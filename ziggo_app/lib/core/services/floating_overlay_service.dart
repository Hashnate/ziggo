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

  static OverlayRideActionHandler? _rideActionHandler;
  static bool _channelHandlerRegistered = false;

  /// Returns true if floating overlays are supported on this platform (Android only).
  static bool get isSupported => Platform.isAndroid;

  /// Check whether the driver has enabled floating widget in app preferences.
  static Future<bool> isEnabled() async {
    try {
      final prefs = await SharedPreferences.getInstance();
      return prefs.getBool(_prefKey) ?? true;
    } catch (_) {
      return true;
    }
  }

  /// Update the driver's floating widget preference.
  static Future<void> setEnabled(bool enabled) async {
    try {
      final prefs = await SharedPreferences.getInstance();
      await prefs.setBool(_prefKey, enabled);
      if (!enabled) {
        await hideFloatingWidget();
      }
    } catch (_) {}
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
    if (!isSupported) return;
    final enabled = await isEnabled();
    if (!enabled) return;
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
    if (!isSupported) return;
    final enabled = await isEnabled();
    if (!enabled) return;
    try {
      await _channel.invokeMethod('showRideRequest', {
        'rideJson': jsonEncode(request),
      });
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
  }

  /// Register a handler for Accept/Decline actions tapped directly on the native overlay.
  static Future<void> initRideActionHandler(OverlayRideActionHandler handler) async {
    _rideActionHandler = handler;
    if (!isSupported) return;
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
