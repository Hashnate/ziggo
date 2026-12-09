import 'package:flutter/material.dart';

import '../../../app/app_colors.dart';
import '../../../app/app_styles.dart';
import '../../../core/utils/amount_format.dart';

/// PickMe-style "new order" pop-up for restaurants and market stalls: what was
/// ordered, for how much, and big Accept / Reject buttons. It closes itself
/// once the order is no longer waiting (answered on another screen or phone,
/// or auto-cancelled). The bell keeps ringing until the order is answered.
Future<void> showIncomingOrderSheet(
  BuildContext context, {
  required Map<String, dynamic> order,
  required String title,
  required Listenable changes,
  required bool Function() stillWaiting,
  required Future<Map<String, dynamic>?> Function() loadDetail,
  required Future<String?> Function() onAccept,
  required Future<String?> Function(String reason) onReject,
  required List<String> rejectReasons,
  required VoidCallback onViewDetails,
  required String acceptedMessage,
}) {
  return showModalBottomSheet<void>(
    context: context,
    useRootNavigator: true,
    isScrollControlled: true,
    isDismissible: false,
    enableDrag: false,
    backgroundColor: Colors.transparent,
    builder: (_) => _IncomingOrderSheet(
      order: order,
      title: title,
      changes: changes,
      stillWaiting: stillWaiting,
      loadDetail: loadDetail,
      onAccept: onAccept,
      onReject: onReject,
      rejectReasons: rejectReasons,
      onViewDetails: onViewDetails,
      acceptedMessage: acceptedMessage,
    ),
  );
}

class _IncomingOrderSheet extends StatefulWidget {
  final Map<String, dynamic> order;
  final String title;
  final Listenable changes;
  final bool Function() stillWaiting;
  final Future<Map<String, dynamic>?> Function() loadDetail;
  final Future<String?> Function() onAccept;
  final Future<String?> Function(String reason) onReject;
  final List<String> rejectReasons;
  final VoidCallback onViewDetails;
  final String acceptedMessage;

  const _IncomingOrderSheet({
    required this.order,
    required this.title,
    required this.changes,
    required this.stillWaiting,
    required this.loadDetail,
    required this.onAccept,
    required this.onReject,
    required this.rejectReasons,
    required this.onViewDetails,
    required this.acceptedMessage,
  });

  @override
  State<_IncomingOrderSheet> createState() => _IncomingOrderSheetState();
}

class _IncomingOrderSheetState extends State<_IncomingOrderSheet>
    with SingleTickerProviderStateMixin {
  late final AnimationController _pulse = AnimationController(
    vsync: this,
    duration: const Duration(milliseconds: 900),
  )..repeat(reverse: true);

  List<Map<String, dynamic>> _items = const [];
  bool _busy = false;
  bool _askingReason = false;
  bool _closed = false;
  String? _error;

  @override
  void initState() {
    super.initState();
    widget.changes.addListener(_closeIfAnswered);
    _loadItems();
  }

  @override
  void dispose() {
    widget.changes.removeListener(_closeIfAnswered);
    _pulse.dispose();
    super.dispose();
  }

  Future<void> _loadItems() async {
    final detail = await widget.loadDetail();
    final raw = detail?['items'];
    if (!mounted || raw is! List) return;
    setState(() => _items = raw.whereType<Map>().map((m) => Map<String, dynamic>.from(m)).toList());
  }

  void _close() {
    if (_closed || !mounted) return;
    _closed = true;
    Navigator.of(context).pop();
  }

  void _closeIfAnswered() {
    if (!mounted || _busy || _askingReason || widget.stillWaiting()) return;
    final error = _error;
    final messenger = ScaffoldMessenger.maybeOf(context);
    _close();
    if (error != null) {
      messenger?.showSnackBar(
        SnackBar(
          content: Text(error),
          backgroundColor: AppColors.error,
          behavior: SnackBarBehavior.floating,
        ),
      );
    }
  }

  Future<void> _accept() async {
    setState(() {
      _busy = true;
      _error = null;
    });
    final err = await widget.onAccept();
    if (!mounted) return;
    if (err == null) {
      final messenger = ScaffoldMessenger.maybeOf(context);
      _close();
      messenger?.showSnackBar(
        SnackBar(
          content: Text(widget.acceptedMessage),
          backgroundColor: AppColors.success,
          behavior: SnackBarBehavior.floating,
        ),
      );
      return;
    }
    setState(() {
      _busy = false;
      _error = err;
    });
    _closeIfAnswered();
  }

  Future<void> _reject() async {
    _askingReason = true;
    final reason = await askRejectReason(context, widget.rejectReasons);
    _askingReason = false;
    if (!mounted) return;
    if (reason == null) {
      _closeIfAnswered();
      return;
    }
    setState(() {
      _busy = true;
      _error = null;
    });
    final err = await widget.onReject(reason);
    if (!mounted) return;
    if (err == null) {
      final messenger = ScaffoldMessenger.maybeOf(context);
      _close();
      messenger?.showSnackBar(
        const SnackBar(
          content: Text('Order rejected. The customer has been told.'),
          behavior: SnackBarBehavior.floating,
        ),
      );
      return;
    }
    setState(() {
      _busy = false;
      _error = err;
    });
    _closeIfAnswered();
  }

  void _viewDetails() {
    _close();
    widget.onViewDetails();
  }

  @override
  Widget build(BuildContext context) {
    final o = widget.order;
    final amount = formatAmount(o['final_amount'] as num? ?? 0);
    final selfPickup = o['is_self_pickup'] == true;
    final address = (o['delivery_address'] ?? '').toString();
    final instructions = (o['instructions'] ?? '').toString().trim();
    final customer = (o['customer_name'] ?? o['customer_phone'] ?? 'Customer').toString();
    final payment = (o['payment_method'] ?? '').toString().toUpperCase();

    return Container(
      decoration: const BoxDecoration(
        color: Colors.white,
        borderRadius: BorderRadius.vertical(top: Radius.circular(AppStyles.radiusLg)),
      ),
      child: SafeArea(
        top: false,
        child: ConstrainedBox(
          constraints: BoxConstraints(maxHeight: MediaQuery.of(context).size.height * 0.85),
          child: SingleChildScrollView(
            padding: const EdgeInsets.fromLTRB(20, 12, 20, 20),
            child: Column(
              mainAxisSize: MainAxisSize.min,
              crossAxisAlignment: CrossAxisAlignment.stretch,
              children: [
                Center(
                  child: Container(
                    width: 44,
                    height: 5,
                    decoration: BoxDecoration(
                      color: AppColors.divider,
                      borderRadius: BorderRadius.circular(100),
                    ),
                  ),
                ),
                const SizedBox(height: 16),
                Row(
                  children: [
                    ScaleTransition(
                      scale: Tween(begin: 0.9, end: 1.1).animate(_pulse),
                      child: Container(
                        width: 52,
                        height: 52,
                        alignment: Alignment.center,
                        decoration: BoxDecoration(
                          color: AppColors.success.withValues(alpha: 0.14),
                          shape: BoxShape.circle,
                        ),
                        child: const Icon(Icons.notifications_active_rounded,
                            color: AppColors.success, size: 28),
                      ),
                    ),
                    const SizedBox(width: 14),
                    Expanded(
                      child: Column(
                        crossAxisAlignment: CrossAxisAlignment.start,
                        children: [
                          Text(
                            widget.title.toUpperCase(),
                            style: const TextStyle(
                              fontSize: 12,
                              fontWeight: FontWeight.w900,
                              letterSpacing: 1.2,
                              color: AppColors.success,
                            ),
                          ),
                          const SizedBox(height: 2),
                          Text(
                            (o['order_ref'] ?? '').toString(),
                            style: const TextStyle(
                              fontSize: 18,
                              fontWeight: FontWeight.w900,
                              letterSpacing: 0.4,
                            ),
                          ),
                        ],
                      ),
                    ),
                    Text(
                      'Rs.$amount',
                      style: const TextStyle(
                        fontSize: 22,
                        fontWeight: FontWeight.w900,
                        color: AppColors.primary,
                      ),
                    ),
                  ],
                ),
                const SizedBox(height: 16),
                if (_items.isNotEmpty)
                  Container(
                    padding: const EdgeInsets.all(12),
                    margin: const EdgeInsets.only(bottom: 12),
                    decoration: BoxDecoration(
                      color: AppColors.surfaceMuted,
                      borderRadius: BorderRadius.circular(AppStyles.radiusXs),
                    ),
                    child: Column(
                      crossAxisAlignment: CrossAxisAlignment.start,
                      children: [for (final it in _items) _ItemLine(item: it)],
                    ),
                  ),
                _InfoLine(icon: Icons.person_rounded, text: customer),
                _InfoLine(
                  icon: selfPickup ? Icons.storefront_rounded : Icons.place_rounded,
                  text: selfPickup ? 'Self pickup' : address,
                ),
                if (payment.isNotEmpty) _InfoLine(icon: Icons.payments_rounded, text: payment),
                if (instructions.isNotEmpty)
                  _InfoLine(icon: Icons.sticky_note_2_rounded, text: instructions),
                if (_error != null)
                  Container(
                    margin: const EdgeInsets.only(top: 8),
                    padding: const EdgeInsets.all(12),
                    decoration: BoxDecoration(
                      color: AppColors.error.withValues(alpha: 0.1),
                      borderRadius: BorderRadius.circular(AppStyles.radiusXs),
                    ),
                    child: Text(
                      _error!,
                      style: const TextStyle(
                        color: AppColors.error,
                        fontWeight: FontWeight.w700,
                      ),
                    ),
                  ),
                const SizedBox(height: 18),
                SizedBox(
                  height: 56,
                  child: ElevatedButton(
                    onPressed: _busy ? null : _accept,
                    style: ElevatedButton.styleFrom(
                      backgroundColor: AppColors.success,
                      foregroundColor: Colors.white,
                      elevation: 0,
                      shape: RoundedRectangleBorder(
                        borderRadius: BorderRadius.circular(AppStyles.radiusSm),
                      ),
                    ),
                    child: _busy
                        ? const SizedBox(
                            width: 22,
                            height: 22,
                            child: CircularProgressIndicator(strokeWidth: 2.5, color: Colors.white),
                          )
                        : const Text(
                            'ACCEPT ORDER',
                            style: TextStyle(fontSize: 16, fontWeight: FontWeight.w900, letterSpacing: 0.8),
                          ),
                  ),
                ),
                const SizedBox(height: 10),
                Row(
                  children: [
                    Expanded(
                      child: OutlinedButton(
                        onPressed: _busy ? null : _reject,
                        style: OutlinedButton.styleFrom(
                          foregroundColor: AppColors.error,
                          side: const BorderSide(color: AppColors.error),
                          padding: const EdgeInsets.symmetric(vertical: 14),
                          shape: RoundedRectangleBorder(
                            borderRadius: BorderRadius.circular(AppStyles.radiusSm),
                          ),
                        ),
                        child: const Text('REJECT', style: TextStyle(fontWeight: FontWeight.w900)),
                      ),
                    ),
                    const SizedBox(width: 10),
                    Expanded(
                      child: TextButton(
                        onPressed: _busy ? null : _viewDetails,
                        style: TextButton.styleFrom(
                          padding: const EdgeInsets.symmetric(vertical: 14),
                        ),
                        child: const Text('View details', style: TextStyle(fontWeight: FontWeight.w800)),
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
}

class _ItemLine extends StatelessWidget {
  final Map<String, dynamic> item;
  const _ItemLine({required this.item});

  @override
  Widget build(BuildContext context) {
    final qty = item['quantity'] ?? 1;
    final half = item['portion'] == 'half' ? ' (half)' : '';
    final unit = (item['unit'] ?? '').toString();
    final notes = (item['notes'] ?? '').toString().trim();
    return Padding(
      padding: const EdgeInsets.symmetric(vertical: 3),
      child: Column(
        crossAxisAlignment: CrossAxisAlignment.start,
        children: [
          Text(
            '$qty × ${item['name'] ?? ''}$half${unit.isNotEmpty ? ' · $unit' : ''}',
            style: const TextStyle(fontWeight: FontWeight.w800, fontSize: 14),
          ),
          if (notes.isNotEmpty)
            Text(
              notes,
              style: const TextStyle(color: AppColors.textSecondary, fontSize: 12),
            ),
        ],
      ),
    );
  }
}

class _InfoLine extends StatelessWidget {
  final IconData icon;
  final String text;
  const _InfoLine({required this.icon, required this.text});

  @override
  Widget build(BuildContext context) {
    if (text.trim().isEmpty) return const SizedBox.shrink();
    return Padding(
      padding: const EdgeInsets.symmetric(vertical: 4),
      child: Row(
        crossAxisAlignment: CrossAxisAlignment.start,
        children: [
          Icon(icon, size: 18, color: AppColors.textSecondary),
          const SizedBox(width: 10),
          Expanded(
            child: Text(
              text,
              style: const TextStyle(fontWeight: FontWeight.w600, color: AppColors.textPrimary),
            ),
          ),
        ],
      ),
    );
  }
}

/// Reason picker for rejecting an order: a preset reason, or a note.
Future<String?> askRejectReason(BuildContext context, List<String> reasons) {
  final note = TextEditingController();
  String? picked;
  return showDialog<String>(
    context: context,
    builder: (ctx) => StatefulBuilder(
      builder: (ctx, setLocal) {
        final typed = note.text.trim();
        final preset = picked == 'Other' ? null : picked;
        final reason = preset != null && typed.isNotEmpty
            ? '$preset: $typed'
            : (typed.isNotEmpty ? typed : preset);
        return AlertDialog(
          shape: RoundedRectangleBorder(borderRadius: BorderRadius.circular(20)),
          title: const Text('Reject order'),
          content: SingleChildScrollView(
            child: Column(
              mainAxisSize: MainAxisSize.min,
              crossAxisAlignment: CrossAxisAlignment.start,
              children: [
                const Text(
                  'Tell the customer why. Wallet payments and points are refunded automatically.',
                  style: TextStyle(fontSize: 13, color: AppColors.textSecondary),
                ),
                const SizedBox(height: 14),
                Wrap(
                  spacing: 8,
                  runSpacing: 8,
                  children: [
                    for (final r in reasons)
                      ChoiceChip(
                        label: Text(r),
                        selected: picked == r,
                        onSelected: (_) => setLocal(() => picked = r),
                        selectedColor: AppColors.error.withValues(alpha: 0.14),
                        labelStyle: TextStyle(
                          fontWeight: FontWeight.w800,
                          fontSize: 12,
                          color: picked == r ? AppColors.error : AppColors.textPrimary,
                        ),
                      ),
                  ],
                ),
                const SizedBox(height: 14),
                TextField(
                  controller: note,
                  maxLines: 2,
                  onChanged: (_) => setLocal(() {}),
                  decoration: InputDecoration(
                    labelText: picked == 'Other' ? 'Reason' : 'Note (optional)',
                    hintText: 'A short message for the customer',
                  ),
                ),
              ],
            ),
          ),
          actionsPadding: const EdgeInsets.fromLTRB(20, 0, 20, 20),
          actions: [
            Row(
              children: [
                Expanded(
                  child: TextButton(
                    onPressed: () => Navigator.pop(ctx),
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
                    style: ElevatedButton.styleFrom(
                      backgroundColor: AppColors.error,
                      foregroundColor: Colors.white,
                      disabledBackgroundColor: AppColors.error.withValues(alpha: 0.4),
                      disabledForegroundColor: Colors.white70,
                      padding: const EdgeInsets.symmetric(vertical: 14),
                      minimumSize: const Size(0, 48),
                      elevation: 0,
                      shape: RoundedRectangleBorder(
                        borderRadius: BorderRadius.circular(100),
                      ),
                    ),
                    onPressed: reason == null ? null : () => Navigator.pop(ctx, reason),
                    child: const Text(
                      'Reject',
                      style: TextStyle(fontWeight: FontWeight.w700),
                    ),
                  ),
                ),
              ],
            ),
          ],
        );
      },
    ),
  );
}
