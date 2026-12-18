// Firebase Cloud Messaging — Flutter side.
//
// Init flow (once at boot from main.dart):
//   1. Firebase.initializeApp()         — reads google-services.json
//   2. Create the Android notification channel "ziggo_ride_alerts" with the
//      custom sound ride_alert.mp3 (pinned: Android won't change a channel's
//      sound after creation, so bump the channel id if you ever swap files)
//   3. Wire onMessage (foreground), onBackgroundMessage, onTokenRefresh
//   4. Cache the FCM device token; AuthProvider pushes it to the backend
//      right after OTP-verify
//
// Foreground handling: Android does NOT auto-show notifications when the
// app is in the foreground — the message arrives via onMessage and we have
// to display it ourselves with flutter_local_notifications, otherwise the
// user only sees the in-app UI update (silent). That was the cause of "test
// push made a sound but real ride didn't" — the app was open during rides.
//
// EVERYTHING is wrapped in try/catch so missing config / revoked perms /
// mis-configured Firebase degrade to a no-op — the app keeps working, just
// without push.

import 'dart:async';
import 'dart:convert';
import 'dart:io';
import 'dart:isolate';
import 'dart:typed_data';
import 'dart:ui' show IsolateNameServer;

import 'package:dio/dio.dart';
import 'package:firebase_core/firebase_core.dart';
import 'package:firebase_messaging/firebase_messaging.dart';
import 'package:flutter/foundation.dart';
import 'package:flutter/services.dart' show rootBundle;
import 'package:path_provider/path_provider.dart';
import 'package:flutter_local_notifications/flutter_local_notifications.dart';
import 'package:flutter_callkit_incoming/entities/entities.dart';
import 'package:flutter_callkit_incoming/flutter_callkit_incoming.dart';
import 'package:audioplayers/audioplayers.dart';

import '../network/api_client.dart';
import '../services/floating_overlay_service.dart';
import '../storage/token_storage.dart';
import 'merchant_order_alert.dart';
import 'notification_router.dart';
import '../utils/amount_format.dart';

// Must match the channel_id the backend sends in FCM payloads
// (see fcm_service.py `channel_id="ziggo_ride_alarm_v16"`). Bumping this id
// forces Android to create a fresh channel with custom sound and ringtone usage.
const String _rideAlertChannelId = 'ziggo_ride_alarm_v16';
const String _rideAlertChannelName = 'Ride alarms';
const String _rideAlertChannelDesc =
    'New ride requests. Rings like an incoming call until you respond or it expires.';

const String _rideOngoingChannelId = 'ziggo_ride_alarm_ongoing_v1';
const String _rideOngoingChannelName = 'Active ride overlay alerts';
const String _rideOngoingChannelDesc =
    'Quiet notification shown while the floating ride offer card is on screen.';

const String _foodAlertChannelId = 'ziggo_food_alerts_v3';
const String _foodAlertChannelName = 'Food and order alerts';
const String _foodAlertChannelDesc =
    'Food and market order updates. Plays custom sound.';

// Restaurants' and market stalls' new orders: the order bell, on the alarm
// stream so it rings through silent mode. Must match MERCHANT_ORDER_CHANNEL in
// the backend's fcm_service.py.
const String _merchantOrderChannelId = 'ziggo_merchant_orders_v1';
const String _merchantOrderChannelName = 'New orders (restaurant / store)';
const String _merchantOrderChannelDesc =
    'New orders for your restaurant or store. Rings with the order bell until you accept or reject.';

/// Pushes that mean "a merchant has an order to accept". While the app is open
/// the merchant screens ring and show the order themselves.
const Set<String> merchantOrderEvents = {
  'new_food_order',
  'new_market_order',
  'merchant_order_reminder',
};

// Fixed notification id for the ride-alert so it can be cancelled later. The
// ride alert plays an INSISTENT (looping) sound, which keeps ringing until the
// notification is cancelled — so accept / decline / timeout must cancel THIS id
// to stop the sound. A fixed id also means a new request replaces the old one
// rather than stacking.
const int _rideAlertNotificationId = 7001;
const int _merchantOrderNotificationBaseId = 80000;

const String _generalAlertChannelId = 'ziggo_general_alerts_v2';
const String _generalAlertChannelName = 'General updates';
const String _generalAlertChannelDesc =
    'Status updates and general notifications. Plays system default sound.';

/// Server-side breadcrumb from the background isolate, where ApiClient isn't
/// initialised. Fire-and-forget; must never throw into the handler.
Future<void> _bgLog(String message) async {
  try {
    final client = HttpClient()..connectionTimeout = const Duration(seconds: 5);
    final req = await client.postUrl(Uri.parse('https://ziggo.lk/api/v1/public/log'));
    req.headers.contentType = ContentType.json;
    req.write(jsonEncode({'message': message}));
    await (await req.close()).drain<void>();
    client.close();
  } catch (_) {}
}

const String _rideActionAccept = 'accept_ride';
const String _rideActionDecline = 'decline_ride';
const String _merchantActionView = 'view_merchant_order';
const String _bgAlarmStopPortName = 'ziggo_bg_alarm_stop_port';
const String _bgMerchantStopPortName = 'ziggo_bg_merchant_stop_port';
const String _mainAlarmStopPortName = 'ziggo_main_alarm_stop_port';

bool _isMainFcmIsolate = false;

void _notifyIsolatePort(String portName, [dynamic message = 'stop']) {
  try {
    final SendPort? port = IsolateNameServer.lookupPortByName(portName);
    port?.send(message);
  } catch (_) {}
}

String? _extractAnyRequestId(Map<String, dynamic> data) {
  for (final key in const ['booking_id', 'food_order_id', 'market_order_id']) {
    final v = data[key]?.toString();
    if (v != null && v.isNotEmpty && v != '0' && v != 'null') return v;
  }
  return null;
}

int _merchantNotificationId(Map<String, dynamic> data) {
  final raw = data['food_order_id'] ?? data['market_order_id'];
  final parsed = int.tryParse(raw?.toString() ?? '');
  if (parsed == null || parsed <= 0) return _merchantOrderNotificationBaseId;
  return _merchantOrderNotificationBaseId + (parsed % 10000);
}

@pragma('vm:entry-point')
Future<void> notificationTapBackground(NotificationResponse response) async {
  if (response.actionId == _rideActionDecline) {
    try {
      await _stopAlarmAudio();
    } catch (_) {}
    _notifyIsolatePort(_bgAlarmStopPortName, 'stop');
    try {
      final local = FlutterLocalNotificationsPlugin();
      const androidInit = AndroidInitializationSettings('@mipmap/launcher_icon');
      await local.initialize(const InitializationSettings(android: androidInit));
      await local.cancel(_rideAlertNotificationId);
    } catch (_) {}
    final payload = response.payload;
    if (payload != null && payload.isNotEmpty) {
      try {
        final decoded = jsonDecode(payload);
        if (decoded is Map) {
          final map = Map<String, dynamic>.from(decoded);
          final reqId = _extractAnyRequestId(map);
          if (reqId != null) {
            await FloatingOverlayService.recordDeclinedId(reqId);
          }
          await FloatingOverlayService.hideRideRequestOverlayCrossIsolate(
            requestId: reqId,
          );
          _notifyIsolatePort(_mainAlarmStopPortName, {
            'action': 'decline',
            'data': map,
          });
          await _declineRideInBackground(map);
          return;
        }
      } catch (_) {}
    }
    await FloatingOverlayService.hideRideRequestOverlayCrossIsolate();
    _notifyIsolatePort(_mainAlarmStopPortName, 'stop');
  }
}

Future<void> _declineRideInBackground(Map<String, dynamic> data) async {
  try {
    final token = await TokenStorage.getToken();
    if (token == null || token.isEmpty) return;
    final isFood = data['is_food'] == true || data['is_food'] == 'true';
    final isMarket = data['is_market'] == true || data['is_market'] == 'true';
    final rawId = isFood
        ? data['food_order_id']
        : isMarket
            ? data['market_order_id']
            : data['booking_id'];
    final id = int.tryParse(rawId?.toString() ?? '');
    if (id == null || id <= 0) return;
    final path = isFood
        ? '/food/orders/$id/decline'
        : isMarket
            ? '/market/orders/$id/decline'
            : '/bookings/$id/decline';
    final client = HttpClient()..connectionTimeout = const Duration(seconds: 5);
    final req = await client.postUrl(Uri.parse('${ApiConfig.baseUrl}$path'));
    req.headers.set(HttpHeaders.authorizationHeader, 'Bearer $token');
    req.headers.contentType = ContentType.json;
    await (await req.close()).drain<void>();
    client.close();
  } catch (_) {}
}

/// Required for background message handling on Android — Firebase invokes a
/// top-level function in an isolated Dart isolate.
@pragma('vm:entry-point')
Future<void> firebaseMessagingBackgroundHandler(RemoteMessage message) async {
  // The background isolate is a fresh Dart VM — Firebase must be re-initialised
  // here or any Firebase call (and some plugin plumbing) fails on release.
  try {
    await Firebase.initializeApp();
  } catch (_) {}

  final data = message.data;
  final event = data['event']?.toString();
  unawaited(_bgLog('[fcm-bg] handler invoked event=$event booking_id=${data['booking_id']} platform=${Platform.operatingSystem}'));

  final dataMap = Map<String, dynamic>.from(data);

  // Merchant answered / auto-cancelled / status update: stop the ringing order
  // bell and clear its tray notification, then show a quiet update if needed.
  final isMerchantAnswered = event == 'merchant_order_answered';
  final isMerchantUpdate = dataMap['audience']?.toString() == 'merchant' &&
      (event == 'order_update' || event == 'market_order_update');
  if (isMerchantAnswered || isMerchantUpdate) {
    try {
      await _bgMerchantAudio.stop();
    } catch (_) {}
    _notifyIsolatePort(_bgMerchantStopPortName, 'stop');
    if (Platform.isAndroid) {
      try {
        final local = FlutterLocalNotificationsPlugin();
        const androidInit = AndroidInitializationSettings('@mipmap/launcher_icon');
        await local.initialize(const InitializationSettings(android: androidInit));
        await local.cancel(_merchantNotificationId(dataMap));

        final title = dataMap['title']?.toString();
        final body = dataMap['body']?.toString();
        if (!isMerchantAnswered && title != null && title.isNotEmpty) {
          final androidPlugin = local.resolvePlatformSpecificImplementation<
              AndroidFlutterLocalNotificationsPlugin>();
          if (androidPlugin != null) {
            await createGeneralAlertChannel(androidPlugin);
          }
          final orderId = dataMap['food_order_id'] ?? dataMap['market_order_id'];
          final kind = dataMap['food_order_id'] != null ? 'food' : 'market';
          final tag = orderId != null ? 'merchant_${kind}_$orderId' : null;
          await local.show(
            tag != null ? 0 : message.messageId.hashCode,
            title,
            body,
            NotificationDetails(
              android: AndroidNotificationDetails(
                _generalAlertChannelId,
                _generalAlertChannelName,
                channelDescription: _generalAlertChannelDesc,
                playSound: true,
                enableVibration: true,
                tag: tag,
              ),
            ),
            payload: jsonEncode(dataMap),
          );
        }
      } catch (_) {}
    }
    return;
  }

  // New / reminded restaurant or market order: Android >= 1.1.11 receives this as
  // data-only so Doze mode still wakes the app and rings the order bell loudly.
  if (event != null && merchantOrderEvents.contains(event)) {
    if (!Platform.isAndroid) {
      return;
    }
    final isMarket = event == 'new_market_order' || dataMap['market_order_id'] != null;
    final defaultTitle = event == 'merchant_order_reminder'
        ? 'Order waiting for you'
        : (isMarket ? 'New market order' : 'New food order');
    final title = (dataMap['title']?.toString().isNotEmpty == true)
        ? dataMap['title'].toString()
        : defaultTitle;
    final body = (dataMap['body']?.toString().isNotEmpty == true)
        ? dataMap['body'].toString()
        : 'Tap to accept or reject.';

    try {
      final local = FlutterLocalNotificationsPlugin();
      const androidInit = AndroidInitializationSettings('@mipmap/launcher_icon');
      await local.initialize(const InitializationSettings(android: androidInit));
      final androidPlugin = local.resolvePlatformSpecificImplementation<
          AndroidFlutterLocalNotificationsPlugin>();
      if (androidPlugin != null) {
        await createMerchantOrderChannel(androidPlugin);
      }
      await showMerchantOrderAlarm(local, title, body, dataMap);
      unawaited(_bgLog('[fcm-bg] merchant alarm shown event=$event order_id=${dataMap['food_order_id'] ?? dataMap['market_order_id']}'));
    } catch (e) {
      unawaited(_bgLog('[fcm-bg] merchant alarm FAILED event=$event: $e'));
    }
    return;
  }

  final status = (data['status'] ?? '').toString().toLowerCase();
  final isCancel = event == 'booking_cancelled' ||
      status == 'cancelled' ||
      status == 'canceled' ||
      (event != null && event.toString().toLowerCase().contains('cancel'));

  if (event == 'ride_taken' ||
      event == 'order_taken' ||
      event == 'market_order_taken' ||
      isCancel) {
    try {
      await _stopAlarmAudio();
    } catch (_) {}
    _notifyIsolatePort(_bgAlarmStopPortName, 'stop');
    _notifyIsolatePort(_mainAlarmStopPortName, {
      'action': 'cleared',
      'data': Map<String, dynamic>.from(data),
    });
    if (Platform.isAndroid) {
      final reqId = _extractAnyRequestId(Map<String, dynamic>.from(data));
      if (reqId != null) {
        try {
          await FloatingOverlayService.recordHandledId(reqId);
        } catch (_) {}
      }
      try {
        await FloatingOverlayService.hideRideRequestOverlayCrossIsolate(
          requestId: reqId,
        );
      } catch (_) {}
      try {
        final local = FlutterLocalNotificationsPlugin();
        const androidInit = AndroidInitializationSettings('@mipmap/launcher_icon');
        await local.initialize(const InitializationSettings(android: androidInit));
        await local.cancel(_rideAlertNotificationId);
      } catch (_) {}
    } else if (Platform.isIOS) {
      try {
        final local = FlutterLocalNotificationsPlugin();
        const iosInit = DarwinInitializationSettings();
        await local.initialize(const InitializationSettings(iOS: iosInit));
        await local.cancel(_rideAlertNotificationId);
      } catch (_) {}
    }
    return;
  }

  if (event == 'new_ride_request') {
    // On iOS, standard APNs already presents the alert banner with ride_alert.caf.
    // Never invoke CallKit (showCallkitIncoming) from a non-VoIP background push,
    // because iOS terminates/crashes apps that report CallKit calls without PushKit.
    if (!Platform.isAndroid) {
      return;
    }

    final dataMap = Map<String, dynamic>.from(data);
    final reqId = _extractAnyRequestId(dataMap);
    if (reqId != null && await FloatingOverlayService.wasRecentlyHandled(reqId)) {
      return;
    }

    final title = data['title'] ?? 'Incoming Ride Request';
    final body = data['body'] ?? 'Tap to view and accept the ride';

    final local = FlutterLocalNotificationsPlugin();
    const androidInit = AndroidInitializationSettings('@mipmap/launcher_icon');
    await local.initialize(const InitializationSettings(android: androidInit));

    // Ensure the call channel exists in the background isolate before showing
    final androidPlugin = local.resolvePlatformSpecificImplementation<
        AndroidFlutterLocalNotificationsPlugin>();
    if (androidPlugin != null) {
      await createRideAlarmChannel(androidPlugin);
    }

    final alreadyRingingInMain = reqId != null &&
        await FloatingOverlayService.wasMainAlarmRecentlyShown(reqId);
    if (alreadyRingingInMain) {
      unawaited(_bgLog('[fcm-bg] skipped duplicate alarm booking_id=${data['booking_id']} (already alerted by WS)'));
      return;
    }
    try {
      await showRideAlarm(
        local,
        title,
        body,
        data,
      );
      unawaited(FloatingOverlayService.showRideRequestOverlayFromBackground(
        FcmService.instance.parseFcmData(dataMap),
      ));
      unawaited(_bgLog('[fcm-bg] alarm shown booking_id=${data['booking_id']}'));
    } catch (e) {
      unawaited(_bgLog('[fcm-bg] alarm FAILED booking_id=${data['booking_id']}: $e'));
    }
  }
}

/// Top-level helper to trigger native CallKit incoming call screen on iOS.
Future<void> showCallkitIncomingForRide(Map<String, dynamic> data) async {
  try {
    final bookingId = (data['booking_id'] ??
            data['food_order_id'] ??
            data['market_order_id'] ??
            DateTime.now().millisecondsSinceEpoch)
        .toString();
    final isFood = data['is_food'] == 'true' || data['is_food'] == true;
    final isMarket = data['is_market'] == 'true' || data['is_market'] == true;

    String callerName = 'New Ride Request';
    if (isFood) {
      callerName = 'New Delivery Request';
    } else if (isMarket) {
      callerName = 'New Market Order';
    }

    final fare = data['fare'] != null ? 'Rs. ${formatAmount(data['fare'])}' : '';
    final pickup = (data['pickup_address'] ??
            data['restaurant_name'] ??
            data['vendor_name'] ??
            '')
        .toString();
    final handle = [fare, pickup].where((s) => s.isNotEmpty).join(' • ');

    final callParams = CallKitParams(
      id: bookingId,
      nameCaller: callerName,
      appName: 'Ziggo Driver',
      avatar: 'https://ziggo.lk/assets/logo.png',
      handle: handle.isNotEmpty ? handle : 'Tap to accept ride',
      type: 0,
      duration: 30000,
      textAccept: 'Accept',
      textDecline: 'Decline',
      extra: Map<String, dynamic>.from(data),
      headers: <String, dynamic>{'apiKey': 'ziggo'},
      android: const AndroidParams(
        isCustomNotification: true,
        isShowLogo: false,
        ringtonePath: 'ride_alert',
        backgroundColor: '#051347',
        actionColor: '#22c55e',
        textColor: '#ffffff',
      ),
      ios: const IOSParams(
        iconName: 'AppIcon',
        handleType: 'generic',
        supportsVideo: false,
        maximumCallGroups: 1,
        maximumCallsPerCallGroup: 1,
        audioSessionMode: 'default',
        audioSessionActive: true,
        audioSessionPreferredSampleRate: 44100.0,
        audioSessionPreferredIOBufferDuration: 0.005,
        supportsDTMF: false,
        supportsHolding: false,
        supportsGrouping: false,
        supportsUngrouping: false,
        ringtonePath: 'ride_alert.caf',
      ),
    );

    await FlutterCallkitIncoming.showCallkitIncoming(callParams);
    unawaited(_bgLog('[callkit] showCallkitIncoming triggered booking_id=$bookingId'));
  } catch (e) {
    unawaited(_bgLog('[callkit] showCallkitIncoming failed: $e'));
  }
}

/// Create (or re-create) the ride alarm channel. Tries the custom ringtone sound
/// first and silently falls back to the system default if the raw resource
/// can't be resolved — a missing asset should cost us the ringtone, never the
/// alert itself.
Future<void> createRideAlarmChannel(
  AndroidFlutterLocalNotificationsPlugin plugin,
) async {
  // Remove stale obsolete channels from earlier iterations so they don't linger on device.
  // IMPORTANT: Android freezes a channel's sound after first creation. The only way to change
  // the sound is to delete the old channel and create a new one with a bumped ID.
  for (final oldId in const [
    'ziggo_ride_alarm_v10',
    'ziggo_ride_alarm_v11',
    'ziggo_ride_alarm_v12',
    'ziggo_ride_alarm_v13',
    'ziggo_ride_alarm_v14',
    'ziggo_ride_alarm_v15',
    'ziggo_ride_calls_v8',
    'ziggo_ride_alerts',
  ]) {
    try {
      await plugin.deleteNotificationChannel(oldId);
    } catch (_) {}
  }

  // Channel with our custom ride_alert.mp3 ringtone.
  final channelWithCustomSound = AndroidNotificationChannel(
    _rideAlertChannelId,
    _rideAlertChannelName,
    description: _rideAlertChannelDesc,
    importance: Importance.max,
    playSound: true,
    sound: const RawResourceAndroidNotificationSound('ride_alert'),
    // Use the alarm audio stream so it rings through silent/vibrate modes
    // and plays full-volume ringtone on the loudspeaker.
    audioAttributesUsage: AudioAttributesUsage.alarm,
    enableVibration: true,
    vibrationPattern: Int64List.fromList([0, 1000, 500, 1000, 500, 1000]),
  );

  // Fallback: if our custom .mp3 can't be resolved, use the system default
  // ringtone — the driver will ALWAYS hear a sound, never silence.
  final channelWithDefaultSound = AndroidNotificationChannel(
    _rideAlertChannelId,
    _rideAlertChannelName,
    description: _rideAlertChannelDesc,
    importance: Importance.max,
    playSound: true,
    sound: null,
    audioAttributesUsage: AudioAttributesUsage.alarm,
    enableVibration: true,
    vibrationPattern: Int64List.fromList([0, 1000, 500, 1000, 500, 1000]),
  );

  try {
    await plugin.createNotificationChannel(channelWithCustomSound);
    unawaited(_bgLog('[fcm-bg] ride alarm channel created with custom sound ride_alert.mp3'));
  } catch (e) {
    unawaited(_bgLog('[fcm-bg] custom sound FAILED ($e) — falling back to system default ringtone'));
    try {
      await plugin.createNotificationChannel(channelWithDefaultSound);
      unawaited(_bgLog('[fcm-bg] ride alarm channel created with system default ringtone'));
    } catch (e2) {
      unawaited(_bgLog('[fcm-bg] channel creation COMPLETELY FAILED: $e2'));
    }
  }

  try {
    await plugin.createNotificationChannel(
      const AndroidNotificationChannel(
        _rideOngoingChannelId,
        _rideOngoingChannelName,
        description: _rideOngoingChannelDesc,
        importance: Importance.low,
        playSound: false,
        enableVibration: false,
      ),
    );
  } catch (_) {}
}

Future<void> createMerchantOrderChannel(
  AndroidFlutterLocalNotificationsPlugin plugin,
) async {
  final custom = AndroidNotificationChannel(
    _merchantOrderChannelId,
    _merchantOrderChannelName,
    description: _merchantOrderChannelDesc,
    importance: Importance.max,
    playSound: true,
    sound: const RawResourceAndroidNotificationSound('order_alert'),
    audioAttributesUsage: AudioAttributesUsage.alarm,
    enableVibration: true,
    vibrationPattern: Int64List.fromList([0, 800, 400, 800, 400, 800]),
  );
  final fallback = AndroidNotificationChannel(
    _merchantOrderChannelId,
    _merchantOrderChannelName,
    description: _merchantOrderChannelDesc,
    importance: Importance.max,
    playSound: true,
    audioAttributesUsage: AudioAttributesUsage.alarm,
    enableVibration: true,
    vibrationPattern: Int64List.fromList([0, 800, 400, 800, 400, 800]),
  );
  try {
    await plugin.createNotificationChannel(custom);
  } catch (_) {
    try {
      await plugin.createNotificationChannel(fallback);
    } catch (_) {}
  }
}

Future<void> createGeneralAlertChannel(
  AndroidFlutterLocalNotificationsPlugin plugin,
) async {
  try {
    await plugin.createNotificationChannel(
      const AndroidNotificationChannel(
        _generalAlertChannelId,
        _generalAlertChannelName,
        description: _generalAlertChannelDesc,
        importance: Importance.defaultImportance,
        playSound: true,
        enableVibration: true,
      ),
    );
  } catch (_) {}
}

class _BgAlarmAudio {
  _BgAlarmAudio({required this.portName, required this.assetPath});

  final String portName;
  final String assetPath;
  final AudioPlayer player = AudioPlayer();
  Timer? stopTimer;
  ReceivePort? receivePort;

  Future<void> play({
    required int timeoutSeconds,
    Future<void> Function()? onTimeout,
  }) async {
    stopTimer?.cancel();
    if (!_isMainFcmIsolate) {
      try {
        receivePort?.close();
        final rp = ReceivePort();
        receivePort = rp;
        IsolateNameServer.removePortNameMapping(portName);
        IsolateNameServer.registerPortWithName(rp.sendPort, portName);
        rp.listen((_) {
          unawaited(stop());
        });
      } catch (_) {}
    }
    try {
      await player.setAudioContext(
        AudioContext(
          android: const AudioContextAndroid(
            isSpeakerphoneOn: true,
            stayAwake: true,
            contentType: AndroidContentType.music,
            usageType: AndroidUsageType.alarm,
            audioMode: AndroidAudioMode.normal,
          ),
          iOS: AudioContextIOS(
            category: AVAudioSessionCategory.playback,
            options: const {
              AVAudioSessionOptions.defaultToSpeaker,
            },
          ),
        ),
      );
      await player.setVolume(1.0);
      await player.setReleaseMode(ReleaseMode.loop);
      await player.play(AssetSource(assetPath));
    } catch (_) {}

    stopTimer = Timer(Duration(seconds: timeoutSeconds), () async {
      await stop();
      if (onTimeout != null) {
        try {
          await onTimeout();
        } catch (_) {}
      }
    });
  }

  Future<void> stop() async {
    stopTimer?.cancel();
    stopTimer = null;
    try {
      await player.stop();
    } catch (_) {}
  }
}

final _BgAlarmAudio _bgRideAudio = _BgAlarmAudio(
  portName: _bgAlarmStopPortName,
  assetPath: 'sounds/ride_alert.mp3',
);

final _BgAlarmAudio _bgMerchantAudio = _BgAlarmAudio(
  portName: _bgMerchantStopPortName,
  assetPath: 'sounds/order_alert.mp3',
);

Future<void> _playAlarmAudio([int timeoutSeconds = 30]) async {
  // Hard auto-stop timer: shuts off looping siren and cancels notification
  // if the driver ignores or doesn't interact with it.
  await _bgRideAudio.play(
    timeoutSeconds: timeoutSeconds,
    onTimeout: () async {
      try {
        await FloatingOverlayService.hideRideRequestOverlayCrossIsolate();
      } catch (_) {}
      try {
        final local = FlutterLocalNotificationsPlugin();
        const androidInit = AndroidInitializationSettings('@mipmap/launcher_icon');
        await local.initialize(const InitializationSettings(android: androidInit));
        await local.cancel(_rideAlertNotificationId);
      } catch (_) {}
    },
  );
}

Future<void> _stopAlarmAudio() => _bgRideAudio.stop();

/// Show a high-priority Android merchant order alarm from the background isolate
/// so Doze mode and other foreground apps do not silence incoming orders.
Future<void> showMerchantOrderAlarm(
  FlutterLocalNotificationsPlugin plugin,
  String title,
  String body,
  Map<String, dynamic> data,
) async {
  unawaited(_bgMerchantAudio.play(timeoutSeconds: 20));
  final notifId = _merchantNotificationId(data);
  final vibrationPattern = Int64List.fromList([0, 800, 400, 800, 400, 800]);
  const actions = <AndroidNotificationAction>[
    AndroidNotificationAction(
      _merchantActionView,
      'VIEW ORDER',
      showsUserInterface: true,
      cancelNotification: true,
    ),
  ];

  Future<void> showWithSound(bool useCustomSound) {
    return plugin.show(
      notifId,
      title,
      body,
      NotificationDetails(
        android: AndroidNotificationDetails(
          _merchantOrderChannelId,
          _merchantOrderChannelName,
          channelDescription: _merchantOrderChannelDesc,
          importance: Importance.max,
          priority: Priority.max,
          playSound: true,
          sound: useCustomSound
              ? const RawResourceAndroidNotificationSound('order_alert')
              : null,
          audioAttributesUsage: AudioAttributesUsage.alarm,
          category: AndroidNotificationCategory.alarm,
          fullScreenIntent: true,
          enableVibration: true,
          vibrationPattern: vibrationPattern,
          autoCancel: true,
          timeoutAfter: 55000,
          visibility: NotificationVisibility.public,
          actions: actions,
        ),
      ),
      payload: jsonEncode(data),
    );
  }

  try {
    await showWithSound(true);
  } catch (_) {
    try {
      await showWithSound(false);
    } catch (_) {}
  }
}

/// The Android ride alarm. Shared by the FCM background isolate (app killed or
/// suspended) and the main isolate (app alive on its WebSocket in the
/// background) — both use the same notification id, so whichever fires second
/// replaces the first instead of stacking a duplicate.
Future<void> showRideAlarm(
  FlutterLocalNotificationsPlugin plugin,
  String title,
  String body,
  Map<String, dynamic> data, {
  bool playAudio = true,
  bool suppressHeadsUp = false,
}) async {
  final rawTimeout = int.tryParse(data['expires_in_seconds']?.toString() ?? '') ?? 30;
  final int timeoutSeconds = rawTimeout.clamp(5, 120);
  if (playAudio) {
    unawaited(_playAlarmAudio(timeoutSeconds));
  }
  final vibrationPattern = Int64List.fromList([0, 1000, 500, 1000, 500, 1000]);
  const androidActions = <AndroidNotificationAction>[
    AndroidNotificationAction(
      _rideActionAccept,
      'ACCEPT',
      showsUserInterface: true,
      cancelNotification: true,
    ),
    AndroidNotificationAction(
      _rideActionDecline,
      'DECLINE',
      showsUserInterface: false,
      cancelNotification: true,
    ),
  ];

  if (suppressHeadsUp) {
    try {
      await plugin.show(
        _rideAlertNotificationId,
        title,
        body,
        NotificationDetails(
          android: AndroidNotificationDetails(
            _rideOngoingChannelId,
            _rideOngoingChannelName,
            channelDescription: _rideOngoingChannelDesc,
            importance: Importance.low,
            priority: Priority.low,
            playSound: false,
            enableVibration: false,
            fullScreenIntent: false,
            ongoing: true,
            autoCancel: false,
            timeoutAfter: timeoutSeconds * 1000,
            visibility: NotificationVisibility.public,
            actions: androidActions,
          ),
        ),
        payload: jsonEncode(data),
      );
    } catch (_) {}
    return;
  }

  try {
    await plugin.show(
      _rideAlertNotificationId,
      title,
      body,
      NotificationDetails(
        android: AndroidNotificationDetails(
          _rideAlertChannelId,
          _rideAlertChannelName,
          channelDescription: _rideAlertChannelDesc,
          importance: Importance.max,
          priority: Priority.max,
          playSound: true,
          sound: const RawResourceAndroidNotificationSound('ride_alert'),
          audioAttributesUsage: AudioAttributesUsage.alarm,
          category: AndroidNotificationCategory.call,
          // fullScreenIntent wakes the screen when locked and displays heads-up
          fullScreenIntent: true,
          // FLAG_INSISTENT (4) — loop the sound until the notification clears.
          additionalFlags: Int32List.fromList(<int>[4]),
          enableVibration: true,
          vibrationPattern: vibrationPattern,
          ongoing: true,
          autoCancel: false,
          timeoutAfter: timeoutSeconds * 1000, // matches expires_in_seconds: 30 from backend
          visibility: NotificationVisibility.public,
          actions: androidActions,
        ),
      ),
      payload: jsonEncode(data),
    );
  } catch (e) {
    unawaited(_bgLog('[fcm-bg] showRideAlarm with custom sound failed: $e, trying fallback'));
    try {
      await plugin.show(
        _rideAlertNotificationId,
        title,
        body,
        NotificationDetails(
          android: AndroidNotificationDetails(
            _rideAlertChannelId,
            _rideAlertChannelName,
            channelDescription: _rideAlertChannelDesc,
            importance: Importance.max,
            priority: Priority.max,
            playSound: true,
            audioAttributesUsage: AudioAttributesUsage.alarm,
            category: AndroidNotificationCategory.call,
            fullScreenIntent: true,
            additionalFlags: Int32List.fromList(<int>[4]),
            enableVibration: true,
            vibrationPattern: vibrationPattern,
            ongoing: true,
            autoCancel: false,
            timeoutAfter: timeoutSeconds * 1000,
            visibility: NotificationVisibility.public,
            actions: androidActions,
          ),
        ),
        payload: jsonEncode(data),
      );
    } catch (_) {}
  }
}

class FcmService {
  FcmService._();
  static final FcmService instance = FcmService._();

  Future<void>? _initFuture;
  bool _firebaseAvailable = false;
   String? _cachedToken;
  String? _lastUploadedToken;
  StreamSubscription<RemoteMessage>? _foregroundSub;
  StreamSubscription<String>? _tokenSub;

  final FlutterLocalNotificationsPlugin _local = FlutterLocalNotificationsPlugin();

  bool get firebaseAvailable => _firebaseAvailable;
  String? get cachedToken => _cachedToken;

  /// Call once during app startup. Idempotent — repeated calls return the same
  /// in-flight (or completed) future, so callers can `await init()` to be sure
  /// the device token has been fetched before registering it with the backend.
  Future<void> init() => _initFuture ??= _init();

  Future<void> _init() async {
    _isMainFcmIsolate = true;
    _registerMainStopPort();
    try {
      await Firebase.initializeApp();
      _firebaseAvailable = true;
      unawaited(_logToServer('[fcm] Firebase initialized successfully on iOS/Android.'));
      await _installIosNotificationSounds();
    } catch (e) {
      unawaited(_logToServer('[fcm] Firebase.initializeApp failed: $e'));
      if (kDebugMode) {
        debugPrint('[fcm] Firebase.initializeApp failed: $e — push disabled');
      }
      return;
    }

    try {
      // 1. flutter_local_notifications init (Android + iOS)
      const androidInit = AndroidInitializationSettings('@mipmap/launcher_icon');
      const iosInit = DarwinInitializationSettings(
        requestAlertPermission: true,
        requestBadgePermission: true,
        requestSoundPermission: true,
      );
      await _local.initialize(
        const InitializationSettings(android: androidInit, iOS: iosInit),
        onDidReceiveNotificationResponse: _handleLocalNotificationResponse,
        onDidReceiveBackgroundNotificationResponse: notificationTapBackground,
      );

      final launchDetails = await _local.getNotificationAppLaunchDetails();
      if (launchDetails != null &&
          launchDetails.didNotificationLaunchApp &&
          launchDetails.notificationResponse != null) {
        _handleLocalNotificationResponse(launchDetails.notificationResponse!);
      }

      // 2. Register the Android channels.
      //    Idempotent — calling create on an existing channel is a no-op.
      if (Platform.isAndroid) {
        final androidPlugin = _local
            .resolvePlatformSpecificImplementation<
                AndroidFlutterLocalNotificationsPlugin>();
        if (androidPlugin != null) {
          // Same definition and same fallback as the background isolate.
          await createRideAlarmChannel(androidPlugin);
          await androidPlugin.createNotificationChannel(
            const AndroidNotificationChannel(
              _foodAlertChannelId,
              _foodAlertChannelName,
              description: _foodAlertChannelDesc,
              importance: Importance.max,
              playSound: true,
              sound: RawResourceAndroidNotificationSound('food_alert'),
              enableVibration: true,
            ),
          );
          await createMerchantOrderChannel(androidPlugin);
          await createGeneralAlertChannel(androidPlugin);
        }
      }

      // 3. Permissions
      final messaging = FirebaseMessaging.instance;
      if (Platform.isIOS) {
        await messaging.requestPermission(alert: true, badge: true, sound: true);
      } else if (Platform.isAndroid) {
        // Android 13+ requires runtime POST_NOTIFICATIONS permission. The
        // firebase_messaging method handles all versions transparently.
        await messaging.requestPermission(alert: true, badge: true, sound: true);
      }

      if (Platform.isAndroid) {
        final st = await messaging.getNotificationSettings();
        unawaited(_logToServer('[fcm] android notification permission: ${st.authorizationStatus}'));
      }

      // 4. Foreground display behaviour
      //    iOS: tell the OS to show the banner + play sound when the app is
      //    in the foreground (otherwise iOS suppresses everything by default).
      await messaging.setForegroundNotificationPresentationOptions(
        alert: true,
        badge: true,
        sound: true,
      );

      // 5. Wire handlers
      FirebaseMessaging.onBackgroundMessage(firebaseMessagingBackgroundHandler);
      _foregroundSub = FirebaseMessaging.onMessage.listen(_onForegroundMessage);

      // Wire CallKit action listener on Android only (iOS does not use PushKit VoIP)
      if (Platform.isAndroid) {
        FlutterCallkitIncoming.onEvent.listen((CallEvent? callEvent) {
          if (callEvent == null) return;
          switch (callEvent.event) {
            case Event.actionCallAccept:
              unawaited(cancelRideAlert());
              final extra = callEvent.body?['extra'];
              if (extra is Map) {
                final map = Map<String, dynamic>.from(extra);
                map['_auto_action'] = 'accept';
                _handleNotificationDataClick(map);
              }
              break;
            case Event.actionCallDecline:
            case Event.actionCallEnded:
            case Event.actionCallTimeout:
              unawaited(cancelRideAlert());
              break;
            default:
              break;
          }
        });
      }

      // Handle when the app is in the background and opened by a notification tap
      FirebaseMessaging.onMessageOpenedApp.listen((RemoteMessage message) {
        if (kDebugMode) {
          debugPrint('[fcm] notification opened app: ${message.data}');
        }
        _handleNotificationClick(message);
      });

      // Handle when the app is completely terminated and opened by a notification tap
      FirebaseMessaging.instance.getInitialMessage().then((RemoteMessage? message) {
        if (message != null) {
          if (kDebugMode) {
            debugPrint('[fcm] initial message: ${message.data}');
          }
          _handleNotificationClick(message);
        }
      });

      // 6. Cache token + listen for rotations
      if (Platform.isIOS) {
        final apns = await messaging.getAPNSToken();
        if (apns != null) {
          try {
            _cachedToken = await messaging.getToken();
          } catch (_) {}
        }
      } else {
        _cachedToken = await messaging.getToken();
      }
      unawaited(_logToServer('[fcm] init step 6 done, cachedToken: ${(_cachedToken != null && _cachedToken!.length > 15) ? _cachedToken!.substring(0, 15) : _cachedToken}...'));
      _tokenSub = messaging.onTokenRefresh.listen((t) {
        _cachedToken = t;
        unawaited(_logToServer('[fcm] onTokenRefresh triggered: ${(t.length > 15) ? t.substring(0, 15) : t}...'));
        unawaited(_sendToBackend(t));
      });

      if (kDebugMode) {
        debugPrint('[fcm] init complete, channel=$_rideAlertChannelId, token=${_cachedToken?.substring(0, 20)}...');
      }
    } catch (e) {
      unawaited(_logToServer('[fcm] init step failed: $e'));
      if (kDebugMode) debugPrint('[fcm] init step failed: $e');
    }
  }

  Future<void> _logToServer(String msg) async {
    try {
      await ApiClient.instance.dio.post(
        '/public/log',
        data: {'message': msg},
      );
    } catch (_) {}
  }

  ReceivePort? _mainStopReceivePort;

  void _registerMainStopPort() {
    try {
      _mainStopReceivePort?.close();
      final rp = ReceivePort();
      _mainStopReceivePort = rp;
      IsolateNameServer.removePortNameMapping(_mainAlarmStopPortName);
      IsolateNameServer.registerPortWithName(rp.sendPort, _mainAlarmStopPortName);
      rp.listen((msg) {
        unawaited(cancelRideAlert());
        if (msg is Map) {
          final action = msg['action']?.toString();
          final rawData = msg['data'];
          if (rawData is Map) {
            final map = Map<String, dynamic>.from(rawData);
            if (action == 'decline') {
              _rideDeclinedController.add(map);
            } else if (action == 'cleared') {
              _rideClearedController.add(map);
            }
          }
        }
      });
    } catch (_) {}
  }

  final StreamController<RemoteMessage> _clickController = StreamController<RemoteMessage>.broadcast();
  Stream<RemoteMessage> get onNotificationClicked => _clickController.stream;
  RemoteMessage? _pendingClick;
  Map<String, dynamic>? _pendingDataClick;

  final StreamController<Map<String, dynamic>> _foregroundEventsController = StreamController<Map<String, dynamic>>.broadcast();
  Stream<Map<String, dynamic>> get onForegroundEvent => _foregroundEventsController.stream;

  final StreamController<Map<String, dynamic>> _rideDeclinedController = StreamController<Map<String, dynamic>>.broadcast();
  Stream<Map<String, dynamic>> get onRideDeclined => _rideDeclinedController.stream;

  final StreamController<Map<String, dynamic>> _rideClearedController = StreamController<Map<String, dynamic>>.broadcast();
  Stream<Map<String, dynamic>> get onRideCleared => _rideClearedController.stream;

  final StreamController<void> _rideAlertCancelledController = StreamController<void>.broadcast();
  Stream<void> get onRideAlertCancelled => _rideAlertCancelledController.stream;

  RemoteMessage? consumePendingClick() {
    final msg = _pendingClick;
    _pendingClick = null;
    return msg;
  }

  Map<String, dynamic>? consumePendingDataClick() {
    final d = _pendingDataClick;
    _pendingDataClick = null;
    return d;
  }

  void _handleLocalNotificationResponse(NotificationResponse response) {
    unawaited(cancelRideAlert());
    unawaited(clearMerchantOrderNotifications());
    final payload = response.payload;
    Map<String, dynamic>? decoded;
    if (payload != null && payload.isNotEmpty) {
      try {
        final raw = jsonDecode(payload);
        if (raw is Map) {
          decoded = Map<String, dynamic>.from(raw);
        }
      } catch (e) {
        if (kDebugMode) debugPrint('[fcm] local notif payload decode error: $e');
      }
    }
    if (response.actionId == _rideActionDecline) {
      if (decoded != null) {
        final reqId = _extractAnyRequestId(decoded);
        if (reqId != null) {
          unawaited(FloatingOverlayService.recordDeclinedId(reqId));
        }
        _rideDeclinedController.add(decoded);
        unawaited(_declineRideInBackground(decoded));
      }
      return;
    }
    if (decoded != null) {
      if (response.actionId == _rideActionAccept) {
        decoded['_auto_action'] = 'accept';
      }
      _handleNotificationDataClick(decoded);
      return;
    }
    _handleNotificationDataClick({'event': 'broadcast_message'});
  }

  void _handleNotificationClick(RemoteMessage message) {
    unawaited(clearMerchantOrderNotifications());
    unawaited(_logToServer('[fcm] notification tapped event=${message.data['event']} booking_id=${message.data['booking_id']}'));
    _pendingClick = message;
    _pendingDataClick = message.data;
    _clickController.add(message);
    unawaited(NotificationRouter.handleNotification(message.data).then((handled) {
      if (handled) {
        if (identical(_pendingClick, message)) _pendingClick = null;
        if (identical(_pendingDataClick, message.data)) _pendingDataClick = null;
      }
    }));
  }

  void _handleNotificationDataClick(Map<String, dynamic> data) {
    _pendingDataClick = data;
    unawaited(NotificationRouter.handleNotification(data).then((handled) {
      if (handled && identical(_pendingDataClick, data)) {
        _pendingDataClick = null;
      }
    }));
  }
  /// Parses a Map<String, dynamic> FCM data payload into typed fields suitable for DriverProvider/BookingProvider.
  Map<String, dynamic> parseFcmData(Map<String, dynamic> data) {
    final result = <String, dynamic>{};
    
    data.forEach((key, value) {
      result[key] = value;
    });

    const intFields = [
      'booking_id',
      'food_order_id',
      'market_order_id',
      'duration_min',
      'expires_in_seconds',
      'rental_hours',
      'courier_eta_days',
      'stop_count',
    ];
    for (final field in intFields) {
      if (data.containsKey(field) && data[field] != null) {
        result[field] = int.tryParse(data[field]!.toString()) ?? result[field];
      }
    }

    const doubleFields = [
      'pickup_lat',
      'pickup_lng',
      'drop_lat',
      'drop_lng',
      'distance_km',
      'fare',
      'driver_earnings',
      'parcel_weight_kg',
    ];
    for (final field in doubleFields) {
      if (data.containsKey(field) && data[field] != null) {
        result[field] = double.tryParse(data[field]!.toString()) ?? result[field];
      }
    }

    const boolFields = [
      'is_flash',
      'is_rental',
      'is_courier',
      'is_food',
      'is_market',
    ];
    for (final field in boolFields) {
      if (data.containsKey(field) && data[field] != null) {
        final val = data[field]!.toString().toLowerCase();
        result[field] = val == 'true' || val == '1';
      }
    }

    return result;
  }

  /// Push the FCM token to the backend. Called after a successful login.
  /// Push the FCM token to the backend. Called after a successful login.
  Future<bool> registerWithBackend() async {
    unawaited(_logToServer('[fcm] registerWithBackend called. waiting for init...'));
    await init();
    unawaited(_logToServer('[fcm] init finished inside registerWithBackend. firebaseAvailable: $_firebaseAvailable'));
    if (!_firebaseAvailable) return false;
    
    if (Platform.isIOS && _cachedToken == null) {
      unawaited(_logToServer('[fcm] iOS device: checking APNS token before retrieving FCM token...'));
      String? apnsToken = await FirebaseMessaging.instance.getAPNSToken();
      int apnsRetries = 0;
      while (apnsToken == null && apnsRetries < 15) {
        unawaited(_logToServer('[fcm] APNS token is null, waiting... try $apnsRetries'));
        await Future.delayed(const Duration(seconds: 1));
        apnsToken = await FirebaseMessaging.instance.getAPNSToken();
        apnsRetries++;
      }
      if (apnsToken == null) {
        unawaited(_logToServer('[fcm] APNS token failed to register after 15 seconds. Make sure your provisioning/certificates match.'));
      } else {
        unawaited(_logToServer('[fcm] APNS token successfully set: ${apnsToken.length > 10 ? apnsToken.substring(0, 10) : apnsToken}...'));
      }
    }

    String? token = _cachedToken;
    unawaited(_logToServer('[fcm] starting token retrieval loop. initial cached token: ${(token != null && token.length > 15) ? token.substring(0, 15) : token}'));
    // Retry up to 8 times with a 1-second delay if the token is null (very common on iOS startup/login)
    for (int i = 0; i < 8; i++) {
      if (token != null && token.isNotEmpty) break;
      try {
        token = await FirebaseMessaging.instance.getToken();
        unawaited(_logToServer('[fcm] getToken loop try $i: ${(token != null && token.length > 15) ? token.substring(0, 15) : token}'));
      } catch (e) {
        unawaited(_logToServer('[fcm] getToken loop try $i threw error: $e'));
      }
      if (token == null || token.isEmpty) {
        await Future.delayed(const Duration(seconds: 1));
      }
    }
    _cachedToken = token;
    unawaited(_logToServer('[fcm] token retrieval loop finished. cachedToken: ${(token != null && token.length > 15) ? token.substring(0, 15) : token}'));
    
    if (token == null || token.isEmpty) return false;
    return _sendToBackend(token);
  }

  /// Clear the FCM token on the backend so the device stops getting pushes
  /// addressed to the previous user. Called from AuthProvider.logout()
  /// BEFORE the JWT is wiped so the auth header is still attached.
  Future<void> clearOnBackend() async {
    final prevToken = _lastUploadedToken ?? _cachedToken;
    _cachedToken = null; // Also clear local cache so next login retrieves a fresh one!
    _lastUploadedToken = null;
    if (!_firebaseAvailable) return;
    try {
      await ApiClient.instance.dio.put(
        '/auth/fcm-token',
        data: {
          'token': null,
          if (prevToken != null && prevToken.isNotEmpty) 'old_token': prevToken,
        },
      );
    } catch (_) {
      // Best-effort — losing the unregister is not fatal.
    }
  }

  Future<bool> _sendToBackend(String token) async {
    try {
      unawaited(_logToServer('[fcm] PUT fcm-token payload sending...'));
      final prevToken = _lastUploadedToken;
      final resp = await ApiClient.instance.dio.put(
        '/auth/fcm-token',
        data: {
          'token': token,
          if (prevToken != null && prevToken.isNotEmpty && prevToken != token)
            'old_token': prevToken,
          'platform': Platform.isIOS ? 'ios' : (Platform.isAndroid ? 'android' : 'web'),
        },
      );
      final ok = resp.data is Map && resp.data['ok'] == true;
      unawaited(_logToServer('[fcm] PUT fcm-token resp status: ${resp.statusCode}, ok: $ok'));
      if (ok) {
        _lastUploadedToken = token;
      }
      return ok;
    } on DioException catch (e) {
      unawaited(_logToServer('[fcm] PUT fcm-token threw DioException: ${e.message}, response: ${e.response?.data}'));
      if (kDebugMode) debugPrint('[fcm] register failed: ${e.message}');
      return false;
    } catch (e) {
      unawaited(_logToServer('[fcm] PUT fcm-token threw unknown exception: $e'));
      return false;
    }
  }

  /// Foreground message handler — Android doesn't auto-show notifications
  /// while the app is open, so we render one ourselves with the same channel
  /// (and therefore the same sound) the OS would have used in background.
  Future<void> _onForegroundMessage(RemoteMessage message) async {
    final event = message.data['event'];
    final isRideRequest = event == 'new_ride_request';

    // Ride requests in the foreground are alerted IN-APP: the WebSocket event
    // pops the request sheet, which loops the ride-alert sound itself. Showing
    // an FCM notification here as well would double the sound, so skip it. The
    // OS still shows the alert when the app is backgrounded/killed (that path
    // is handled by the system, not this foreground handler).
    if (isRideRequest) return;

    // Same for a merchant's new or waiting order: the merchant screens reload,
    // ring the order bell and pop the order up. On iOS the system has already
    // played the tone for this push, so the in-app bell waits for it.
    if (merchantOrderEvents.contains(event)) {
      unawaited(clearMerchantOrderNotifications());
      _foregroundEventsController.add(Map<String, dynamic>.from(message.data));
      if (Platform.isIOS) MerchantOrderAlert.instance.yieldToSystemSound();
      return;
    }

    if (event == 'merchant_order_answered') {
      unawaited(clearMerchantOrderNotifications());
      _foregroundEventsController.add(Map<String, dynamic>.from(message.data));
      return;
    }

    final status = (message.data['status'] ?? '').toString().toLowerCase();
    final isTaken = event == 'ride_taken' ||
        event == 'order_taken' ||
        event == 'market_order_taken';
    final isCancelled = status == 'cancelled' ||
        status == 'canceled' ||
        event == 'booking_cancelled' ||
        (event != null && event.toLowerCase().contains('cancel'));

    if (isTaken || isCancelled || (event == 'booking_update' && status == 'cancelled')) {
      await cancelRideAlert();
      _rideClearedController.add(Map<String, dynamic>.from(message.data));
    }

    final notif = message.notification;
    final String? title = notif?.title ?? message.data['title'];
    final String? body = notif?.body ?? message.data['body'];
    if (title == null || title.isEmpty) return;

    if (kDebugMode) {
      debugPrint('[fcm] foreground: $title — $body');
    }

    // Emit event so providers can listen to push notifications and refresh state
    _foregroundEventsController.add(message.data);

    // On iOS, setForegroundNotificationPresentationOptions(alert: true, sound: true)
    // already renders notifications with an APNs alert payload; calling _local.show
    // here too duplicates every notification in the foreground.
    if (Platform.isIOS && notif != null) return;

    // A food / Mart order step is one plain notification with the normal
    // sound. Each order keeps a single tray entry, tagged like the server's
    // push (order_food_7, merchant_market_9), which the next step replaces.
    final orderId = message.data['food_order_id'] ?? message.data['market_order_id'];
    final isOrderUpdate = event == 'food_order_update' ||
        event == 'order_update' ||
        event == 'market_order_update';
    String? tag;
    if (isOrderUpdate && orderId != null) {
      final kind = message.data['food_order_id'] != null ? 'food' : 'market';
      final who = message.data['audience'] == 'merchant' ? 'merchant' : 'order';
      tag = '${who}_${kind}_$orderId';
    }

    try {
      await _local.show(
        // Tagged order steps use id 0 like FCM's own tray entries, so they
        // replace each other; anything else stacks by FCM message hash.
        tag != null ? 0 : message.messageId.hashCode,
        title,
        body,
        NotificationDetails(
          android: AndroidNotificationDetails(
            _generalAlertChannelId,
            _generalAlertChannelName,
            channelDescription: _generalAlertChannelDesc,
            playSound: true,
            enableVibration: true,
            tag: tag,
          ),
          iOS: const DarwinNotificationDetails(
            presentAlert: true,
            presentBadge: true,
            presentSound: true,
          ),
        ),
        payload: jsonEncode(message.data),
      );
    } catch (e) {
      if (kDebugMode) debugPrint('[fcm] failed to show foreground notification: $e');
    }
  }

  /// Cancel the active ride-alert notification — call this the moment a request
  /// is accepted, declined, or expires so the looping insistent sound stops.
  /// iOS only plays a custom notification sound from the main bundle or from
  /// the app's Library/Sounds folder. Flutter assets are in neither, so copy
  /// the .caf files there on every launch (cheap, and picks up replacements).
  /// Without this the backend's `sound: ride_alert.caf` silently falls back to
  /// the quiet default tone — the "silent" ride request.
  Future<void> _installIosNotificationSounds() async {
    if (!Platform.isIOS) return;
    try {
      final lib = await getLibraryDirectory();
      final dir = Directory('${lib.path}/Sounds');
      if (!await dir.exists()) await dir.create(recursive: true);
      for (final name in const ['ride_alert.caf', 'food_alert.caf', 'order_alert.caf']) {
        final data = await rootBundle.load('assets/sounds/$name');
        await File('${dir.path}/$name').writeAsBytes(
          data.buffer.asUint8List(data.offsetInBytes, data.lengthInBytes),
          flush: true,
        );
      }
      if (kDebugMode) debugPrint('[fcm] iOS notification sounds installed');
    } catch (e) {
      if (kDebugMode) debugPrint('[fcm] iOS sound install failed: $e');
    }
  }

  /// Raise the ride alarm from the live app. Used when a request arrives over
  /// the WebSocket while the app is alive but not on screen (backgrounded or
  /// phone locked during an online session).
  Future<void> showRideAlarmFromApp(Map<String, dynamic> data) async {
    try {
      final isFood = data['is_food'] == true || data['is_food'] == 'true';
      final isMarket = data['is_market'] == true || data['is_market'] == 'true';
      final defaultTitle = (isFood || isMarket)
          ? 'New delivery request'
          : 'New ride request';
      final title = (data['title']?.toString().isNotEmpty == true)
          ? data['title'].toString()
          : defaultTitle;
      String defaultBody = 'Tap to view and accept';
      final fareVal = (data['fare'] as num?)?.toDouble();
      final pickup = (data['restaurant_name'] ?? data['vendor_name'] ?? data['pickup_address'] ?? '').toString();
      final drop = (data['drop_address'] ?? data['delivery_address'] ?? '').toString();
      final summaryBits = <String>[
        if (fareVal != null && fareVal > 0) 'Rs. ${formatAmount(fareVal)}',
        if (pickup.isNotEmpty) pickup.split(',').first.trim(),
        if (drop.isNotEmpty) drop.split(',').first.trim(),
      ];
      if (summaryBits.isNotEmpty) {
        defaultBody = summaryBits.join(' • ');
      }
      final body = (data['body']?.toString().isNotEmpty == true)
          ? data['body'].toString()
          : defaultBody;
      final alarmData = <String, dynamic>{
        'event': 'new_ride_request',
        ...data,
      };
      if (Platform.isIOS) {
        await _local.show(
          _rideAlertNotificationId,
          title,
          body,
          const NotificationDetails(
            iOS: DarwinNotificationDetails(
              presentAlert: true,
              presentBadge: true,
              presentSound: true,
              sound: 'ride_alert.caf',
            ),
          ),
          payload: jsonEncode(alarmData),
        );
        return;
      }
      final reqId = _extractAnyRequestId(alarmData);
      if (reqId != null) {
        await FloatingOverlayService.recordMainAlarmId(reqId);
      }
      final suppressHeadsUp = await FloatingOverlayService.canShowUnobstructedOverlay();
      await showRideAlarm(
        _local,
        title,
        body,
        alarmData,
        suppressHeadsUp: suppressHeadsUp,
      );
      unawaited(_logToServer('[fcm] app-side alarm shown booking_id=${data['booking_id']} suppressHeadsUp=$suppressHeadsUp'));
    } catch (e) {
      if (kDebugMode) debugPrint('[fcm] showRideAlarmFromApp failed: $e');
    }
  }

  Future<void> cancelRideAlert() async {
    try {
      _rideAlertCancelledController.add(null);
    } catch (_) {}
    try {
      await _stopAlarmAudio();
    } catch (_) {}
    _notifyIsolatePort(_bgAlarmStopPortName, 'stop');
    try {
      await _local.cancel(_rideAlertNotificationId);
    } catch (_) {}
    if (Platform.isAndroid) {
      try {
        await FlutterCallkitIncoming.endAllCalls();
      } catch (_) {}
      try {
        await FloatingOverlayService.hideRideRequestOverlay();
      } catch (_) {}
    }
  }

  /// Take ringing new-order notifications out of the tray (stopping their
  /// sound) once the merchant is looking at the app or has answered them.
  /// Android only: iOS plays the tone once and leaves no way to stop it.
  Future<void> clearMerchantOrderNotifications() async {
    try {
      await _bgMerchantAudio.stop();
    } catch (_) {}
    _notifyIsolatePort(_bgMerchantStopPortName, 'stop');
    if (!Platform.isAndroid || !_firebaseAvailable) return;
    try {
      final active = await _local.getActiveNotifications();
      for (final n in active) {
        final id = n.id ?? 0;
        final isMerchantId = id >= _merchantOrderNotificationBaseId &&
            id < _merchantOrderNotificationBaseId + 10000;
        if (n.channelId != _merchantOrderChannelId && !isMerchantId) continue;
        await _local.cancel(id, tag: n.tag);
      }
    } catch (_) {}
  }

  /// Show a local notification for an incoming chat message.
  Future<void> showChatNotification(String title, String body, {Map<String, dynamic>? data}) async {
    try {
      final payloadData = data ?? {'event': 'chat_message', 'title': title, 'body': body};
      await _local.show(
        DateTime.now().millisecondsSinceEpoch.hashCode,
        title,
        body,
        const NotificationDetails(
          android: AndroidNotificationDetails(
            _generalAlertChannelId,
            _generalAlertChannelName,
            channelDescription: _generalAlertChannelDesc,
            importance: Importance.max,
            priority: Priority.high,
            playSound: true,
            enableVibration: true,
          ),
          iOS: DarwinNotificationDetails(
            presentAlert: true,
            presentBadge: true,
            presentSound: true,
          ),
        ),
        payload: jsonEncode(payloadData),
      );
    } catch (e) {
      if (kDebugMode) debugPrint('[fcm] failed to show chat notification: $e');
    }
  }

  Future<void> dispose() async {
    _mainStopReceivePort?.close();
    _mainStopReceivePort = null;
    IsolateNameServer.removePortNameMapping(_mainAlarmStopPortName);
    await _foregroundSub?.cancel();
    await _tokenSub?.cancel();
    await _clickController.close();
    await _foregroundEventsController.close();
    await _rideDeclinedController.close();
    await _rideClearedController.close();
    await _rideAlertCancelledController.close();
  }
}
