import 'dart:async';
import 'dart:io';

import 'package:flutter/foundation.dart';
import 'package:flutter/material.dart';
import 'package:flutter/services.dart';

import '../../../app/app_colors.dart';
import '../../../app/app_styles.dart';

/// Alerts restaurant and market owners when Android notification permission or
/// battery optimization settings can silence incoming order bells in Doze mode
/// or while using other apps.
class MerchantAlertHealthBanner extends StatefulWidget {
  const MerchantAlertHealthBanner({super.key});

  @override
  State<MerchantAlertHealthBanner> createState() =>
      _MerchantAlertHealthBannerState();
}

class _MerchantAlertHealthBannerState extends State<MerchantAlertHealthBanner>
    with WidgetsBindingObserver {
  static const MethodChannel _channel =
      MethodChannel('lk.ziggo.app/device_settings');

  bool _notificationsEnabled = true;
  bool _ignoringBattery = true;
  bool _dismissedBattery = false;

  @override
  void initState() {
    super.initState();
    WidgetsBinding.instance.addObserver(this);
    unawaited(_refreshStatus());
  }

  @override
  void dispose() {
    WidgetsBinding.instance.removeObserver(this);
    super.dispose();
  }

  @override
  void didChangeAppLifecycleState(AppLifecycleState state) {
    if (state == AppLifecycleState.resumed) {
      unawaited(_refreshStatus());
    }
  }

  Future<void> _refreshStatus() async {
    if (kIsWeb || !Platform.isAndroid) return;
    try {
      final res = await _channel.invokeMapMethod<String, dynamic>(
        'getNotificationAndBatteryStatus',
      );
      if (!mounted || res == null) return;
      setState(() {
        _notificationsEnabled = res['notificationsEnabled'] != false;
        _ignoringBattery = res['ignoringBatteryOptimizations'] != false;
      });
    } catch (_) {}
  }

  Future<void> _openSettings(String method) async {
    try {
      await _channel.invokeMethod<bool>(method);
    } catch (_) {}
  }

  @override
  Widget build(BuildContext context) {
    if (kIsWeb || !Platform.isAndroid) return const SizedBox.shrink();

    if (!_notificationsEnabled) {
      return _BannerCard(
        color: AppColors.error,
        icon: Icons.notifications_off_rounded,
        title: 'Order notifications are turned off',
        subtitle: 'Enable notifications so new orders ring even when the screen is off.',
        buttonLabel: 'Enable',
        onAction: () => _openSettings('openNotificationSettings'),
      );
    }

    if (!_ignoringBattery && !_dismissedBattery) {
      return _BannerCard(
        color: AppColors.warning,
        icon: Icons.battery_alert_rounded,
        title: 'Allow unrestricted battery for order alerts',
        subtitle:
            'Set Ziggo to "Unrestricted" / "Don\'t optimize" so orders ring in Doze mode or other apps.',
        buttonLabel: 'Settings',
        onAction: () => _openSettings('openBatterySettings'),
        onDismiss: () => setState(() => _dismissedBattery = true),
      );
    }

    return const SizedBox.shrink();
  }
}

class _BannerCard extends StatelessWidget {
  const _BannerCard({
    required this.color,
    required this.icon,
    required this.title,
    required this.subtitle,
    required this.buttonLabel,
    required this.onAction,
    this.onDismiss,
  });

  final Color color;
  final IconData icon;
  final String title;
  final String subtitle;
  final String buttonLabel;
  final VoidCallback onAction;
  final VoidCallback? onDismiss;

  @override
  Widget build(BuildContext context) {
    return Container(
      margin: const EdgeInsets.fromLTRB(16, 10, 16, 0),
      padding: const EdgeInsets.symmetric(horizontal: 12, vertical: 10),
      decoration: BoxDecoration(
        color: color.withOpacity(0.10),
        borderRadius: BorderRadius.circular(AppStyles.radiusMd),
        border: Border.all(color: color.withOpacity(0.35)),
      ),
      child: Row(
        children: [
          Icon(icon, color: color, size: 22),
          const SizedBox(width: 10),
          Expanded(
            child: Column(
              crossAxisAlignment: CrossAxisAlignment.start,
              children: [
                Text(
                  title,
                  style: const TextStyle(
                    fontSize: 12.5,
                    fontWeight: FontWeight.w800,
                    color: AppColors.textPrimary,
                  ),
                ),
                const SizedBox(height: 2),
                Text(
                  subtitle,
                  style: const TextStyle(
                    fontSize: 11.5,
                    color: AppColors.textSecondary,
                  ),
                ),
              ],
            ),
          ),
          const SizedBox(width: 8),
          TextButton(
            onPressed: onAction,
            style: TextButton.styleFrom(
              backgroundColor: color,
              foregroundColor: Colors.white,
              padding: const EdgeInsets.symmetric(horizontal: 12, vertical: 6),
              minimumSize: Size.zero,
              tapTargetSize: MaterialTapTargetSize.shrinkWrap,
              shape: RoundedRectangleBorder(
                borderRadius: BorderRadius.circular(10),
              ),
            ),
            child: Text(
              buttonLabel,
              style: const TextStyle(fontSize: 12, fontWeight: FontWeight.w700),
            ),
          ),
          if (onDismiss != null)
            IconButton(
              onPressed: onDismiss,
              icon: const Icon(Icons.close_rounded, size: 18),
              color: AppColors.textSecondary,
              padding: const EdgeInsets.only(left: 4),
              constraints: const BoxConstraints(),
            ),
        ],
      ),
    );
  }
}
