import 'dart:convert';
import 'dart:io' show Platform;
import 'package:flutter/services.dart';
import 'package:shared_preferences/shared_preferences.dart';

typedef OverlayRideActionHandler = Future<void> Function(
  String action,
  Map<String, dynamic> request,
);

class FloatingOverlayService {
  static const MethodChannel _channel = MethodChannel('lk.ziggo.app/floating_widget');
  static const String _prefKey = 'driver_floating_widget_enabled';
  static const String _prefHideCmd = 'ziggo_overlay_hide_cmd';
  static const String _prefShowJson = 'ziggo_overlay_show_json';
  static const String _prefShowCmd = 'ziggo_overlay_show_cmd';
  static const String _prefDeclinedId = 'ziggo_overlay_declined_id';
  static const String _prefHandledId = 'ziggo_ride_handled_id';
  static const String _prefMainAlarmId = 'ziggo_main_alarm_id';

  static OverlayRideActionHandler? _rideActionHandler;
  static bool _channelHandlerRegistered = false;
  static bool _cachedEnabled = true;

  /// Returns true if floating overlays are supported on this platform (Android only).
  static bool get isSupported => Platform.isAndroid;

  /// Check whether the driver has enabled floating widget in app preferences.
  static Future<bool> isEnabled() async {
    try {
      final prefs = await SharedPreferences.getInstance();
      final val = prefs.getBool(_prefKey) ?? true;
      _cachedEnabled = val;
      return val;
    } catch (_) {
      return _cachedEnabled;
    }
  }

  /// Update the driver's floating widget preference.
  static Future<void> setEnabled(bool enabled) async {
    _cachedEnabled = enabled;
    try {
      final prefs = await SharedPreferences.getInstance();
      await prefs.setBool(_prefKey, enabled);
      if (!enabled) {
        await hideFloatingWidget();
      }
    } catch (_) {}
  }

  /// True if overlay permission is granted, feature is enabled, and the
  /// device screen is currently awake and unlocked (so the native floating card
  /// will be visible without a heads-up notification banner blocking it).
  static Future<bool> canShowUnobstructedOverlay() async {
    if (!isSupported) return false;
    final enabled = await isEnabled();
    if (!enabled) return false;
    try {
      final bool? ready = await _channel.invokeMethod<bool>('canShowUnobstructedOverlay');
      return ready ?? false;
    } catch (_) {
      return false;
    }
  }

  /// Check whether "Display over other apps" (SYSTEM_ALERT_WINDOW) permission is granted.
  static Future<bool> isPermissionGranted() async {
    if (!isSupported) return false;
    try {
      final bool? granted = await _channel.invokeMethod<bool>('canDrawOverlays');
      return granted ?? false;
    } catch (_) {
      return false;
    }
  }

  /// Launch Android system settings to grant "Display over other apps" permission.
  static Future<bool> requestPermission() async {
    if (!isSupported) return false;
    try {
      final bool? result = await _channel.invokeMethod<bool>('requestOverlayPermission');
      return result ?? false;
    } catch (_) {
      return false;
    }
  }

  /// Show the floating driver icon widget on top of all other apps.
  static Future<void> showFloatingWidget() async {
    if (!isSupported || !_cachedEnabled) return;
    try {
      await _channel.invokeMethod('showFloatingWidget');
    } catch (_) {}
  }

  /// Hide/dismiss the floating driver icon widget.
  static Future<void> hideFloatingWidget() async {
    if (!isSupported) return;
    try {
      await _channel.invokeMethod('hideFloatingWidget');
    } catch (_) {}
  }

  /// Check if the floating widget is currently displaying.
  static Future<bool> isShowing() async {
    if (!isSupported) return false;
    try {
      final bool? showing = await _channel.invokeMethod<bool>('isFloatingWidgetShowing');
      return showing ?? false;
    } catch (_) {
      return false;
    }
  }

  /// Show an interactive incoming ride/delivery offer card over other apps.
  static Future<void> showRideRequestOverlay(Map<String, dynamic> request) async {
    if (!isSupported || !_cachedEnabled) return;
    try {
      await _channel.invokeMethod('showRideRequest', {
        'rideJson': jsonEncode(request),
      });
    } catch (_) {}
  }

  /// Trigger the floating offer card from a background isolate (e.g. FCM) via
  /// SharedPreferences, which FloatingWidgetService listens to in-process.
  static Future<void> showRideRequestOverlayFromBackground(
    Map<String, dynamic> request,
  ) async {
    if (!isSupported) return;
    final enabled = await isEnabled();
    if (!enabled) return;
    try {
      final prefs = await SharedPreferences.getInstance();
      await prefs.setString(_prefShowJson, jsonEncode(request));
      await prefs.setString(
        _prefShowCmd,
        DateTime.now().microsecondsSinceEpoch.toString(),
      );
    } catch (_) {}
  }

  /// Dismiss the incoming ride offer overlay if it is showing.
  static Future<void> hideRideRequestOverlay({String? requestId}) async {
    if (!isSupported) return;
    try {
      await _channel.invokeMethod('hideRideRequest', {
        if (requestId != null) 'requestId': requestId,
      });
    } catch (_) {}
    await hideRideRequestOverlayCrossIsolate(requestId: requestId);
  }

  /// Dismiss the floating overlay from any Dart isolate (main or background).
  static Future<void> hideRideRequestOverlayCrossIsolate({
    String? requestId,
  }) async {
    if (!isSupported) return;
    try {
      final prefs = await SharedPreferences.getInstance();
      final prefix = (requestId != null && requestId.isNotEmpty) ? requestId : 'all';
      await prefs.setString(
        _prefHideCmd,
        '$prefix:${DateTime.now().microsecondsSinceEpoch}',
      );
    } catch (_) {}
  }

  static Future<void> _recordIdTs(String key, String requestId) async {
    if (requestId.isEmpty) return;
    try {
      final prefs = await SharedPreferences.getInstance();
      await prefs.setString(
        key,
        '$requestId:${DateTime.now().millisecondsSinceEpoch}',
      );
    } catch (_) {}
  }

  static Future<bool> _wasIdRecent(String key, String requestId, int ttlMs) async {
    if (requestId.isEmpty) return false;
    try {
      final prefs = await SharedPreferences.getInstance();
      await prefs.reload();
      final val = prefs.getString(key);
      if (val == null || val.isEmpty) return false;
      final parts = val.split(':');
      if (parts.length != 2 || parts[0] != requestId) return false;
      final ts = int.tryParse(parts[1]) ?? 0;
      return DateTime.now().millisecondsSinceEpoch - ts < ttlMs;
    } catch (_) {
      return false;
    }
  }

  /// Record a declined request ID from a background isolate (e.g. notification
  /// DECLINE action) so loadPendingRequest() skips it if recovered on resume.
  static Future<void> recordDeclinedId(String requestId) async {
    await _recordIdTs(_prefDeclinedId, requestId);
    await _recordIdTs(_prefHandledId, requestId);
  }

  /// True if [requestId] was declined recently via the overlay or notification.
  static Future<bool> wasRecentlyDeclined(String requestId) =>
      _wasIdRecent(_prefDeclinedId, requestId, 180000);

  /// Record that [requestId] was already accepted/declined/taken/cancelled so a
  /// late FCM duplicate does not re-ring or re-open the overlay.
  static Future<void> recordHandledId(String requestId) =>
      _recordIdTs(_prefHandledId, requestId);

  static Future<bool> wasRecentlyHandled(String requestId) =>
      _wasIdRecent(_prefHandledId, requestId, 180000);

  /// Record that the main isolate already raised the alarm for [requestId] so
  /// the FCM background isolate does not start a second overlapping audio player.
  static Future<void> recordMainAlarmId(String requestId) =>
      _recordIdTs(_prefMainAlarmId, requestId);

  static Future<bool> wasMainAlarmRecentlyShown(String requestId) =>
      _wasIdRecent(_prefMainAlarmId, requestId, 15000);

  /// Register a handler for Accept/Decline actions tapped directly on the native overlay.
  static Future<void> initRideActionHandler(OverlayRideActionHandler handler) async {
    _rideActionHandler = handler;
    if (!isSupported) return;
    await isEnabled();
    if (!_channelHandlerRegistered) {
      _channelHandlerRegistered = true;
      _channel.setMethodCallHandler((call) async {
        if (call.method == 'onOverlayRideAction') {
          await _dispatchRawAction(call.arguments);
        }
      });
    }
    try {
      final initial = await _channel.invokeMethod<dynamic>('getInitialRideAction');
      if (initial != null) {
        await _dispatchRawAction(initial);
      }
    } catch (_) {}
  }

  static Future<void> _dispatchRawAction(dynamic args) async {
    final handler = _rideActionHandler;
    if (handler == null || args is! Map) return;
    final action = args['action']?.toString();
    final rideJson = args['rideJson']?.toString();
    if (action == null || rideJson == null || rideJson.isEmpty) return;
    try {
      final decoded = jsonDecode(rideJson);
      if (decoded is Map) {
        await handler(action, Map<String, dynamic>.from(decoded));
      }
    } catch (_) {}
  }
}
