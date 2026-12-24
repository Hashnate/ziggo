import 'dart:async';

import 'package:flutter/material.dart';
import 'package:provider/provider.dart';

import '../../../app/app_colors.dart';
import '../../../app/app_styles.dart';
import 'package:qr_flutter/qr_flutter.dart';
import '../booking_provider.dart';
import '../food_provider.dart';
import '../food_ui.dart';
import 'checkout_screen.dart';
import '../../../core/utils/amount_format.dart';

class RestaurantDetailScreen extends StatefulWidget {
  final int restaurantId;
  const RestaurantDetailScreen({super.key, required this.restaurantId});

  @override
  State<RestaurantDetailScreen> createState() => _RestaurantDetailScreenState();
}

class _RestaurantDetailScreenState extends State<RestaurantDetailScreen> {
  late Future<Map<String, dynamic>?> _detailFuture;
  final ScrollController _scrollCtrl = ScrollController();
  final TextEditingController _searchCtrl = TextEditingController();
  final Map<String, GlobalKey> _sectionKeys = {};
  StreamSubscription? _adminSub;
  String _search = '';
  int _activeCategoryIndex = 0;

  @override
  void initState() {
    super.initState();
    _detailFuture = context.read<FoodProvider>().fetchRestaurantDetail(widget.restaurantId);
    _adminSub = context.read<BookingProvider>().adminUpdates.listen((data) {
      if (!mounted) return;
      final rid = data['restaurant_id'];
      if (rid == null || rid == widget.restaurantId) {
        _reloadDetail();
      }
    });
  }

  Future<void> _reloadDetail() async {
    final future = context.read<FoodProvider>().fetchRestaurantDetail(widget.restaurantId);
    if (mounted) {
      setState(() => _detailFuture = future);
    }
    await future;
  }

  @override
  void dispose() {
    _adminSub?.cancel();
    _searchCtrl.dispose();
    _scrollCtrl.dispose();
    super.dispose();
  }

  GlobalKey _keyFor(String id) => _sectionKeys.putIfAbsent(id, () => GlobalKey());

  Widget _topBackButton({VoidCallback? onTap}) {
    return Positioned(
      top: MediaQuery.of(context).padding.top + 10,
      left: 16,
      child: GestureDetector(
        onTap: onTap ?? () => Navigator.pop(context),
        child: Container(
          width: 38,
          height: 38,
          decoration: BoxDecoration(
            color: Colors.white,
            shape: BoxShape.circle,
            boxShadow: AppStyles.shadowSm,
            border: Border.all(color: AppColors.divider.withOpacity(0.6)),
          ),
          child: const Icon(Icons.arrow_back_rounded, color: AppColors.textPrimary, size: 20),
        ),
      ),
    );
  }

  @override
  Widget build(BuildContext context) {
    final food = context.watch<FoodProvider>();
    return Scaffold(
      backgroundColor: Colors.white,
      body: FutureBuilder<Map<String, dynamic>?>(
        future: _detailFuture,
        builder: (_, snap) {
          if (snap.connectionState != ConnectionState.done) {
            return Stack(
              children: [
                _topBackButton(),
                const Center(child: CircularProgressIndicator(color: AppColors.primary)),
              ],
            );
          }
          final r = snap.data;
          if (r == null) {
            return Stack(
              children: [
                _topBackButton(),
                Center(
                  child: Padding(
                    padding: const EdgeInsets.symmetric(horizontal: 24),
                    child: Column(
                      mainAxisSize: MainAxisSize.min,
                      children: [
                        Container(
                          width: 80,
                          height: 80,
                          decoration: const BoxDecoration(
                            color: AppColors.surfaceMuted,
                            shape: BoxShape.circle,
                          ),
                          child: const Icon(
                            Icons.restaurant_rounded,
                            size: 40,
                            color: AppColors.textTertiary,
                          ),
                        ),
                        const SizedBox(height: 16),
                        const Text(
                          'Restaurant not found',
                          style: TextStyle(
                            color: AppColors.textSecondary,
                            fontWeight: FontWeight.w700,
                            fontSize: 16,
                          ),
                        ),
                        const SizedBox(height: 20),
                        ElevatedButton.icon(
                          onPressed: () {
                            if (Navigator.of(context).canPop()) {
                              Navigator.of(context).popUntil((route) => route.isFirst);
                            }
                          },
                          icon: const Icon(Icons.arrow_back_rounded, size: 18),
                          label: const Text(
                            'Return to Home',
                            style: TextStyle(fontWeight: FontWeight.w700),
                          ),
                          style: ElevatedButton.styleFrom(
                            backgroundColor: AppColors.primary,
                            foregroundColor: Colors.white,
                            padding: const EdgeInsets.symmetric(horizontal: 24, vertical: 12),
                            shape: RoundedRectangleBorder(
                              borderRadius: BorderRadius.circular(24),
                            ),
                            elevation: 0,
                          ),
                        ),
                      ],
                    ),
                  ),
                ),
              ],
            );
          }

          final items = (r['items'] as List).cast<Map<String, dynamic>>();

          final byCat = <int, List<Map<String, dynamic>>>{};
          for (final it in items) {
            final cid = (it['category_id'] as int?) ?? 0;
            byCat.putIfAbsent(cid, () => []).add(it);
          }

          final categories = List<Map<String, dynamic>>.from(
            (r['categories'] as List).cast<Map<String, dynamic>>(),
          );
          if (byCat[0]?.isNotEmpty ?? false) {
            categories.add({
              'id': 0,
              'name': 'Other',
              'description': 'Other items',
            });
          }

          // Popular Picks come from the backend (most-ordered available items).
          final byId = {for (final it in items) it['id'] as int: it};
          final popularPicks = ((r['popular_item_ids'] as List?) ?? const [])
              .map((e) => byId[e as int])
              .whereType<Map<String, dynamic>>()
              .toList();

           final tabs = <MapEntry<String, dynamic>>[];
          if (popularPicks.isNotEmpty) {
            tabs.add(const MapEntry('Popular Picks', 'popular'));
          }
          for (final cat in categories) {
            final id = cat['id'] as int;
            if ((byCat[id] ?? const []).isNotEmpty) {
              tabs.add(MapEntry(cat['name']?.toString() ?? '', cat));
            }
          }

          if (_activeCategoryIndex >= tabs.length) {
            _activeCategoryIndex = 0;
          }
          final activeTab = tabs.isNotEmpty ? tabs[_activeCategoryIndex] : null;

          final searching = _search.isNotEmpty;

          return RefreshIndicator(
            onRefresh: _reloadDetail,
            child: CustomScrollView(
              controller: _scrollCtrl,
              physics: const AlwaysScrollableScrollPhysics(),
              slivers: [
              // 1. Cover Image Header (NOT an appbar, just a sliver that scrolls away)
              SliverToBoxAdapter(
                child: _buildHeader(r, food),
              ),

              // 2. Restaurant Info Text & Search
              SliverToBoxAdapter(
                child: _buildInfoSection(r),
              ),

              if (searching)
                ..._buildSearchResults(items, r)
              else ...[
                // 3. Popular Picks (real, most-ordered)
                if (popularPicks.isNotEmpty && activeTab?.value == 'popular')
                  SliverToBoxAdapter(
                    child: _buildPopularPicks(popularPicks, r),
                  ),

                // 4. Sticky Category Tabs
                if (tabs.isNotEmpty)
                  SliverPersistentHeader(
                    pinned: true,
                    delegate: _StickyHeaderDelegate(
                      minHeight: 50,
                      maxHeight: 50,
                      child: Container(
                        color: Colors.white,
                        alignment: Alignment.centerLeft,
                        child: _buildCategoryTabs(tabs),
                      ),
                    ),
                  ),

                // 5. Category Lists
                if (activeTab != null && activeTab.value != 'popular')
                  _buildCategorySlivers(activeTab.value, byCat, r),
              ],
              ],
            ),
          );
        },
      ),
      floatingActionButton: _buildCartFab(food),
      floatingActionButtonLocation: FloatingActionButtonLocation.centerFloat,
    );
  }

  // ----------- WIDGET BUILDERS -----------

  Widget _buildHeader(Map<String, dynamic> r, FoodProvider food) {
    final coverUrl = r['cover_url']?.toString() ?? r['image_url']?.toString();
    final logoUrl = r['image_url']?.toString();
    final firstLetter = (r['name']?.toString() ?? 'R').substring(0, 1).toUpperCase();
    final isFav = food.isFavorite(r['id'] as int);

    return Stack(
      clipBehavior: Clip.none,
      children: [
        // Cover Image
        Container(
          height: 200,
          width: double.infinity,
          color: AppColors.surfaceMuted,
          child: coverUrl != null 
             ? Image.network(resolveFoodAsset(coverUrl) ?? '', fit: BoxFit.cover, errorBuilder: (_,__,___)=>const SizedBox())
             : const SizedBox(),
        ),
        // Action Buttons (Back & Icons)
        Positioned(
          top: MediaQuery.of(context).padding.top + 10,
          left: 16,
          right: 16,
          child: Row(
            mainAxisAlignment: MainAxisAlignment.spaceBetween,
            children: [
              _circleBtn(Icons.arrow_back_rounded, () => Navigator.pop(context)),
              Row(
                children: [
                  _circleBtn(
                    isFav ? Icons.favorite_rounded : Icons.favorite_border_rounded, 
                    () => food.toggleFavorite(r['id'] as int),
                    color: isFav ? Colors.red : Colors.black87,
                  ),
                  const SizedBox(width: 12),
                  _circleBtn(Icons.qr_code_2_rounded, () => _showPayQrCode(context, r)),
                ],
              ),
            ],
          ),
        ),
        // Logo (Overlapping)
        Positioned(
          bottom: -35,
          right: 16,
          child: Container(
            width: 70,
            height: 70,
            decoration: BoxDecoration(
              color: Colors.white,
              shape: BoxShape.circle,
              boxShadow: AppStyles.shadowSm,
              border: Border.all(color: Colors.white, width: 3),
              image: logoUrl != null ? DecorationImage(image: NetworkImage(resolveFoodAsset(logoUrl) ?? ''), fit: BoxFit.cover) : null,
            ),
            child: logoUrl == null 
               ? Center(child: Text(firstLetter, style: const TextStyle(fontWeight: FontWeight.w900, fontSize: 24)))
               : null,
          ),
        ),
      ],
    );
  }

  Widget _circleBtn(IconData icon, VoidCallback onTap, {Color color = Colors.black87}) {
    return GestureDetector(
      onTap: onTap,
      child: Container(
        width: 38,
        height: 38,
        decoration: BoxDecoration(
          color: Colors.white.withOpacity(0.8),
          shape: BoxShape.circle,
        ),
        child: Icon(icon, color: color, size: 20),
      ),
    );
  }

  Widget _buildInfoSection(Map<String, dynamic> r) {
    final ratingStr = formatRating(r['rating'] as num?);
    final cuisine = r['cuisine']?.toString();
    final eta = r['eta_minutes'];
    final isOpenNow = r['is_open_now'] == true;
    // The delivery price starts at the restaurant's delivery fee, or at its
    // pickup fee when it has none, and grows with the distance.
    final ownFee = (r['delivery_fee'] as num?)?.toDouble() ?? 0;
    final startFee = ownFee > 0 ? ownFee : (r['pickup_fee'] as num?)?.toDouble() ?? 70.0;

    return Padding(
      padding: const EdgeInsets.fromLTRB(16, 42, 16, 0),
      child: Column(
        crossAxisAlignment: CrossAxisAlignment.start,
        children: [
          Row(
            children: [
              Expanded(
                child: Text(r['name']?.toString() ?? '', style: const TextStyle(fontWeight: FontWeight.w900, fontSize: 22)),
              ),
              const SizedBox(width: 8),
              _openBadge(isOpenNow),
            ],
          ),
          if (cuisine != null && cuisine.isNotEmpty) ...[
            const SizedBox(height: 4),
            Text(cuisine, style: const TextStyle(color: AppColors.textSecondary, fontSize: 13, fontWeight: FontWeight.w700)),
          ],
          const SizedBox(height: 6),
          Row(
            children: [
              const Icon(Icons.location_on, size: 14, color: AppColors.textTertiary),
              const SizedBox(width: 4),
              Expanded(
                child: Text(
                   r['address']?.toString() ?? 'Location details not available',
                   style: const TextStyle(color: AppColors.textSecondary, fontSize: 13, fontWeight: FontWeight.w600),
                   maxLines: 1, overflow: TextOverflow.ellipsis,
                ),
              ),
            ],
          ),
          const SizedBox(height: 12),
          Row(
            children: [
              Icon(Icons.star_rounded, size: 16, color: ratingStr != null ? AppColors.warning : AppColors.textTertiary),
              const SizedBox(width: 4),
              Text(ratingStr ?? 'New', style: const TextStyle(color: AppColors.textPrimary, fontSize: 12, fontWeight: FontWeight.w800)),
              const Padding(padding: EdgeInsets.symmetric(horizontal: 8), child: Text('•', style: TextStyle(color: AppColors.textTertiary))),
              const Icon(Icons.timer_rounded, size: 14, color: AppColors.textTertiary),
              const SizedBox(width: 4),
              Text('Est: $eta mins', style: const TextStyle(color: AppColors.textSecondary, fontSize: 12, fontWeight: FontWeight.w600)),
              const Padding(padding: EdgeInsets.symmetric(horizontal: 8), child: Text('•', style: TextStyle(color: AppColors.textTertiary))),
              Flexible(
                child: Text(
                  'Fee: from ${formatRs(startFee)}',
                  style: const TextStyle(color: AppColors.textSecondary, fontSize: 12, fontWeight: FontWeight.w600),
                  maxLines: 1, overflow: TextOverflow.ellipsis,
                ),
              ),
            ],
          ),
          const SizedBox(height: 20),
          // Search Bar (filters this restaurant's menu)
          Container(
            height: 48,
            decoration: BoxDecoration(
              color: AppColors.surfaceMuted,
              borderRadius: BorderRadius.circular(12),
            ),
            padding: const EdgeInsets.symmetric(horizontal: 14),
            child: Row(
              children: [
                const Icon(Icons.search_rounded, color: AppColors.textTertiary, size: 22),
                const SizedBox(width: 10),
                Expanded(
                  child: TextField(
                    controller: _searchCtrl,
                    onChanged: (v) => setState(() => _search = v.trim()),
                    textInputAction: TextInputAction.search,
                    style: const TextStyle(
                      fontSize: 14,
                      fontWeight: FontWeight.w600,
                      color: AppColors.textPrimary,
                    ),
                    decoration: InputDecoration(
                      isDense: true,
                      filled: false,
                      contentPadding: EdgeInsets.zero,
                      border: InputBorder.none,
                      enabledBorder: InputBorder.none,
                      focusedBorder: InputBorder.none,
                      hintText: 'Search in ${r['name']}',
                      hintStyle: const TextStyle(
                        color: AppColors.textTertiary,
                        fontSize: 14,
                        fontWeight: FontWeight.w500,
                      ),
                    ),
                  ),
                ),
                if (_search.isNotEmpty)
                  GestureDetector(
                    onTap: () {
                      _searchCtrl.clear();
                      setState(() => _search = '');
                      FocusScope.of(context).unfocus();
                    },
                    child: const Padding(
                      padding: EdgeInsets.only(left: 8),
                      child: Icon(Icons.close_rounded, color: AppColors.textTertiary, size: 20),
                    ),
                  ),
              ],
            ),
          ),
          const SizedBox(height: 24),
        ],
      ),
    );
  }

  Widget _openBadge(bool isOpenNow) {
    final color = isOpenNow ? AppColors.success : AppColors.error;
    return Container(
      padding: const EdgeInsets.symmetric(horizontal: 10, vertical: 5),
      decoration: BoxDecoration(
        color: color.withOpacity(0.12),
        borderRadius: BorderRadius.circular(100),
      ),
      child: Row(
        mainAxisSize: MainAxisSize.min,
        children: [
          Container(width: 7, height: 7, decoration: BoxDecoration(color: color, shape: BoxShape.circle)),
          const SizedBox(width: 6),
          Text(
            isOpenNow ? 'Open' : 'Closed',
            style: TextStyle(color: color, fontWeight: FontWeight.w900, fontSize: 11),
          ),
        ],
      ),
    );
  }

  Widget _buildPopularPicks(List<Map<String, dynamic>> items, Map<String, dynamic> r) {
    return Column(
      crossAxisAlignment: CrossAxisAlignment.start,
      children: [
        Padding(
          key: _keyFor('popular'),
          padding: const EdgeInsets.fromLTRB(16, 4, 16, 8),
          child: const Row(
            children: [
               Icon(Icons.star_rounded, color: AppColors.warning, size: 20),
               SizedBox(width: 8),
               Text('Popular Picks', style: TextStyle(fontWeight: FontWeight.w900, fontSize: 18)),
            ],
          ),
        ),
        for (final it in items) DishTile(item: it, restaurant: r),
        const SizedBox(height: 8),
      ],
    );
  }

  // Tabs are built from the real sections: an optional Popular Picks tab plus
  // every category that actually has items. Tapping filters by category.
  Widget _buildCategoryTabs(List<MapEntry<String, dynamic>> tabs) {
    return SingleChildScrollView(
      scrollDirection: Axis.horizontal,
      padding: const EdgeInsets.symmetric(horizontal: 16),
      child: Row(
        children: [
          for (var i = 0; i < tabs.length; i++)
            _catTab(tabs[i].key, i),
        ],
      ),
    );
  }

  Widget _catTab(String name, int index) {
    final active = _activeCategoryIndex == index;
    return GestureDetector(
      onTap: () => setState(() => _activeCategoryIndex = index),
      child: Container(
        margin: const EdgeInsets.only(right: 8),
        padding: const EdgeInsets.symmetric(horizontal: 16, vertical: 8),
        decoration: BoxDecoration(
          color: active ? AppColors.textPrimary : Colors.white,
          borderRadius: BorderRadius.circular(20),
          border: Border.all(color: active ? AppColors.textPrimary : AppColors.cardBorder),
        ),
        child: Text(
          name,
          style: TextStyle(
            color: active ? Colors.white : AppColors.textSecondary,
            fontWeight: active ? FontWeight.w900 : FontWeight.w700,
            fontSize: 13,
          ),
        ),
      ),
    );
  }

  Widget _buildCategorySlivers(
    dynamic activeCategory,
    Map<int, List<Map<String, dynamic>>> byCat,
    Map<String, dynamic> r,
  ) {
    final children = <Widget>[];
    if (activeCategory is Map<String, dynamic>) {
      final id = activeCategory['id'] as int;
      final catItems = byCat[id] ?? const [];
      if (catItems.isNotEmpty) {
        children.add(Padding(
          padding: const EdgeInsets.fromLTRB(16, 20, 16, 8),
          child: Text(
            activeCategory['name']?.toString().toUpperCase() ?? '',
            style: const TextStyle(fontWeight: FontWeight.w900, fontSize: 18),
          ),
        ));
        for (final it in catItems) {
          children.add(DishTile(item: it, restaurant: r));
        }
      }
    }
    children.add(const SizedBox(height: 100));
    return SliverToBoxAdapter(
      child: Column(
        crossAxisAlignment: CrossAxisAlignment.start,
        children: children,
      ),
    );
  }

  List<Widget> _buildSearchResults(List<Map<String, dynamic>> items, Map<String, dynamic> r) {
    final q = _search.toLowerCase();
    final results = items.where((it) {
      final name = it['name']?.toString().toLowerCase() ?? '';
      final desc = it['description']?.toString().toLowerCase() ?? '';
      return name.contains(q) || desc.contains(q);
    }).toList();

    if (results.isEmpty) {
      return [
        SliverToBoxAdapter(
          child: Padding(
            padding: const EdgeInsets.fromLTRB(24, 40, 24, 40),
            child: Column(
              children: [
                const Icon(Icons.search_off_rounded, size: 48, color: AppColors.textTertiary),
                const SizedBox(height: 12),
                Text(
                  'No items match "$_search"',
                  textAlign: TextAlign.center,
                  style: const TextStyle(color: AppColors.textSecondary, fontWeight: FontWeight.w700),
                ),
              ],
            ),
          ),
        ),
      ];
    }
    return [
      SliverList(
        delegate: SliverChildListDelegate([
          const Padding(
            padding: EdgeInsets.fromLTRB(16, 4, 16, 8),
            child: Text('RESULTS', style: TextStyle(fontWeight: FontWeight.w900, fontSize: 14, color: AppColors.textTertiary, letterSpacing: 0.5)),
          ),
          for (final it in results) DishTile(item: it, restaurant: r),
          const SizedBox(height: 100),
        ]),
      ),
    ];
  }

  Widget? _buildCartFab(FoodProvider food) {
    if (food.cart.isEmpty || food.activeRestaurantId != widget.restaurantId) return null;
    return Padding(
      padding: const EdgeInsets.only(bottom: 4),
      child: GestureDetector(
        onTap: () => Navigator.push(
          context,
          MaterialPageRoute(builder: (_) => const CheckoutScreen()),
        ),
        child: Container(
          height: 60,
          margin: const EdgeInsets.symmetric(horizontal: 16),
          padding: const EdgeInsets.symmetric(horizontal: 18),
          decoration: BoxDecoration(
            color: AppColors.primary,
            borderRadius: BorderRadius.circular(16),
            boxShadow: AppStyles.shadowLg,
          ),
          child: Row(
            children: [
              Container(
                padding: const EdgeInsets.symmetric(horizontal: 10, vertical: 6),
                decoration: BoxDecoration(
                  color: Colors.white.withOpacity(0.2),
                  borderRadius: BorderRadius.circular(8),
                ),
                child: Text(
                  '${food.cartCount}',
                  style: const TextStyle(color: Colors.white, fontWeight: FontWeight.w900, fontSize: 13),
                ),
              ),
              const SizedBox(width: 12),
              const Text('View cart', style: TextStyle(color: Colors.white, fontWeight: FontWeight.w900, fontSize: 15)),
              const Spacer(),
              Text('Rs.${formatAmount(food.cartTotal)}', style: const TextStyle(color: Colors.white, fontWeight: FontWeight.w900, fontSize: 15)),
            ],
          ),
        ),
      ),
    );
  }

  void _showPayQrCode(BuildContext context, Map<String, dynamic> restaurant) {
    final qrData = 'ziggopay://pay?type=restaurant&id=${restaurant['id']}';
    showDialog(
      context: context,
      builder: (ctx) => Dialog(
        shape: RoundedRectangleBorder(borderRadius: BorderRadius.circular(24)),
        child: Padding(
          padding: const EdgeInsets.symmetric(horizontal: 24, vertical: 20),
          child: Column(
            mainAxisSize: MainAxisSize.min,
            children: [
              const SizedBox(height: 8),
              Text(
                restaurant['name']?.toString() ?? 'Merchant',
                style: const TextStyle(fontWeight: FontWeight.w900, fontSize: 18),
                textAlign: TextAlign.center,
              ),
              const SizedBox(height: 4),
              const Text(
                'Scan to Pay QR Code',
                style: TextStyle(color: AppColors.textTertiary, fontSize: 12),
              ),
              const SizedBox(height: 20),
              Container(
                padding: const EdgeInsets.all(12),
                decoration: BoxDecoration(
                  color: Colors.white,
                  borderRadius: BorderRadius.circular(20),
                  border: Border.all(color: AppColors.cardBorder),
                ),
                child: QrImageView(
                  data: qrData,
                  version: QrVersions.auto,
                  size: 200.0,
                ),
              ),
              const SizedBox(height: 20),
              SizedBox(
                width: 130,
                height: 46,
                child: ElevatedButton(
                  onPressed: () => Navigator.pop(ctx),
                  style: ElevatedButton.styleFrom(
                    backgroundColor: AppColors.primary,
                    foregroundColor: Colors.white,
                    elevation: 0,
                    shape: RoundedRectangleBorder(borderRadius: BorderRadius.circular(12)),
                  ),
                  child: const Text('Close', style: TextStyle(fontWeight: FontWeight.w700, fontSize: 14)),
                ),
              ),
              const SizedBox(height: 8),
            ],
          ),
        ),
      ),
    );
  }
}

// Delegate for Sticky Tabs
class _StickyHeaderDelegate extends SliverPersistentHeaderDelegate {
  _StickyHeaderDelegate({required this.minHeight, required this.maxHeight, required this.child});
  final double minHeight;
  final double maxHeight;
  final Widget child;

  @override double get minExtent => minHeight;
  @override double get maxExtent => maxHeight;

  @override
  Widget build(BuildContext context, double shrinkOffset, bool overlapsContent) {
    return SizedBox.expand(child: child);
  }

  @override
  bool shouldRebuild(_StickyHeaderDelegate oldDelegate) {
    return maxHeight != oldDelegate.maxHeight || minHeight != oldDelegate.minHeight || child != oldDelegate.child;
  }
}
