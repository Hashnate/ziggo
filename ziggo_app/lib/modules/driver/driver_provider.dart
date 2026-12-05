import 'dart:async';
import 'dart:io';

import 'package:dio/dio.dart';
import 'package:flutter/foundation.dart';
import 'package:flutter/scheduler.dart' show SchedulerBinding, AppLifecycleState;
import 'package:flutter/widgets.dart' show WidgetsBinding, WidgetsBindingObserver;
import 'package:geolocator/geolocator.dart';
import 'package:latlong2/latlong.dart';
import 'package:wakelock_plus/wakelock_plus.dart';

import 'package:shared_preferences/shared_preferences.dart';

import '../../core/map/trip_routes.dart';
import '../../core/network/api_client.dart';
import '../../core/network/ws_client.dart';
import '../../core/notifications/fcm_service.dart';
import '../../core/services/floating_overlay_service.dart';

class DriverProvider extends ChangeNotifier with WidgetsBindingObserver {
  final WsClient _ws = WsClient();
  WsClient get ws => _ws;

  /// Road routes for this driver's rides and ride requests, worked out by the
  /// server (the phone no longer asks Google every 20 m).
  late final TripRoutes routes = TripRoutes(onChanged: notifyListeners);

  bool _isOnline = false;
  bool get isOnline => _isOnline;

  bool _keepScreenOn = true;
  bool get keepScreenOn => _keepScreenOn;

  bool _inDriverApp = false;
  bool get inDriverApp => _inDriverApp;

  bool _isForeground = true;
  bool? _wakelockEnabled;

  Map<String, dynamic>? _profile;
  Map<String, dynamic>? get profile => _profile;

  Map<String, dynamic>? _activeRide;
  Map<String, dynamic>? get activeRide => _activeRide;

  Map<String, dynamic>? _queuedRide;
  Map<String, dynamic>? get queuedRide => _queuedRide;

  Map<String, dynamic>? _activeFoodOrder;
  Map<String, dynamic>? get activeFoodOrder => _activeFoodOrder;

  Map<String, dynamic>? _activeMarketOrder;
  Map<String, dynamic>? get activeMarketOrder => _activeMarketOrder;

  Map<String, dynamic>? _pendingRequest;
  Map<String, dynamic>? get pendingRequest => _pendingRequest;
  DateTime? _pendingReceivedAt;

  int get pendingRemainingSeconds {
    final p = _pendingRequest;
    if (p == null) return 0;
    final initial = (p['expires_in_seconds'] as num?)?.toInt() ??
        int.tryParse(p['expires_in_seconds']?.toString() ?? '') ??
        30;
    final seenAt = _pendingReceivedAt;
    if (seenAt == null) return initial < 1 ? 1 : initial;
    final elapsed = DateTime.now().difference(seenAt).inSeconds;
    final rem = initial - elapsed;
    return rem < 0 ? 0 : rem;
  }

  String? _requestErrorNotice;
  String? get requestErrorNotice => _requestErrorNotice;
  void clearRequestErrorNotice() => _requestErrorNotice = null;
  String? _lastAcceptError;
  int? _acceptingRequestId;

  // A ride of this driver's that the customer (or Ziggo) cancelled after it
  // was accepted: {booking_id, booking_ref, reason, cancelled_by}. The home
  // screen shows it once and clears it.
  Map<String, dynamic>? _rideCancelNotice;
  Map<String, dynamic>? get rideCancelNotice => _rideCancelNotice;
  // Both the socket event and the loadActive fallback can report one cancel.
  int? _lastCancelNoticeId;

  void clearRideCancelNotice() => _rideCancelNotice = null;

  static const _acceptedStatuses = {'accepted', 'arrived', 'started'};

  LatLng? _currentLocation;
  LatLng? get currentLocation => _currentLocation;

  List<Map<String, dynamic>> _incentives = [];
  List<Map<String, dynamic>> get incentives => _incentives;

  List<Map<String, dynamic>> _surgeZones = [];
  List<Map<String, dynamic>> get surgeZones => _surgeZones;

  List<Map<String, dynamic>> _vehicles = [];
  List<Map<String, dynamic>> get vehicles => _vehicles;
  List<Map<String, dynamic>> get approvedVehicles => _vehicles.where((v) => v['is_approved'] == true).toList();
  Map<String, dynamic>? get activeVehicle => _vehicles.firstWhere(
        (v) => v['is_active'] == true,
        orElse: () => _vehicles.isNotEmpty ? _vehicles.first : {},
      );

  StreamSubscription<Position>? _locationSub;
  StreamSubscription<Map<String, dynamic>>? _wsSub;
  StreamSubscription<Map<String, dynamic>>? _declineSub;
  StreamSubscription<Map<String, dynamic>>? _clearedSub;
  int _locationGen = 0;
  DateTime? _lastLocationPush;
  Timer? _profileTimer;

  /// Every GPS fix, for the home screen. Screens must listen here instead of
  /// calling Geolocator.getPositionStream: geolocator hands every caller the
  /// stream the first caller opened, with that caller's settings. A screen
  /// stream opened before going online left the whole online session without
  /// the background settings, so location stopped reaching the server (admin
  /// and customer maps froze) once the driver switched to Google Maps.
  final _positions = StreamController<Position>.broadcast();
  Stream<Position> get positions => _positions.stream;

  DriverProvider() {
    _initLocation();
    _initKeepScreenOn();
    _initExternalRideListeners();
    try {
      WidgetsBinding.instance.addObserver(this);
      _isForeground = (SchedulerBinding.instance.lifecycleState == AppLifecycleState.resumed);
    } catch (_) {}
  }

  void _initExternalRideListeners() {
    unawaited(FloatingOverlayService.initRideActionHandler(_onOverlayRideAction));
    _declineSub?.cancel();
    _declineSub = FcmService.instance.onRideDeclined.listen((data) {
      unawaited(_handleExternalDecline(data));
    });
    _clearedSub?.cancel();
    _clearedSub = FcmService.instance.onRideCleared.listen((data) {
      _clearPendingIfMatching(data);
    });
  }

  void _clearPendingIfMatching(Map<String, dynamic> data) {
    final id = _extractRequestId(data);
    if (id > 0) {
      unawaited(FloatingOverlayService.recordHandledId(id.toString()));
    }
    unawaited(FcmService.instance.cancelRideAlert());
    final pending = _pendingRequest;
    if (pending == null) return;
    final sameBooking = data['booking_id'] != null &&
        pending['booking_id']?.toString() == data['booking_id']?.toString();
    final sameFood = data['food_order_id'] != null &&
        pending['food_order_id']?.toString() == data['food_order_id']?.toString();
    final sameMarket = data['market_order_id'] != null &&
        pending['market_order_id']?.toString() == data['market_order_id']?.toString();
    final hasAnyId = data['booking_id'] != null ||
        data['food_order_id'] != null ||
        data['market_order_id'] != null;
    if (!hasAnyId || sameBooking || sameFood || sameMarket) {
      _pendingRequest = null;
      _pendingReceivedAt = null;
      notifyListeners();
    }
  }

  int _extractRequestId(Map<String, dynamic> data) {
    final raw = data['booking_id'] ?? data['food_order_id'] ?? data['market_order_id'] ?? 0;
    if (raw is int) return raw;
    if (raw is num) return raw.toInt();
    return int.tryParse(raw.toString()) ?? 0;
  }

  Future<void> _onOverlayRideAction(String action, Map<String, dynamic> request) async {
    if (action == 'accept') {
      await acceptExternalRequest(request);
    } else if (action == 'decline') {
      await _handleExternalDecline(request);
    }
  }

  Future<bool> acceptExternalRequest(Map<String, dynamic> request) async {
    final parsed = FcmService.instance.parseFcmData(request);
    final id = _extractRequestId(parsed);
    if (id <= 0) return false;
    final isFood = parsed['is_food'] == true;
    final isMarket = parsed['is_market'] == true;
    final idStr = id.toString();
    bool alreadyAccepted = false;
    if (isFood) {
      alreadyAccepted = _activeFoodOrder?['id']?.toString() == idStr;
    } else if (isMarket) {
      alreadyAccepted = _activeMarketOrder?['id']?.toString() == idStr;
    } else {
      alreadyAccepted = (_activeRide?['id']?.toString() == idStr) ||
          (_queuedRide?['id']?.toString() == idStr);
    }
    if (alreadyAccepted) {
      unawaited(FcmService.instance.cancelRideAlert());
      return true;
    }
    if (_acceptingRequestId == id) return true;
    _pendingRequest = parsed;
    _pendingReceivedAt = DateTime.now();
    final ok = await acceptRide(id);
    if (!ok) {
      _requestErrorNotice = _lastAcceptError ??
          ((isFood || isMarket)
              ? 'Order already taken by another driver'
              : 'Ride already taken by another driver');
      notifyListeners();
    }
    return ok;
  }

  Future<void> _handleExternalDecline(Map<String, dynamic> request) async {
    final parsed = FcmService.instance.parseFcmData(request);
    final id = _extractRequestId(parsed);
    if (id <= 0) return;
    _pendingRequest = parsed;
    await declineRide(id);
  }

  Future<void> _initKeepScreenOn() async {
    try {
      final prefs = await SharedPreferences.getInstance();
      _keepScreenOn = prefs.getBool('driver_keep_screen_on') ?? true;
      _updateWakelock();
    } catch (_) {}
  }

  Future<void> setKeepScreenOn(bool value) async {
    if (_keepScreenOn == value) return;
    _keepScreenOn = value;
    try {
      final prefs = await SharedPreferences.getInstance();
      await prefs.setBool('driver_keep_screen_on', value);
    } catch (_) {}
    _updateWakelock(force: true);
    notifyListeners();
  }

  void setInDriverApp(bool active) {
    if (_inDriverApp == active) return;
    _inDriverApp = active;
    _updateWakelock(force: true);
    notifyListeners();
  }

  void updateWakelock({bool force = false}) {
    _updateWakelock(force: force);
  }

  @override
  void didChangeAppLifecycleState(AppLifecycleState state) {
    final wasForeground = _isForeground;
    _isForeground = (state == AppLifecycleState.resumed);
    if (wasForeground != _isForeground) {
      _updateWakelock(force: true);
    }
  }

  Future<void> _initLocation() async {
    try {
      final prefs = await SharedPreferences.getInstance();
      final lat = prefs.getDouble('driver_last_lat');
      final lng = prefs.getDouble('driver_last_lng');
      if (lat != null && lng != null && _currentLocation == null) {
        _currentLocation = LatLng(lat, lng);
        notifyListeners();
      }
    } catch (_) {}

    try {
      final pos = await Geolocator.getLastKnownPosition();
      if (pos != null) {
        _currentLocation = LatLng(pos.latitude, pos.longitude);
        _saveCachedLocation(_currentLocation!);
        notifyListeners();
      }
    } catch (_) {}
  }

  Future<void> _saveCachedLocation(LatLng loc) async {
    try {
      final prefs = await SharedPreferences.getInstance();
      await prefs.setDouble('driver_last_lat', loc.latitude);
      await prefs.setDouble('driver_last_lng', loc.longitude);
    } catch (_) {}
  }

  Future<void> bootstrap(String token) async {
    _inDriverApp = true;
    _updateWakelock();
    _ws.connect(token);
    await _wsSub?.cancel();
    _wsSub = _ws.events.listen(_onWsEvent);
    unawaited(FloatingOverlayService.initRideActionHandler(_onOverlayRideAction));
    unawaited(_pushLocationOnce());
    await Future.wait([
      loadProfile(),
      loadVehicles(),
      loadActive(),
      loadActiveFoodOrder(),
      loadActiveMarketOrder(),
      loadPendingRequest(),
      loadIncentives(),
      loadSurgeZones(),
    ]);
    _startProfileTimer();

    await _startLocationStream(online: _isOnline);
  }

  void _startProfileTimer() {
    _profileTimer?.cancel();
    _profileTimer = Timer.periodic(const Duration(seconds: 30), (_) {
      loadProfile();
      loadIncentives();
      loadSurgeZones();
    });
  }

  void _onWsEvent(Map<String, dynamic> msg) {
    final event = msg['event'];
    final data = msg['data'] as Map<String, dynamic>?;

    if (event == 'admin_config_update') {
      loadProfile();
      loadIncentives();
      loadSurgeZones();
      return;
    }

    if (event == 'broadcast_message') {
      return;
    }

    if (data == null) return;

    if (event == 'passenger_location_update') {
      _takePassengerPoint(data['booking_id'], data);
      return;
    }
    if (event == 'passenger_location_stopped') {
      if (_passengerPoint != null && _passengerPoint!['booking_id'] == data['booking_id']) {
        _clearPassengerPoint();
        notifyListeners();
      }
      return;
    }
    // A new road route for a ride (the driver left the old one, or the customer
    // changed the destination). Handled before the request catch-all below.
    if (event == 'route_changed') {
      final bid = data['booking_id'];
      if (bid is int) routes.fetch(bid);
      return;
    }

    // Aggressive catch-all: If it looks like a request, show it!
    // Exclude cancellation events and broadcast notifications.
    final isCancelEvent = event.toString().contains('cancel');
    final isBroadcast = event.toString().contains('broadcast');
    final isRequestEvent = !isCancelEvent && !isBroadcast && (
                           event == 'new_ride_request' || 
                           event == 'new_ride' || 
                           event == 'new_market_order' || 
                           event == 'new_market_request' || 
                           (event.toString().contains('request') && !isBroadcast) ||
                           (data.containsKey('pickup_lat') && data.containsKey('fare'))
    );

    if (isCancelEvent) {
      loadActive();
      final cancelId = _extractRequestId(data);
      if (cancelId > 0) {
        unawaited(FloatingOverlayService.recordHandledId(cancelId.toString()));
      }
      FcmService.instance.cancelRideAlert();
      final pending = _pendingRequest;
      if (pending != null) {
        final pendingBid = (pending['booking_id'] ?? pending['food_order_id'] ?? pending['market_order_id'])?.toString();
        final dataBid   = (data['booking_id'] ?? data['food_order_id'] ?? data['market_order_id'])?.toString();
        if (dataBid == null || pendingBid == null || pendingBid == dataBid) {
          _pendingRequest = null;
          notifyListeners();
        }
      }
      final reason = data['reason']?.toString();
      if (SchedulerBinding.instance.lifecycleState != AppLifecycleState.resumed && reason != null && reason.isNotEmpty) {
        unawaited(FcmService.instance.showChatNotification(
          'Ride Cancelled by Customer',
          'Reason: $reason',
          data: data,
        ));
      }
    } else if (isRequestEvent) {
      final reqId = _extractRequestId(data);
      // Rich payload — rides, parcels (is_flash), food orders (is_food),
      // and market orders (is_market) all flow through this listener.
      _pendingRequest = data;
      _pendingReceivedAt = DateTime.now();
      notifyListeners();
      // App alive but off-screen (backgrounded or locked mid-session, kept
      // running by the location stream): sound the alarm now instead of
      // waiting on FCM. Same notification id as the push path, so if FCM
      // lands a second later it replaces this rather than stacking.
      if (SchedulerBinding.instance.lifecycleState != AppLifecycleState.resumed) {
        if (reqId > 0) {
          unawaited(FloatingOverlayService.recordMainAlarmId(reqId.toString()));
        }
        unawaited(FcmService.instance.showRideAlarmFromApp(data));
        unawaited(FloatingOverlayService.showRideRequestOverlay(data));
      }
    } else if (event == 'booking_update' || event == 'destination_updated' || event == 'stop_arrived' || event == 'stop_departed') {
      loadActive();
      // If the booking was cancelled by the customer while the driver still has
      // a pending request for the same booking, dismiss the request card now so
      // the driver is NOT shown a stale alert for a ride that no longer exists.
      final cancelledStatus = data['status']?.toString();
      if (cancelledStatus == 'cancelled') {
        final cancelId = _extractRequestId(data);
        if (cancelId > 0) {
          unawaited(FloatingOverlayService.recordHandledId(cancelId.toString()));
        }
        FcmService.instance.cancelRideAlert();
        final pending = _pendingRequest;
        if (pending != null) {
          final pendingBid = pending['booking_id']?.toString();
          final dataBid   = data['booking_id']?.toString();
          if (dataBid == null || pendingBid == null || pendingBid == dataBid) {
            _pendingRequest = null;
            notifyListeners();
          }
        }
        final dataBid = data['booking_id']?.toString();
        final wasMine = [_activeRide, _queuedRide].any((r) => r != null && r['id'].toString() == dataBid);
        if (data['cancelled_by'] != 'driver') {
          if (wasMine) {
            _noteRideCancelled(
              data['booking_id'] as int?,
              bookingRef: data['booking_ref'],
              reason: data['reason'],
              cancelledBy: data['cancelled_by'],
            );
          }
          final reason = data['reason']?.toString();
          if (SchedulerBinding.instance.lifecycleState != AppLifecycleState.resumed && reason != null && reason.isNotEmpty) {
            unawaited(FcmService.instance.showChatNotification(
              data['cancelled_by'] == 'customer' ? 'Ride Cancelled by Customer' : 'Ride Cancelled',
              'Reason: $reason',
              data: data,
            ));
          }
        }
      }
    } else if (event == 'booking_cancelled') {
      // Dedicated cancellation event — dismiss matching pending request.
      loadActive();
      FcmService.instance.cancelRideAlert();
      final pending = _pendingRequest;
      if (pending != null) {
        final pendingBid = pending['booking_id']?.toString();
        final dataBid   = data['booking_id']?.toString();
        if (dataBid == null || pendingBid == null || pendingBid == dataBid) {
          _pendingRequest = null;
          notifyListeners();
        }
      }
      final reason = data['reason']?.toString();
      if (SchedulerBinding.instance.lifecycleState != AppLifecycleState.resumed && reason != null && reason.isNotEmpty) {
        unawaited(FcmService.instance.showChatNotification(
          'Ride Cancelled by Customer',
          'Reason: $reason',
          data: data,
        ));
      }
    } else if (event == 'order_update') {
      loadActiveFoodOrder();
    } else if (event == 'market_order_update') {
      loadActiveMarketOrder();
    } else if (event == 'ride_taken' || event == 'order_taken' || event == 'market_order_taken') {
      // Another driver claimed it. Always ensure any active ride alarm & overlay are silenced immediately.
      _clearPendingIfMatching(data);
    } else if (event == 'queued_ride_activated') {
      loadActive();
      notifyListeners();
    }
  }

  Future<bool> acceptRide(int bookingId) async {
    if (bookingId <= 0) return false;
    if (_acceptingRequestId == bookingId) return true;
    _acceptingRequestId = bookingId;
    _lastAcceptError = null;
    final pending = _pendingRequest;
    final isFood = pending != null && (pending['is_food'] == true || pending['is_food'] == 'true');
    final isMarket = pending != null && (pending['is_market'] == true || pending['is_market'] == 'true');
    final path = isFood
        ? '/food/orders/${pending['food_order_id'] ?? bookingId}/accept'
        : isMarket
            ? '/market/orders/${pending['market_order_id'] ?? bookingId}/accept'
            : '/bookings/$bookingId/accept';
    _pendingRequest = null;
    _pendingReceivedAt = null;
    unawaited(FloatingOverlayService.recordHandledId(bookingId.toString()));
    unawaited(FcmService.instance.cancelRideAlert());
    notifyListeners();
    try {
      final resp = await ApiClient.instance.dio.post(path);
      if (isFood) {
        _activeRide = null;
        await loadActiveFoodOrder();
      } else if (isMarket) {
        _activeRide = null;
        await loadActiveMarketOrder();
      } else {
        if (_activeRide != null && _activeRide!['status'] == 'started') {
          // Mid-trip back-to-back ride accepted! Keep activeRide as primary, store as queuedRide.
          _queuedRide = Map<String, dynamic>.from(resp.data);
        } else {
          _activeRide = Map<String, dynamic>.from(resp.data);
          // The road route to the pickup straight away, not on the next redraw.
          unawaited(routes.ensure(_activeRide));
        }
      }
      notifyListeners();
      return true;
    } on DioException catch (e) {
      final detail = (e.response?.data is Map) ? e.response?.data['detail']?.toString() : null;
      if (detail != null && detail.isNotEmpty) {
        _lastAcceptError = detail;
      } else if (e.type == DioExceptionType.connectionTimeout ||
          e.type == DioExceptionType.receiveTimeout ||
          e.type == DioExceptionType.connectionError) {
        _lastAcceptError = 'Connection error. Could not accept right now.';
      }
      notifyListeners();
      return false;
    } finally {
      if (_acceptingRequestId == bookingId) {
        _acceptingRequestId = null;
      }
    }
  }

  Future<void> declineRide(int bookingId) async {
    final pending = _pendingRequest;
    final isFood = pending != null && (pending['is_food'] == true || pending['is_food'] == 'true');
    final isMarket = pending != null && (pending['is_market'] == true || pending['is_market'] == 'true');
    final path = isFood
        ? '/food/orders/${pending['food_order_id'] ?? bookingId}/decline'
        : isMarket
            ? '/market/orders/${pending['market_order_id'] ?? bookingId}/decline'
            : '/bookings/$bookingId/decline';
    _pendingRequest = null;
    _pendingReceivedAt = null;
    if (bookingId > 0) {
      unawaited(FloatingOverlayService.recordDeclinedId(bookingId.toString()));
    }
    unawaited(FcmService.instance.cancelRideAlert());
    notifyListeners();
    try {
      await ApiClient.instance.dio.post(path);
    } on DioException {
      // ignore
    }
  }

  Future<void> loadActiveMarketOrder() async {
    try {
      final resp = await ApiClient.instance.dio.get('/market/orders/active');
      if (resp.data == null || (resp.data is String && resp.data == '')) {
        _activeMarketOrder = null;
      } else {
        _activeMarketOrder = Map<String, dynamic>.from(resp.data);
      }
      notifyListeners();
    } catch (_) {}
  }

  Future<bool> updateMarketOrderStatus(String status) async {
    final order = _activeMarketOrder;
    if (order == null) return false;
    final id = order['id'];
    try {
      await ApiClient.instance.dio.patch(
        '/market/orders/$id/status',
        data: {'status': status},
      );
      if (status == 'delivered' || status == 'cancelled') {
        _activeMarketOrder = null;
        await loadProfile();
        await loadIncentives();
      } else {
        await loadActiveMarketOrder();
      }
      notifyListeners();
      return true;
    } on DioException {
      return false;
    }
  }

  Future<void> loadProfile() async {
    try {
      final resp = await ApiClient.instance.dio.get('/driver/me');
      _profile = Map<String, dynamic>.from(resp.data);
      _isOnline = _profile?['is_online'] == true;
      notifyListeners();
    } on DioException {
      // ignore
    }
  }

  Future<void> loadVehicles() async {
    try {
      final resp = await ApiClient.instance.dio.get('/driver/vehicles');
      if (resp.data is List) {
        _vehicles = (resp.data as List)
            .map((e) => Map<String, dynamic>.from(e as Map))
            .toList();
      } else if (resp.data is Map && resp.data['vehicles'] is List) {
        _vehicles = (resp.data['vehicles'] as List)
            .map((e) => Map<String, dynamic>.from(e as Map))
            .toList();
      }
      notifyListeners();
    } catch (e, st) {
      debugPrint('[driver_provider] Error loading vehicles: $e\n$st');
    }
  }

  Future<bool> selectActiveVehicle(int vehicleId) async {
    try {
      await ApiClient.instance.dio.post('/driver/vehicles/$vehicleId/select');
      await loadVehicles();
      await loadProfile();
      return true;
    } on DioException catch (e) {
      if (e.response?.data != null && e.response!.data is Map && e.response!.data['detail'] != null) {
        throw Exception(e.response!.data['detail']);
      }
      return false;
    }
  }

  Future<bool> addVehicle({
    required String vehicleType,
    required String vehicleNumber,
    String? vehicleModel,
    String? vehicleColor,
    int? vehicleYear,
    String? vehiclePhotoUrl,
    String? registrationDocUrl,
    String? insuranceDocUrl,
    String? revenueLicenseDocUrl,
  }) async {
    try {
      await ApiClient.instance.dio.post('/driver/vehicles', data: {
        'vehicle_type': vehicleType,
        'vehicle_number': vehicleNumber,
        if (vehicleModel != null) 'vehicle_model': vehicleModel,
        if (vehicleColor != null) 'vehicle_color': vehicleColor,
        if (vehicleYear != null) 'vehicle_year': vehicleYear,
        if (vehiclePhotoUrl != null) 'vehicle_photo_url': vehiclePhotoUrl,
        if (registrationDocUrl != null) 'registration_doc_url': registrationDocUrl,
        if (insuranceDocUrl != null) 'insurance_doc_url': insuranceDocUrl,
        if (revenueLicenseDocUrl != null) 'revenue_license_doc_url': revenueLicenseDocUrl,
      });
      await loadVehicles();
      return true;
    } on DioException catch (e) {
      if (e.response?.data != null && e.response!.data is Map && e.response!.data['detail'] != null) {
        throw Exception(e.response!.data['detail']);
      }
      return false;
    }
  }

  Future<bool> deleteVehicle(int vehicleId) async {
    try {
      await ApiClient.instance.dio.delete('/driver/vehicles/$vehicleId');
      await loadVehicles();
      return true;
    } catch (_) {
      return false;
    }
  }

  bool get profileComplete => _profile?['profile_complete'] == true || isApproved;
  bool get isApproved => _profile?['is_approved'] == true || _profile?['status'] == 'approved';

  Future<String?> register({
    required String fullName,
    String? email,
    required String nicNumber,
    required String licenseNumber,
    required String vehicleType,
    required String driverType,
    required String vehicleNumber,
    required String vehicleModel,
    required String vehicleColor,
    required String relativeName,
    required String relativeContact,
    required String relativeRelationship,
    String? referralCode,
    String? gender,
  }) async {
    try {
      final resp = await ApiClient.instance.dio.post('/driver/register', data: {
        'full_name': fullName,
        if (email != null && email.isNotEmpty) 'email': email,
        'nic_number': nicNumber,
        'license_number': licenseNumber,
        'vehicle_type': vehicleType,
        'driver_type': driverType,
        'vehicle_number': vehicleNumber,
        'vehicle_model': vehicleModel,
        'vehicle_color': vehicleColor,
        'relative_name': relativeName,
        'relative_contact': relativeContact,
        'relative_relationship': relativeRelationship,
        if (referralCode != null && referralCode.isNotEmpty) 'referral_code': referralCode,
        if (gender != null) 'gender': gender,
      });
      _profile = Map<String, dynamic>.from(resp.data);
      notifyListeners();
      return null; // success
    } on DioException catch (e) {
      return e.response?.data?['detail']?.toString() ?? e.message ?? 'Registration failed';
    }
  }

  Future<void> loadActive() async {
    final before = _activeRide;
    try {
      final asked = DateTime.now();
      final resp = await ApiClient.instance.dio.get('/bookings/active');
      if (resp.data == null || (resp.data is String && resp.data == '')) {
        _activeRide = null;
      } else {
        _activeRide = Map<String, dynamic>.from(resp.data);
        unawaited(routes.ensure(_activeRide));
      }
      _syncPassengerPoint(asked);
    } catch (_) {}

    try {
      final qResp = await ApiClient.instance.dio.get('/bookings/queued');
      if (qResp.data == null || (qResp.data is String && qResp.data == '')) {
        _queuedRide = null;
      } else {
        _queuedRide = Map<String, dynamic>.from(qResp.data);
      }
    } catch (_) {
      _queuedRide = null;
    }
    if (before != null &&
        _activeRide?['id'] != before['id'] &&
        _acceptedStatuses.contains(before['status'])) {
      await _noteIfCancelled(before['id'] as int?);
    }
    notifyListeners();
  }

  // The ride left /bookings/active without its cancel event reaching us
  // (socket down). Ask for the booking so the driver still hears why.
  Future<void> _noteIfCancelled(int? bookingId) async {
    if (bookingId == null || bookingId == _lastCancelNoticeId) return;
    try {
      final resp = await ApiClient.instance.dio.get('/bookings/$bookingId');
      final b = Map<String, dynamic>.from(resp.data as Map);
      if (b['status'] != 'cancelled' || b['cancelled_by'] == 'driver') return;
      _noteRideCancelled(
        bookingId,
        bookingRef: b['booking_ref'],
        reason: b['cancellation_reason'],
        cancelledBy: b['cancelled_by'],
      );
    } catch (_) {}
  }

  void _noteRideCancelled(int? bookingId, {dynamic bookingRef, dynamic reason, dynamic cancelledBy}) {
    if (bookingId == null || bookingId == _lastCancelNoticeId) return;
    _lastCancelNoticeId = bookingId;
    _rideCancelNotice = {
      'booking_id': bookingId,
      'booking_ref': bookingRef?.toString(),
      'reason': reason?.toString(),
      'cancelled_by': cancelledBy?.toString(),
    };
    notifyListeners();
  }

  Future<void> loadActiveFoodOrder() async {
    try {
      final resp = await ApiClient.instance.dio.get('/food/orders/active');
      if (resp.data == null || (resp.data is String && resp.data == '')) {
        _activeFoodOrder = null;
      } else {
        _activeFoodOrder = Map<String, dynamic>.from(resp.data);
      }
      notifyListeners();
    } catch (_) {}
  }

  Future<bool> updateFoodOrderStatus(String status) async {
    final order = _activeFoodOrder;
    if (order == null) return false;
    final id = order['id'];
    try {
      await ApiClient.instance.dio.patch(
        '/food/orders/$id/status',
        data: {'status': status},
      );
      if (status == 'delivered' || status == 'cancelled') {
        _activeFoodOrder = null;
        await loadProfile();
        await loadIncentives();
      } else {
        await loadActiveFoodOrder();
      }
      notifyListeners();
      return true;
    } on DioException {
      return false;
    }
  }

  Future<bool> toggleOnline(bool online) async {
    try {
      final resp = await ApiClient.instance.dio.post(
        '/driver/online',
        data: {'is_online': online},
      );
      _isOnline = resp.data['is_online'] == true;
      notifyListeners();

      await _startLocationStream(online: _isOnline);
      if (!_isOnline) {
        unawaited(FloatingOverlayService.hideFloatingWidget());
      }
      return true;
    } on DioException catch (e) {
      if (e.response?.data != null && e.response!.data is Map && e.response!.data['detail'] != null) {
        throw Exception(e.response!.data['detail']);
      }
      return false;
    }
  }

  /// Keeps the app alive for the whole online session — the way Uber does it.
  ///
  /// A plain Timer dies the moment the OS suspends the app, which on iOS is
  /// seconds after the driver switches apps or locks the phone. A continuous
  /// location stream is different: with the `location` background mode (iOS)
  /// or a location foreground service (Android) the OS lets the process keep
  /// running, so the WebSocket stays connected, location keeps reaching
  /// dispatch, and a ride request lands in the app the instant it's sent.
  ///
  /// Offline, a plain stream only feeds the map ([positions]); nothing is sent.
  Future<void> _startLocationStream({bool online = true}) async {
    _stopLocationStream();
    final gen = _locationGen;

    LocationPermission perm = await Geolocator.checkPermission();
    if (perm == LocationPermission.denied && online) {
      perm = await Geolocator.requestPermission();
    }
    if (perm == LocationPermission.denied || perm == LocationPermission.deniedForever) {
      return;
    }

    if (online) await _pushLocationOnce();
    // A later start or stop won the race; subscribing now would leave two
    // listeners and pin the shared stream to this call's settings.
    if (gen != _locationGen) return;

    final LocationSettings settings;
    if (!online) {
      settings = const LocationSettings(accuracy: LocationAccuracy.high, distanceFilter: 5);
    } else if (Platform.isAndroid) {
      settings = AndroidSettings(
        accuracy: LocationAccuracy.high,
        distanceFilter: 10,
        // Fixes every 5 s so the 10 s server push below never skips a beat
        // (at exactly 10 s, jitter dropped every other fix).
        intervalDuration: const Duration(seconds: 5),
        // The foreground service is what stops Android killing the process
        // while the driver is online. Its notification is mandatory and is
        // the "You're online" card the driver sees.
        foregroundNotificationConfig: const ForegroundNotificationConfig(
          notificationTitle: "You're online",
          notificationText: 'Ziggo is listening for ride requests',
          notificationChannelName: 'Online status',
          enableWakeLock: true,
          setOngoing: true,
        ),
      );
    } else if (Platform.isIOS) {
      settings = AppleSettings(
        accuracy: LocationAccuracy.high,
        distanceFilter: 10,
        activityType: ActivityType.automotiveNavigation,
        // Never let iOS pause updates when it decides the phone is stationary;
        // a parked driver waiting for a request is exactly who we need alive.
        pauseLocationUpdatesAutomatically: false,
        allowBackgroundLocationUpdates: true,
        showBackgroundLocationIndicator: true,
      );
    } else {
      settings = const LocationSettings(accuracy: LocationAccuracy.high, distanceFilter: 10);
    }

    _locationSub = Geolocator.getPositionStream(locationSettings: settings).listen(
      (pos) {
        _currentLocation = LatLng(pos.latitude, pos.longitude);
        _saveCachedLocation(_currentLocation!);
        notifyListeners();
        _positions.add(pos);
        if (!online) return;
        // Every fix keeps the process alive; only some need to reach the server.
        final now = DateTime.now();
        if (_lastLocationPush == null ||
            now.difference(_lastLocationPush!) >= const Duration(seconds: 10)) {
          _lastLocationPush = now;
          unawaited(_sendLocation(pos));
        }
      },
      onError: (e) {
        if (kDebugMode) debugPrint('[driver] location stream error: $e');
      },
    );
  }

  void _stopLocationStream() {
    _locationGen++;
    _locationSub?.cancel();
    _locationSub = null;
    _lastLocationPush = null;
  }

  Future<void> _sendLocation(Position pos) async {
    try {
      await ApiClient.instance.dio.post(
        '/driver/location',
        data: {
          'lat': pos.latitude,
          'lng': pos.longitude,
          if (pos.heading >= 0.0 && pos.heading <= 360.0) 'heading': pos.heading,
        },
      );
    } catch (_) {}
  }

  Future<void> _pushLocationOnce() async {
    try {
      // Permission and platform check
      LocationPermission perm = await Geolocator.checkPermission();
      if (perm == LocationPermission.denied) {
        perm = await Geolocator.requestPermission();
      }
      if (perm == LocationPermission.deniedForever || perm == LocationPermission.denied) return;

      // First check last known position quickly
      final lastPos = await Geolocator.getLastKnownPosition();
      if (lastPos != null && _currentLocation == null) {
        _currentLocation = LatLng(lastPos.latitude, lastPos.longitude);
        _saveCachedLocation(_currentLocation!);
        notifyListeners();
      }

      final pos = await Geolocator.getCurrentPosition(
        locationSettings: const LocationSettings(
          accuracy: LocationAccuracy.high,
          timeLimit: Duration(seconds: 5),
        ),
      );
      _currentLocation = LatLng(pos.latitude, pos.longitude);
      _saveCachedLocation(_currentLocation!);
      notifyListeners();
      _lastLocationPush = DateTime.now();
      await _sendLocation(pos);
    } catch (_) {}
  }

  void updateCurrentLocation(LatLng location) {
    _currentLocation = location;
    _saveCachedLocation(location);
    notifyListeners();
  }

  Map<String, dynamic>? _lastCompletedRide;
  Map<String, dynamic>? get lastCompletedRide => _lastCompletedRide;

  Future<bool> updateRideStatus(
    String status, {
    String? reason,
    String? otp,
    double? actualDropLat,
    double? actualDropLng,
  }) async {
    if (_activeRide == null) return false;
    final id = _activeRide!['id'];
    try {
      final resp = await ApiClient.instance.dio.patch(
        '/bookings/$id/status',
        data: {
          'status': status,
          if (reason != null) 'reason': reason,
          if (otp != null) 'otp': otp,
          if (actualDropLat != null) 'lat': actualDropLat,
          if (actualDropLng != null) 'lng': actualDropLng,
        },
      );
      final updated = Map<String, dynamic>.from(resp.data);
      _activeRide = updated;
      if (status == 'completed') {
        _lastCompletedRide = updated;
      }
      if (status == 'completed' || status == 'cancelled') {
        if (_queuedRide != null) {
          _activeRide = _queuedRide;
          _queuedRide = null;
        } else {
          _activeRide = null;
        }
        await loadProfile();
        await loadIncentives();
        await loadActive();
      }
      notifyListeners();
      return true;
    } on DioException {
      return false;
    }
  }

  Future<bool> arriveAtStop(int bookingId, int orderIndex) async {
    try {
      await ApiClient.instance.dio.post(
        '/bookings/$bookingId/stops/$orderIndex/arrive',
      );
      await loadActive();
      notifyListeners();
      return true;
    } on DioException {
      return false;
    }
  }

  Future<bool> departFromStop(int bookingId, int orderIndex) async {
    try {
      await ApiClient.instance.dio.post(
        '/bookings/$bookingId/stops/$orderIndex/depart',
      );
      await loadActive();
      notifyListeners();
      return true;
    } on DioException {
      return false;
    }
  }

  Future<bool> updateBankDetails({
    required String bankName,
    required String accountHolderName,
    required String accountNumber,
    required String branchName,
  }) async {
    try {
      final resp = await ApiClient.instance.dio.post('/driver/bank-details', data: {
        'bank_name': bankName,
        'account_holder_name': accountHolderName,
        'account_number': accountNumber,
        'branch_name': branchName,
      });
      _profile = Map<String, dynamic>.from(resp.data);
      notifyListeners();
      return true;
    } catch (_) {
      return false;
    }
  }

  /// Lady drivers only: get ride requests from female customers only.
  /// Returns an error message, or null when saved.
  Future<String?> setFemalePassengersOnly(bool enabled) async {
    try {
      final resp = await ApiClient.instance.dio.post(
        '/driver/female-passengers-only',
        data: {'enabled': enabled},
      );
      _profile = Map<String, dynamic>.from(resp.data);
      notifyListeners();
      return null;
    } on DioException catch (e) {
      return e.response?.data?['detail']?.toString() ?? 'Could not save. Check your connection and try again.';
    }
  }

  Future<bool> rateBooking({required int bookingId, required int rating, String? feedback}) async {
    try {
      await ApiClient.instance.dio.post(
        '/bookings/$bookingId/rate',
        data: {'rating': rating, if (feedback != null) 'feedback': feedback},
      );
      notifyListeners();
      return true;
    } catch (_) {
      return false;
    }
  }

  /// Recover an outstanding ride offer from the server. A request normally
  /// arrives as a WebSocket event or a notification tap; if the app was asleep
  /// for the first and the second didn't route, the offer was invisible. Now
  /// it's fetched on every open and resume — the way Uber's driver app does.
  Future<void> loadPendingRequest() async {
    if (_acceptingRequestId != null) return;
    if (_activeFoodOrder != null ||
        _activeMarketOrder != null ||
        _queuedRide != null ||
        (_activeRide != null && _activeRide!['status'] != 'started')) {
      if (_pendingRequest != null) {
        _pendingRequest = null;
        _pendingReceivedAt = null;
        notifyListeners();
      }
      unawaited(FcmService.instance.cancelRideAlert());
      return;
    }
    try {
      final resp = await ApiClient.instance.dio.get('/driver/pending-request');
      if (_acceptingRequestId != null) return;
      final data = resp.data;
      if (data == null || data is! Map) {
        if (_pendingRequest != null &&
            _pendingRequest!['is_food'] != true &&
            _pendingRequest!['is_market'] != true) {
          _pendingRequest = null;
          _pendingReceivedAt = null;
          notifyListeners();
        }
        if (_pendingRequest == null) {
          unawaited(FcmService.instance.cancelRideAlert());
        }
        return;
      }
      final request = Map<String, dynamic>.from(data);
      final incoming = request['booking_id'];
      if (incoming != null &&
          await FloatingOverlayService.wasRecentlyDeclined(incoming.toString())) {
        return;
      }
      final current = _pendingRequest?['booking_id'];
      // Same offer already on screen — leave its countdown alone.
      if (current != null && incoming != null && current.toString() == incoming.toString()) return;
      _pendingRequest = request;
      _pendingReceivedAt = DateTime.now();
      notifyListeners();
    } catch (_) {}
  }

  void setPendingRequest(Map<String, dynamic> request) {
    _pendingRequest = request;
    _pendingReceivedAt = DateTime.now();
    notifyListeners();
  }

  void dismissPendingRequest() {
    _pendingRequest = null;
    _pendingReceivedAt = null;
    unawaited(FcmService.instance.cancelRideAlert());
    notifyListeners();
  }

  Future<void> loadIncentives() async {
    try {
      final resp = await ApiClient.instance.dio.get('/driver/incentives');
      _incentives = List<Map<String, dynamic>>.from(resp.data);
      notifyListeners();
    } catch (_) {}
  }

  Future<void> loadSurgeZones() async {
    try {
      final resp = await ApiClient.instance.dio.get('/surge-zones/active');
      _surgeZones = List<Map<String, dynamic>>.from(resp.data);
      notifyListeners();
    } catch (_) {}
  }

  Future<bool> updateProfilePhoto(String filePath) async {
    try {
      final photoForm = FormData.fromMap({
        'photo': await MultipartFile.fromFile(filePath),
      });
      final resp = await ApiClient.instance.dio.post('/driver/profile-photo', data: photoForm);
      if (resp.data != null && resp.data['profile_photo'] != null) {
        _profile?['profile_photo'] = resp.data['profile_photo'];
        notifyListeners();
        return true;
      }
      return false;
    } catch (_) {
      return false;
    }
  }

  @override
  void notifyListeners() {
    _updateWakelock();
    super.notifyListeners();
  }

  void _updateWakelock({bool force = false}) {
    final bool hasActiveTrip = (_activeRide != null && !['completed', 'cancelled'].contains(_activeRide?['status'])) ||
        (_activeFoodOrder != null && !['delivered', 'cancelled'].contains(_activeFoodOrder?['status'])) ||
        (_activeMarketOrder != null && !['delivered', 'cancelled'].contains(_activeMarketOrder?['status']));

    // Keep screen always on when the driver is in the driver mobile app
    // (until the driver turns off the screen toggle, locks/turns off the device screen, or leaves the app).
    final bool shouldKeepScreenOn = _isForeground && _inDriverApp && (_keepScreenOn || hasActiveTrip);

    if (!force && _wakelockEnabled == shouldKeepScreenOn) return;

    try {
      if (shouldKeepScreenOn) {
        WakelockPlus.enable();
      } else {
        WakelockPlus.disable();
      }
      _wakelockEnabled = shouldKeepScreenOn;
    } catch (_) {}
  }

  // ---- Phase 2 feature 01 — the customer's live location ----------------
  // Shown beside the pickup pin while the driver is on the way, and only while
  // fresh. Its age is timed from when the point reached this phone, so a wrong
  // phone clock can neither hide it nor keep it on screen.
  static const _passengerLiveSeconds = 60;
  Map<String, dynamic>? _passengerPoint;
  Timer? _passengerTimer;
  String? _passengerAge;

  /// The customer's live point on the active ride, with a coarse age label.
  ({LatLng point, String age})? get passengerLocation {
    final p = _passengerPoint;
    final ride = _activeRide;
    if (p == null || ride == null || ride['id'] != p['booking_id']) return null;
    if (ride['status'] != 'accepted' && ride['status'] != 'arrived') return null;
    final age = _passengerAgeLabel(p);
    if (age == null) return null;
    return (point: LatLng(p['lat'] as double, p['lng'] as double), age: age);
  }

  static String? _passengerAgeLabel(Map<String, dynamic> p) {
    final seconds = DateTime.now().difference(p['seen'] as DateTime).inSeconds;
    if (seconds > _passengerLiveSeconds) return null;
    return seconds < 10 ? 'updated just now' : 'updated ${seconds ~/ 10 * 10} s ago';
  }

  void _takePassengerPoint(dynamic bookingId, Map p, {bool reloaded = false}) {
    final lat = (p['lat'] as num?)?.toDouble();
    final lng = (p['lng'] as num?)?.toDouble();
    if (bookingId == null || lat == null || lng == null) return;
    final at = DateTime.tryParse(p['at']?.toString() ?? '');
    final held = _passengerPoint;
    if (held != null && held['booking_id'] == bookingId) {
      final heldAt = held['at'] as DateTime?;
      // A reload can return a point the live channel already delivered, or an
      // older one if it raced a newer update.
      if (heldAt != null && at != null && !at.isAfter(heldAt)) return;
    }
    var seen = DateTime.now();
    // A reload can hand over a point that is already up to a minute old; use
    // its server time when this phone's clock agrees with it.
    if (reloaded && at != null) {
      final age = seen.difference(at);
      if (age > Duration.zero && age.inSeconds <= _passengerLiveSeconds) seen = at.toLocal();
    }
    _passengerPoint = {'booking_id': bookingId, 'lat': lat, 'lng': lng, 'at': at, 'seen': seen};
    _passengerAge = _passengerAgeLabel(_passengerPoint!);
    _passengerTimer ??= Timer.periodic(const Duration(seconds: 1), (_) {
      final held = _passengerPoint;
      final age = held == null ? null : _passengerAgeLabel(held);
      if (age == null) {
        _clearPassengerPoint();
        notifyListeners();
      } else if (age != _passengerAge) {
        _passengerAge = age;
        notifyListeners();
      }
    });
    if (!reloaded) notifyListeners();
  }

  void _syncPassengerPoint(DateTime asked) {
    final ride = _activeRide;
    final held = _passengerPoint;
    final sharing = ride != null && ride['passenger_sharing'] == true;
    // Only a reply sent after the point arrived can say sharing has stopped.
    if (held != null && !sharing && (held['seen'] as DateTime).isBefore(asked)) {
      _clearPassengerPoint();
    }
    final p = ride?['passenger_location'];
    if (sharing && p is Map) _takePassengerPoint(ride!['id'], p, reloaded: true);
  }

  void _clearPassengerPoint() {
    _passengerPoint = null;
    _passengerAge = null;
    _passengerTimer?.cancel();
    _passengerTimer = null;
  }

  @override
  void dispose() {
    try {
      WidgetsBinding.instance.removeObserver(this);
    } catch (_) {}
    _inDriverApp = false;
    _clearPassengerPoint();
    try {
      WakelockPlus.disable();
      _wakelockEnabled = false;
    } catch (_) {}
    _stopLocationStream();
    _wsSub?.cancel();
    _declineSub?.cancel();
    _clearedSub?.cancel();
    _positions.close();
    _profileTimer?.cancel();
    _ws.dispose();
    super.dispose();
  }
}
