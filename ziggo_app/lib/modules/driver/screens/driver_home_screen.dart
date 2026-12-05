import 'dart:async';
import 'dart:io' show Platform;
import 'dart:math' as math;

import 'package:flutter/material.dart';
import 'package:flutter/services.dart';
import 'package:geolocator/geolocator.dart';
import 'package:latlong2/latlong.dart';
import 'package:provider/provider.dart';
import 'package:url_launcher/url_launcher.dart';
import 'package:firebase_messaging/firebase_messaging.dart';
import 'package:audioplayers/audioplayers.dart';

import '../../../core/notifications/fcm_service.dart';
import '../../../core/services/floating_overlay_service.dart';
import '../../common/screens/ride_chat_screen.dart';

import '../../../app/app_colors.dart';
import '../../../app/app_styles.dart';
import '../../../core/map/ziggo_map.dart';
import '../../../core/map/maps_service.dart';
import '../../../core/map/route_progress.dart';
import '../../../core/network/api_client.dart';
import '../../../core/network/ws_client.dart';
import '../../auth/auth_provider.dart';
import '../../customer/screens/support_screen.dart';
import '../driver_provider.dart';
import '../driver_theme.dart';
import 'driver_history_screen.dart';
import 'driver_documents_screen.dart';
import 'driver_earnings_screen.dart';
import 'driver_profile_screen.dart';
import 'driver_registration_screen.dart';
import 'driver_rating_screen.dart';
import 'driver_food_rating_screen.dart';
import 'driver_market_rating_screen.dart';
import 'driver_ride_details_screen.dart';
import 'driver_notifications_screen.dart';
import '../../customer/notifications_provider.dart';
import '../../customer/screens/food_order_details_screen.dart';
import '../../customer/screens/market_order_details_screen.dart';
import '../../../core/utils/amount_format.dart';
import '../../../core/widgets/app_version_text.dart';

// Ziggo light driver UI tokens — clean light brand surfaces + gold accent.
const Color _kPanel = AppColors.surface;       // clean white (matching surface)
const Color _kPanelLight = AppColors.surfaceMuted;  // light grey for inset cards
const Color _kGold = AppColors.accent;         // Ziggo gold accent (#FBBF24)

class DriverHomeScreen extends StatefulWidget {
  const DriverHomeScreen({super.key});

  @override
  State<DriverHomeScreen> createState() => _DriverHomeScreenState();
}

class _DriverHomeScreenState extends State<DriverHomeScreen> with WidgetsBindingObserver {
  final GlobalKey<ScaffoldState> _scaffoldKey = GlobalKey<ScaffoldState>();
  final ZiggoMapController _mapController = ZiggoMapController();
  bool _bootstrapped = false;
  // BRD: speed display + mute toggle
  double _speedKmh = 0;          // updated by the geolocator stream
  double _heading = 0.0;         // updated by the geolocator stream to orient location arrow
  bool _muted = false;           // local-only — wired into TTS when we add it
  StreamSubscription<Position>? _speedSub;
  StreamSubscription<RemoteMessage>? _notificationSubscription;
  StreamSubscription? _wsSub;
  bool _isShowingRideRequest = false;
  bool _isNavigating = false;
  bool _incentivesExpanded = true;
  bool _activeRideExpanded = true;
  int _activeIncentiveIndex = 0;
  final PageController _incentivePageController = PageController(initialPage: 0);

  // Food/Mart deliveries: one road route per leg (POST /maps/route, through the
  // server), shrunk here as the driver moves. A new one only when the driver has
  // been more than 60 m off it for 20 s, at most once a minute.
  String? _lastRouteOrderType; // 'food' or 'market'
  int? _lastRouteOrderId;
  String? _lastRouteOrderStatus;
  List<LatLng> _driverToPickupPoints = [];
  List<LatLng> _pickupToDeliveryPoints = [];
  RouteGeometry? _orderLegGeometry;
  DateTime? _orderRouteAskedAt;
  DateTime? _orderOffRouteSince;
  bool _orderRouteLoading = false;

  LatLng? _pendingPickupLatLng;
  String? _pendingPickupLabel;
  bool _requestSheetCollapsed = false;
  int? _lastPendingRequestId;

  // Rides: the road route comes from the server (DriverProvider.routes) and is
  // shrunk here. These only drive the camera and the off-route safety net.
  String? _lastRideCameraKey;
  DateTime? _rideOffRouteSince;
  DateTime? _rideRouteAskedAt;
  LatLng? _lastFollowLatLng;

  void _foodMarketRoutePointsCleaned() {
    _lastRouteOrderId = null;
    _lastRouteOrderType = null;
    _lastRouteOrderStatus = null;
    _driverToPickupPoints = [];
    _pickupToDeliveryPoints = [];
    _orderLegGeometry = null;
    _orderRouteAskedAt = null;
    _orderOffRouteSince = null;
  }

  List<LatLng> get _foodMarketRoutePoints {
    final driver = context.read<DriverProvider>();
    final activeOrder = driver.activeFoodOrder ?? driver.activeMarketOrder;
    if (activeOrder == null || _driverToPickupPoints.isEmpty) return [];

    final status = (activeOrder['status'] ?? '').toString();
    final headingToCustomer = status == 'out_for_delivery';
    final here = driver.currentLocation;
    final geo = _orderLegGeometry;
    final remaining = (geo != null && here != null) ? geo.remaining(here) : _driverToPickupPoints;

    if (headingToCustomer) {
      return remaining;
    } else {
      return [...remaining, ..._pickupToDeliveryPoints];
    }
  }

  Future<void> _updateFoodMarketRoute(LatLng driverLoc, Map<String, dynamic> order, bool isMarket) async {
    final orderId = order['id'] as int?;
    final status = (order['status'] ?? '').toString();
    final pickupLat = (order['pickup_lat'] as num?)?.toDouble();
    final pickupLng = (order['pickup_lng'] as num?)?.toDouble();
    final dropLat = (order['delivery_lat'] as num?)?.toDouble();
    final dropLng = (order['delivery_lng'] as num?)?.toDouble();

    if (pickupLat == null || pickupLng == null || dropLat == null || dropLng == null || orderId == null) {
      return;
    }

    final pickup = LatLng(pickupLat, pickupLng);
    final drop = LatLng(dropLat, dropLng);
    final type = isMarket ? 'market' : 'food';

    // A new order: the shop -> customer part, once.
    if (_lastRouteOrderId != orderId || _lastRouteOrderType != type) {
      _foodMarketRoutePointsCleaned();
      _lastRouteOrderId = orderId;
      _lastRouteOrderType = type;
      final dir = await MapsService.instance.directions(pickup, drop);
      if (!mounted || _lastRouteOrderId != orderId) return;
      _pickupToDeliveryPoints = (dir != null && dir.points.isNotEmpty) ? dir.points : [pickup, drop];
    }

    // The driver's own leg: when it starts or changes, or after 20 s off it.
    final now = DateTime.now();
    var fetch = _lastRouteOrderStatus != status;
    if (!fetch && _orderLegGeometry != null) {
      if (_orderLegGeometry!.locate(driverLoc).offMeters <= 60) {
        _orderOffRouteSince = null;
      } else {
        _orderOffRouteSince ??= now;
        fetch = now.difference(_orderOffRouteSince!) >= const Duration(seconds: 20) &&
            (_orderRouteAskedAt == null || now.difference(_orderRouteAskedAt!) >= const Duration(seconds: 60));
      }
    }
    if (!fetch || _orderRouteLoading) return;

    _lastRouteOrderStatus = status;
    _orderRouteAskedAt = now;
    _orderOffRouteSince = null;
    _orderRouteLoading = true;
    final target = status == 'out_for_delivery' ? drop : pickup;
    try {
      final dir = await MapsService.instance.directions(driverLoc, target);
      if (!mounted || _lastRouteOrderId != orderId) return;
      _driverToPickupPoints = (dir != null && dir.points.isNotEmpty) ? dir.points : [driverLoc, target];
      _orderLegGeometry = RouteGeometry(_driverToPickupPoints, const []);
      setState(() {});
    } finally {
      _orderRouteLoading = false;
    }
  }

  /// The ride's road route from the server, shrunk to what is still ahead of the
  /// driver. Nothing while it loads; a straight line only if the server has no
  /// route for this stage.
  List<LatLng> _rideRoutePoints(DriverProvider driver, Map<String, dynamic> ride) {
    final here = driver.currentLocation;
    final answer = driver.routes.current(ride);
    if (answer == null) return const [];
    final geo = answer.geometry;
    if (geo != null) return here == null ? geo.points : geo.remaining(here);
    final started = ride['status'] == 'started';
    final lat = ((started ? ride['drop_lat'] : ride['pickup_lat']) as num?)?.toDouble();
    final lng = ((started ? ride['drop_lng'] : ride['pickup_lng']) as num?)?.toDouble();
    if (here == null || lat == null || lng == null) return const [];
    return [here, LatLng(lat, lng)];
  }

  /// Asks the server for the ride's route when the phone needs one (cheap when
  /// it doesn't), and frames driver and pickup once a ride is accepted.
  void _syncRideRoute(DriverProvider driver, Map<String, dynamic> ride) {
    driver.routes.ensure(ride).then((changed) {
      if (changed && mounted) setState(() {});
    });
    final key = '${ride['id']}:${ride['status']}';
    if (_lastRideCameraKey == key) return;
    _lastRideCameraKey = key;
    _rideOffRouteSince = null;
    final here = driver.currentLocation;
    final pickupLat = (ride['pickup_lat'] as num?)?.toDouble();
    final pickupLng = (ride['pickup_lng'] as num?)?.toDouble();
    if (ride['status'] == 'accepted' && here != null && pickupLat != null && pickupLng != null) {
      _centerMapOnDriverAndPickup(here, LatLng(pickupLat, pickupLng));
    }
  }

  /// Safety net for a missed route_changed event: more than 80 m off the drawn
  /// route for 30 s, ask the server for the ride's route again (the server
  /// decides whether Google is asked).
  void _checkRideOffRoute(DriverProvider driver, Map<String, dynamic> ride, LatLng here) {
    final id = ride['id'];
    final geo = driver.routes.current(ride)?.geometry;
    if (id is! int || geo == null || ride['status'] == 'arrived' || geo.locate(here).offMeters <= 80) {
      _rideOffRouteSince = null;
      return;
    }
    final now = DateTime.now();
    _rideOffRouteSince ??= now;
    if (now.difference(_rideOffRouteSince!) < const Duration(seconds: 30)) return;
    if (_rideRouteAskedAt != null && now.difference(_rideRouteAskedAt!) < const Duration(seconds: 30)) return;
    _rideRouteAskedAt = now;
    driver.routes.fetch(id).then((changed) {
      if (changed && mounted) setState(() {});
    });
  }

  /// The destination of a ride request (not food/Mart orders), if it has one.
  LatLng? _pendingDrop(Map<String, dynamic>? pending) {
    if (pending == null || pending['is_food'] == true || pending['is_market'] == true) return null;
    final lat = (pending['drop_lat'] as num?)?.toDouble();
    final lng = (pending['drop_lng'] as num?)?.toDouble();
    return (lat == null || lng == null) ? null : LatLng(lat, lng);
  }

  /// A ride request in view: the driver, the pickup and the destination.
  void _fitPendingRequest(LatLng loc) {
    final pickup = _pendingPickupLatLng;
    if (pickup == null) return;
    final drop = _pendingDrop(context.read<DriverProvider>().pendingRequest);
    try {
      _mapController.fitBounds([loc, pickup, if (drop != null) drop], padding: 80);
    } catch (e) {
      _mapController.moveTo(pickup, zoom: 14);
    }
  }

  @override
  void initState() {
    super.initState();
    WidgetsBinding.instance.addObserver(this);
    WidgetsBinding.instance.addPostFrameCallback((_) {
      if (mounted) {
        context.read<DriverProvider>().setInDriverApp(true);
      }
    });
    WidgetsBinding.instance.addPostFrameCallback((_) => _bootstrap());

    _notificationSubscription = FcmService.instance.onNotificationClicked.listen((message) {
      _processNotificationMessage(message);
    });

    WidgetsBinding.instance.addPostFrameCallback((_) {
      final initialMessage = FcmService.instance.consumePendingClick();
      if (initialMessage != null) {
        _processNotificationMessage(initialMessage);
      }
    });

    _wsSub = WsClient.instance.events.listen((msg) {
      if (msg['event'] == 'chat_message') {
        final data = msg['data'] as Map<String, dynamic>?;
        if (data != null && data['message'] != null && data['sender_type'] != 'driver') {
          if (!RideChatScreen.isOpen) {
            FcmService.instance.showChatNotification('Message from Customer', data['message']);
            if (mounted) {
              ScaffoldMessenger.of(context).showSnackBar(
                SnackBar(
                  content: Text('Customer: ${data['message']}'),
                  backgroundColor: AppColors.primary,
                  behavior: SnackBarBehavior.floating,
                ),
              );
            }
          }
        }
      }
    });
  }

  void _processNotificationMessage(RemoteMessage message) {
    if (!mounted) return;
    
    final data = message.data;
    final event = data['event'];
    
    final isBroadcast = event.toString().contains('broadcast');
    final isRequestEvent = !isBroadcast && (
                           event == 'new_ride_request' || 
                           event == 'new_ride' || 
                           event == 'new_market_order' || 
                           event == 'new_market_request' || 
                           (event.toString().contains('request') && !isBroadcast) ||
                           (data.containsKey('pickup_lat') && data.containsKey('fare')));
                           
    if (isRequestEvent) {
      final parsed = FcmService.instance.parseFcmData(data);
      
      // If we are currently on a sub-screen, return to the home screen first
      Navigator.of(context).popUntil((route) => route.isFirst);
      
      context.read<DriverProvider>().setPendingRequest(parsed);
    }
  }

  Future<void> _bootstrap() async {
    if (_bootstrapped) return;
    _bootstrapped = true;

    // Fast-path: immediately use last known GPS position to center map
    try {
      final lastPos = await Geolocator.getLastKnownPosition();
      if (lastPos != null && mounted) {
        final loc = LatLng(lastPos.latitude, lastPos.longitude);
        context.read<DriverProvider>().updateCurrentLocation(loc);
        _mapController.moveTo(loc, zoom: 16);
      }
    } catch (_) {}

    await _ensureLocationReady();
    if (!mounted) return;

    // Fast-path: get quick position right away
    try {
      final pos = await Geolocator.getCurrentPosition(
        locationSettings: const LocationSettings(
          accuracy: LocationAccuracy.high,
          timeLimit: Duration(seconds: 4),
        ),
      );
      if (mounted) {
        final loc = LatLng(pos.latitude, pos.longitude);
        context.read<DriverProvider>().updateCurrentLocation(loc);
        _mapController.moveTo(loc, zoom: 16);
      }
    } catch (_) {}

    final auth = context.read<AuthProvider>();
    final driver = context.read<DriverProvider>();
    if (auth.token != null) {
      await driver.bootstrap(auth.token!);
      _centerOnDriver();
    }
    context.read<NotificationsProvider>().refresh();

    // BRD: live speed read-out — subscribe once, convert m/s → km/h.
    // DriverProvider owns the only GPS stream; see DriverProvider.positions.
    _speedSub ??= driver.positions.listen((p) {
      final driver = context.read<DriverProvider>();
      if (!driver.profileComplete) return;

      final kmh = (p.speed.isNaN || p.speed < 0) ? 0.0 : p.speed * 3.6;
      if (!mounted) return;
      
      final bool speedChanged = (kmh - _speedKmh).abs() >= 1.5;
      final bool headingChanged = (p.heading >= 0 && p.heading <= 360) && (p.heading - _heading).abs() >= 5.0;
      
      if (speedChanged || headingChanged) {
        setState(() {
          if (speedChanged) _speedKmh = kmh;
          if (headingChanged) _heading = p.heading;
        });
      }
      
      final food = driver.activeFoodOrder;
      final market = driver.activeMarketOrder;
      final currentLoc = LatLng(p.latitude, p.longitude);
      
      // Not driver.currentLocation: DriverProvider stores each fix before
      // passing it on, so the distance would always be ~0 and the camera
      // would never follow.
      final lastLoc = _lastFollowLatLng;
      final bool movedSignificantly = lastLoc == null ||
          Geolocator.distanceBetween(lastLoc.latitude, lastLoc.longitude, currentLoc.latitude, currentLoc.longitude) >= 10;

      if (movedSignificantly) {
        _lastFollowLatLng = currentLoc;
        driver.updateCurrentLocation(currentLoc);

        if (driver.activeRide != null) {
          final ride = driver.activeRide!;
          final rideStatus = ride['status'] as String?;
          final pickupLat = (ride['pickup_lat'] as num?)?.toDouble();
          final pickupLng = (ride['pickup_lng'] as num?)?.toDouble();

          if (rideStatus == 'accepted' && pickupLat != null && pickupLng != null) {
            // Driver is heading to pickup: fit driver and pickup in bounds so full route is visible
            _centerMapOnDriverAndPickup(currentLoc, LatLng(pickupLat, pickupLng));
          } else if (rideStatus == 'started') {
            _isNavigating = true;
            _mapController.startNavigation(currentLoc, bearing: _heading);
          } else {
            _mapController.moveTo(currentLoc, zoom: 16);
          }
        } else if (food != null || market != null) {
          _isNavigating = true;
          _mapController.startNavigation(currentLoc, bearing: _heading);
        } else if (_pendingPickupLatLng != null) {
          _fitPendingRequest(currentLoc);
        } else {
          _mapController.moveTo(currentLoc, zoom: 16);
        }
      }

      final activeRide = driver.activeRide;
      if (activeRide != null) _checkRideOffRoute(driver, activeRide, currentLoc);

      if (food != null) {
        _updateFoodMarketRoute(currentLoc, food, false);
      } else if (market != null) {
        _updateFoodMarketRoute(currentLoc, market, true);
      }
    });
  }

  @override
  void dispose() {
    WidgetsBinding.instance.removeObserver(this);
    FloatingOverlayService.hideFloatingWidget();
    _wsSub?.cancel();
    _speedSub?.cancel();
    _notificationSubscription?.cancel();
    _incentivePageController.dispose();
    super.dispose();
  }

  @override
  void didChangeAppLifecycleState(AppLifecycleState state) {
    if (state == AppLifecycleState.resumed) {
      FloatingOverlayService.hideFloatingWidget();
      if (mounted) {
        final driver = context.read<DriverProvider>();
        driver.setInDriverApp(true);
        driver.updateWakelock(force: true);
        final pending = driver.pendingRequest;
        if (pending == null) {
          unawaited(FcmService.instance.cancelRideAlert());
        }
      }
    } else if (state == AppLifecycleState.paused ||
        state == AppLifecycleState.hidden) {
      if (mounted) {
        final driver = context.read<DriverProvider>();
        if (driver.isOnline) {
          FloatingOverlayService.showFloatingWidget();
          final pending = driver.pendingRequest;
          final remaining = driver.pendingRemainingSeconds;
          if (pending != null && remaining > 0) {
            FloatingOverlayService.showRideRequestOverlay({
              ...pending,
              'expires_in_seconds': remaining,
            });
          }
        }
      }
    }
  }

  /// BRD: Incident reporting — driver taps a chip from a bottom sheet,
  /// we POST current location + selected kind to the backend.
  Future<void> _reportIncident() async {
    final kinds = const [
      ('accident', 'Accident', Icons.car_crash_rounded, Color(0xFFEF4444)),
      ('traffic', 'Heavy traffic', Icons.traffic_rounded, Color(0xFFF59E0B)),
      ('closure', 'Road closed', Icons.do_not_disturb_on_rounded, Color(0xFFEF4444)),
      ('police', 'Police checkpoint', Icons.shield_rounded, Color(0xFF3B82F6)),
      ('hazard', 'Hazard / debris', Icons.warning_amber_rounded, Color(0xFFF59E0B)),
      ('other', 'Other', Icons.report_rounded, Color(0xFF6B7280)),
    ];
    final chosen = await showModalBottomSheet<String>(
      context: context,
      backgroundColor: Colors.white,
      shape: const RoundedRectangleBorder(
        borderRadius: BorderRadius.vertical(top: Radius.circular(22)),
      ),
      builder: (ctx) => SafeArea(
        child: Padding(
          padding: const EdgeInsets.all(20),
          child: Column(
            mainAxisSize: MainAxisSize.min,
            crossAxisAlignment: CrossAxisAlignment.start,
            children: [
              const Text('Report incident',
                  style: TextStyle(fontWeight: FontWeight.w900, fontSize: 17)),
              const SizedBox(height: 4),
              const Text(
                'Other drivers near you will see your warning for the next hour.',
                style: TextStyle(
                  color: AppColors.textSecondary,
                  fontSize: 12,
                  fontWeight: FontWeight.w600,
                ),
              ),
              const SizedBox(height: 14),
              Wrap(
                spacing: 8, runSpacing: 8,
                children: [
                  for (final (kind, label, icon, color) in kinds)
                    GestureDetector(
                      onTap: () => Navigator.pop(ctx, kind),
                      child: Container(
                        padding: const EdgeInsets.symmetric(horizontal: 14, vertical: 10),
                        decoration: BoxDecoration(
                          color: color.withOpacity(0.12),
                          borderRadius: BorderRadius.circular(12),
                          border: Border.all(color: color.withOpacity(0.3)),
                        ),
                        child: Row(
                          mainAxisSize: MainAxisSize.min,
                          children: [
                            Icon(icon, color: color, size: 18),
                            const SizedBox(width: 8),
                            Text(label,
                                style: TextStyle(
                                  color: color,
                                  fontWeight: FontWeight.w900,
                                  fontSize: 12,
                                )),
                          ],
                        ),
                      ),
                    ),
                ],
              ),
            ],
          ),
        ),
      ),
    );
    if (chosen == null) return;
    try {
      final pos = await Geolocator.getCurrentPosition();
      await ApiClient.instance.dio.post('/incidents', data: {
        'kind': chosen,
        'lat': pos.latitude,
        'lng': pos.longitude,
      });
      if (!mounted) return;
      ScaffoldMessenger.of(context).showSnackBar(
        SnackBar(
          backgroundColor: AppColors.success,
          content: Text('Thanks — drivers near you have been warned.'),
          behavior: SnackBarBehavior.floating,
        ),
      );
    } catch (_) {
      if (!mounted) return;
      ScaffoldMessenger.of(context).showSnackBar(
        const SnackBar(
          backgroundColor: AppColors.error,
          content: Text('Could not send incident. Check your connection.'),
          behavior: SnackBarBehavior.floating,
        ),
      );
    }
  }

  /// Asks the driver to enable location services and grant permission. Drivers
  /// can't accept rides without an active location, so this prompt fires the
  /// moment they land on the home screen.
  Future<void> _ensureLocationReady() async {
    if (!mounted) return;

    if (!await Geolocator.isLocationServiceEnabled()) {
      if (!mounted) return;
      final open = await _showLocationDialog(
        title: 'Turn on location',
        message:
            'Ziggo needs your location to send you nearby ride requests. Please turn on Location services.',
        actionLabel: 'Open settings',
      );
      if (open == true) {
        await Geolocator.openLocationSettings();
      }
      return;
    }

    var perm = await Geolocator.checkPermission();
    if (perm == LocationPermission.denied) {
      perm = await Geolocator.requestPermission();
    }

    if (perm == LocationPermission.deniedForever) {
      if (!mounted) return;
      final open = await _showLocationDialog(
        title: 'Location permission needed',
        message:
            'You have permanently denied location access. Open app settings to allow Ziggo to use your location.',
        actionLabel: 'Open app settings',
      );
      if (open == true) {
        await Geolocator.openAppSettings();
      }
    }
  }

  Future<bool?> _showLocationDialog({
    required String title,
    required String message,
    required String actionLabel,
  }) {
    return showDialog<bool>(
      context: context,
      barrierDismissible: false,
      builder: (ctx) => AlertDialog(
        shape: RoundedRectangleBorder(borderRadius: BorderRadius.circular(20)),
        icon: const Icon(Icons.location_on, color: AppColors.primary, size: 36),
        title: Text(title, textAlign: TextAlign.center),
        content: Text(message, textAlign: TextAlign.center),
        actionsAlignment: MainAxisAlignment.center,
        actionsPadding: const EdgeInsets.fromLTRB(16, 0, 16, 16),
        actions: [
          ElevatedButton(
            onPressed: () => Navigator.of(ctx).pop(true),
            style: ElevatedButton.styleFrom(
              backgroundColor: AppColors.primary,
              foregroundColor: Colors.white,
              shape: const StadiumBorder(),
              padding: const EdgeInsets.symmetric(horizontal: 40, vertical: 12),
              elevation: 0,
            ),
            child: Text(actionLabel, style: const TextStyle(fontWeight: FontWeight.bold)),
          ),
        ],
      ),
    );
  }

  Future<void> _centerOnDriver() async {
    if (!mounted) return;
    setState(() {
      _isNavigating = false;
    });
    final driver = context.read<DriverProvider>();
    final loc = driver.currentLocation;

    if (driver.activeRide != null && loc != null) {
      final ride = driver.activeRide!;
      final status = ride['status'] as String?;
      final targetLat = status == 'started'
          ? (ride['drop_lat'] as num?)?.toDouble()
          : (ride['pickup_lat'] as num?)?.toDouble();
      final targetLng = status == 'started'
          ? (ride['drop_lng'] as num?)?.toDouble()
          : (ride['pickup_lng'] as num?)?.toDouble();
      if (targetLat != null && targetLng != null) {
        _mapController.fitBounds([loc, LatLng(targetLat, targetLng)], padding: 80);
        return;
      }
    }

    if (loc != null) {
      _mapController.moveTo(loc, zoom: 16);
    } else {
      await _ensureLocationReady();
      try {
        final pos = await Geolocator.getCurrentPosition(
          locationSettings: const LocationSettings(accuracy: LocationAccuracy.high),
        );
        final newLoc = LatLng(pos.latitude, pos.longitude);
        driver.updateCurrentLocation(newLoc);
        _mapController.moveTo(newLoc, zoom: 16);
      } catch (_) {
        // ignore
      }
    }
  }

  void _centerMapOnDriverAndPickup(LatLng loc, LatLng pickup) {
    try {
      _mapController.fitBounds([loc, pickup], padding: 80);
    } catch (e) {
      _mapController.moveTo(pickup, zoom: 14);
    }
  }

  Future<void> _handleToggleOnline(bool goingOnline) async {
    final driver = context.read<DriverProvider>();
    if (goingOnline) {
      await driver.loadVehicles();
      final approvedVehicles = driver.approvedVehicles;
      if (approvedVehicles.length > 1) {
        if (!mounted) return;
        final selected = await _showVehicleSelectorModal(context, driver);
        if (!selected) return; // Driver cancelled or closed modal
      }

      if (!await Geolocator.isLocationServiceEnabled()) {
        if (!mounted) return;
        final open = await _showLocationDialog(
          title: 'Turn on location to go online',
          message:
              'You need to enable Location services before you can receive ride requests.',
          actionLabel: 'Open settings',
        );
        if (open == true) {
          await Geolocator.openLocationSettings();
        }
        return;
      }
      var perm = await Geolocator.checkPermission();
      if (perm == LocationPermission.denied) {
        perm = await Geolocator.requestPermission();
      }
      if (perm == LocationPermission.deniedForever || perm == LocationPermission.denied) {
        if (!mounted) return;
        await _showLocationDialog(
          title: 'Location permission needed',
          message:
              'Grant location permission so customers can find you on the map.',
          actionLabel: 'OK',
        );
        return;
      }

      if (FloatingOverlayService.isSupported) {
        final hasOverlayPerm = await FloatingOverlayService.isPermissionGranted();
        if (!hasOverlayPerm && mounted) {
          await _showFloatingOverlayPermissionSheet(context);
        }
      }
    } else {
      FloatingOverlayService.hideFloatingWidget();
    }
    try {
      final success = await driver.toggleOnline(goingOnline);
      if (!mounted) return;
      if (!success) {
        ScaffoldMessenger.of(context).showSnackBar(
          const SnackBar(content: Text('Failed to change online status.')),
        );
        return;
      }
      if (goingOnline) _centerOnDriver();
    } catch (e) {
      if (!mounted) return;
      ScaffoldMessenger.of(context).showSnackBar(
        SnackBar(content: Text(e.toString().replaceAll('Exception: ', ''))),
      );
    }
  }

  Future<void> _showFloatingOverlayPermissionSheet(BuildContext context) async {
    await showModalBottomSheet<void>(
      context: context,
      backgroundColor: Colors.transparent,
      isScrollControlled: true,
      builder: (ctx) => Container(
        padding: const EdgeInsets.fromLTRB(24, 20, 24, 28),
        decoration: const BoxDecoration(
          color: Colors.white,
          borderRadius: BorderRadius.vertical(top: Radius.circular(24)),
        ),
        child: Column(
          mainAxisSize: MainAxisSize.min,
          children: [
            Container(
              width: 40,
              height: 4,
              decoration: BoxDecoration(
                color: Colors.grey.shade300,
                borderRadius: BorderRadius.circular(2),
              ),
            ),
            const SizedBox(height: 20),
            Container(
              width: 68,
              height: 68,
              decoration: BoxDecoration(
                color: const Color(0xFF070E28),
                borderRadius: BorderRadius.circular(18),
                border: Border.all(color: const Color(0xFFFBBF24), width: 3),
                boxShadow: [
                  BoxShadow(
                    color: const Color(0xFFFBBF24).withOpacity(0.35),
                    blurRadius: 16,
                    offset: const Offset(0, 4),
                  ),
                ],
              ),
              child: Stack(
                clipBehavior: Clip.none,
                children: [
                  Center(
                    child: ClipRRect(
                      borderRadius: BorderRadius.circular(12),
                      child: Image.asset(
                        'assets/images/app_icon_fixed_1.png',
                        width: 42,
                        height: 42,
                        fit: BoxFit.contain,
                        errorBuilder: (_, __, ___) => const Icon(
                          Icons.local_taxi_rounded,
                          color: Color(0xFFFBBF24),
                          size: 30,
                        ),
                      ),
                    ),
                  ),
                  Positioned(
                    top: -2,
                    right: -2,
                    child: Container(
                      width: 14,
                      height: 14,
                      decoration: BoxDecoration(
                        color: const Color(0xFF10B981),
                        shape: BoxShape.circle,
                        border: Border.all(color: const Color(0xFF070E28), width: 2),
                      ),
                    ),
                  ),
                ],
              ),
            ),
            const SizedBox(height: 18),
            const Text(
              'Floating App Icon',
              style: TextStyle(
                fontSize: 20,
                fontWeight: FontWeight.w800,
                color: Color(0xFF111827),
              ),
            ),
            const SizedBox(height: 8),
            const Text(
              'Show the floating Ziggo icon and incoming ride request popups over other apps (like Google Maps, Phone, or WhatsApp) while you are online so you can accept hires without switching apps.',
              textAlign: TextAlign.center,
              style: TextStyle(
                fontSize: 14,
                color: Color(0xFF6B7280),
                height: 1.4,
              ),
            ),
            const SizedBox(height: 24),
            SizedBox(
              width: double.infinity,
              height: 48,
              child: ElevatedButton(
                style: ElevatedButton.styleFrom(
                  backgroundColor: const Color(0xFF051347),
                  foregroundColor: Colors.white,
                  shape: RoundedRectangleBorder(
                    borderRadius: BorderRadius.circular(14),
                  ),
                  elevation: 0,
                ),
                onPressed: () async {
                  Navigator.pop(ctx);
                  await FloatingOverlayService.requestPermission();
                },
                child: const Text(
                  'Enable Display Over Apps',
                  style: TextStyle(fontWeight: FontWeight.w700, fontSize: 15),
                ),
              ),
            ),
            const SizedBox(height: 10),
            TextButton(
              onPressed: () => Navigator.pop(ctx),
              child: const Text(
                'Maybe later',
                style: TextStyle(
                  color: Color(0xFF6B7280),
                  fontWeight: FontWeight.w600,
                ),
              ),
            ),
          ],
        ),
      ),
    );
  }

  Future<bool> _showVehicleSelectorModal(BuildContext context, DriverProvider driver) async {
    final approved = driver.approvedVehicles;
    if (approved.length <= 1) return true;

    int selectedId = driver.activeVehicle?['id'] ?? (approved.isNotEmpty ? approved.first['id'] : 0);

    final result = await showModalBottomSheet<bool>(
      context: context,
      backgroundColor: Colors.white,
      shape: const RoundedRectangleBorder(
        borderRadius: BorderRadius.vertical(top: Radius.circular(24)),
      ),
      builder: (ctx) {
        return StatefulBuilder(
          builder: (ctx, setModalState) {
            return Padding(
              padding: const EdgeInsets.all(24.0),
              child: Column(
                mainAxisSize: MainAxisSize.min,
                crossAxisAlignment: CrossAxisAlignment.start,
                children: [
                  Row(
                    mainAxisAlignment: MainAxisAlignment.spaceBetween,
                    children: [
                      const Text(
                        'Select Vehicle for Today',
                        style: TextStyle(
                          fontSize: 18,
                          fontWeight: FontWeight.bold,
                          color: Color(0xFF1E293B),
                        ),
                      ),
                      IconButton(
                        icon: const Icon(Icons.close, color: Colors.grey),
                        onPressed: () => Navigator.pop(ctx, false),
                      ),
                    ],
                  ),
                  const SizedBox(height: 6),
                  const Text(
                    'Which vehicle will you be driving for this session?',
                    style: TextStyle(fontSize: 13, color: Colors.grey),
                  ),
                  const SizedBox(height: 16),
                  ...approved.map((v) {
                    final isSelected = v['id'] == selectedId;
                    final vType = (v['vehicle_type'] ?? 'car').toString().toUpperCase();
                    final vNum = v['vehicle_number'] ?? '';
                    final vModel = v['vehicle_model'] ?? '';
                    IconData iconData = Icons.directions_car;
                    if (vType.contains('BIKE')) iconData = Icons.two_wheeler;
                    if (vType.contains('TUK')) iconData = Icons.electric_rickshaw;
                    if (vType.contains('VAN')) iconData = Icons.airport_shuttle;
                    if (vType.contains('TRUCK')) iconData = Icons.local_shipping;

                    return GestureDetector(
                      onTap: () {
                        setModalState(() {
                          selectedId = v['id'];
                        });
                      },
                      child: Container(
                        margin: const EdgeInsets.only(bottom: 12),
                        padding: const EdgeInsets.all(14),
                        decoration: BoxDecoration(
                          color: isSelected ? const Color(0xFFFFFBEB) : const Color(0xFFF8FAFC),
                          borderRadius: BorderRadius.circular(16),
                          border: Border.all(
                            color: isSelected ? const Color(0xFFF59E0B) : const Color(0xFFE2E8F0),
                            width: isSelected ? 2 : 1,
                          ),
                        ),
                        child: Row(
                          children: [
                            Container(
                              width: 44,
                              height: 44,
                              decoration: BoxDecoration(
                                color: isSelected ? const Color(0xFFFDE68A) : Colors.white,
                                borderRadius: BorderRadius.circular(12),
                              ),
                              child: Icon(iconData, color: isSelected ? const Color(0xFFB45309) : Colors.grey[700]),
                            ),
                            const SizedBox(width: 14),
                            Expanded(
                              child: Column(
                                crossAxisAlignment: CrossAxisAlignment.start,
                                children: [
                                  Text(
                                    '$vType • $vNum',
                                    style: TextStyle(
                                      fontWeight: FontWeight.bold,
                                      fontSize: 15,
                                      color: isSelected ? const Color(0xFF92400E) : Colors.black87,
                                    ),
                                  ),
                                  if (vModel.isNotEmpty)
                                    Text(
                                      vModel,
                                      style: TextStyle(fontSize: 12, color: Colors.grey[600]),
                                    ),
                                ],
                              ),
                            ),
                            if (isSelected)
                              const Icon(Icons.check_circle, color: Color(0xFFF59E0B))
                            else
                              const Icon(Icons.radio_button_unchecked, color: Colors.grey),
                          ],
                        ),
                      ),
                    );
                  }).toList(),
                  const SizedBox(height: 12),
                  SizedBox(
                    width: double.infinity,
                    child: ElevatedButton(
                      style: ElevatedButton.styleFrom(
                        backgroundColor: const Color(0xFF1E293B),
                        foregroundColor: Colors.white,
                        padding: const EdgeInsets.symmetric(vertical: 14),
                        shape: RoundedRectangleBorder(borderRadius: BorderRadius.circular(14)),
                      ),
                      onPressed: () async {
                        try {
                          await driver.selectActiveVehicle(selectedId);
                          if (ctx.mounted) Navigator.pop(ctx, true);
                        } catch (e) {
                          if (ctx.mounted) {
                            ScaffoldMessenger.of(ctx).showSnackBar(
                              SnackBar(content: Text(e.toString())),
                            );
                          }
                        }
                      },
                      child: const Text('Confirm & Go Online', style: TextStyle(fontWeight: FontWeight.bold, fontSize: 16)),
                    ),
                  ),
                ],
              ),
            );
          },
        );
      },
    );

    return result ?? false;
  }


  Future<void> _callPhone(String? phone) async {
    if (phone == null || phone.trim().isEmpty) {
      ScaffoldMessenger.of(context).showSnackBar(
        const SnackBar(content: Text('Phone number unavailable')),
      );
      return;
    }
    final uri = Uri(scheme: 'tel', path: phone.trim());
    try {
      if (await canLaunchUrl(uri)) {
        await launchUrl(uri);
      } else {
        if (mounted) {
          ScaffoldMessenger.of(context).showSnackBar(
            const SnackBar(content: Text('No phone app available')),
          );
        }
      }
    } catch (_) {
      if (mounted) {
        ScaffoldMessenger.of(context).showSnackBar(
          const SnackBar(content: Text('Failed to launch call')),
        );
      }
    }
  }

  Future<void> _messageCustomer(BuildContext context, int bookingId) async {
    final driverProvider = context.read<DriverProvider>();
    final ride = driverProvider.activeRide ?? driverProvider.pendingRequest;
    
    String customerName = 'Customer';
    if (ride != null && ride['customer'] != null && ride['customer']['name'] != null) {
      customerName = ride['customer']['name'];
    }

    Navigator.push(
      context,
      MaterialPageRoute(
        builder: (_) => RideChatScreen(
          bookingId: bookingId,
          otherParticipantName: customerName,
          isDriver: true,
        ),
      ),
    );
  }

  Future<void> _openNavigation(double lat, double lng) async {
    // Launch Google Maps driving directions via standard universal URL to prevent
    // Google Maps from attaching its own duplicate grey return chathead.
    // This ensures only Ziggo's custom branded floating widget remains visible.
    final mapUrl = Uri.parse("https://www.google.com/maps/dir/?api=1&destination=$lat,$lng&travelmode=driving");
    final geoUrl = Uri.parse("geo:$lat,$lng?q=$lat,$lng");

    try {
      if (await canLaunchUrl(mapUrl)) {
        await launchUrl(mapUrl, mode: LaunchMode.externalApplication);
      } else if (await canLaunchUrl(geoUrl)) {
        await launchUrl(geoUrl, mode: LaunchMode.externalApplication);
      } else {
        if (mounted) {
          ScaffoldMessenger.of(context).showSnackBar(
            const SnackBar(content: Text('Could not open navigation application')),
          );
        }
      }
    } catch (_) {
      try {
        if (await canLaunchUrl(geoUrl)) {
          await launchUrl(geoUrl, mode: LaunchMode.externalApplication);
        }
      } catch (e) {
        if (mounted) {
          ScaffoldMessenger.of(context).showSnackBar(
            const SnackBar(content: Text('Failed to launch navigation')),
          );
        }
      }
    }
  }

  @override
  Widget build(BuildContext context) {
    final driver = context.watch<DriverProvider>();

    if (driver.profile != null && !driver.isApproved && !driver.profileComplete) {
      return const DriverRegistrationScreen();
    }
    if (driver.profile != null && !driver.isApproved) {
      return _PendingApprovalScreen(
        profile: driver.profile!,
        onRefresh: () => driver.loadProfile(),
        onLogout: () => context.read<AuthProvider>().logout(),
      );
    }

    final ride = driver.activeRide;
    final passenger = driver.passengerLocation;
    final food = driver.activeFoodOrder;
    final market = driver.activeMarketOrder;
    final pending = driver.pendingRequest;
    final loc = driver.currentLocation ?? kColomboCenter;

    final cancelNotice = driver.rideCancelNotice;
    if (cancelNotice != null) {
      driver.clearRideCancelNotice();
      WidgetsBinding.instance.addPostFrameCallback((_) {
        if (mounted) _showRideCancelledNotice(cancelNotice);
      });
    }

    final reqErr = driver.requestErrorNotice;
    if (reqErr != null) {
      driver.clearRequestErrorNotice();
      WidgetsBinding.instance.addPostFrameCallback((_) {
        if (!mounted) return;
        ScaffoldMessenger.of(context).showSnackBar(
          SnackBar(
            content: Text(reqErr),
            backgroundColor: AppColors.warning,
            behavior: SnackBarBehavior.floating,
          ),
        );
      });
    }

    double? mapNavLat;
    double? mapNavLng;
    if (ride != null) {
      final rideStatus = ride['status'] as String?;
      final customerLat = (ride['pickup_lat'] as num).toDouble();
      final customerLng = (ride['pickup_lng'] as num).toDouble();
      final dropLat = (ride['drop_lat'] as num).toDouble();
      final dropLng = (ride['drop_lng'] as num).toDouble();
      mapNavLat = rideStatus == 'started' ? dropLat : customerLat;
      mapNavLng = rideStatus == 'started' ? dropLng : customerLng;
    } else if (food != null || market != null) {
      final order = food ?? market;
      if (order != null) {
        final status = (order['status'] ?? '').toString();
        final pickupLat = (order['pickup_lat'] as num?)?.toDouble();
        final pickupLng = (order['pickup_lng'] as num?)?.toDouble();
        final dropLat = (order['delivery_lat'] as num?)?.toDouble();
        final dropLng = (order['delivery_lng'] as num?)?.toDouble();
        final headingToCustomer = status == 'out_for_delivery';
        mapNavLat = headingToCustomer ? dropLat : pickupLat;
        mapNavLng = headingToCustomer ? dropLng : pickupLng;
      }
    }

    if (mapNavLat == null || mapNavLng == null) {
      _isNavigating = false;
    }

    if (ride == null) {
      _lastRideCameraKey = null;
      _rideOffRouteSince = null;
    } else {
      WidgetsBinding.instance.addPostFrameCallback((_) {
        if (mounted) _syncRideRoute(driver, ride);
      });
    }

    if (food == null && market == null) {
      _foodMarketRoutePointsCleaned();
    } else if (driver.currentLocation != null) {
      if (food != null) {
        WidgetsBinding.instance.addPostFrameCallback((_) {
          if (mounted) _updateFoodMarketRoute(driver.currentLocation!, food, false);
        });
      } else if (market != null) {
        WidgetsBinding.instance.addPostFrameCallback((_) {
          if (mounted) _updateFoodMarketRoute(driver.currentLocation!, market, true);
        });
      }
    }

    if (pending != null) {
      final rawId = pending['booking_id'] ?? pending['food_order_id'] ?? pending['market_order_id'] ?? 0;
      final currentId = rawId is int ? rawId : (int.tryParse(rawId.toString()) ?? 0);
      if (_lastPendingRequestId != currentId) {
        _lastPendingRequestId = currentId;
        _requestSheetCollapsed = false;
        _pendingPickupLatLng = null;
        _pendingPickupLabel = null;
        // Uber-style preview: the trip on the roads, worked out once per booking
        // by the server and shared by every driver shown the request.
        final previewId = pending['booking_id'];
        if (previewId is int && pending['is_food'] != true && pending['is_market'] != true) {
          driver.routes.preview(previewId).then((arrived) {
            if (arrived && mounted) setState(() {});
          });
        }
      }
    } else {
      _lastPendingRequestId = null;
      if (_pendingPickupLatLng != null) {
        WidgetsBinding.instance.addPostFrameCallback((_) {
          if (mounted) {
            setState(() {
              _pendingPickupLatLng = null;
              _pendingPickupLabel = null;
              _requestSheetCollapsed = false;
            });
          }
        });
      }
    }

    final surgePolygons = driver.surgeZones.map((z) {
      final coordsList = z['coordinates'] as List<dynamic>? ?? [];
      final points = coordsList.map((c) {
        final lat = (c['lat'] as num).toDouble();
        final lng = (c['lng'] as num).toDouble();
        return LatLng(lat, lng);
      }).toList();
      
      final colorHex = z['color'] as String?;
      Color fillColor = const Color(0x33DC3545);
      Color strokeColor = const Color(0x88DC3545);
      if (colorHex != null && colorHex.startsWith('#') && colorHex.length == 7) {
        try {
          final hexVal = int.parse(colorHex.substring(1), radix: 16);
          fillColor = Color((hexVal & 0xFFFFFF) | 0x33000000);
          strokeColor = Color((hexVal & 0xFFFFFF) | 0x88000000);
        } catch (e) {
          debugPrint("Error parsing surge zone color: $e");
        }
      }
      return ZiggoPolygon(points: points, fillColor: fillColor, strokeColor: strokeColor);
    }).toList();

    final rideRoute = ride == null ? const <LatLng>[] : _rideRoutePoints(driver, ride);
    // A ride request on the map: driver, pickup, stops and destination, with the
    // trip on the roads (server preview) and a dashed line to the pickup.
    final pendingDrop = _pendingPickupLatLng == null ? null : _pendingDrop(pending);
    final pendingTrip = pendingDrop == null
        ? const <LatLng>[]
        : (driver.routes[pending?['booking_id']]?.route?.points ?? const <LatLng>[]);
    final pendingStops = <LatLng>[
      if (pendingDrop != null)
        for (final s in (pending?['stops'] as List?) ?? const [])
          if (s is Map && s['lat'] is num && s['lng'] is num)
            LatLng((s['lat'] as num).toDouble(), (s['lng'] as num).toDouble()),
    ];

    return Scaffold(
      key: _scaffoldKey,
      backgroundColor: AppColors.background,
      drawer: _Drawer(
        onHistory: () {
          Navigator.pop(context);
          Navigator.push(
            context,
            MaterialPageRoute(builder: (_) => const DriverHistoryScreen()),
          );
        },
        onDocuments: () {
          Navigator.pop(context);
          Navigator.push(
            context,
            MaterialPageRoute(builder: (_) => const DriverDocumentsScreen()),
          );
        },
      ),
      body: Stack(
        children: [
          Positioned.fill(
            child: Opacity(
              opacity: 1.0,
              child: ZiggoMap(
                controller: _mapController,
                center: loc,
                zoom: 15,
                showMyLocation: true,
                darkMode: false,
                padding: _pendingPickupLatLng != null
                    ? const EdgeInsets.only(bottom: 350)
                    : (ride != null || food != null || market != null)
                        ? const EdgeInsets.only(bottom: 260)
                        : EdgeInsets.zero,
                polygons: surgePolygons,
                polylines: [
                  if (_foodMarketRoutePoints.isNotEmpty)
                    ZiggoPolyline(
                      points: _foodMarketRoutePoints,
                      strokeWidth: 10,
                      color: Colors.black,
                    ),
                  if (_pendingPickupLatLng != null && driver.currentLocation != null)
                    ZiggoPolyline(
                      points: [driver.currentLocation!, _pendingPickupLatLng!],
                      strokeWidth: 5,
                      color: AppColors.primaryDark,
                      dashed: true,
                    ),
                  if (pendingTrip.length >= 2)
                    ZiggoPolyline(
                      points: pendingTrip,
                      strokeWidth: 8,
                      color: AppColors.primaryDark,
                    ),
                  if (rideRoute.length >= 2)
                    ZiggoPolyline(
                      points: rideRoute,
                      strokeWidth: 10,
                      color: AppColors.primaryDark,
                    ),
                ],
                markers: [
                  if (driver.currentLocation != null)
                    pinMarker(
                      point: driver.currentLocation!,
                      icon: Icons.navigation_rounded,
                      color: Colors.black,
                      assetPath: 'assets/icons/heading_indicator.png',
                      rotation: _heading,
                      size: 32,
                    ),
                  if (_pendingPickupLatLng != null)
                    pinMarker(
                      point: _pendingPickupLatLng!,
                      icon: Icons.storefront_rounded,
                      color: AppColors.primary,
                      size: 30,
                      label: (_pendingPickupLabel == null || _pendingPickupLabel!.trim().isEmpty || _pendingPickupLabel == 'Pickup')
                          ? 'Pickup'
                          : 'Pickup | $_pendingPickupLabel',
                    ),
                  for (int i = 0; i < pendingStops.length; i++)
                    pinMarker(
                      point: pendingStops[i],
                      icon: Icons.location_on_rounded,
                      color: AppColors.warning,
                      size: 30,
                      label: 'Stop ${i + 1}',
                    ),
                  if (pendingDrop != null)
                    pinMarker(
                      point: pendingDrop,
                      icon: Icons.location_on_rounded,
                      color: AppColors.primaryDark,
                      size: 30,
                      label: 'Drop | ${pending?['drop_address'] ?? ''}',
                    ),
                  if (ride != null) ...[
                    pinMarker(
                      point: LatLng(
                        (ride['pickup_lat'] as num).toDouble(),
                        (ride['pickup_lng'] as num).toDouble(),
                      ),
                      icon: Icons.my_location_rounded,
                      color: AppColors.info,
                      size: 30,
                      label: 'Pickup | ${ride['pickup_address'] ?? ''}',
                    ),
                    if ((ride['stops'] as List?)?.isNotEmpty == true)
                      for (int i = 0; i < (ride['stops'] as List).length; i++)
                        pinMarker(
                          point: LatLng(
                            (ride['stops'][i]['lat'] as num).toDouble(),
                            (ride['stops'][i]['lng'] as num).toDouble(),
                          ),
                          icon: Icons.location_on_rounded,
                          color: AppColors.warning,
                          size: 30,
                          label: 'Stop ${i + 1} | ${ride['stops'][i]['address'] ?? ''}',
                        ),
                    pinMarker(
                      point: LatLng(
                        (ride['drop_lat'] as num).toDouble(),
                        (ride['drop_lng'] as num).toDouble(),
                      ),
                      icon: Icons.location_on_rounded,
                      color: AppColors.primaryDark,
                      size: 30,
                      label: 'Drop | ${ride['drop_address'] ?? ''}',
                    ),
                    // The customer chose to share where she or he is (Phase 2, feature 01).
                    if (passenger != null)
                      pinMarker(
                        point: passenger.point,
                        icon: Icons.emoji_people_rounded,
                        color: AppColors.success,
                        size: 30,
                        label: 'Customer | ${passenger.age}',
                      ),
                  ],
                  if (ride == null && food != null) ...[
                    if (food['pickup_lat'] != null && food['pickup_lng'] != null)
                      pinMarker(
                        point: LatLng(
                          (food['pickup_lat'] as num).toDouble(),
                          (food['pickup_lng'] as num).toDouble(),
                        ),
                        icon: Icons.restaurant_rounded,
                        color: AppColors.flash,
                        label: 'Shop | ${food['restaurant_name'] ?? 'Restaurant'}',
                      ),
                    if (food['delivery_lat'] != null &&
                        food['delivery_lng'] != null)
                      pinMarker(
                        point: LatLng(
                          (food['delivery_lat'] as num).toDouble(),
                          (food['delivery_lng'] as num).toDouble(),
                        ),
                        icon: Icons.location_on_rounded,
                        color: AppColors.error,
                        label: 'Drop | ${food['delivery_address'] ?? ''}',
                      ),
                  ],
                  if (ride == null && market != null) ...[
                    if (market['pickup_lat'] != null && market['pickup_lng'] != null)
                      pinMarker(
                        point: LatLng(
                          (market['pickup_lat'] as num).toDouble(),
                          (market['pickup_lng'] as num).toDouble(),
                        ),
                        icon: Icons.storefront_rounded,
                        color: AppColors.flash,
                        label: 'Shop | ${market['vendor_name'] ?? 'Vendor'}',
                      ),
                    if (market['delivery_lat'] != null &&
                        market['delivery_lng'] != null)
                      pinMarker(
                        point: LatLng(
                          (market['delivery_lat'] as num).toDouble(),
                          (market['delivery_lng'] as num).toDouble(),
                        ),
                        icon: Icons.location_on_rounded,
                        color: AppColors.error,
                        label: 'Drop | ${market['delivery_address'] ?? ''}',
                      ),
                  ],
                ],
              ),
            ),
          ),
          SafeArea(child: _buildTopBar(driver)),
          if (ride != null || food != null || market != null)
            Align(
              alignment: Alignment.bottomCenter,
              child: _buildBottomCard(driver, ride, food, market),
            ),
          if (pending != null)
            Align(
              alignment: Alignment.bottomCenter,
              child: _RideRequestSheet(
                request: pending,
                driverLocation: loc,
                onShowPickupOnMap: (pickup, routePoints, label) {
                  setState(() {
                    _pendingPickupLatLng = pickup;
                    _pendingPickupLabel = label;
                    _requestSheetCollapsed = false;
                  });
                  WidgetsBinding.instance.addPostFrameCallback((_) {
                    if (!mounted) return;
                    _fitPendingRequest(loc);
                  });
                },
                isCollapsed: _requestSheetCollapsed,
                onToggleCollapse: () {
                  setState(() {
                    _requestSheetCollapsed = !_requestSheetCollapsed;
                  });
                },
              ),
            )
          else if (ride == null && food == null && market == null)
            Align(
              alignment: Alignment.bottomCenter,
              child: _buildPickMeIdle(driver),
            ),
          // GPS / Geolocator button to center/find driver location
          Positioned(
            right: 14,
            bottom: (ride != null || food != null || market != null)
                ? (ride != null
                    ? (_activeRideExpanded ? 460.0 : 160.0)
                    : 300.0)
                : (pending != null
                    ? (_requestSheetCollapsed ? 110.0 : 400.0)
                    : (_incentivesExpanded ? 360.0 : 160.0)),
            child: GestureDetector(
              onTap: _centerOnDriver,
              child: Container(
                width: 50,
                height: 50,
                decoration: BoxDecoration(
                  color: Colors.white,
                  shape: BoxShape.circle,
                  boxShadow: [
                    BoxShadow(
                      color: Colors.black.withOpacity(0.12),
                      blurRadius: 10,
                      offset: const Offset(0, 4),
                    ),
                  ],
                ),
                child: const Icon(
                  Icons.my_location_rounded,
                  color: AppColors.primary,
                  size: 24,
                ),
              ),
            ),
          ),
          // BRD: speed display + mute toggle + incident-report quick action.
          // Only shown while on an active trip (mirrors the PickMe driving HUD).
          if (driver.isOnline && (ride != null || food != null || market != null))
            Positioned(
              right: 12,
              top: MediaQuery.of(context).padding.top + 12,
              child: _DriverHUD(
                speedKmh: _speedKmh,
                muted: _muted,
                onToggleMute: () => setState(() => _muted = !_muted),
                onReportIncident: _reportIncident,
                onOpenNavigation: (mapNavLat != null && mapNavLng != null)
                    ? () => _openNavigation(mapNavLat!, mapNavLng!)
                    : null,
              ),
            ),
        ],
      ),
    );
  }

  // ── PickMe-style driver home ─────────────────────────────────────────────

  Widget _buildTopBar(DriverProvider driver) {
    final auth = context.watch<AuthProvider>();
    final notifs = context.watch<NotificationsProvider>();
    final profile = driver.profile ?? const <String, dynamic>{};
    final name = auth.fullName ?? 'Driver';
    final initial = name.isNotEmpty ? name[0].toUpperCase() : 'D';
    final photoPath = profile['profile_photo']?.toString();
    final photoUrl = (photoPath != null && photoPath.isNotEmpty)
        ? (photoPath.startsWith('http')
            ? photoPath
            : '${ApiConfig.baseHost}$photoPath')
        : null;
    final earnings = (profile['today_earnings'] as num?)?.toDouble() ?? 0;

    return Padding(
      padding: const EdgeInsets.fromLTRB(14, 8, 14, 0),
      child: Stack(
        alignment: Alignment.center,
        children: [
          Row(
            children: [
              GestureDetector(
                onTap: () => _scaffoldKey.currentState?.openDrawer(),
                child: Container(
                  width: 48,
                  height: 48,
                  decoration: BoxDecoration(
                    shape: BoxShape.circle,
                    color: _kPanel,
                    border: Border.all(color: AppColors.divider, width: 2),
                    boxShadow: AppStyles.shadowSm,
                  ),
                  clipBehavior: Clip.antiAlias,
                  child: photoUrl != null
                      ? CircleAvatar(
                          radius: 22,
                          backgroundColor: AppColors.primaryLight,
                          backgroundImage: NetworkImage(photoUrl),
                          onBackgroundImageError: (exception, stackTrace) {
                            debugPrint('Error loading avatar: $exception');
                          },
                        )
                      : _avatarFallback(initial),
                ),
              ),
            ],
          ),
          Row(
            mainAxisSize: MainAxisSize.min,
            children: [
              GestureDetector(
                onTap: () => Navigator.push(
                  context,
                  MaterialPageRoute(builder: (_) => const DriverEarningsScreen()),
                ),
                child: Container(
                  padding: const EdgeInsets.symmetric(horizontal: 22, vertical: 7),
                  decoration: BoxDecoration(
                    color: _kPanel,
                    borderRadius: BorderRadius.circular(100),
                    boxShadow: AppStyles.shadowSm,
                  ),
                  child: Column(
                    mainAxisSize: MainAxisSize.min,
                    children: [
                      Row(
                        mainAxisSize: MainAxisSize.min,
                        crossAxisAlignment: CrossAxisAlignment.baseline,
                        textBaseline: TextBaseline.alphabetic,
                        children: [
                          const Text(
                            'LKR ',
                            style: TextStyle(
                              color: AppColors.textSecondary,
                              fontWeight: FontWeight.w800,
                              fontSize: 13,
                            ),
                          ),
                          Text(
                            formatAmount(earnings, 2),
                            style: const TextStyle(
                              color: AppColors.textPrimary,
                              fontWeight: FontWeight.w900,
                              fontSize: 17,
                            ),
                          ),
                        ],
                      ),
                      const SizedBox(height: 1),
                      Row(
                        mainAxisSize: MainAxisSize.min,
                        children: const [
                          Icon(Icons.savings_rounded, color: AppColors.primary, size: 12),
                          SizedBox(width: 4),
                          Text(
                            'Earnings',
                            style: TextStyle(
                              color: AppColors.textSecondary,
                              fontWeight: FontWeight.w700,
                              fontSize: 11,
                            ),
                          ),
                        ],
                      ),
                    ],
                  ),
                ),
              ),
              const SizedBox(width: 8),
              GestureDetector(
                onTap: () => Navigator.push(
                  context,
                  MaterialPageRoute(
                      builder: (_) => const DriverNotificationsScreen()),
                ),
                child: Stack(
                  clipBehavior: Clip.none,
                  children: [
                    Container(
                      width: 48,
                      height: 48,
                      alignment: Alignment.center,
                      decoration: BoxDecoration(
                        shape: BoxShape.circle,
                        color: _kPanel,
                        boxShadow: AppStyles.shadowSm,
                      ),
                      child: Icon(
                        notifs.unreadCount > 0
                            ? Icons.notifications_active_rounded
                            : Icons.notifications_outlined,
                        color: notifs.unreadCount > 0
                            ? AppColors.primary
                            : AppColors.textSecondary,
                        size: 24,
                      ),
                    ),
                    if (notifs.unreadCount > 0)
                      Positioned(
                        right: 0,
                        top: 0,
                        child: Container(
                          padding: const EdgeInsets.all(4),
                          decoration: const BoxDecoration(
                            color: AppColors.error,
                            shape: BoxShape.circle,
                          ),
                          constraints: const BoxConstraints(
                            minWidth: 18,
                            minHeight: 18,
                          ),
                          child: Text(
                            '${notifs.unreadCount > 99 ? '99+' : notifs.unreadCount}',
                            style: const TextStyle(
                              color: Colors.white,
                              fontSize: 10,
                              fontWeight: FontWeight.w900,
                            ),
                            textAlign: TextAlign.center,
                          ),
                        ),
                      ),
                  ],
                ),
              ),
              const SizedBox(width: 8),
              GestureDetector(
                onTap: auth.isSwitchingRole ? null : () => context.read<AuthProvider>().toggleCustomerMode(),
                child: Container(
                  width: 48,
                  height: 48,
                  alignment: Alignment.center,
                  decoration: BoxDecoration(
                    shape: BoxShape.circle,
                    color: _kPanel,
                    boxShadow: AppStyles.shadowSm,
                  ),
                  child: auth.isSwitchingRole
                      ? const SizedBox(
                          width: 20,
                          height: 20,
                          child: CircularProgressIndicator(
                            strokeWidth: 2,
                            color: AppColors.primary,
                          ),
                        )
                      : const Icon(
                          Icons.swap_horiz_rounded,
                          color: AppColors.textSecondary,
                          size: 24,
                        ),
                ),
              ),
            ],
          ),
        ],
      ),
    );
  }

  Widget _avatarFallback(String initial) {
    return Center(
      child: Text(
        initial,
        style: const TextStyle(
          color: AppColors.primary,
          fontWeight: FontWeight.w900,
          fontSize: 20,
        ),
      ),
    );
  }

  Widget _buildPickMeIdle(DriverProvider driver) {
    final profile = driver.profile;
    final isCurrentlyPeak = profile?['is_currently_peak'] == true;
    final peakExtraAmount = (profile?['peak_extra_amount'] as num?)?.toDouble() ?? 0.0;

    return Column(
      mainAxisSize: MainAxisSize.min,
      children: [
        if (isCurrentlyPeak && peakExtraAmount > 0) ...[
          Container(
            margin: const EdgeInsets.symmetric(horizontal: 18),
            padding: const EdgeInsets.symmetric(horizontal: 16, vertical: 12),
            decoration: BoxDecoration(
              gradient: const LinearGradient(
                colors: [Color(0xFFFF8C00), Color(0xFFFF4500)],
                begin: Alignment.topLeft,
                end: Alignment.bottomRight,
              ),
              borderRadius: BorderRadius.circular(16),
              boxShadow: [
                BoxShadow(
                  color: const Color(0xFFFF4500).withOpacity(0.35),
                  blurRadius: 12,
                  offset: const Offset(0, 4),
                ),
              ],
            ),
            child: Row(
              children: [
                const Icon(Icons.bolt_rounded, color: Colors.white, size: 28),
                const SizedBox(width: 12),
                Expanded(
                  child: Column(
                    crossAxisAlignment: CrossAxisAlignment.start,
                    children: [
                      const Text(
                        'Peak Hour Active!',
                        style: TextStyle(
                          color: Colors.white,
                          fontWeight: FontWeight.w900,
                          fontSize: 15,
                        ),
                      ),
                      Text(
                        'Earn an extra Rs. ${formatAmount(peakExtraAmount, 2)} per ride',
                        style: const TextStyle(
                          color: Colors.white70,
                          fontWeight: FontWeight.w700,
                          fontSize: 12,
                        ),
                      ),
                    ],
                  ),
                ),
              ],
            ),
          ),
          const SizedBox(height: 16),
        ],
        _statusPill(driver),
        const SizedBox(height: 16),
        _incentivesPanel(driver),
      ],
    );
  }

  /// Floating availability toggle — a sliding switch. The power knob sits on
  /// the left (dark) when offline and slides right (green) when online. Tapping
  /// anywhere on the pill flips the state.
  Widget _statusPill(DriverProvider driver) {
    final online = driver.isOnline;
    const dur = Duration(milliseconds: 260);
    const curve = Curves.easeOut;

    return GestureDetector(
      onTap: () {
        HapticFeedback.mediumImpact();
        _handleToggleOnline(!online);
      },
      child: AnimatedContainer(
        duration: dur,
        curve: curve,
        width: 208,
        height: 60,
        padding: const EdgeInsets.all(8),
        decoration: BoxDecoration(
          color: online ? AppColors.success : _kPanel,
          borderRadius: BorderRadius.circular(100),
          boxShadow: online
              ? [
                  BoxShadow(
                    color: AppColors.success.withOpacity(0.45),
                    blurRadius: 22,
                    offset: const Offset(0, 8),
                  ),
                ]
              : AppStyles.shadowLg,
        ),
        child: Stack(
          children: [
            // Label — sits opposite the knob.
            AnimatedAlign(
              duration: dur,
              curve: curve,
              alignment:
                  online ? Alignment.centerLeft : Alignment.centerRight,
              child: Padding(
                padding: const EdgeInsets.symmetric(horizontal: 18),
                child: Text(
                  online ? 'Online' : 'Go online',
                  style: TextStyle(
                    color: online ? Colors.white : AppColors.primary,
                    fontWeight: FontWeight.w900,
                    fontSize: 17,
                  ),
                ),
              ),
            ),
            // Sliding knob.
            AnimatedAlign(
              duration: dur,
              curve: curve,
              alignment:
                  online ? Alignment.centerRight : Alignment.centerLeft,
              child: Container(
                width: 44,
                height: 44,
                alignment: Alignment.center,
                decoration: const BoxDecoration(
                  color: Colors.white,
                  shape: BoxShape.circle,
                ),
                child: Icon(
                  Icons.power_settings_new_rounded,
                  color: online ? AppColors.success : AppColors.primary,
                  size: 24,
                ),
              ),
            ),
          ],
        ),
      ),
    );
  }

  String _getRemainingText(int limitDays) {
    if (limitDays <= 1) {
      final hoursLeft = 24 - DateTime.now().hour;
      return "$hoursLeft hours left";
    } else {
      return "$limitDays days left";
    }
  }

  Widget _incentivesPanel(DriverProvider driver) {
    final todayRides = (driver.profile?['today_rides'] as num?)?.toInt() ?? 0;
    final incentives = driver.incentives;
    final expanded = _incentivesExpanded;

    final hasIncentives = incentives.isNotEmpty;
    final activeInc = hasIncentives ? incentives[_activeIncentiveIndex] : null;
    final mainTitle = activeInc != null ? (activeInc['title'] ?? 'Incentives') : 'Driver Incentives';
    final mainRemaining = activeInc != null
        ? _getRemainingText((activeInc['limit_days'] as num?)?.toInt() ?? 1)
        : '';

    return Container(
      width: double.infinity,
      decoration: const BoxDecoration(
        color: _kPanel,
        borderRadius: BorderRadius.vertical(top: Radius.circular(28)),
      ),
      child: SafeArea(
        top: false,
        child: Padding(
          padding: const EdgeInsets.fromLTRB(18, 6, 18, 16),
          child: Column(
            mainAxisSize: MainAxisSize.min,
            crossAxisAlignment: CrossAxisAlignment.start,
            children: [
              // Drag handle — tap or swipe to collapse/expand the panel.
              GestureDetector(
                behavior: HitTestBehavior.opaque,
                onTap: () =>
                    setState(() => _incentivesExpanded = !_incentivesExpanded),
                onVerticalDragEnd: (d) {
                  final v = d.primaryVelocity ?? 0;
                  if (v > 80 && _incentivesExpanded) {
                    setState(() => _incentivesExpanded = false);
                  } else if (v < -80 && !_incentivesExpanded) {
                    setState(() => _incentivesExpanded = true);
                  }
                },
                child: Padding(
                  padding: const EdgeInsets.symmetric(vertical: 8),
                  child: Center(
                    child: Container(
                      width: 44,
                      height: 5,
                      decoration: BoxDecoration(
                        color: AppColors.divider,
                        borderRadius: BorderRadius.circular(10),
                      ),
                    ),
                  ),
                ),
              ),
              const SizedBox(height: 8),
              Row(
                children: [
                  Text(
                    mainTitle,
                    style: const TextStyle(
                      color: AppColors.textPrimary,
                      fontWeight: FontWeight.w900,
                      fontSize: 15,
                    ),
                  ),
                  const Spacer(),
                  if (mainRemaining.isNotEmpty) ...[
                    const Icon(Icons.access_time_rounded, color: AppColors.primary, size: 15),
                    const SizedBox(width: 5),
                    Text(
                      mainRemaining,
                      style: const TextStyle(
                        color: AppColors.textSecondary,
                        fontWeight: FontWeight.w700,
                        fontSize: 12,
                      ),
                    ),
                    const SizedBox(width: 8),
                  ],
                  Icon(
                    expanded
                        ? Icons.keyboard_arrow_down_rounded
                        : Icons.keyboard_arrow_up_rounded,
                    color: AppColors.textTertiary,
                    size: 20,
                  ),
                ],
              ),
              AnimatedSize(
                duration: const Duration(milliseconds: 220),
                curve: Curves.easeOut,
                alignment: Alignment.topCenter,
                child: expanded
                    ? Column(
                        crossAxisAlignment: CrossAxisAlignment.start,
                        children: [
                          const SizedBox(height: 12),
                          if (!hasIncentives)
                            Container(
                              width: double.infinity,
                              padding: const EdgeInsets.fromLTRB(14, 14, 14, 16),
                              decoration: BoxDecoration(
                                color: AppColors.surfaceMuted,
                                borderRadius: BorderRadius.circular(16),
                              ),
                              child: const Text(
                                'No active incentive milestones at the moment. Keep driving!',
                                style: TextStyle(
                                  color: AppColors.textSecondary,
                                  fontWeight: FontWeight.w700,
                                  fontSize: 13,
                                  height: 1.3,
                                ),
                              ),
                            )
                          else ...[
                            SizedBox(
                              height: 145,
                              child: PageView.builder(
                                controller: _incentivePageController,
                                itemCount: incentives.length,
                                onPageChanged: (index) {
                                  setState(() {
                                    _activeIncentiveIndex = index;
                                  });
                                },
                                itemBuilder: (context, index) {
                                  final inc = incentives[index];
                                  final activeIndex = index + 1;
                                  final activeTrips = (inc['trips_required'] as num).toInt();
                                  final activeReward = (inc['reward_amount'] as num).toDouble();
                                  final previousTrips = 0;
                                  final ridesCompleted = (inc['rides_completed'] as num?)?.toInt() ?? todayRides;

                                  return Container(
                                    width: double.infinity,
                                    decoration: BoxDecoration(
                                      color: AppColors.surfaceMuted,
                                      borderRadius: BorderRadius.horizontal(
                                        left: Radius.circular(index == 0 ? 20 : 0),
                                        right: Radius.circular(index == incentives.length - 1 ? 20 : 0),
                                      ),
                                    ),
                                    child: Column(
                                      crossAxisAlignment: CrossAxisAlignment.start,
                                      children: [
                                        Padding(
                                          padding: const EdgeInsets.fromLTRB(16, 16, 16, 0),
                                          child: Text(
                                            '$activeIndex. Complete $activeTrips trips to earn an additional LKR ${activeReward.toStringAsFixed(0).replaceAllMapped(RegExp(r'(\d{1,3})(?=(\d{3})+(?!\d))'), (Match m) => '${m[1]},')}.',
                                            style: const TextStyle(
                                              color: AppColors.textPrimary,
                                              fontWeight: FontWeight.w900,
                                              fontSize: 14,
                                              height: 1.3,
                                            ),
                                          ),
                                        ),
                                        const Spacer(),
                                        _segmentProgress(
                                          index: index,
                                          totalSegments: incentives.length,
                                          ridesCompleted: ridesCompleted,
                                          startTrips: previousTrips,
                                          endTrips: activeTrips,
                                        ),
                                        const SizedBox(height: 16),
                                      ],
                                    ),
                                  );
                                },
                              ),
                            ),
                          ],
                          if (driver.isOnline) ...[
                            const SizedBox(height: 18),
                            const Text(
                               'Shortcuts',
                              style: TextStyle(
                                color: AppColors.textPrimary,
                                fontWeight: FontWeight.w900,
                                fontSize: 14,
                              ),
                            ),
                            const SizedBox(height: 10),
                            _shortcutButton(
                              icon: Icons.insights_rounded,
                              label: 'My performance',
                              onTap: () => Navigator.push(
                                context,
                                MaterialPageRoute(
                                    builder: (_) => const DriverHistoryScreen()),
                              ),
                            ),
                          ],
                        ],
                      )
                    : const SizedBox(width: double.infinity),
              ),
            ],
          ),
        ),
      ),
    );
  }

  Widget _segmentProgress({
    required int index,
    required int totalSegments,
    required int ridesCompleted,
    required int startTrips,
    required int endTrips,
  }) {
    // Calculate progress fraction for this segment
    double fraction = 0.0;
    if (ridesCompleted >= endTrips) {
      fraction = 1.0;
    } else if (ridesCompleted > startTrips) {
      fraction = (ridesCompleted - startTrips) / (endTrips - startTrips);
    }
    fraction = fraction.clamp(0.0, 1.0);

    return LayoutBuilder(
      builder: (context, constraints) {
        final width = constraints.maxWidth;
        return Column(
          children: [
            Stack(
              clipBehavior: Clip.none,
              children: [
                // 1. Track Background
                Container(
                  height: 24,
                  decoration: BoxDecoration(
                    color: const Color(0xFFD1D5DB),
                    borderRadius: BorderRadius.circular(12),
                    border: Border.all(color: const Color(0xFF4B5563), width: 1.5),
                  ),
                ),
                // 2. Orange Filled Progress
                if (fraction > 0)
                  Container(
                    height: 24,
                    width: width * fraction,
                    decoration: BoxDecoration(
                      color: AppColors.primaryLight,
                      borderRadius: BorderRadius.horizontal(
                        left: const Radius.circular(12),
                        right: Radius.circular(fraction >= 1.0 ? 12 : 0),
                      ),
                      border: Border(
                        top: const BorderSide(color: Color(0xFF4B5563), width: 1.5),
                        bottom: const BorderSide(color: Color(0xFF4B5563), width: 1.5),
                        left: const BorderSide(color: Color(0xFF4B5563), width: 1.5),
                        right: fraction >= 1.0
                            ? const BorderSide(color: Color(0xFF4B5563), width: 1.5)
                            : BorderSide.none,
                      ),
                    ),
                  ),
                // 3. Centered progress text inside the bar segment
                Positioned.fill(
                  child: Center(
                    child: Text(
                      '$ridesCompleted/$endTrips',
                      style: const TextStyle(
                        color: Colors.white,
                        fontWeight: FontWeight.w900,
                        fontSize: 12,
                        shadows: [
                          Shadow(
                            color: Colors.black54,
                            offset: Offset(0, 1),
                            blurRadius: 2,
                          ),
                        ],
                      ),
                    ),
                  ),
                ),
                // 4. Milestone Markers (concentric circles on the track)
                // Left marker
                Positioned(
                  left: -6,
                  top: 0,
                  child: Container(
                    width: 24,
                    height: 24,
                    decoration: BoxDecoration(
                      color: ridesCompleted > 0 ? AppColors.primaryLight : Colors.white,
                      shape: BoxShape.circle,
                      border: Border.all(
                        color: ridesCompleted > 0 ? AppColors.primaryLight : const Color(0xFF4B5563), 
                        width: 2
                      ),
                    ),
                    alignment: Alignment.center,
                    child: Container(
                      width: 10,
                      height: 10,
                      decoration: const BoxDecoration(
                        color: Colors.white,
                        shape: BoxShape.circle,
                      ),
                    ),
                  ),
                ),
                // Right marker
                Positioned(
                  right: -6,
                  top: 0,
                  child: Container(
                    width: 24,
                    height: 24,
                    decoration: BoxDecoration(
                      color: ridesCompleted >= endTrips ? AppColors.primaryLight : Colors.white,
                      shape: BoxShape.circle,
                      border: Border.all(
                        color: ridesCompleted >= endTrips ? AppColors.primaryLight : const Color(0xFF4B5563), 
                        width: 2
                      ),
                    ),
                    alignment: Alignment.center,
                    child: Container(
                      width: 10,
                      height: 10,
                      decoration: const BoxDecoration(
                        color: Colors.white,
                        shape: BoxShape.circle,
                      ),
                    ),
                  ),
                ),
              ],
            ),
            const SizedBox(height: 6),
            // 5. Milestone labels below the circles
            SizedBox(
              height: 20,
              child: Stack(
                clipBehavior: Clip.none,
                children: [
                  Positioned(
                    left: 0,
                    child: Text(
                      '0',
                      style: const TextStyle(
                        color: Color(0xFF6B7280),
                        fontWeight: FontWeight.w800,
                        fontSize: 10,
                      ),
                    ),
                  ),
                  Positioned(
                    right: 0,
                    child: Text(
                      '$endTrips',
                      style: const TextStyle(
                        color: Color(0xFF6B7280),
                        fontWeight: FontWeight.w800,
                        fontSize: 10,
                      ),
                    ),
                  ),
                ],
              ),
            ),
          ],
        );
      },
    );
  }

  Widget _shortcutButton({
    required IconData icon,
    required String label,
    required VoidCallback onTap,
  }) {
    return GestureDetector(
      onTap: onTap,
      child: Container(
        padding: const EdgeInsets.symmetric(horizontal: 16, vertical: 16),
        decoration: BoxDecoration(
          borderRadius: BorderRadius.circular(14),
          border: Border.all(color: AppColors.divider),
        ),
        child: Row(
          children: [
            Icon(icon, color: AppColors.primary, size: 20),
            const SizedBox(width: 12),
            Expanded(
              child: Center(
                child: Text(
                  label,
                  style: const TextStyle(
                    color: AppColors.textPrimary,
                    fontWeight: FontWeight.w800,
                    fontSize: 14,
                  ),
                ),
              ),
            ),
            const Icon(Icons.chevron_right_rounded,
                color: AppColors.textTertiary, size: 22),
          ],
        ),
      ),
    );
  }

  Widget _buildBottomCard(
    DriverProvider driver,
    Map<String, dynamic>? ride,
    Map<String, dynamic>? food,
    Map<String, dynamic>? market,
  ) {
    return Container(
      width: double.infinity,
      decoration: BoxDecoration(
        color: Colors.white,
        borderRadius: const BorderRadius.vertical(top: Radius.circular(32)),
        boxShadow: AppStyles.shadowLg,
      ),
      child: SafeArea(
        top: false,
        child: Padding(
          padding: const EdgeInsets.fromLTRB(20, 14, 20, 18),
          child: Column(
            mainAxisSize: MainAxisSize.min,
            children: [
              GestureDetector(
                behavior: HitTestBehavior.opaque,
                onTap: () {
                  if (ride != null) {
                    setState(() => _activeRideExpanded = !_activeRideExpanded);
                  }
                },
                onVerticalDragEnd: (d) {
                  if (ride != null) {
                    final v = d.primaryVelocity ?? 0;
                    if (v > 80 && _activeRideExpanded) {
                      setState(() => _activeRideExpanded = false);
                    } else if (v < -80 && !_activeRideExpanded) {
                      setState(() => _activeRideExpanded = true);
                    }
                  }
                },
                child: Padding(
                  padding: const EdgeInsets.symmetric(vertical: 8),
                  child: Center(
                    child: Container(
                      width: 44,
                      height: 5,
                      decoration: BoxDecoration(
                        color: AppColors.divider,
                        borderRadius: BorderRadius.circular(10),
                      ),
                    ),
                  ),
                ),
              ),
              const SizedBox(height: 16),
              if (ride != null)
                _activeRideView(driver, ride)
              else if (food != null)
                _activeFoodOrderView(driver, food, isMarket: false)
              else if (market != null)
                _activeFoodOrderView(driver, market, isMarket: true)
              else
                _idleView(driver),
            ],
          ),
        ),
      ),
    );
  }

  Widget _idleView(DriverProvider driver) {
    return Column(
      crossAxisAlignment: CrossAxisAlignment.start,
      children: [
        Text(
          driver.isOnline ? "You're online" : 'Ready to earn?',
          style: const TextStyle(fontSize: 22, fontWeight: FontWeight.w900, letterSpacing: -0.4),
        ),
        const SizedBox(height: 4),
        Text(
          driver.isOnline
              ? 'New ride requests will appear automatically'
              : 'Go online to start receiving ride requests',
          style: const TextStyle(
            color: AppColors.textSecondary,
            fontSize: 13,
            fontWeight: FontWeight.w600,
          ),
        ),
        const SizedBox(height: 18),
        // Stats card
        Container(
          padding: const EdgeInsets.all(16),
          decoration: BoxDecoration(
            gradient: AppColors.primaryGradient,
            borderRadius: BorderRadius.circular(20),
            boxShadow: [
              BoxShadow(
                color: AppColors.primary.withOpacity(0.28),
                blurRadius: 18,
                offset: const Offset(0, 10),
              ),
            ],
          ),
          child: Row(
            children: [
              Expanded(
                child: _statBlock(
                  'Today',
                  'Rs.${formatAmount(driver.profile?['today_earnings'], 2)}',
                  Colors.white,
                  Icons.payments_rounded,
                ),
              ),
              Container(width: 1, height: 36, color: Colors.white24),
              Expanded(
                child: _statBlock(
                  'Rides',
                  (driver.profile?['today_rides'] ?? 0).toString(),
                  Colors.white,
                  Icons.directions_car_rounded,
                ),
              ),
              Container(width: 1, height: 36, color: Colors.white24),
              Expanded(
                child: _statBlock(
                  'Rating',
                  (driver.profile?['rating'] ?? 0).toString(),
                  AppColors.accent,
                  Icons.star_rounded,
                ),
              ),
            ],
          ),
        ),
        const SizedBox(height: 16),
        PrimaryButton(
          label: driver.isOnline ? 'GO OFFLINE' : 'GO ONLINE',
          icon: driver.isOnline ? Icons.pause_rounded : Icons.bolt_rounded,
          gold: !driver.isOnline,
          onPressed: () => _handleToggleOnline(!driver.isOnline),
        ),
      ],
    );
  }

  Widget _activeRideView(DriverProvider driver, Map<String, dynamic> ride) {
    final status = ride['status'] as String?;
    final customerLat = (ride['pickup_lat'] as num).toDouble();
    final customerLng = (ride['pickup_lng'] as num).toDouble();
    final dropLat = (ride['drop_lat'] as num).toDouble();
    final dropLng = (ride['drop_lng'] as num).toDouble();
    final customerName = (ride['customer_name'] ?? 'Customer').toString();
    final customerPhone = (ride['customer_phone'] ?? '').toString();
    final note = ride['parcel_instructions'] as String?;
    final secondaryPhone = ride['receiver_phone'] as String?;

    final stops = (ride['stops'] as List? ?? []);
    Map<String, dynamic>? activeStop;
    bool isWaitingAtStop = false;
    if (status == 'started' && stops.isNotEmpty) {
      for (final s in stops) {
        if (s is Map && s['departed_at'] == null) {
          activeStop = Map<String, dynamic>.from(s);
          isWaitingAtStop = activeStop['arrived_at'] != null;
          break;
        }
      }
    }

    String nextAction = 'COMPLETE';
    String nextStatus = 'completed';
    Color actionColor = AppColors.success;
    IconData actionIcon = Icons.check_rounded;
    switch (status) {
      case 'accepted':
        nextAction = "I'VE ARRIVED";
        nextStatus = 'arrived';
        actionColor = AppColors.flash;
        actionIcon = Icons.location_on_rounded;
        break;
      case 'arrived':
        nextAction = 'START TRIP';
        nextStatus = 'started';
        actionColor = AppColors.primary;
        actionIcon = Icons.play_arrow_rounded;
        break;
      case 'started':
        if (activeStop != null) {
          if (!isWaitingAtStop) {
            nextAction = "ARRIVED AT STOP ${activeStop['order_index']}";
            nextStatus = 'stop_arrive';
            actionColor = const Color(0xFFF59E0B);
            actionIcon = Icons.pin_drop_rounded;
          } else {
            nextAction = "DEPART STOP ${activeStop['order_index']}";
            nextStatus = 'stop_depart';
            actionColor = AppColors.primary;
            actionIcon = Icons.navigation_rounded;
          }
        } else {
          nextAction = 'COMPLETE TRIP';
          nextStatus = 'completed';
          actionColor = AppColors.success;
          actionIcon = Icons.check_rounded;
        }
        break;
    }

    final expanded = _activeRideExpanded;

    return Column(
      crossAxisAlignment: CrossAxisAlignment.start,
      children: [
        if (driver.queuedRide != null) ...[
          Container(
            margin: const EdgeInsets.only(bottom: 12),
            padding: const EdgeInsets.symmetric(horizontal: 14, vertical: 10),
            decoration: BoxDecoration(
              gradient: LinearGradient(
                colors: [
                  AppColors.primary.withOpacity(0.12),
                  AppColors.primary.withOpacity(0.04),
                ],
              ),
              borderRadius: BorderRadius.circular(14),
              border: Border.all(color: AppColors.primary.withOpacity(0.3)),
            ),
            child: Row(
              children: [
                Container(
                  padding: const EdgeInsets.all(6),
                  decoration: BoxDecoration(
                    color: AppColors.primary,
                    borderRadius: BorderRadius.circular(8),
                  ),
                  child: const Icon(Icons.electric_bolt_rounded, color: Colors.white, size: 14),
                ),
                const SizedBox(width: 10),
                Expanded(
                  child: Column(
                    crossAxisAlignment: CrossAxisAlignment.start,
                    children: [
                      const Text(
                        'NEXT RIDE QUEUED',
                        style: TextStyle(
                          color: AppColors.primary,
                          fontWeight: FontWeight.w900,
                          fontSize: 10,
                          letterSpacing: 1.0,
                        ),
                      ),
                      Text(
                        '${driver.queuedRide!['customer_name'] ?? 'Customer'} • Pickup: ${driver.queuedRide!['pickup_address'] ?? 'Nearby'}',
                        maxLines: 1,
                        overflow: TextOverflow.ellipsis,
                        style: const TextStyle(
                          color: AppColors.textPrimary,
                          fontWeight: FontWeight.w700,
                          fontSize: 12,
                        ),
                      ),
                    ],
                  ),
                ),
                const SizedBox(width: 6),
                Text(
                  'Rs.${formatAmount(driver.queuedRide!['final_amount'])}',
                  style: const TextStyle(
                    color: AppColors.primary,
                    fontWeight: FontWeight.w900,
                    fontSize: 14,
                  ),
                ),
              ],
            ),
          ),
        ],
        if (expanded) ...[
          Row(
            children: [
              Container(
                padding: const EdgeInsets.symmetric(horizontal: 10, vertical: 4),
                decoration: BoxDecoration(
                  color: AppColors.primary.withOpacity(0.18),
                  borderRadius: BorderRadius.circular(100),
                ),
                child: Row(
                  mainAxisSize: MainAxisSize.min,
                  children: [
                    if (ride['is_flash'] == true) ...[
                      const Icon(Icons.inventory_2_rounded,
                          color: AppColors.textPrimary, size: 12),
                      const SizedBox(width: 4),
                    ],
                    Text(
                      ride['is_flash'] == true
                          ? 'PARCEL • ${(status ?? '').toUpperCase()}'
                          : (status ?? '').toUpperCase(),
                      style: const TextStyle(
                        color: AppColors.textPrimary,
                        fontWeight: FontWeight.w900,
                        fontSize: 10,
                        letterSpacing: 1.4,
                      ),
                    ),
                  ],
                ),
              ),
              const Spacer(),
              Text(
                'Rs.${formatAmount(ride['final_amount'])}',
                style: const TextStyle(
                  fontWeight: FontWeight.w900,
                  fontSize: 18,
                ),
              ),
            ],
          ),
          if (ride['is_flash'] == true) ...[
            const SizedBox(height: 10),
            _parcelInfoBanner(ride),
          ],
          const SizedBox(height: 14),
          Container(
            padding: const EdgeInsets.symmetric(horizontal: 14, vertical: 10),
            decoration: BoxDecoration(
              color: AppColors.surfaceMuted,
              borderRadius: BorderRadius.circular(16),
            ),
            child: Row(
              children: [
                CircleAvatar(
                  backgroundColor: AppColors.primary.withOpacity(0.12),
                  radius: 18,
                  child: Text(
                    customerName.isNotEmpty ? customerName[0].toUpperCase() : 'C',
                    style: const TextStyle(
                      color: AppColors.primary,
                      fontWeight: FontWeight.w900,
                      fontSize: 14,
                    ),
                  ),
                ),
                const SizedBox(width: 10),
                Expanded(
                  child: Column(
                    crossAxisAlignment: CrossAxisAlignment.start,
                    children: [
                      Text(
                        customerName,
                        style: const TextStyle(
                          fontWeight: FontWeight.w900,
                          fontSize: 14,
                        ),
                      ),
                      const SizedBox(height: 2),
                      Text(
                        customerPhone.isNotEmpty ? customerPhone : 'No phone number',
                        style: const TextStyle(
                          color: AppColors.textSecondary,
                          fontSize: 11,
                          fontWeight: FontWeight.w600,
                        ),
                      ),
                      if (secondaryPhone != null && secondaryPhone.isNotEmpty) ...[
                        const SizedBox(height: 4),
                        Text(
                          'Secondary: $secondaryPhone',
                          style: const TextStyle(
                            color: AppColors.textSecondary,
                            fontSize: 11,
                            fontWeight: FontWeight.w700,
                          ),
                        ),
                      ],
                    ],
                  ),
                ),
                Row(
                  mainAxisSize: MainAxisSize.min,
                  children: [
                    if (customerPhone.isNotEmpty)
                      IconButton(
                        padding: EdgeInsets.zero,
                        constraints: const BoxConstraints(),
                        icon: const Icon(Icons.phone_rounded, color: AppColors.success, size: 22),
                        onPressed: () => _callPhone(customerPhone),
                      ),
                    if (customerPhone.isNotEmpty)
                      const SizedBox(width: 12),
                    if (customerPhone.isNotEmpty && ride['id'] != null)
                      IconButton(
                        padding: EdgeInsets.zero,
                        constraints: const BoxConstraints(),
                        icon: const Icon(Icons.chat_bubble_rounded, color: AppColors.primary, size: 22),
                        onPressed: () => _messageCustomer(context, ride['id'] as int),
                      ),
                    if (customerPhone.isNotEmpty && secondaryPhone != null && secondaryPhone.isNotEmpty)
                      const SizedBox(width: 12),
                    if (secondaryPhone != null && secondaryPhone.isNotEmpty)
                      IconButton(
                        padding: EdgeInsets.zero,
                        constraints: const BoxConstraints(),
                        icon: const Icon(Icons.phone_iphone_rounded, color: AppColors.primary, size: 22),
                        onPressed: () => _callPhone(secondaryPhone),
                      ),
                  ],
                ),
              ],
            ),
          ),
          if (note != null && note.isNotEmpty) ...[
            const SizedBox(height: 10),
            Container(
              width: double.infinity,
              padding: const EdgeInsets.all(12),
              decoration: BoxDecoration(
                color: Colors.amber.withOpacity(0.08),
                border: Border.all(color: Colors.amber.withOpacity(0.3)),
                borderRadius: BorderRadius.circular(16),
              ),
              child: Row(
                crossAxisAlignment: CrossAxisAlignment.start,
                children: [
                  const Icon(Icons.edit_note_rounded, color: Colors.amber, size: 20),
                  const SizedBox(width: 8),
                  Expanded(
                    child: Column(
                      crossAxisAlignment: CrossAxisAlignment.start,
                      children: [
                        const Text(
                          'Note from Customer',
                          style: TextStyle(fontWeight: FontWeight.w900, fontSize: 12, color: Colors.amber),
                        ),
                        const SizedBox(height: 4),
                        Text(
                          note,
                          style: const TextStyle(fontSize: 12, color: AppColors.textPrimary, fontWeight: FontWeight.w500),
                        ),
                      ],
                    ),
                  ),
                ],
              ),
            ),
          ],
          const SizedBox(height: 14),
          Container(
            padding: const EdgeInsets.all(14),
            decoration: BoxDecoration(
              color: AppColors.surfaceMuted,
              borderRadius: BorderRadius.circular(16),
            ),
            child: Column(
              crossAxisAlignment: CrossAxisAlignment.start,
              children: [
                IntrinsicHeight(
                  child: Row(
                    crossAxisAlignment: CrossAxisAlignment.stretch,
                    children: [
                      SizedBox(
                        width: 50,
                        child: Column(
                          mainAxisAlignment: MainAxisAlignment.spaceBetween,
                          crossAxisAlignment: CrossAxisAlignment.start,
                          children: [
                            const Text('PICKUP', style: TextStyle(fontWeight: FontWeight.w900, fontSize: 10, color: AppColors.primary, letterSpacing: 0.5)),
                            if ((ride['stops'] as List?)?.isNotEmpty == true)
                              for (int i = 0; i < (ride['stops'] as List).length; i++)
                                Text('STOP ${i + 1}', style: const TextStyle(fontWeight: FontWeight.w900, fontSize: 10, color: AppColors.primary, letterSpacing: 0.5)),
                            const Text('DROP', style: TextStyle(fontWeight: FontWeight.w900, fontSize: 10, color: AppColors.primary, letterSpacing: 0.5)),
                          ],
                        ),
                      ),
                      const SizedBox(width: 8),
                      SizedBox(
                        width: 16,
                        child: Stack(
                          alignment: Alignment.topCenter,
                          children: [
                            Positioned(
                              top: 6, bottom: 6,
                              child: Container(width: 2, color: AppColors.primary),
                            ),
                            Column(
                              mainAxisAlignment: MainAxisAlignment.spaceBetween,
                              children: [
                                Container(
                                  width: 12, height: 12,
                                  margin: const EdgeInsets.only(top: 2),
                                  decoration: BoxDecoration(
                                    color: Colors.white,
                                    shape: BoxShape.circle,
                                    border: Border.all(color: AppColors.primary, width: 2.5),
                                  ),
                                ),
                                if ((ride['stops'] as List?)?.isNotEmpty == true)
                                  for (int i = 0; i < (ride['stops'] as List).length; i++)
                                    Container(
                                      width: 12, height: 12,
                                      decoration: BoxDecoration(
                                        color: Colors.white,
                                        shape: BoxShape.circle,
                                        border: Border.all(color: AppColors.primary, width: 2.5),
                                      ),
                                    ),
                                Container(
                                  width: 12, height: 12,
                                  margin: const EdgeInsets.only(bottom: 2),
                                  decoration: BoxDecoration(
                                    color: Colors.white,
                                    shape: BoxShape.circle,
                                    border: Border.all(color: AppColors.primary, width: 2.5),
                                  ),
                                ),
                              ],
                            ),
                          ],
                        ),
                      ),
                      const SizedBox(width: 12),
                      Expanded(
                        child: Column(
                          crossAxisAlignment: CrossAxisAlignment.start,
                          mainAxisAlignment: MainAxisAlignment.spaceBetween,
                          children: [
                            Text(
                              ride['pickup_address']?.toString() ?? '',
                              maxLines: 1,
                              overflow: TextOverflow.ellipsis,
                              style: const TextStyle(fontWeight: FontWeight.w900, fontSize: 13, color: Colors.black87),
                            ),
                            if ((ride['stops'] as List?)?.isNotEmpty == true)
                              for (final stop in (ride['stops'] as List)) ...[
                                const SizedBox(height: 12),
                                Row(
                                  children: [
                                    Expanded(
                                      child: Text(
                                        stop['address']?.toString() ?? '',
                                        maxLines: 1,
                                        overflow: TextOverflow.ellipsis,
                                        style: const TextStyle(fontWeight: FontWeight.w800, fontSize: 13, color: AppColors.textSecondary),
                                      ),
                                    ),
                                    if (stop['departed_at'] != null)
                                      Container(
                                        padding: const EdgeInsets.symmetric(horizontal: 6, vertical: 2),
                                        decoration: BoxDecoration(
                                          color: AppColors.success.withOpacity(0.12),
                                          borderRadius: BorderRadius.circular(6),
                                        ),
                                        child: const Text('DEPARTED', style: TextStyle(color: AppColors.success, fontSize: 9, fontWeight: FontWeight.w900)),
                                      )
                                    else if (stop['arrived_at'] != null)
                                      Container(
                                        padding: const EdgeInsets.symmetric(horizontal: 6, vertical: 2),
                                        decoration: BoxDecoration(
                                          color: const Color(0xFFF59E0B).withOpacity(0.15),
                                          borderRadius: BorderRadius.circular(6),
                                        ),
                                        child: const Text('WAITING', style: TextStyle(color: Color(0xFFD97706), fontSize: 9, fontWeight: FontWeight.w900)),
                                      ),
                                  ],
                                ),
                              ],
                            const SizedBox(height: 12),
                            Text(
                              ride['drop_address']?.toString() ?? '',
                              maxLines: 1,
                              overflow: TextOverflow.ellipsis,
                              style: const TextStyle(fontWeight: FontWeight.w800, fontSize: 13, color: AppColors.textSecondary),
                            ),
                          ],
                        ),
                      ),
                    ],
                  ),
                ),
              ],
            ),
          ),
          const SizedBox(height: 14),
        ],
        if (activeStop != null && isWaitingAtStop && activeStop['arrived_at'] != null)
          _StopWaitingTimerWidget(
            arrivedAtIso: activeStop['arrived_at'].toString(),
            freeWaitSeconds: (activeStop['free_wait_seconds'] as num?)?.toInt() ?? 180,
            excessRatePerMinute: (activeStop['excess_rate_per_minute'] as num?)?.toDouble() ?? 5.0,
          )
        else if (activeStop != null && !isWaitingAtStop)
          Container(
            margin: const EdgeInsets.only(bottom: 12),
            padding: const EdgeInsets.symmetric(horizontal: 14, vertical: 10),
            decoration: BoxDecoration(
              color: const Color(0xFFFEF3C7),
              borderRadius: BorderRadius.circular(12),
              border: Border.all(color: const Color(0xFFFDE68A)),
            ),
            child: Row(
              children: [
                const Icon(Icons.pin_drop_rounded, size: 20, color: Color(0xFFD97706)),
                const SizedBox(width: 8),
                Expanded(
                  child: Text(
                    'Next destination: Stop ${activeStop['order_index']} (${activeStop['address'] ?? ''})',
                    maxLines: 1,
                    overflow: TextOverflow.ellipsis,
                    style: const TextStyle(
                      fontSize: 12,
                      fontWeight: FontWeight.w700,
                      color: Color(0xFF92400E),
                    ),
                  ),
                ),
              ],
            ),
          ),
        Row(
          children: [
            Expanded(
              child: GestureDetector(
                onTap: () => _handleCancelRide(driver, ride),
                child: Container(
                  padding: const EdgeInsets.symmetric(vertical: 14),
                  alignment: Alignment.center,
                  decoration: BoxDecoration(
                    color: AppColors.error.withOpacity(0.08),
                    borderRadius: BorderRadius.circular(14),
                    border: Border.all(color: AppColors.error.withOpacity(0.3)),
                  ),
                  child: const Row(
                    mainAxisAlignment: MainAxisAlignment.center,
                    children: [
                      Icon(Icons.close_rounded, color: AppColors.error, size: 16),
                      SizedBox(width: 6),
                      Flexible(
                        child: Text(
                          'CANCEL RIDE',
                          maxLines: 1,
                          overflow: TextOverflow.ellipsis,
                          style: TextStyle(
                            color: AppColors.error,
                            fontWeight: FontWeight.w900,
                            letterSpacing: 0.5,
                          ),
                        ),
                      ),
                    ],
                  ),
                ),
              ),
            ),
            const SizedBox(width: 10),
            Expanded(
              child: GestureDetector(
                onTap: () async {
                  if (nextStatus == 'completed') {
                    _handleCompleteTrip(driver, ride);
                  } else if (nextStatus == 'started') {
                    _handleStartTrip(driver, ride);
                  } else if (nextStatus == 'stop_arrive' && activeStop != null) {
                    final orderIndex = (activeStop['order_index'] as num?)?.toInt() ?? 1;
                    await driver.arriveAtStop(ride['id'], orderIndex);
                  } else if (nextStatus == 'stop_depart' && activeStop != null) {
                    final orderIndex = (activeStop['order_index'] as num?)?.toInt() ?? 1;
                    await driver.departFromStop(ride['id'], orderIndex);
                  } else {
                    driver.updateRideStatus(nextStatus);
                  }
                },
                child: Container(
                  padding: const EdgeInsets.symmetric(vertical: 14),
                  alignment: Alignment.center,
                  decoration: BoxDecoration(
                    color: actionColor,
                    borderRadius: BorderRadius.circular(14),
                    boxShadow: [
                      BoxShadow(
                        color: actionColor.withOpacity(0.3),
                        blurRadius: 12,
                        offset: const Offset(0, 4),
                      ),
                    ],
                  ),
                  child: Row(
                    mainAxisAlignment: MainAxisAlignment.center,
                    children: [
                      Icon(actionIcon, color: Colors.white, size: 16),
                      const SizedBox(width: 6),
                      Flexible(
                        child: Text(
                          nextAction,
                          maxLines: 1,
                          overflow: TextOverflow.ellipsis,
                          style: const TextStyle(
                            color: Colors.white,
                            fontWeight: FontWeight.w900,
                            letterSpacing: 0.5,
                          ),
                        ),
                      ),
                    ],
                  ),
                ),
              ),
            ),
          ],
        ),
        if (activeStop != null && status == 'started') ...[
          const SizedBox(height: 6),
          Center(
            child: GestureDetector(
              onTap: () => _handleCompleteTrip(driver, ride),
              child: const Padding(
                padding: EdgeInsets.symmetric(vertical: 4, horizontal: 8),
                child: Row(
                  mainAxisSize: MainAxisSize.min,
                  children: [
                    Icon(Icons.flag_rounded, size: 13, color: AppColors.textSecondary),
                    SizedBox(width: 4),
                    Text(
                      'Customer ending trip early? Complete Trip',
                      style: TextStyle(
                        color: AppColors.textSecondary,
                        fontSize: 11,
                        fontWeight: FontWeight.w700,
                      ),
                    ),
                  ],
                ),
              ),
            ),
          ),
        ],
      ],
    );
  }

  Future<void> _handleCancelRide(
      DriverProvider driver, Map<String, dynamic> ride) async {
    final reasons = const [
      'Customer not at pickup',
      'Customer asked to cancel',
      'Unable to reach customer',
      'Vehicle / mechanical issue',
      'Wrong pickup location',
      'Other',
    ];

    final reason = await showModalBottomSheet<String>(
      context: context,
      backgroundColor: Colors.white,
      shape: const RoundedRectangleBorder(
        borderRadius: BorderRadius.vertical(top: Radius.circular(22)),
      ),
      builder: (ctx) => SafeArea(
        child: Padding(
          padding: const EdgeInsets.fromLTRB(20, 16, 20, 20),
          child: Column(
            mainAxisSize: MainAxisSize.min,
            crossAxisAlignment: CrossAxisAlignment.start,
            children: [
              const Text('Cancel ride?',
                  style: TextStyle(fontWeight: FontWeight.w900, fontSize: 17)),
              const SizedBox(height: 4),
              const Text(
                'Let the customer know why you are cancelling.',
                style: TextStyle(
                  color: AppColors.textSecondary,
                  fontSize: 12,
                  fontWeight: FontWeight.w600,
                ),
              ),
              const SizedBox(height: 14),
              for (final r in reasons)
                Padding(
                  padding: const EdgeInsets.only(bottom: 8),
                  child: GestureDetector(
                    onTap: () => Navigator.pop(ctx, r),
                    child: Container(
                      width: double.infinity,
                      padding: const EdgeInsets.symmetric(
                          horizontal: 16, vertical: 14),
                      decoration: BoxDecoration(
                        color: AppColors.surfaceMuted,
                        borderRadius: BorderRadius.circular(14),
                      ),
                      child: Text(
                        r,
                        style: const TextStyle(
                          fontWeight: FontWeight.w700,
                          fontSize: 13,
                        ),
                      ),
                    ),
                  ),
                ),
            ],
          ),
        ),
      ),
    );

    if (reason == null) return;

    final confirmed = await showDialog<bool>(
      context: context,
      builder: (ctx) => Dialog(
        shape: RoundedRectangleBorder(borderRadius: BorderRadius.circular(20)),
        child: Padding(
          padding: const EdgeInsets.all(24),
          child: Column(
            mainAxisSize: MainAxisSize.min,
            children: [
              const Text('Cancel this ride?',
                  textAlign: TextAlign.center,
                  style: TextStyle(fontSize: 18, fontWeight: FontWeight.w900)),
              const SizedBox(height: 12),
              Text(
                'Reason: $reason\n\nFrequent cancellations can affect your rating.',
                textAlign: TextAlign.center,
                style: const TextStyle(color: AppColors.textSecondary, fontSize: 13),
              ),
              const SizedBox(height: 24),
              Row(
                children: [
                  Expanded(
                    child: TextButton(
                      onPressed: () => Navigator.of(ctx).pop(false),
                      style: TextButton.styleFrom(
                        padding: const EdgeInsets.symmetric(vertical: 14),
                        shape: RoundedRectangleBorder(
                          borderRadius: BorderRadius.circular(12),
                          side: const BorderSide(color: AppColors.divider),
                        ),
                      ),
                      child: const Text('Keep ride',
                          style: TextStyle(color: AppColors.textPrimary, fontWeight: FontWeight.w900)),
                    ),
                  ),
                  const SizedBox(width: 12),
                  Expanded(
                    child: ElevatedButton(
                      onPressed: () => Navigator.of(ctx).pop(true),
                      style: ElevatedButton.styleFrom(
                        padding: const EdgeInsets.symmetric(vertical: 14),
                        backgroundColor: AppColors.error,
                        foregroundColor: Colors.white,
                        elevation: 0,
                        shape: RoundedRectangleBorder(
                            borderRadius: BorderRadius.circular(12)),
                      ),
                      child: const Text('Cancel ride',
                          style: TextStyle(fontWeight: FontWeight.w900)),
                    ),
                  ),
                ],
              ),
            ],
          ),
        ),
      ),
    );

    if (confirmed != true) return;

    final ok = await driver.updateRideStatus('cancelled', reason: reason);
    if (!mounted) return;
    ScaffoldMessenger.of(context).showSnackBar(
      SnackBar(
        backgroundColor: AppColors.error,
        content: Text(ok
            ? 'Ride cancelled. The customer has been told why.'
            : 'Could not cancel the ride. Please try again.'),
        behavior: SnackBarBehavior.floating,
      ),
    );
  }

  void _showRideCancelledNotice(Map<String, dynamic> notice) {
    final reason = (notice['reason'] ?? '').toString().trim();
    final ref = notice['booking_ref']?.toString();
    showDialog<void>(
      context: context,
      builder: (ctx) => Dialog(
        shape: RoundedRectangleBorder(borderRadius: BorderRadius.circular(20)),
        child: Padding(
          padding: const EdgeInsets.all(24),
          child: Column(
            mainAxisSize: MainAxisSize.min,
            children: [
              Container(
                width: 56,
                height: 56,
                decoration: BoxDecoration(
                  color: AppColors.error.withOpacity(0.1),
                  shape: BoxShape.circle,
                ),
                child: const Icon(Icons.cancel_rounded, color: AppColors.error, size: 32),
              ),
              const SizedBox(height: 14),
              Text(
                notice['cancelled_by'] == 'customer' ? 'Ride cancelled by customer' : 'Ride cancelled',
                textAlign: TextAlign.center,
                style: const TextStyle(fontSize: 18, fontWeight: FontWeight.w900),
              ),
              if (ref != null && ref.isNotEmpty) ...[
                const SizedBox(height: 4),
                Text(
                  'Booking $ref',
                  style: const TextStyle(color: AppColors.textSecondary, fontSize: 13),
                ),
              ],
              const SizedBox(height: 16),
              Container(
                width: double.infinity,
                padding: const EdgeInsets.all(14),
                decoration: BoxDecoration(
                  color: AppColors.error.withOpacity(0.06),
                  borderRadius: BorderRadius.circular(12),
                ),
                child: Text(
                  reason.isNotEmpty ? 'Reason: $reason' : 'No reason was given.',
                  textAlign: TextAlign.center,
                  style: const TextStyle(fontSize: 14, fontWeight: FontWeight.w700),
                ),
              ),
              const SizedBox(height: 20),
              SizedBox(
                width: double.infinity,
                child: ElevatedButton(
                  onPressed: () => Navigator.of(ctx).pop(),
                  style: ElevatedButton.styleFrom(
                    padding: const EdgeInsets.symmetric(vertical: 14),
                    backgroundColor: AppColors.primary,
                    foregroundColor: Colors.white,
                    elevation: 0,
                    shape: RoundedRectangleBorder(borderRadius: BorderRadius.circular(12)),
                  ),
                  child: const Text('OK', style: TextStyle(fontWeight: FontWeight.w900)),
                ),
              ),
            ],
          ),
        ),
      ),
    );
  }

  Future<void> _handleStartTrip(
      DriverProvider driver, Map<String, dynamic> ride) async {
    final textController = TextEditingController();
    String? errorText;

    final otpConfirmed = await showDialog<bool>(
      context: context,
      barrierDismissible: false,
      builder: (ctx) => StatefulBuilder(
        builder: (ctx, setState) => AlertDialog(
          backgroundColor: Colors.white,
          shape: RoundedRectangleBorder(borderRadius: BorderRadius.circular(20)),
          title: const Text('Enter Start Trip OTP', textAlign: TextAlign.center, style: TextStyle(fontWeight: FontWeight.bold)),
          content: Column(
            mainAxisSize: MainAxisSize.min,
            children: [
              const Text(
                'Ask the customer for the 4-digit OTP shown on their screen to start the trip.',
                textAlign: TextAlign.center,
                style: TextStyle(color: AppColors.textSecondary, fontSize: 13, fontWeight: FontWeight.w500),
              ),
              const SizedBox(height: 16),
              TextField(
                controller: textController,
                keyboardType: TextInputType.number,
                maxLength: 4,
                textAlign: TextAlign.center,
                style: const TextStyle(fontSize: 28, fontWeight: FontWeight.bold, letterSpacing: 8, color: AppColors.textPrimary),
                decoration: InputDecoration(
                  counterText: '',
                  errorText: errorText,
                  errorStyle: const TextStyle(fontWeight: FontWeight.bold),
                  filled: true,
                  fillColor: AppColors.surfaceMuted,
                  border: OutlineInputBorder(
                    borderRadius: BorderRadius.circular(16),
                    borderSide: BorderSide.none,
                  ),
                  focusedBorder: OutlineInputBorder(
                    borderRadius: BorderRadius.circular(16),
                    borderSide: const BorderSide(color: AppColors.primary, width: 2),
                  ),
                ),
                onChanged: (_) {
                  if (errorText != null) {
                    setState(() => errorText = null);
                  }
                },
              ),
            ],
          ),
          actionsPadding: const EdgeInsets.fromLTRB(20, 0, 20, 20),
          actions: [
            Row(
              children: [
                Expanded(
                  child: TextButton(
                    onPressed: () => Navigator.of(ctx).pop(false),
                    style: TextButton.styleFrom(
                      backgroundColor: AppColors.surfaceMuted,
                      foregroundColor: AppColors.textPrimary,
                      padding: const EdgeInsets.symmetric(vertical: 14),
                      shape: RoundedRectangleBorder(
                        borderRadius: BorderRadius.circular(100),
                      ),
                    ),
                    child: const Text(
                      'Cancel',
                      style: TextStyle(fontWeight: FontWeight.w700),
                    ),
                  ),
                ),
                const SizedBox(width: 12),
                Expanded(
                  child: ElevatedButton(
                    onPressed: () async {
                      final otp = textController.text.trim();
                      if (otp.length != 4) {
                        setState(() => errorText = 'Enter 4 digits');
                        return;
                      }
                      final success = await driver.updateRideStatus('started', otp: otp);
                      if (success) {
                        Navigator.of(ctx).pop(true);
                      } else {
                        setState(() => errorText = 'Invalid OTP. Please try again.');
                      }
                    },
                    style: ElevatedButton.styleFrom(
                      backgroundColor: AppColors.primary,
                      foregroundColor: Colors.white,
                      elevation: 0,
                      padding: const EdgeInsets.symmetric(vertical: 14),
                      shape: RoundedRectangleBorder(borderRadius: BorderRadius.circular(100)),
                    ),
                    child: const Text(
                      'Start Trip',
                      style: TextStyle(fontWeight: FontWeight.w700),
                    ),
                  ),
                ),
              ],
            ),
          ],
        ),
      ),
    );

    if (otpConfirmed == true && mounted) {
      ScaffoldMessenger.of(context).showSnackBar(
        const SnackBar(
          backgroundColor: AppColors.success,
          content: Text('Trip started successfully!'),
          behavior: SnackBarBehavior.floating,
        ),
      );
    }
  }

  Future<void> _handleCompleteTrip(DriverProvider driver, Map<String, dynamic> ride) async {
    showDialog(
      context: context,
      barrierDismissible: false,
      builder: (ctx) => const Center(
        child: CircularProgressIndicator(color: AppColors.primary),
      ),
    );

    final success = await driver.updateRideStatus(
      'completed',
      actualDropLat: driver.currentLocation?.latitude,
      actualDropLng: driver.currentLocation?.longitude,
    );

    if (mounted) {
      Navigator.of(context).pop();
    }

    if (!success) {
      if (mounted) {
        ScaffoldMessenger.of(context).showSnackBar(
          const SnackBar(content: Text('Failed to complete trip. Please try again.')),
        );
      }
      return;
    }

    final updatedRide = driver.lastCompletedRide ?? ride;
    final paymentMethod = (updatedRide['payment_method'] ?? 'cash').toString().toLowerCase();
    final amount = (updatedRide['final_amount'] as num?)?.toDouble() ?? 0.0;
    final pickupFee = (updatedRide['pickup_fee'] as num?)?.toDouble() ?? 0.0;

    final passDeductible = (updatedRide['passenger_deductible'] as num?)?.toDouble() ?? 0.0;
    final grossTotal = (updatedRide['final_amount'] as num?)?.toDouble() ?? 0.0;
    final tripFare = (updatedRide['fare_amount'] as num?)?.toDouble() ?? (grossTotal - passDeductible);
    final appUsage = (updatedRide['app_usage_charges'] as num?)?.toDouble() ?? (updatedRide['platform_fee'] as num?)?.toDouble() ?? 0.0;
    final totalDeductions = (updatedRide['deductions'] as num?)?.toDouble() ?? (appUsage + passDeductible);
    final driverEarnings = (updatedRide['driver_earnings'] as num?)?.toDouble() ?? (grossTotal - totalDeductions);

    Widget buildItemizedRow(String label, String val, {bool isNegative = false, bool isBold = false, Color? customColor}) {
      return Padding(
        padding: const EdgeInsets.symmetric(vertical: 4),
        child: Row(
          mainAxisAlignment: MainAxisAlignment.spaceBetween,
          children: [
            Text(label, style: TextStyle(fontSize: 12, color: isBold ? AppColors.textPrimary : AppColors.textSecondary, fontWeight: isBold ? FontWeight.bold : FontWeight.normal)),
            Text(isNegative ? '-Rs.$val' : 'Rs.$val', style: TextStyle(fontSize: 12, color: customColor ?? (isNegative ? AppColors.error : (isBold ? AppColors.primary : AppColors.textPrimary)), fontWeight: isBold ? FontWeight.bold : FontWeight.normal)),
          ],
        ),
      );
    }

    if (paymentMethod == 'cash') {
      await showDialog<bool>(
        context: context,
        barrierDismissible: false,
        builder: (ctx) => AlertDialog(
          shape: RoundedRectangleBorder(borderRadius: BorderRadius.circular(20)),
          title: const Text('Collect Cash', textAlign: TextAlign.center),
          content: Column(
            mainAxisSize: MainAxisSize.min,
            children: [
              const Icon(Icons.payments_rounded, color: AppColors.success, size: 48),
              const SizedBox(height: 16),
              const Text('Please collect', style: TextStyle(color: AppColors.textSecondary)),
              Text('Rs.${formatAmount(amount)}', style: const TextStyle(fontSize: 32, fontWeight: FontWeight.w900)),
              const Text('from the customer.', style: TextStyle(color: AppColors.textSecondary)),
              const SizedBox(height: 16),
              const Divider(height: 1),
              const SizedBox(height: 8),
              buildItemizedRow('Trip Fare', formatAmount(tripFare, 2)),
              if (pickupFee > 0)
                buildItemizedRow('Pickup Fee (included)', formatAmount(pickupFee, 2)),
              if (passDeductible > 0)
                buildItemizedRow('Passenger Deductibles', formatAmount(passDeductible, 2)),
              buildItemizedRow('Gross Total', formatAmount(grossTotal, 2), isBold: true),
              const Divider(height: 8),
              buildItemizedRow('App Usage Charges', formatAmount(appUsage, 2), isNegative: true),
              if (passDeductible > 0)
                buildItemizedRow('Passenger Deductibles', formatAmount(passDeductible, 2), isNegative: true),
              buildItemizedRow('Deduction', formatAmount(totalDeductions, 2), isNegative: true, isBold: true),
              const Divider(height: 1),
              const SizedBox(height: 8),
              buildItemizedRow('Your Earnings', formatAmount(driverEarnings, 2), isBold: true, customColor: AppColors.primary),
              if (driverEarnings > grossTotal) ...[
                const SizedBox(height: 6),
                buildItemizedRow('Ziggo Subsidy (Added to Payout)', formatAmount((driverEarnings - grossTotal), 2), customColor: AppColors.success, isBold: true),
              ],
            ],
          ),
          actionsAlignment: MainAxisAlignment.center,
          actions: [
            ElevatedButton(
              onPressed: () => Navigator.of(ctx).pop(true),
              style: ElevatedButton.styleFrom(
                backgroundColor: AppColors.success,
                foregroundColor: Colors.white,
                shape: RoundedRectangleBorder(borderRadius: BorderRadius.circular(12)),
              ),
              child: const Text('Confirm Payment'),
            ),
          ],
        ),
      );
    } else if (paymentMethod == 'wallet' || paymentMethod == 'card' || paymentMethod.startsWith('card')) {
      await showDialog<bool>(
        context: context,
        barrierDismissible: false,
        builder: (ctx) => AlertDialog(
          shape: RoundedRectangleBorder(borderRadius: BorderRadius.circular(20)),
          title: const Text('Digital Payment', textAlign: TextAlign.center),
          content: Column(
            mainAxisSize: MainAxisSize.min,
            children: [
              const Icon(Icons.account_balance_wallet_rounded, color: AppColors.primary, size: 48),
              const SizedBox(height: 16),
              const Text('Payment of', style: TextStyle(color: AppColors.textSecondary)),
              Text('Rs.${formatAmount(amount)}', style: const TextStyle(fontSize: 32, fontWeight: FontWeight.w900, color: AppColors.primary)),
              const Text('was successfully deducted from customer.', style: TextStyle(color: AppColors.textSecondary), textAlign: TextAlign.center),
              const SizedBox(height: 16),
              const Divider(height: 1),
              const SizedBox(height: 8),
              buildItemizedRow('Trip Fare', formatAmount(tripFare, 2)),
              if (pickupFee > 0)
                buildItemizedRow('Pickup Fee (included)', formatAmount(pickupFee, 2)),
              if (passDeductible > 0)
                buildItemizedRow('Passenger Deductibles', formatAmount(passDeductible, 2)),
              buildItemizedRow('Gross Total', formatAmount(grossTotal, 2), isBold: true),
              const Divider(height: 8),
              buildItemizedRow('App Usage Charges', formatAmount(appUsage, 2), isNegative: true),
              if (passDeductible > 0)
                buildItemizedRow('Passenger Deductibles', formatAmount(passDeductible, 2), isNegative: true),
              buildItemizedRow('Deduction', formatAmount(totalDeductions, 2), isNegative: true, isBold: true),
              const Divider(height: 1),
              const SizedBox(height: 8),
              buildItemizedRow('Your Earnings', formatAmount(driverEarnings, 2), isBold: true, customColor: AppColors.primary),
            ],
          ),
          actionsAlignment: MainAxisAlignment.center,
          actions: [
            ElevatedButton(
              onPressed: () => Navigator.of(ctx).pop(true),
              style: ElevatedButton.styleFrom(
                backgroundColor: AppColors.primary,
                foregroundColor: Colors.white,
                shape: RoundedRectangleBorder(borderRadius: BorderRadius.circular(12)),
              ),
              child: const Text('Complete Trip'),
            ),
          ],
        ),
      );
    }

    final bookingId = updatedRide['id'] as int;
    if (mounted) {
      Navigator.push(
        context,
        MaterialPageRoute(
          builder: (_) => DriverRatingScreen(bookingId: bookingId),
        ),
      );
    }
  }

  Widget _parcelInfoBanner(Map<String, dynamic> ride) {
    final type = (ride['parcel_type'] ?? 'parcel').toString();
    final weight = ride['parcel_weight_kg'];
    final receiverName = (ride['receiver_name'] ?? '').toString();
    final receiverPhone = (ride['receiver_phone'] ?? '').toString();
    final instructions = (ride['parcel_instructions'] ?? '').toString();

    return Container(
      padding: const EdgeInsets.all(12),
      decoration: BoxDecoration(
        color: AppColors.primary.withOpacity(0.10),
        borderRadius: BorderRadius.circular(14),
        border: Border.all(color: AppColors.primary.withOpacity(0.30)),
      ),
      child: Row(
        children: [
          Container(
            width: 38,
            height: 38,
            alignment: Alignment.center,
            decoration: BoxDecoration(
              color: AppColors.primary,
              borderRadius: BorderRadius.circular(11),
            ),
            child: const Icon(Icons.inventory_2_rounded,
                color: Colors.white, size: 18),
          ),
          const SizedBox(width: 10),
          Expanded(
            child: Column(
              crossAxisAlignment: CrossAxisAlignment.start,
              children: [
                Text(
                  '${type.toUpperCase()}${weight != null ? ' • $weight kg' : ''}',
                  style: const TextStyle(
                    fontWeight: FontWeight.w900,
                    fontSize: 12,
                    letterSpacing: 0.4,
                  ),
                ),
                if (receiverName.isNotEmpty || receiverPhone.isNotEmpty)
                  Padding(
                    padding: const EdgeInsets.only(top: 2),
                    child: Text(
                      'To: $receiverName'
                      '${receiverPhone.isNotEmpty ? ' • $receiverPhone' : ''}',
                      maxLines: 1,
                      overflow: TextOverflow.ellipsis,
                      style: const TextStyle(
                        fontWeight: FontWeight.w700,
                        fontSize: 11,
                        color: AppColors.textSecondary,
                      ),
                    ),
                  ),
                if (instructions.isNotEmpty)
                  Padding(
                    padding: const EdgeInsets.only(top: 2),
                    child: Text(
                      '"$instructions"',
                      maxLines: 2,
                      overflow: TextOverflow.ellipsis,
                      style: const TextStyle(
                        fontSize: 10,
                        fontStyle: FontStyle.italic,
                        color: AppColors.textSecondary,
                      ),
                    ),
                  ),
              ],
            ),
          ),
          if (receiverPhone.isNotEmpty)
            GestureDetector(
              onTap: () async {
                final uri = Uri.parse('tel:$receiverPhone');
                if (await canLaunchUrl(uri)) await launchUrl(uri);
              },
              child: Container(
                width: 38,
                height: 38,
                alignment: Alignment.center,
                decoration: BoxDecoration(
                  color: AppColors.success,
                  borderRadius: BorderRadius.circular(11),
                ),
                child: const Icon(Icons.call_rounded,
                    color: Colors.white, size: 18),
              ),
            ),
        ],
      ),
    );
  }

  Widget _activeFoodOrderView(
    DriverProvider driver,
    Map<String, dynamic> order, {
    required bool isMarket,
  }) {
    final status = (order['status'] ?? '').toString();
    final pickupLat = (order['pickup_lat'] as num?)?.toDouble();
    final pickupLng = (order['pickup_lng'] as num?)?.toDouble();
    final dropLat = (order['delivery_lat'] as num?)?.toDouble();
    final dropLng = (order['delivery_lng'] as num?)?.toDouble();
    final originName = (order[isMarket ? 'vendor_name' : 'restaurant_name'] ??
            (isMarket ? 'Vendor' : 'Restaurant'))
        .toString();
    final originAddress =
        (order[isMarket ? 'vendor_address' : 'restaurant_address'] ?? '')
            .toString();
    final deliveryAddress = (order['delivery_address'] ?? '').toString();
    final customerName = (order['customer_name'] ?? 'Customer').toString();
    final customerPhone = (order['customer_phone'] ?? '').toString();
    final amount = (order['final_amount'] as num?)?.toDouble() ?? 0;
    final serviceLabel = isMarket ? 'MARKET' : 'FOOD';
    final originIcon =
        isMarket ? Icons.storefront_rounded : Icons.restaurant_rounded;

    // Until the rider picks the food up, "Navigate" goes to the restaurant.
    final headingToCustomer = status == 'out_for_delivery';
    final navLat = headingToCustomer ? dropLat : pickupLat;
    final navLng = headingToCustomer ? dropLng : pickupLng;

    String nextAction;
    String? nextStatus;
    Color actionColor;
    IconData actionIcon;
    switch (status) {
      case 'confirmed':
      case 'preparing':
      case 'ready_for_pickup':
        nextAction = 'PICKED UP';
        nextStatus = 'out_for_delivery';
        actionColor = AppColors.primary;
        actionIcon = Icons.delivery_dining_rounded;
        break;
      case 'out_for_delivery':
        nextAction = 'MARK DELIVERED';
        nextStatus = 'delivered';
        actionColor = AppColors.success;
        actionIcon = Icons.check_rounded;
        break;
      default:
        nextAction = 'COMPLETE';
        nextStatus = null;
        actionColor = AppColors.success;
        actionIcon = Icons.check_rounded;
    }

    return GestureDetector(
      onTap: () {
        Navigator.push(
          context,
          MaterialPageRoute(
            builder: (_) => isMarket
                ? MarketOrderDetailsScreen(order: order)
                : FoodOrderDetailsScreen(order: order),
          ),
        );
      },
      child: Column(
        crossAxisAlignment: CrossAxisAlignment.start,
        children: [
          Row(
          children: [
            Container(
              padding: const EdgeInsets.symmetric(horizontal: 10, vertical: 4),
              decoration: BoxDecoration(
                color: AppColors.primary.withOpacity(0.18),
                borderRadius: BorderRadius.circular(100),
              ),
              child: Row(
                mainAxisSize: MainAxisSize.min,
                children: [
                  Icon(originIcon, color: AppColors.primary, size: 12),
                  const SizedBox(width: 4),
                  Text(
                    '$serviceLabel • ${status.replaceAll('_', ' ').toUpperCase()}',
                    style: const TextStyle(
                      color: AppColors.textPrimary,
                      fontWeight: FontWeight.w900,
                      fontSize: 10,
                      letterSpacing: 1.2,
                    ),
                  ),
                ],
              ),
            ),
            const Spacer(),
            Text(
              'Rs.${formatAmount(amount)}',
              style: const TextStyle(fontWeight: FontWeight.w900, fontSize: 18),
            ),
          ],
        ),
        const SizedBox(height: 14),
        Container(
          padding: const EdgeInsets.all(14),
          decoration: BoxDecoration(
            color: AppColors.surfaceMuted,
            borderRadius: BorderRadius.circular(16),
          ),
          child: Column(
            crossAxisAlignment: CrossAxisAlignment.start,
            children: [
              Row(
                children: [
                  Icon(originIcon, color: AppColors.flash, size: 14),
                  const SizedBox(width: 6),
                  Expanded(
                    child: Text(
                      originName,
                      maxLines: 1,
                      overflow: TextOverflow.ellipsis,
                      style: const TextStyle(
                          fontWeight: FontWeight.w900, fontSize: 13),
                    ),
                  ),
                ],
              ),
              if (originAddress.isNotEmpty)
                Padding(
                  padding: const EdgeInsets.only(left: 20, top: 2),
                  child: Text(
                    originAddress,
                    maxLines: 1,
                    overflow: TextOverflow.ellipsis,
                    style: const TextStyle(
                      color: AppColors.textSecondary,
                      fontSize: 11,
                      fontWeight: FontWeight.w600,
                    ),
                  ),
                ),
              const SizedBox(height: 8),
              Row(
                children: [
                  const Icon(Icons.location_on_rounded,
                      color: AppColors.error, size: 14),
                  const SizedBox(width: 6),
                  Expanded(
                    child: Text(
                      deliveryAddress,
                      maxLines: 1,
                      overflow: TextOverflow.ellipsis,
                      style: const TextStyle(
                          fontWeight: FontWeight.w900, fontSize: 13),
                    ),
                  ),
                ],
              ),
              Row(
                children: [
                  const SizedBox(width: 20),
                  Expanded(
                    child: Text(
                      customerName +
                          (customerPhone.isNotEmpty ? ' • $customerPhone' : ''),
                      maxLines: 1,
                      overflow: TextOverflow.ellipsis,
                      style: const TextStyle(
                        color: AppColors.textSecondary,
                        fontSize: 11,
                        fontWeight: FontWeight.w600,
                      ),
                    ),
                  ),
                  if (customerPhone.isNotEmpty)
                    GestureDetector(
                      onTap: () => _callPhone(customerPhone),
                      child: Container(
                        padding: const EdgeInsets.symmetric(horizontal: 10, vertical: 4),
                        decoration: BoxDecoration(
                          color: AppColors.success.withOpacity(0.12),
                          borderRadius: BorderRadius.circular(20),
                        ),
                        child: const Row(
                          mainAxisSize: MainAxisSize.min,
                          children: [
                            Icon(Icons.phone_rounded, color: AppColors.success, size: 12),
                            SizedBox(width: 4),
                            Text(
                              'CALL',
                              style: TextStyle(
                                color: AppColors.success,
                                fontSize: 10,
                                fontWeight: FontWeight.w900,
                              ),
                            ),
                          ],
                        ),
                      ),
                    ),
                ],
              ),
            ],
          ),
        ),
        const SizedBox(height: 14),
        Row(
          children: [
            Expanded(
              child: GestureDetector(
                onTap: nextStatus == null
                    ? null
                    : () async {
                        final orderId = order['id'] as int;
                        final ok = isMarket
                            ? await driver.updateMarketOrderStatus(nextStatus!)
                            : await driver.updateFoodOrderStatus(nextStatus!);
                        if (ok && nextStatus == 'delivered' && mounted) {
                           Navigator.push(
                            context,
                            MaterialPageRoute(
                              builder: (_) => isMarket
                                  ? DriverMarketRatingScreen(orderId: orderId)
                                  : DriverFoodRatingScreen(orderId: orderId),
                            ),
                          );
                        }
                      },
                child: Container(
                  padding: const EdgeInsets.symmetric(vertical: 14),
                  alignment: Alignment.center,
                  decoration: BoxDecoration(
                    color: actionColor,
                    borderRadius: BorderRadius.circular(14),
                    boxShadow: [
                      BoxShadow(
                        color: actionColor.withOpacity(0.3),
                        blurRadius: 12,
                        offset: const Offset(0, 4),
                      ),
                    ],
                  ),
                  child: Row(
                    mainAxisSize: MainAxisSize.min,
                    mainAxisAlignment: MainAxisAlignment.center,
                    children: [
                      Icon(actionIcon, color: Colors.white, size: 16),
                      const SizedBox(width: 6),
                      Text(
                        nextAction,
                        textAlign: TextAlign.center,
                        style: const TextStyle(
                          color: Colors.white,
                          fontWeight: FontWeight.w900,
                          letterSpacing: 0.5,
                        ),
                      ),
                    ],
                  ),
                ),
              ),
            ),
          ],
        ),
      ],
    ),
  );
}

  Widget _statBlock(String label, String value, Color color, IconData icon) {
    return Column(
      children: [
        Icon(icon, color: color, size: 18),
        const SizedBox(height: 4),
        Text(
          value,
          style: TextStyle(fontSize: 16, fontWeight: FontWeight.w900, color: color),
        ),
        Text(
          label,
          style: const TextStyle(
            fontSize: 10,
            fontWeight: FontWeight.w700,
            color: Colors.white60,
          ),
        ),
      ],
    );
  }

  void _showRideRequest(Map<String, dynamic> request) {
    if (_isShowingRideRequest) return;
    _isShowingRideRequest = true;

    final driver = context.read<DriverProvider>();
    final loc = driver.currentLocation;

    showModalBottomSheet(
      context: context,
      isDismissible: false,
      enableDrag: false,
      isScrollControlled: true,
      backgroundColor: Colors.transparent,
      builder: (ctx) => _RideRequestSheet(
        request: request,
        driverLocation: loc,
        isCollapsed: false,
        onToggleCollapse: () {},
        onShowPickupOnMap: (pickup, routePoints, label) {
          setState(() {
            _pendingPickupLatLng = pickup;
            _pendingPickupLabel = label;
          });
          WidgetsBinding.instance.addPostFrameCallback((_) {
            if (!mounted) return;
            if (loc != null) {
              _centerMapOnDriverAndPickup(loc, pickup);
            } else {
              _mapController.moveTo(pickup, zoom: 13);
            }
          });
        },
      ),
    ).whenComplete(() {
      _isShowingRideRequest = false;
      setState(() {
        _pendingPickupLatLng = null;
        _pendingPickupLabel = null;
      });
    });
  }
}

class _RideRequestSheet extends StatefulWidget {
  final Map<String, dynamic> request;
  final LatLng? driverLocation;
  final Function(LatLng pickup, List<LatLng> routePoints, String label) onShowPickupOnMap;
  final bool isCollapsed;
  final VoidCallback onToggleCollapse;

  const _RideRequestSheet({
    required this.request,
    required this.onShowPickupOnMap,
    required this.isCollapsed,
    required this.onToggleCollapse,
    this.driverLocation,
  });

  @override
  State<_RideRequestSheet> createState() => _RideRequestSheetState();
}

class _RideRequestSheetState extends State<_RideRequestSheet>
    with SingleTickerProviderStateMixin, WidgetsBindingObserver {
  late int _secondsLeft;
  late DateTime _expiresAt;
  Timer? _timer;
  StreamSubscription<void>? _cancelAlertSub;
  bool _busy = false;
  final AudioPlayer _alertPlayer = AudioPlayer();
  bool _alertSoundPlaying = false;

  int _initialSeconds(Map<String, dynamic> req) {
    final s = (req['expires_in_seconds'] as num?)?.toInt() ?? 30;
    return s < 1 ? 1 : s;
  }

  void _resetCountdown() {
    final secs = _initialSeconds(widget.request);
    _secondsLeft = secs;
    _expiresAt = DateTime.now().add(Duration(seconds: secs));
  }

  @override
  void initState() {
    super.initState();
    WidgetsBinding.instance.addObserver(this);
    _cancelAlertSub = FcmService.instance.onRideAlertCancelled.listen((_) {
      unawaited(_stopAlertSound());
    });
    // Only play the in-app player when the app is actually on screen; when
    // minimized, showRideAlarm owns the alert so two players don't overlap.
    if (WidgetsBinding.instance.lifecycleState == AppLifecycleState.resumed) {
      _startAlertSound();
    }

    _resetCountdown();
    _timer = Timer.periodic(const Duration(seconds: 1), (t) {
      if (!mounted) return;
      final remaining = _expiresAt.difference(DateTime.now()).inSeconds;
      setState(() => _secondsLeft = remaining < 0 ? 0 : remaining);
      if (remaining <= 0) {
        t.cancel();
        // Cancel the persistent full-screen notification and stop sound
        _stopAlertSound();
        FcmService.instance.cancelRideAlert();
        final isResumed =
            WidgetsBinding.instance.lifecycleState == AppLifecycleState.resumed;
        if (isResumed) {
          _decline();
        } else {
          // Do not send /decline to the server when the app was minimized;
          // just clear the expired local card so loadPendingRequest() can recover
          // if the booking is still SEARCHING when the driver returns.
          context.read<DriverProvider>().dismissPendingRequest();
        }
      }
    });
    WidgetsBinding.instance.addPostFrameCallback((_) {
      _showPickupOnMapAutomatically();
    });
  }

  @override
  void didUpdateWidget(covariant _RideRequestSheet oldWidget) {
    super.didUpdateWidget(oldWidget);
    final oldId = oldWidget.request['booking_id'] ??
        oldWidget.request['food_order_id'] ??
        oldWidget.request['market_order_id'];
    final newId = widget.request['booking_id'] ??
        widget.request['food_order_id'] ??
        widget.request['market_order_id'];
    if (oldId != newId ||
        oldWidget.request['expires_in_seconds'] != widget.request['expires_in_seconds']) {
      _resetCountdown();
    }
  }

  @override
  void didChangeAppLifecycleState(AppLifecycleState state) {
    if (state != AppLifecycleState.resumed) {
      unawaited(_stopAlertSound());
      return;
    }
    if (!_busy && mounted) {
      final remaining = _expiresAt.difference(DateTime.now()).inSeconds;
      if (remaining > 0) {
        setState(() => _secondsLeft = remaining);
        _startAlertSound();
      } else {
        _timer?.cancel();
        _stopAlertSound();
        context.read<DriverProvider>().dismissPendingRequest();
      }
    }
  }

  Future<void> _showPickupOnMapAutomatically() async {
    final r = widget.request;
    final double? lat = (r['pickup_lat'] as num?)?.toDouble();
    final double? lng = (r['pickup_lng'] as num?)?.toDouble();
    if (lat != null && lng != null) {
      final pickup = LatLng(lat, lng);
      final label = (r['restaurant_name'] ?? r['vendor_name'] ?? 'Pickup').toString();
      
      // Show the request on the map. The home screen draws a dashed line to the
      // pickup and the trip from the server's preview: no route request per
      // driver shown the request.
      if (mounted) {
        widget.onShowPickupOnMap(pickup, [], label);
      }
    }
  }

  // Loop the ride-alert sound for as long as the request sheet is open (foreground or background).
  Future<void> _startAlertSound() async {
    if (_alertSoundPlaying || _busy || !mounted) return;
    _alertSoundPlaying = true;
    try {
      try {
        await _alertPlayer.setAudioContext(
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
      } catch (e) {
        debugPrint('[audio] setAudioContext failed: $e');
      }
      if (!_alertSoundPlaying || _busy || !mounted) return;
      await _alertPlayer.setVolume(1.0);
      await _alertPlayer.setReleaseMode(ReleaseMode.loop);
      if (!_alertSoundPlaying || _busy || !mounted) return;
      await _alertPlayer.play(AssetSource('sounds/ride_alert.mp3'));
    } catch (e) {
      debugPrint('[audio] play ride_alert failed: $e');
    }
  }

  Future<void> _stopAlertSound() async {
    _alertSoundPlaying = false;
    try {
      await _alertPlayer.stop();
    } catch (_) {}
  }

  @override
  void dispose() {
    WidgetsBinding.instance.removeObserver(this);
    _cancelAlertSub?.cancel();
    _timer?.cancel();
    _alertSoundPlaying = false;
    try {
      _alertPlayer.stop();
      _alertPlayer.dispose();
    } catch (_) {}
    super.dispose();
  }

  // booking_id is set for ride/parcel; food orders only carry food_order_id.
  // The provider's accept/decline routes by `is_food` flag and uses the right
  // path, so we just need an int that won't crash the call site.
  int get _requestId {
    final raw = widget.request['booking_id'] ?? 
                widget.request['food_order_id'] ?? 
                widget.request['market_order_id'] ?? 0;
    if (raw is int) return raw;
    if (raw is String) return int.tryParse(raw) ?? 0;
    if (raw is double) return raw.toInt();
    return 0;
  }

  bool get _isFood => widget.request['is_food'] == true;

  Future<void> _accept() async {
    if (_busy) return;
    HapticFeedback.mediumImpact();
    setState(() => _busy = true);
    _timer?.cancel();
    // Stop the looping alert sound immediately so audio halts the moment the driver taps Accept
    await _stopAlertSound();
    unawaited(FcmService.instance.cancelRideAlert());
    bool ok = false;
    try {
      ok = await context.read<DriverProvider>().acceptRide(_requestId);
      if (ok && mounted && context.read<DriverProvider>().queuedRide != null) {
        ScaffoldMessenger.of(context).showSnackBar(
          const SnackBar(
            content: Text('Next ride queued! Complete your current trip first.'),
            backgroundColor: AppColors.success,
            behavior: SnackBarBehavior.floating,
          ),
        );
      }
    } finally {
      if (mounted) setState(() => _busy = false);
    }
    if (!mounted) return;
    if (!ok) {
      ScaffoldMessenger.of(context).showSnackBar(
        SnackBar(
          content: Text(_isFood
              ? 'Order already taken by another driver'
              : 'Ride already taken by another driver'),
          backgroundColor: AppColors.warning,
          behavior: SnackBarBehavior.floating,
        ),
      );
    }
  }

  Future<void> _decline() async {
    if (_busy) return;
    setState(() => _busy = true);
    _timer?.cancel();
    // Stop the looping alert sound immediately
    await _stopAlertSound();
    unawaited(FcmService.instance.cancelRideAlert());
    try {
      await context.read<DriverProvider>().declineRide(_requestId);
    } finally {
      if (mounted) setState(() => _busy = false);
    }
  }

  @override
  Widget build(BuildContext context) {
    final pending = context.watch<DriverProvider>().pendingRequest;
    if (pending == null && !_busy) {
      return const SizedBox.shrink();
    }

    final r = widget.request;
    final distance = (r['distance_km'] as num?)?.toDouble() ?? 0;
    final duration = (r['duration_min'] as num?)?.toInt() ?? 0;
    final fare = (r['fare'] as num?)?.toDouble() ?? 0;
    final earnings = (r['driver_earnings'] as num?)?.toDouble() ?? fare;
    final zoneSurcharge = (r['zone_surcharge'] as num?)?.toDouble() ?? 0;
    final paymentMethodRaw = (r['payment_method'] ?? 'cash').toString().toUpperCase();
    final payment = paymentMethodRaw.startsWith('CARD') ? 'CARD' : paymentMethodRaw;
    final customer = (r['customer_name'] ?? 'Customer').toString();
    final initial =
        customer.isNotEmpty ? customer[0].toUpperCase() : 'C';
    final progress = _secondsLeft / 30.0;
    final isFlash = r['is_flash'] == true;
    final isFood = r['is_food'] == true;
    final isMarket = r['is_market'] == true;
    final isB2b = r['is_back_to_back'] == true ||
        (context.watch<DriverProvider>().activeRide != null &&
            context.watch<DriverProvider>().activeRide!['status'] == 'started');
    final badgeIcon = isB2b
        ? Icons.electric_bolt_rounded
        : (isMarket
            ? Icons.storefront_rounded
            : isFood
                ? Icons.restaurant_rounded
                : (isFlash ? Icons.inventory_2_rounded : Icons.bolt_rounded));
    final badgeLabel = isB2b
        ? 'NEXT RIDE (BACK-TO-BACK)'
        : (isMarket
            ? 'MARKET DELIVERY'
            : isFood
                ? 'FOOD DELIVERY'
                : (isFlash ? 'PARCEL DELIVERY' : 'NEW RIDE'));

    if (widget.isCollapsed) {
      return Container(
        margin: const EdgeInsets.fromLTRB(12, 0, 12, 14),
        decoration: BoxDecoration(
          color: AppColors.surface,
          borderRadius: BorderRadius.circular(24),
          boxShadow: AppStyles.shadowLg,
        ),
        child: SafeArea(
          top: false,
          child: InkWell(
            onTap: widget.onToggleCollapse,
            borderRadius: BorderRadius.circular(24),
            child: Padding(
              padding: const EdgeInsets.symmetric(horizontal: 20, vertical: 14),
              child: Row(
                children: [
                  Container(
                    padding: const EdgeInsets.symmetric(horizontal: 10, vertical: 4),
                    decoration: BoxDecoration(
                      color: AppColors.primary.withOpacity(0.12),
                      borderRadius: BorderRadius.circular(100),
                    ),
                    child: Row(
                      mainAxisSize: MainAxisSize.min,
                      children: [
                        Icon(badgeIcon, color: AppColors.primary, size: 12),
                        const SizedBox(width: 4),
                        Text(
                          badgeLabel,
                          style: const TextStyle(
                            color: AppColors.primary,
                            fontWeight: FontWeight.w900,
                            fontSize: 10,
                            letterSpacing: 1.5,
                          ),
                        ),
                      ],
                    ),
                  ),
                  const SizedBox(width: 8),
                  Expanded(
                    child: Row(
                      mainAxisAlignment: MainAxisAlignment.center,
                      children: const [
                        Icon(Icons.keyboard_arrow_up_rounded, color: AppColors.primary, size: 20),
                        SizedBox(width: 4),
                        Text(
                          'TAP TO EXPAND',
                          style: TextStyle(
                            color: AppColors.primary,
                            fontWeight: FontWeight.w900,
                            fontSize: 10,
                            letterSpacing: 1.0,
                          ),
                        ),
                      ],
                    ),
                  ),
                  const SizedBox(width: 8),
                  Stack(
                    alignment: Alignment.center,
                    children: [
                      SizedBox(
                        width: 28,
                        height: 28,
                        child: CircularProgressIndicator(
                          value: progress.clamp(0.0, 1.0),
                          strokeWidth: 2.5,
                          color: _secondsLeft <= 10 ? AppColors.error : AppColors.primary,
                          backgroundColor: Colors.black12,
                        ),
                      ),
                      Text(
                        '$_secondsLeft',
                        style: const TextStyle(
                          color: AppColors.textPrimary,
                          fontWeight: FontWeight.w900,
                          fontSize: 10,
                        ),
                      ),
                    ],
                  ),
                ],
              ),
            ),
          ),
        ),
      );
    }

    return Container(
      margin: const EdgeInsets.fromLTRB(12, 0, 12, 14),
      decoration: BoxDecoration(
        color: AppColors.surface,
        borderRadius: BorderRadius.circular(32),
        boxShadow: AppStyles.shadowLg,
      ),
      child: SafeArea(
        top: false,
        child: Padding(
          padding: const EdgeInsets.fromLTRB(20, 18, 20, 20),
          child: Column(
            mainAxisSize: MainAxisSize.min,
            crossAxisAlignment: CrossAxisAlignment.start,
            children: [
              // Header with countdown
              Row(
                children: [
                  Container(
                    padding: const EdgeInsets.symmetric(horizontal: 10, vertical: 4),
                    decoration: BoxDecoration(
                      color: AppColors.primary.withOpacity(0.12),
                      borderRadius: BorderRadius.circular(100),
                    ),
                    child: Row(
                      mainAxisSize: MainAxisSize.min,
                      children: [
                        Icon(
                          badgeIcon,
                          color: AppColors.primary,
                          size: 12,
                        ),
                        const SizedBox(width: 4),
                        Text(
                          badgeLabel,
                          style: const TextStyle(
                            color: AppColors.primary,
                            fontWeight: FontWeight.w900,
                            fontSize: 10,
                            letterSpacing: 1.5,
                          ),
                        ),
                      ],
                    ),
                  ),
                  const Spacer(),
                  Stack(
                    alignment: Alignment.center,
                    children: [
                      SizedBox(
                        width: 36,
                        height: 36,
                        child: CircularProgressIndicator(
                          value: progress.clamp(0.0, 1.0),
                          strokeWidth: 3,
                          color: _secondsLeft <= 10
                              ? AppColors.error
                              : AppColors.primary,
                          backgroundColor: Colors.black12,
                        ),
                      ),
                      Text(
                        '$_secondsLeft',
                        style: const TextStyle(
                          color: AppColors.textPrimary,
                          fontWeight: FontWeight.w900,
                          fontSize: 12,
                        ),
                      ),
                    ],
                  ),
                ],
              ),
              if (isB2b) ...[
                const SizedBox(height: 12),
                Container(
                  padding: const EdgeInsets.symmetric(horizontal: 14, vertical: 10),
                  decoration: BoxDecoration(
                    color: const Color(0xFFFEF3C7),
                    borderRadius: BorderRadius.circular(14),
                    border: Border.all(color: const Color(0xFFF59E0B).withOpacity(0.4)),
                  ),
                  child: Row(
                    children: [
                      const Icon(Icons.info_outline_rounded, size: 18, color: Color(0xFFB45309)),
                      const SizedBox(width: 8),
                      Expanded(
                        child: Text(
                          r['current_drop_address'] != null && r['current_drop_address'].toString().isNotEmpty
                              ? 'Starts after drop-off at ${r['current_drop_address']}'
                              : 'Starts immediately after your current drop-off',
                          style: const TextStyle(
                            color: Color(0xFFB45309),
                            fontWeight: FontWeight.w700,
                            fontSize: 11,
                          ),
                        ),
                      ),
                    ],
                  ),
                ),
              ],
              if (r['lady_driver_requested'] == true) ...[
                const SizedBox(height: 12),
                Container(
                  padding: const EdgeInsets.symmetric(horizontal: 14, vertical: 10),
                  decoration: BoxDecoration(
                    color: AppColors.ladies.withOpacity(0.08),
                    borderRadius: BorderRadius.circular(14),
                    border: Border.all(color: AppColors.ladies.withOpacity(0.35)),
                  ),
                  child: const Row(
                    children: [
                      Icon(Icons.woman_rounded, size: 18, color: AppColors.ladies),
                      SizedBox(width: 8),
                      Expanded(
                        child: Text(
                          'Lady driver requested',
                          style: TextStyle(color: AppColors.ladies, fontWeight: FontWeight.w800, fontSize: 12),
                        ),
                      ),
                    ],
                  ),
                ),
              ],
              const SizedBox(height: 16),
              // Customer + fare
              Row(
                children: [
                  Container(
                    width: 44,
                    height: 44,
                    alignment: Alignment.center,
                    decoration: BoxDecoration(
                      color: AppColors.primary,
                      borderRadius: BorderRadius.circular(14),
                    ),
                    child: Text(
                      initial,
                      style: const TextStyle(
                        color: Colors.white,
                        fontWeight: FontWeight.w900,
                        fontSize: 18,
                      ),
                    ),
                  ),
                  const SizedBox(width: 12),
                  Expanded(
                    child: Column(
                      crossAxisAlignment: CrossAxisAlignment.start,
                      children: [
                        Text(
                          customer,
                          style: const TextStyle(
                            color: AppColors.textPrimary,
                            fontWeight: FontWeight.w900,
                            fontSize: 16,
                          ),
                        ),
                        Text(
                          '${(r['service_type'] ?? '').toString().toUpperCase()} • $payment',
                          style: const TextStyle(
                            color: AppColors.textSecondary,
                            fontWeight: FontWeight.w700,
                            fontSize: 11,
                            letterSpacing: 0.5,
                          ),
                        ),
                      ],
                    ),
                  ),
                  Column(
                    crossAxisAlignment: CrossAxisAlignment.end,
                    children: [
                      Text(
                        'Rs.${formatAmount(fare)}',
                        style: const TextStyle(
                          color: AppColors.primary,
                          fontWeight: FontWeight.w900,
                          fontSize: 22,
                          letterSpacing: -0.5,
                        ),
                      ),
                      Text(
                        'You earn Rs.${formatAmount(earnings)}',
                        style: const TextStyle(
                          color: AppColors.textSecondary,
                          fontWeight: FontWeight.w700,
                          fontSize: 10,
                        ),
                      ),
                      if (zoneSurcharge > 0)
                        Padding(
                          padding: const EdgeInsets.only(top: 2),
                          child: Text(
                            '+ Rs.${formatAmount(zoneSurcharge)} Zone Surge',
                            style: const TextStyle(
                              color: Color(0xFFFF8C00),
                              fontWeight: FontWeight.w900,
                              fontSize: 10,
                            ),
                          ),
                        ),
                    ],
                  ),
                ],
              ),
              // Food banner (only when this is a food delivery)
              if (isFood) ...[
                const SizedBox(height: 14),
                Container(
                  padding: const EdgeInsets.all(12),
                  decoration: BoxDecoration(
                    color: AppColors.primary.withOpacity(0.08),
                    borderRadius: BorderRadius.circular(14),
                    border: Border.all(color: AppColors.primary.withOpacity(0.2)),
                  ),
                  child: Row(
                    children: [
                      Container(
                        width: 38,
                        height: 38,
                        alignment: Alignment.center,
                        decoration: BoxDecoration(
                          color: AppColors.primary,
                          borderRadius: BorderRadius.circular(11),
                        ),
                        child: const Icon(
                          Icons.restaurant_rounded,
                          color: Colors.white,
                          size: 18,
                        ),
                      ),
                      const SizedBox(width: 10),
                      Expanded(
                        child: Column(
                          crossAxisAlignment: CrossAxisAlignment.start,
                          children: [
                            Text(
                              (r['restaurant_name'] ?? 'Restaurant').toString(),
                              maxLines: 1,
                              overflow: TextOverflow.ellipsis,
                              style: const TextStyle(
                                color: AppColors.textPrimary,
                                fontWeight: FontWeight.w900,
                                fontSize: 13,
                                letterSpacing: 0.2,
                              ),
                            ),
                            Text(
                              '${r['items_count'] ?? 0} item(s) • Order ${r['order_ref'] ?? ''}',
                              style: const TextStyle(
                                color: AppColors.textSecondary,
                                fontWeight: FontWeight.w700,
                                fontSize: 11,
                              ),
                            ),
                            if ((r['instructions'] ?? '').toString().isNotEmpty)
                              Padding(
                                padding: const EdgeInsets.only(top: 2),
                                child: Text(
                                  '"${r['instructions']}"',
                                  maxLines: 2,
                                  overflow: TextOverflow.ellipsis,
                                  style: const TextStyle(
                                    color: AppColors.textSecondary,
                                    fontStyle: FontStyle.italic,
                                    fontSize: 10,
                                  ),
                                ),
                              ),
                          ],
                        ),
                      ),
                    ],
                  ),
                ),
              ],
              // Parcel banner (only when this is a flash delivery)
              if (isFlash) ...[
                const SizedBox(height: 14),
                Container(
                  padding: const EdgeInsets.all(12),
                  decoration: BoxDecoration(
                    color: AppColors.primary.withOpacity(0.08),
                    borderRadius: BorderRadius.circular(14),
                    border: Border.all(color: AppColors.primary.withOpacity(0.2)),
                  ),
                  child: Row(
                    children: [
                      Container(
                        width: 38,
                        height: 38,
                        alignment: Alignment.center,
                        decoration: BoxDecoration(
                          color: AppColors.primary,
                          borderRadius: BorderRadius.circular(11),
                        ),
                        child: const Icon(
                          Icons.inventory_2_rounded,
                          color: Colors.white,
                          size: 18,
                        ),
                      ),
                      const SizedBox(width: 10),
                      Expanded(
                        child: Column(
                          crossAxisAlignment: CrossAxisAlignment.start,
                          children: [
                            Text(
                              '${(r['parcel_type'] ?? 'parcel').toString().toUpperCase()}'
                              '${r['parcel_weight_kg'] != null ? ' • ${r['parcel_weight_kg']} kg' : ''}',
                              style: const TextStyle(
                                color: AppColors.textPrimary,
                                fontWeight: FontWeight.w900,
                                fontSize: 12,
                                letterSpacing: 0.4,
                              ),
                            ),
                            if ((r['receiver_name'] ?? '').toString().isNotEmpty ||
                                (r['receiver_phone'] ?? '').toString().isNotEmpty)
                              Text(
                                'To: ${r['receiver_name'] ?? ''}'
                                '${(r['receiver_phone'] ?? '').toString().isNotEmpty ? ' • ${r['receiver_phone']}' : ''}',
                                style: const TextStyle(
                                  color: AppColors.textSecondary,
                                  fontWeight: FontWeight.w700,
                                  fontSize: 11,
                                ),
                              ),
                            if ((r['parcel_instructions'] ?? '').toString().isNotEmpty)
                              Padding(
                                padding: const EdgeInsets.only(top: 2),
                                child: Text(
                                  '“${r['parcel_instructions']}”',
                                  style: const TextStyle(
                                    color: AppColors.textSecondary,
                                    fontSize: 11,
                                    fontStyle: FontStyle.italic,
                                  ),
                                ),
                              ),
                          ],
                        ),
                      ),
                    ],
                  ),
                ),
              ],
              const SizedBox(height: 16),
              // Pickup + drop
              Container(
                padding: const EdgeInsets.all(14),
                decoration: BoxDecoration(
                  color: AppColors.surfaceMuted,
                  borderRadius: BorderRadius.circular(16),
                ),
                child: Column(
                  children: [
                    _addressRow(
                      icon: Icons.my_location_rounded,
                      color: AppColors.flash,
                      label: 'PICKUP',
                      value: (r['pickup_address'] ?? '').toString(),
                    ),
                    // BRD: CD-19 — intermediate stops in the expanded card
                    for (final stop in (r['stops'] as List? ?? const [])) ...[
                      Padding(
                        padding: const EdgeInsets.only(left: 13, top: 6, bottom: 6),
                        child: Column(
                          children: List.generate(
                            2,
                            (_) => Container(
                              margin: const EdgeInsets.only(bottom: 2),
                              width: 2,
                              height: 4,
                              color: Colors.black12,
                            ),
                          ),
                        ),
                      ),
                      _addressRow(
                        icon: Icons.pin_drop_rounded,
                        color: AppColors.warning,
                        label: 'STOP ${stop['order_index'] ?? ''}',
                        value: (stop['address'] ?? '').toString().isEmpty
                            ? 'Stop ${stop['order_index'] ?? ''}'
                            : stop['address'].toString(),
                      ),
                    ],
                    Padding(
                      padding: const EdgeInsets.only(left: 13, top: 6, bottom: 6),
                      child: Column(
                        children: List.generate(
                          2,
                          (_) => Container(
                            margin: const EdgeInsets.only(bottom: 2),
                            width: 2,
                            height: 4,
                            color: Colors.black12,
                          ),
                        ),
                      ),
                    ),
                    _addressRow(
                      icon: Icons.location_on_rounded,
                      color: AppColors.error,
                      label: 'DROP-OFF',
                      value: (r['drop_address'] ?? '').toString(),
                    ),
                  ],
                ),
              ),
              const SizedBox(height: 12),
              // Trip stats
              Row(
                children: [
                  _statChip(
                    icon: Icons.straighten_rounded,
                    label: '${distance.toStringAsFixed(1)} km',
                  ),
                  const SizedBox(width: 8),
                  _statChip(
                    icon: Icons.timer_rounded,
                    label: '$duration min',
                  ),
                ],
              ),
              const SizedBox(height: 18),
              // Actions
              Row(
                children: [
                  Expanded(
                    child: GestureDetector(
                      onTap: _busy ? null : _decline,
                      child: Container(
                        padding: const EdgeInsets.symmetric(vertical: 16),
                        alignment: Alignment.center,
                        decoration: BoxDecoration(
                          color: AppColors.surfaceMuted,
                          borderRadius: BorderRadius.circular(16),
                        ),
                        child: const Text(
                          'DECLINE',
                          style: TextStyle(
                            color: AppColors.textSecondary,
                            fontWeight: FontWeight.w900,
                            letterSpacing: 0.8,
                          ),
                        ),
                      ),
                    ),
                  ),
                  const SizedBox(width: 10),
                  Expanded(
                    flex: 2,
                    child: GestureDetector(
                      onTap: _busy ? null : _accept,
                      child: Container(
                        padding: const EdgeInsets.symmetric(vertical: 16),
                        alignment: Alignment.center,
                        decoration: BoxDecoration(
                          color: AppColors.primary,
                          borderRadius: BorderRadius.circular(16),
                          boxShadow: [
                            BoxShadow(
                              color: AppColors.primary.withOpacity(0.4),
                              blurRadius: 16,
                              offset: const Offset(0, 6),
                            ),
                          ],
                        ),
                        child: _busy
                            ? const SizedBox(
                                width: 22,
                                height: 22,
                                child: CircularProgressIndicator(
                                  color: Colors.white,
                                  strokeWidth: 3,
                                ),
                              )
                            : Row(
                                mainAxisAlignment: MainAxisAlignment.center,
                                children: [
                                  const Icon(Icons.check_rounded, color: Colors.white, size: 18),
                                  const SizedBox(width: 6),
                                  Text(
                                    isB2b ? 'ACCEPT NEXT RIDE' : 'ACCEPT RIDE',
                                    style: const TextStyle(
                                      color: Colors.white,
                                      fontWeight: FontWeight.w900,
                                      letterSpacing: 0.8,
                                    ),
                                  ),
                                ],
                              ),
                      ),
                    ),
                  ),
                ],
              ),
            ],
          ),
        ),
      ),
    );
  }

  Widget _addressRow({
    required IconData icon,
    required Color color,
    required String label,
    required String value,
  }) {
    return Row(
      crossAxisAlignment: CrossAxisAlignment.start,
      children: [
        Icon(icon, color: color, size: 16),
        const SizedBox(width: 8),
        Expanded(
          child: Column(
            crossAxisAlignment: CrossAxisAlignment.start,
            children: [
              Text(
                label,
                style: const TextStyle(
                  color: AppColors.textTertiary,
                  fontSize: 9,
                  fontWeight: FontWeight.w900,
                  letterSpacing: 1.2,
                ),
              ),
              Text(
                value,
                style: const TextStyle(
                  color: AppColors.textPrimary,
                  fontWeight: FontWeight.w900,
                  fontSize: 13,
                ),
                maxLines: 2,
                overflow: TextOverflow.ellipsis,
              ),
            ],
          ),
        ),
      ],
    );
  }

  Widget _statChip({required IconData icon, required String label}) {
    return Container(
      padding: const EdgeInsets.symmetric(horizontal: 10, vertical: 6),
      decoration: BoxDecoration(
        color: AppColors.surfaceMuted,
        borderRadius: BorderRadius.circular(10),
      ),
      child: Row(
        mainAxisSize: MainAxisSize.min,
        children: [
          Icon(icon, color: AppColors.textSecondary, size: 14),
          const SizedBox(width: 6),
          Text(
            label,
            style: const TextStyle(
              color: AppColors.textPrimary,
              fontWeight: FontWeight.w900,
              fontSize: 12,
            ),
          ),
        ],
      ),
    );
  }
}

class _Drawer extends StatelessWidget {
  final VoidCallback onHistory;
  final VoidCallback onDocuments;
  const _Drawer({required this.onHistory, required this.onDocuments});

  @override
  Widget build(BuildContext context) {
    final auth = context.watch<AuthProvider>();
    final driver = context.watch<DriverProvider>();
    final name = auth.fullName ?? 'Driver';
    final initial = name.isNotEmpty ? name[0].toUpperCase() : 'D';
    final profile = driver.profile ?? const <String, dynamic>{};
    final photoPath = profile['profile_photo']?.toString();
    final photoUrl = (photoPath != null && photoPath.isNotEmpty)
        ? (photoPath.startsWith('http') ? photoPath : '${ApiConfig.baseHost}$photoPath')
        : null;

    return Drawer(
      backgroundColor: _kPanel,
      child: Column(
        children: [
          // Blue gradient header
          Container(
            width: double.infinity,
            padding: EdgeInsets.fromLTRB(
                18, MediaQuery.of(context).padding.top + 16, 16, 22),
            decoration: const BoxDecoration(
              gradient: AppColors.primaryGradient,
              borderRadius: BorderRadius.vertical(bottom: Radius.circular(24)),
            ),
            child: Row(
              children: [
                Container(
                  width: 56,
                  height: 56,
                  alignment: Alignment.center,
                  decoration: BoxDecoration(
                    color: Colors.white,
                    shape: BoxShape.circle,
                    border: Border.all(color: Colors.white, width: 2),
                  ),
                  clipBehavior: Clip.antiAlias,
                  child: photoUrl != null
                      ? ClipOval(
                          child: Image.network(
                            photoUrl,
                            width: 56,
                            height: 56,
                            fit: BoxFit.cover,
                            errorBuilder: (_, __, ___) => _drawerInitial(initial),
                          ),
                        )
                      : _drawerInitial(initial),
                ),
                const SizedBox(width: 14),
                Expanded(
                  child: Text(
                    name,
                    maxLines: 1,
                    overflow: TextOverflow.ellipsis,
                    style: const TextStyle(
                      fontWeight: FontWeight.w900,
                      fontSize: 18,
                      color: Colors.white,
                    ),
                  ),
                ),
                GestureDetector(
                  onTap: () => _confirmLogout(context),
                  child: Container(
                    width: 44,
                    height: 44,
                    alignment: Alignment.center,
                    decoration: BoxDecoration(
                      color: Colors.black.withOpacity(0.65),
                      shape: BoxShape.circle,
                    ),
                    child: const Icon(Icons.logout_rounded,
                        color: Colors.white, size: 20),
                  ),
                ),
              ],
            ),
          ),
          // Menu list
          Expanded(
            child: ListView(
              padding: const EdgeInsets.symmetric(vertical: 8),
              children: [
                _drawerTile(
                  icon: Icons.person_outline_rounded,
                  label: 'Profile',
                  onTap: () {
                    Navigator.pop(context);
                    Navigator.push(
                      context,
                      MaterialPageRoute(
                          builder: (_) => const DriverProfileScreen()),
                    );
                  },
                ),
                _drawerTile(
                  icon: Icons.account_balance_wallet_outlined,
                  label: 'Earnings',
                  onTap: () {
                    Navigator.pop(context);
                    Navigator.push(
                      context,
                      MaterialPageRoute(
                          builder: (_) => const DriverEarningsScreen()),
                    );
                  },
                ),
                _drawerTile(
                  icon: Icons.notifications_outlined,
                  label: 'Notifications',
                  badgeCount: context.watch<NotificationsProvider>().unreadCount,
                  onTap: () {
                    Navigator.pop(context);
                    Navigator.push(
                      context,
                      MaterialPageRoute(
                          builder: (_) => const DriverNotificationsScreen()),
                    );
                  },
                ),
                _drawerTile(
                  icon: Icons.insights_rounded,
                  label: 'My performance',
                  onTap: onHistory,
                ),
                _drawerTile(
                  icon: Icons.badge_outlined,
                  label: 'KYC documents',
                  onTap: onDocuments,
                ),
                _drawerSwitchTile(
                  icon: Icons.stay_current_portrait_rounded,
                  label: 'Keep screen awake',
                  value: driver.keepScreenOn,
                  onChanged: (val) => driver.setKeepScreenOn(val),
                ),
                _drawerTile(
                  icon: Icons.swap_horiz_rounded,
                  label: 'Switch to User',
                  onTap: () {
                    Navigator.pop(context);
                    context.read<DriverProvider>().setInDriverApp(false);
                    context.read<AuthProvider>().toggleCustomerMode();
                  },
                ),
              ],
            ),
          ),
          // Settings + version footer
          _drawerTile(
            icon: Icons.settings_outlined,
            label: 'Settings and support',
            accent: true,
            chevronDown: true,
            onTap: () {
              Navigator.pop(context);
              Navigator.push(
                context,
                MaterialPageRoute(
                    builder: (_) => const SupportScreen(isDriver: true)),
              );
            },
          ),
          const SizedBox(height: 6),
          const Padding(
            padding: EdgeInsets.only(bottom: 16),
            child: AppVersionText(
              prefix: 'Version ',
              style: TextStyle(
                color: AppColors.textTertiary,
                fontWeight: FontWeight.w600,
                fontSize: 12,
              ),
            ),
          ),
        ],
      ),
    );
  }

  static Widget _drawerInitial(String initial) => Text(
        initial,
        style: const TextStyle(
          color: AppColors.primary,
          fontWeight: FontWeight.w900,
          fontSize: 24,
        ),
      );

  static Widget _drawerTile({
    required IconData icon,
    required String label,
    required VoidCallback onTap,
    bool accent = false,
    bool chevronDown = false,
    int badgeCount = 0,
  }) {
    return Material(
      color: Colors.transparent,
      child: InkWell(
        onTap: onTap,
        child: Padding(
          padding: const EdgeInsets.symmetric(horizontal: 22, vertical: 16),
          child: Row(
            children: [
              Icon(icon, color: AppColors.textPrimary, size: 24),
              const SizedBox(width: 18),
              Expanded(
                child: Row(
                  mainAxisSize: MainAxisSize.min,
                  children: [
                    Flexible(
                      child: Text(
                        label,
                        maxLines: 1,
                        overflow: TextOverflow.ellipsis,
                        style: const TextStyle(
                          color: AppColors.textPrimary,
                          fontWeight: FontWeight.w700,
                          fontSize: 15,
                        ),
                      ),
                    ),
                    if (accent) ...[
                      const SizedBox(width: 8),
                      const Icon(Icons.auto_awesome, color: AppColors.primaryLight, size: 14),
                    ],
                    if (badgeCount > 0) ...[
                      const SizedBox(width: 8),
                      Container(
                        padding: const EdgeInsets.symmetric(horizontal: 7, vertical: 2),
                        decoration: BoxDecoration(
                          color: AppColors.error,
                          borderRadius: BorderRadius.circular(100),
                        ),
                        child: Text(
                          '$badgeCount',
                          style: const TextStyle(
                            color: Colors.white,
                            fontSize: 11,
                            fontWeight: FontWeight.w900,
                          ),
                        ),
                      ),
                    ],
                  ],
                ),
              ),
              if (chevronDown) ...[
                const SizedBox(width: 8),
                const Icon(Icons.keyboard_arrow_down_rounded,
                    color: AppColors.textTertiary, size: 22),
              ],
            ],
          ),
        ),
      ),
    );
  }

  static Widget _drawerSwitchTile({
    required IconData icon,
    required String label,
    required bool value,
    required ValueChanged<bool> onChanged,
  }) {
    return Padding(
      padding: const EdgeInsets.symmetric(horizontal: 22, vertical: 8),
      child: Row(
        children: [
          Icon(icon, color: AppColors.textPrimary, size: 24),
          const SizedBox(width: 18),
          Expanded(
            child: Text(
              label,
              maxLines: 1,
              overflow: TextOverflow.ellipsis,
              style: const TextStyle(
                color: AppColors.textPrimary,
                fontWeight: FontWeight.w700,
                fontSize: 15,
              ),
            ),
          ),
          Switch(
            value: value,
            activeColor: AppColors.primary,
            onChanged: onChanged,
          ),
        ],
      ),
    );
  }

  static Future<void> _confirmLogout(BuildContext context) async {
    final yes = await showDialog<bool>(
      context: context,
      builder: (ctx) => AlertDialog(
        shape: RoundedRectangleBorder(borderRadius: BorderRadius.circular(20)),
        icon: const Icon(Icons.logout_rounded, color: AppColors.error, size: 36),
        title: const Text('Log out?', textAlign: TextAlign.center),
        content: const Text(
          'You will go offline and stop receiving ride requests until you log back in.',
          textAlign: TextAlign.center,
        ),
        actionsPadding: const EdgeInsets.fromLTRB(20, 0, 20, 20),
        actions: [
          Row(
            children: [
              Expanded(
                child: TextButton(
                  onPressed: () => Navigator.of(ctx).pop(false),
                  style: TextButton.styleFrom(
                    backgroundColor: AppColors.primary,
                    foregroundColor: Colors.white,
                    padding: const EdgeInsets.symmetric(vertical: 14),
                    shape: RoundedRectangleBorder(
                      borderRadius: BorderRadius.circular(100),
                    ),
                  ),
                  child: const Text(
                    'Cancel',
                    style: TextStyle(fontWeight: FontWeight.w700),
                  ),
                ),
              ),
              const SizedBox(width: 12),
              Expanded(
                child: ElevatedButton(
                  onPressed: () => Navigator.of(ctx).pop(true),
                  style: ElevatedButton.styleFrom(
                    backgroundColor: AppColors.error,
                    foregroundColor: Colors.white,
                    padding: const EdgeInsets.symmetric(vertical: 14),
                    elevation: 0,
                    shape: RoundedRectangleBorder(
                      borderRadius: BorderRadius.circular(100),
                    ),
                  ),
                  child: const Text(
                    'Log out',
                    style: TextStyle(fontWeight: FontWeight.w700),
                  ),
                ),
              ),
            ],
          ),
        ],
      ),
    );
    if (yes != true) return;
    if (!context.mounted) return;
    final driver = context.read<DriverProvider>();
    driver.setInDriverApp(false);
    if (driver.isOnline) {
      await driver.toggleOnline(false);
    }
    if (!context.mounted) return;
    await context.read<AuthProvider>().logout();
    if (context.mounted) Navigator.popUntil(context, (r) => r.isFirst);
  }
}

class _PendingApprovalScreen extends StatelessWidget {
  final Map<String, dynamic> profile;
  final Future<void> Function() onRefresh;
  final Future<void> Function() onLogout;

  const _PendingApprovalScreen({
    required this.profile,
    required this.onRefresh,
    required this.onLogout,
  });

  @override
  Widget build(BuildContext context) {
    return Theme(
      data: driverTheme(context),
      child: _buildScaffold(context),
    );
  }

  Widget _buildScaffold(BuildContext context) {
    return Scaffold(
      backgroundColor: kDriverBg,
      body: SafeArea(
        child: Padding(
          padding: const EdgeInsets.all(24),
          child: Column(
            crossAxisAlignment: CrossAxisAlignment.stretch,
            children: [
              const SizedBox(height: 30),
              Center(
                child: Container(
                  width: 120,
                  height: 120,
                  alignment: Alignment.center,
                  decoration: BoxDecoration(
                    gradient: AppColors.goldGradient,
                    shape: BoxShape.circle,
                    boxShadow: AppStyles.goldGlow,
                  ),
                  child: const Icon(Icons.hourglass_top_rounded,
                      color: Colors.black, size: 60),
                ),
              ),
              const SizedBox(height: 28),
              const Text(
                'Awaiting approval',
                textAlign: TextAlign.center,
                style: TextStyle(
                  fontSize: 26,
                  fontWeight: FontWeight.w900,
                  letterSpacing: -0.5,
                ),
              ),
              const SizedBox(height: 8),
              const Text(
                'Your registration was submitted. The admin will review and approve your account shortly.',
                textAlign: TextAlign.center,
                style: TextStyle(
                  color: AppColors.textSecondary,
                  fontWeight: FontWeight.w600,
                ),
              ),
              const SizedBox(height: 28),
              Container(
                padding: const EdgeInsets.all(16),
                decoration: BoxDecoration(
                  color: kDriverCard,
                  borderRadius: BorderRadius.circular(20),
                  border: Border.all(color: AppColors.divider),
                ),
                child: Column(
                  children: [
                    _row('Name', profile['full_name']?.toString() ?? '-'),
                    const Divider(height: 14, color: AppColors.divider),
                    _row('Phone', profile['phone_number']?.toString() ?? '-'),
                    const Divider(height: 14, color: AppColors.divider),
                    _row('Vehicle',
                        '${profile['vehicle_model'] ?? ''} (${profile['vehicle_number'] ?? ''})'),
                    const Divider(height: 14, color: AppColors.divider),
                    _row('Type',
                        (profile['vehicle_type'] ?? '').toString().toUpperCase()),
                    const Divider(height: 14, color: AppColors.divider),
                    _row('License', profile['license_number']?.toString() ?? '-'),
                  ],
                ),
              ),
              const Spacer(),
              PrimaryButton(
                label: 'REFRESH STATUS',
                icon: Icons.refresh_rounded,
                onPressed: onRefresh,
              ),
              const SizedBox(height: 10),
              TextButton(
                onPressed: onLogout,
                child: const Text(
                  'LOG OUT',
                  style: TextStyle(color: AppColors.error, fontWeight: FontWeight.w900),
                ),
              ),
            ],
          ),
        ),
      ),
    );
  }

  Widget _row(String k, String v) {
    return Row(
      children: [
        SizedBox(
          width: 80,
          child: Text(
            k,
            style: const TextStyle(
              fontWeight: FontWeight.w900,
              color: AppColors.textSecondary,
              fontSize: 11,
              letterSpacing: 1.2,
            ),
          ),
        ),
        Expanded(
          child: Text(
            v,
            style: const TextStyle(fontWeight: FontWeight.w900, fontSize: 13),
          ),
        ),
      ],
    );
  }
}


/// BRD: vertical HUD on the driver map — speed read-out, mute toggle, and
/// the SOS/incident quick-report. Floats over the map top-right.
class _DriverHUD extends StatelessWidget {
  final double speedKmh;
  final bool muted;
  final VoidCallback onToggleMute;
  final VoidCallback onReportIncident;
  final VoidCallback? onOpenNavigation;
  const _DriverHUD({
    required this.speedKmh,
    required this.muted,
    required this.onToggleMute,
    required this.onReportIncident,
    this.onOpenNavigation,
  });

  @override
  Widget build(BuildContext context) {
    return Column(
      crossAxisAlignment: CrossAxisAlignment.end,
      children: [
        // Speed pill
        Container(
          padding: const EdgeInsets.symmetric(horizontal: 12, vertical: 6),
          decoration: BoxDecoration(
            color: Colors.white,
            borderRadius: BorderRadius.circular(16),
            boxShadow: AppStyles.shadowSm,
          ),
          child: Row(
            mainAxisSize: MainAxisSize.min,
            children: [
              Text(
                speedKmh.toStringAsFixed(0),
                style: const TextStyle(
                  fontWeight: FontWeight.w900,
                  fontSize: 18,
                  color: AppColors.textPrimary,
                ),
              ),
              const SizedBox(width: 4),
              const Text('km/h',
                  style: TextStyle(
                    color: AppColors.textSecondary,
                    fontWeight: FontWeight.w900,
                    fontSize: 10,
                    letterSpacing: 0.6,
                  )),
            ],
          ),
        ),
        const SizedBox(height: 8),
        // Mute toggle
        GestureDetector(
          onTap: onToggleMute,
          child: Container(
            width: 44, height: 44,
            alignment: Alignment.center,
            decoration: BoxDecoration(
              color: muted ? AppColors.textTertiary : Colors.white,
              borderRadius: BorderRadius.circular(14),
              boxShadow: AppStyles.shadowSm,
            ),
            child: Icon(
              muted ? Icons.volume_off_rounded : Icons.volume_up_rounded,
              color: muted ? Colors.white : AppColors.textPrimary,
              size: 20,
            ),
          ),
        ),
        const SizedBox(height: 8),
        // Incident report
        GestureDetector(
          onTap: onReportIncident,
          child: Container(
            width: 44, height: 44,
            alignment: Alignment.center,
            decoration: BoxDecoration(
              color: AppColors.warning,
              borderRadius: BorderRadius.circular(14),
              boxShadow: AppStyles.shadowSm,
            ),
            child: const Icon(Icons.report_rounded, color: Colors.white, size: 22),
          ),
        ),
        if (onOpenNavigation != null) ...[
          const SizedBox(height: 8),
          GestureDetector(
            onTap: onOpenNavigation,
            child: Container(
              width: 44, height: 44,
              alignment: Alignment.center,
              decoration: BoxDecoration(
                color: AppColors.primaryDark,
                borderRadius: BorderRadius.circular(14),
                boxShadow: AppStyles.shadowSm,
              ),
              child: const Icon(Icons.navigation_rounded, color: Colors.white, size: 22),
            ),
          ),
        ],
      ],
    );
  }
}

class _StopWaitingTimerWidget extends StatefulWidget {
  final String arrivedAtIso;
  final int freeWaitSeconds;
  final double excessRatePerMinute;

  const _StopWaitingTimerWidget({
    Key? key,
    required this.arrivedAtIso,
    this.freeWaitSeconds = 180,
    this.excessRatePerMinute = 5.0,
  }) : super(key: key);

  @override
  State<_StopWaitingTimerWidget> createState() => _StopWaitingTimerWidgetState();
}

class _StopWaitingTimerWidgetState extends State<_StopWaitingTimerWidget> {
  Timer? _ticker;
  late DateTime _arrivedAt;

  @override
  void initState() {
    super.initState();
    _arrivedAt = DateTime.tryParse(widget.arrivedAtIso)?.toUtc() ?? DateTime.now().toUtc();
    _ticker = Timer.periodic(const Duration(seconds: 1), (_) {
      if (mounted) setState(() {});
    });
  }

  @override
  void didUpdateWidget(covariant _StopWaitingTimerWidget oldWidget) {
    super.didUpdateWidget(oldWidget);
    if (oldWidget.arrivedAtIso != widget.arrivedAtIso) {
      _arrivedAt = DateTime.tryParse(widget.arrivedAtIso)?.toUtc() ?? DateTime.now().toUtc();
    }
  }

  @override
  void dispose() {
    _ticker?.cancel();
    super.dispose();
  }

  String _formatSeconds(int sec) {
    final m = (sec ~/ 60).toString().padLeft(2, '0');
    final s = (sec % 60).toString().padLeft(2, '0');
    return '$m:$s';
  }

  @override
  Widget build(BuildContext context) {
    final now = DateTime.now().toUtc();
    final waitedSec = math.max(0, now.difference(_arrivedAt).inSeconds);
    final freeSec = widget.freeWaitSeconds;
    final isExcess = waitedSec > freeSec;

    if (!isExcess) {
      final remaining = freeSec - waitedSec;
      return Container(
        margin: const EdgeInsets.only(bottom: 12),
        padding: const EdgeInsets.symmetric(horizontal: 14, vertical: 10),
        decoration: BoxDecoration(
          color: const Color(0xFFEFF6FF),
          borderRadius: BorderRadius.circular(12),
          border: Border.all(color: const Color(0xFFBFDBFE)),
        ),
        child: Row(
          children: [
            const Icon(Icons.timer_rounded, size: 20, color: Color(0xFF2563EB)),
            const SizedBox(width: 10),
            Expanded(
              child: Column(
                crossAxisAlignment: CrossAxisAlignment.start,
                children: [
                  const Text(
                    'Free Waiting Window',
                    style: TextStyle(
                      fontSize: 11,
                      fontWeight: FontWeight.bold,
                      color: Color(0xFF1E40AF),
                      letterSpacing: 0.3,
                    ),
                  ),
                  const SizedBox(height: 2),
                  Text(
                    'Total wait: ${_formatSeconds(waitedSec)} (Free: ${_formatSeconds(remaining)} left)',
                    style: const TextStyle(
                      fontSize: 12,
                      fontWeight: FontWeight.w700,
                      color: Color(0xFF1E3A8A),
                    ),
                  ),
                ],
              ),
            ),
            Container(
              padding: const EdgeInsets.symmetric(horizontal: 8, vertical: 4),
              decoration: BoxDecoration(
                color: const Color(0xFF2563EB),
                borderRadius: BorderRadius.circular(8),
              ),
              child: Text(
                _formatSeconds(remaining),
                style: const TextStyle(
                  color: Colors.white,
                  fontWeight: FontWeight.w900,
                  fontSize: 13,
                ),
              ),
            ),
          ],
        ),
      );
    } else {
      final excessSec = waitedSec - freeSec;
      final excessMin = (excessSec + 59) ~/ 60;
      final charge = excessMin * widget.excessRatePerMinute;
      return Container(
        margin: const EdgeInsets.only(bottom: 12),
        padding: const EdgeInsets.symmetric(horizontal: 14, vertical: 10),
        decoration: BoxDecoration(
          color: const Color(0xFFFFFBEB),
          borderRadius: BorderRadius.circular(12),
          border: Border.all(color: const Color(0xFFFDE68A), width: 1.5),
        ),
        child: Row(
          children: [
            const Icon(Icons.warning_amber_rounded, size: 22, color: Color(0xFFD97706)),
            const SizedBox(width: 10),
            Expanded(
              child: Column(
                crossAxisAlignment: CrossAxisAlignment.start,
                children: [
                  const Text(
                    'Excess Wait Time Charged',
                    style: TextStyle(
                      fontSize: 11,
                      fontWeight: FontWeight.bold,
                      color: Color(0xFFB45309),
                      letterSpacing: 0.3,
                    ),
                  ),
                  const SizedBox(height: 2),
                  Text(
                    'Wait: ${_formatSeconds(waitedSec)} (+${_formatSeconds(excessSec)} excess)',
                    style: const TextStyle(
                      fontSize: 12,
                      fontWeight: FontWeight.w700,
                      color: Color(0xFF92400E),
                    ),
                  ),
                ],
              ),
            ),
            Container(
              padding: const EdgeInsets.symmetric(horizontal: 10, vertical: 4),
              decoration: BoxDecoration(
                color: const Color(0xFFD97706),
                borderRadius: BorderRadius.circular(8),
              ),
              child: Text(
                '+Rs.${formatAmount(charge, 2)}',
                style: const TextStyle(
                  color: Colors.white,
                  fontWeight: FontWeight.w900,
                  fontSize: 13,
                ),
              ),
            ),
          ],
        ),
      );
    }
  }
}
