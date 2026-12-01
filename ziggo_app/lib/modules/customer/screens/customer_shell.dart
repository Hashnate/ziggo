import 'package:flutter/material.dart';
import 'package:geolocator/geolocator.dart';
import 'package:provider/provider.dart';

import '../../../app/app_colors.dart';
import '../../../core/notifications/fcm_service.dart';
import '../../../core/notifications/notification_router.dart';
import '../../../core/services/location_intent_service.dart';
import '../../../core/widgets/curved_navbar.dart';
import '../../../core/widgets/guest_login_prompt.dart';
import '../../auth/auth_provider.dart';
import '../food_provider.dart';
import 'fare_estimate_screen.dart';
import 'home_screen.dart';
import 'market_home_screen.dart';
import 'notifications_screen.dart';
import 'profile_screen.dart';
import 'saved_addresses_screen.dart';
import 'ride_history_screen.dart';
import 'promotions_screen.dart';
import 'wallet_screen.dart';
import 'support_screen.dart';
import 'subscription_screen.dart';

/// 5-tab shell wrapping the customer experience with a Foodix-style floating
/// navbar. Slots: 0 Mart · 1 Rides · 2 Home (raised center) · 3 Alerts · 4 Profile.
class CustomerShell extends StatefulWidget {
  const CustomerShell({super.key});

  @override
  State<CustomerShell> createState() => CustomerShellState();
}

class CustomerShellState extends State<CustomerShell> {
  final GlobalKey<ScaffoldState> _scaffoldKey = GlobalKey<ScaffoldState>();

  // Home is the center slot and the default landing tab.
  int _index = 2;

  void goToTab(int i) => setState(() => _index = i);

  late final List<Widget> _screens;

  @override
  void initState() {
    super.initState();
    _screens = [
      // Mart and Rides are opened as full-screen routes (see navbar onTap), so
      // these slots are never shown — placeholders keep the navbar's indices.
      // (A hidden Rides screen here used to look the address up on every app
      // start and resume, and poll /driver/nearby every 6 s, for nobody.)
      const SizedBox.shrink(),
      const SizedBox.shrink(),
      HomeScreen(onMenu: () => _scaffoldKey.currentState?.openDrawer()),
      const NotificationsScreen(),
      const ProfileScreen(),
    ];
    WidgetsBinding.instance.addPostFrameCallback((_) {
      _ensureLocationReady();
      LocationIntentService.instance.init(context);
      final pending = FcmService.instance.consumePendingClick();
      if (pending != null) {
        NotificationRouter.handleNotification(pending.data);
      } else {
        final pendingData = FcmService.instance.consumePendingDataClick();
        if (pendingData != null) {
          NotificationRouter.handleNotification(pendingData);
        }
      }
    });
  }

  void _open(Widget screen) {
    Navigator.push(context, MaterialPageRoute(builder: (_) => screen));
  }

  Future<void> _ensureLocationReady() async {
    if (!mounted) return;

    if (!await Geolocator.isLocationServiceEnabled()) {
      if (!mounted) return;
      final open = await _showLocationDialog(
        title: 'Turn on location',
        message:
            'Ziggo needs your location to find nearby rides, restaurants and shops. Please turn on Location services.',
        actionLabel: 'Open settings',
      );
      if (open == true) {
        await Geolocator.openLocationSettings();
      }
      return;
    }

    var perm = await Geolocator.checkPermission();
    final hadPermission = perm == LocationPermission.always || perm == LocationPermission.whileInUse;
    if (perm == LocationPermission.denied) {
      perm = await Geolocator.requestPermission();
    }

    if (!hadPermission &&
        (perm == LocationPermission.always || perm == LocationPermission.whileInUse) &&
        mounted) {
      context.read<FoodProvider>().fetchHome();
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
          TextButton(
            onPressed: () => Navigator.of(ctx).pop(false),
            child: const Text('Not now', style: TextStyle(color: AppColors.textSecondary, fontWeight: FontWeight.w600)),
          ),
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

  @override
  Widget build(BuildContext context) {
    return PopScope(
      canPop: _index == 2,
      onPopInvokedWithResult: (didPop, result) {
        if (didPop) return;
        if (_index != 2) {
          setState(() => _index = 2);
        }
      },
      child: Scaffold(
        key: _scaffoldKey,
        backgroundColor: AppColors.background,
        extendBody: true,
        body: IndexedStack(
          index: _index,
          children: _screens,
        ),
        bottomNavigationBar: CurvedNavbar(
          currentIndex: _index,
          onTap: (i) async {
            if (i == 2) {
              setState(() => _index = 2);
              return;
            }
            final auth = context.read<AuthProvider>();
            if (auth.isGuest && (i == 4 || i == 3)) {
              await GuestLoginPrompt.ensureAuthenticated(
                context,
                message: 'Please sign in or create an account to access your profile, notifications, and account settings.',
              );
              return;
            }
            setState(() => _index = 2);
            if (i == 0) {
              _open(const MarketHomeScreen());
            } else if (i == 1) {
              _open(const FareEstimateScreen());
            } else if (i == 3) {
              _open(const NotificationsScreen());
            } else if (i == 4) {
              _open(const ProfileScreen());
            }
          },
        ),
      ),
    );
  }
}
