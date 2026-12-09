import 'package:flutter/material.dart';

import '../../../app/app_colors.dart';
import '../../../app/app_styles.dart';
import '../../../core/utils/amount_format.dart';

/// Shows a modal popup when a restaurant or market vendor rejects an order,
/// mirroring the ride-cancellation flow with the rejection reason and a button
/// returning the customer to the restaurant or market home screen.
Future<void> showOrderRejectedDialog({
  required BuildContext context,
  required String title,
  required String orderRef,
  required String backLabel,
  required VoidCallback onBack,
  String? placeName,
  String? reason,
  num? amount,
  String? paymentMethod,
  String? paymentStatus,
}) {
  return showDialog<void>(
    context: context,
    barrierDismissible: false,
    builder: (ctx) => Dialog(
      backgroundColor: Colors.white,
      shape: RoundedRectangleBorder(
        borderRadius: BorderRadius.circular(AppStyles.radiusLg),
      ),
      child: Padding(
        padding: const EdgeInsets.fromLTRB(20, 24, 20, 20),
        child: OrderRejectedContent(
          title: title,
          orderRef: orderRef,
          placeName: placeName,
          reason: reason,
          amount: amount,
          paymentMethod: paymentMethod,
          paymentStatus: paymentStatus,
          backLabel: backLabel,
          onBack: () {
            Navigator.of(ctx).pop();
            onBack();
          },
        ),
      ),
    ),
  );
}

/// Reusable rejection summary card used inside the rejection popup and the
/// cancelled state of order tracking screens.
class OrderRejectedContent extends StatelessWidget {
  final String title;
  final String orderRef;
  final String? placeName;
  final String? reason;
  final num? amount;
  final String? paymentMethod;
  final String? paymentStatus;
  final String backLabel;
  final VoidCallback onBack;

  const OrderRejectedContent({
    super.key,
    required this.title,
    required this.orderRef,
    required this.backLabel,
    required this.onBack,
    this.placeName,
    this.reason,
    this.amount,
    this.paymentMethod,
    this.paymentStatus,
  });

  @override
  Widget build(BuildContext context) {
    final cleanReason = (reason ?? '').trim();
    final cleanPlace = (placeName ?? '').trim();
    final subtitle = cleanPlace.isNotEmpty
        ? 'Order $orderRef · $cleanPlace'
        : 'Order $orderRef';

    final method = (paymentMethod ?? '').trim().toLowerCase();
    final paidStatus = (paymentStatus ?? '').trim().toLowerCase();
    final String refundNote;
    if (paidStatus == 'refunded' && amount != null && amount! > 0) {
      refundNote =
          'Rs.${formatAmount(amount!)} has been refunded to your wallet. Sorry about that — you can place another order.';
    } else if (method == 'cash') {
      refundNote =
          'Sorry about that. No payment was taken — you can place another order.';
    } else {
      refundNote =
          'Sorry about that. If you paid via wallet, your amount has been refunded.';
    }

    return Column(
      mainAxisSize: MainAxisSize.min,
      crossAxisAlignment: CrossAxisAlignment.start,
      children: [
        Row(
          children: [
            Container(
              width: 48,
              height: 48,
              decoration: BoxDecoration(
                color: AppColors.error.withValues(alpha: 0.1),
                shape: BoxShape.circle,
              ),
              child: const Icon(
                Icons.cancel_rounded,
                color: AppColors.error,
                size: 28,
              ),
            ),
            const SizedBox(width: 14),
            Expanded(
              child: Column(
                crossAxisAlignment: CrossAxisAlignment.start,
                children: [
                  Text(
                    title,
                    style: const TextStyle(
                      fontSize: 18,
                      fontWeight: FontWeight.w900,
                      color: AppColors.textPrimary,
                    ),
                  ),
                  if (orderRef.isNotEmpty)
                    Text(
                      subtitle,
                      style: const TextStyle(
                        fontSize: 13,
                        fontWeight: FontWeight.w600,
                        color: AppColors.textSecondary,
                      ),
                    ),
                ],
              ),
            ),
          ],
        ),
        if (cleanReason.isNotEmpty) ...[
          const SizedBox(height: 18),
          Container(
            width: double.infinity,
            padding: const EdgeInsets.all(14),
            decoration: BoxDecoration(
              color: AppColors.error.withValues(alpha: 0.06),
              borderRadius: BorderRadius.circular(AppStyles.radiusSm),
            ),
            child: Column(
              crossAxisAlignment: CrossAxisAlignment.start,
              children: [
                const Text(
                  'REASON',
                  style: TextStyle(
                    fontSize: 11,
                    fontWeight: FontWeight.w900,
                    letterSpacing: 1.2,
                    color: AppColors.error,
                  ),
                ),
                const SizedBox(height: 4),
                Text(
                  cleanReason,
                  style: const TextStyle(
                    fontSize: 15,
                    fontWeight: FontWeight.w700,
                    color: AppColors.textPrimary,
                  ),
                ),
              ],
            ),
          ),
        ],
        const SizedBox(height: 12),
        Text(
          refundNote,
          style: const TextStyle(
            fontSize: 13,
            fontWeight: FontWeight.w600,
            color: AppColors.textSecondary,
            height: 1.4,
          ),
        ),
        const SizedBox(height: 20),
        PrimaryButton(label: backLabel, gold: true, onPressed: onBack),
      ],
    );
  }
}
