import 'dart:convert';
import 'dart:io';
import 'dart:typed_data';

import 'package:dio/dio.dart';
import 'package:flutter/material.dart';
import 'package:flutter/services.dart';
import 'package:flutter_secure_storage/flutter_secure_storage.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:google_maps_flutter_platform_interface/google_maps_flutter_platform_interface.dart';
import 'package:provider/provider.dart';

import 'package:ziggo_app/app/app_colors.dart';
import 'package:ziggo_app/core/map/places.dart';
import 'package:ziggo_app/core/network/api_client.dart';
import 'package:ziggo_app/core/services/app_version_service.dart';
import 'package:ziggo_app/modules/auth/auth_provider.dart';
import 'package:ziggo_app/modules/customer/booking_provider.dart';
import 'package:ziggo_app/modules/customer/food_provider.dart';
import 'package:ziggo_app/modules/customer/market_provider.dart';
import 'package:ziggo_app/modules/customer/payment_methods_provider.dart';
import 'package:ziggo_app/modules/customer/screens/add_stops_screen.dart';
import 'package:ziggo_app/modules/customer/screens/courier_confirm_details_screen.dart';
import 'package:ziggo_app/modules/customer/screens/edit_profile_screen.dart';
import 'package:ziggo_app/modules/customer/screens/market_orders_screen.dart';
import 'package:ziggo_app/modules/customer/screens/market_vendor_screen.dart';
import 'package:ziggo_app/modules/customer/screens/restaurant_detail_screen.dart';
import 'package:ziggo_app/modules/customer/wallet_provider.dart';

/// Answers from [replies] by path; anything else is a 404.
class _FakeServer implements HttpClientAdapter {
  final Map<String, Object> replies = {};

  @override
  Future<ResponseBody> fetch(RequestOptions o, Stream<Uint8List>? _, Future<void>? __) async {
    final reply = replies.entries.where((e) => o.uri.path.endsWith(e.key)).firstOrNull?.value;
    return ResponseBody.fromString(jsonEncode(reply ?? {'detail': 'Not found'}), reply == null ? 404 : 200,
        headers: {Headers.contentTypeHeader: [Headers.jsonContentType]});
  }

  @override
  void close({bool force = false}) {}
}

class _NoMap extends GoogleMapsFlutterPlatform {
  @override
  Widget buildViewWithConfiguration(int creationId, PlatformViewCreatedCallback onPlatformViewCreated,
          {required MapWidgetConfiguration widgetConfiguration,
          MapConfiguration mapConfiguration = const MapConfiguration(),
          MapObjects mapObjects = const MapObjects()}) =>
      const SizedBox.expand();
}

void main() {
  final server = _FakeServer();
  late AuthProvider auth;

  setUpAll(() async {
    // The default test font draws every letter as a full square, so rows overflow that fit on a phone.
    final fonts = '${Platform.environment['FLUTTER_ROOT']}/bin/cache/artifacts/material_fonts';
    final roboto = FontLoader('Roboto');
    for (final weight in ['Regular', 'Medium', 'Bold', 'Black']) {
      final bytes = File('$fonts/Roboto-$weight.ttf').readAsBytesSync();
      roboto.addFont(Future.value(ByteData.sublistView(bytes)));
    }
    await roboto.load();
  });

  setUp(() {
    FlutterSecureStorage.setMockInitialValues({});
    AppVersionService.setLoaderForTesting(() async => '1.1.11');
    GoogleMapsFlutterPlatform.instance = _NoMap();
    server.replies.clear();
    ApiClient.instance.dio.httpClientAdapter = server;
    auth = AuthProvider();
  });

  Future<void> show(WidgetTester tester, Widget screen) async {
    tester.view.physicalSize = const Size(360 * 3, 780 * 3);
    tester.view.devicePixelRatio = 3;
    addTearDown(tester.view.reset);
    await tester.pumpWidget(MultiProvider(
      providers: [
        ChangeNotifierProvider.value(value: auth),
        ChangeNotifierProvider(create: (_) => BookingProvider()),
        ChangeNotifierProvider(create: (_) => FoodProvider()),
        ChangeNotifierProvider(create: (_) => MarketProvider()),
        ChangeNotifierProvider(create: (_) => PaymentMethodsProvider()),
        ChangeNotifierProvider(create: (_) => WalletProvider()),
      ],
      child: MaterialApp(home: screen),
    ));
    for (var i = 0; i < 12; i++) {
      await tester.runAsync(() => Future<void>.delayed(const Duration(milliseconds: 10)));
      await tester.pump(const Duration(milliseconds: 100));
    }
  }

  Color? colorOf(WidgetTester tester, String text) {
    expect(find.text(text), findsOneWidget, reason: '${tester.widgetList<Text>(find.byType(Text)).map((t) => t.data)}');
    return tester.widget<Text>(find.text(text)).style?.color;
  }

  group('restaurant fee is in rupees', () {
    Future<void> open(WidgetTester tester, num deliveryFee) async {
      server.replies['/food/restaurants/1'] = {
        'id': 1, 'name': 'Spice Garden', 'cuisine': 'Sri Lankan', 'address': '123 Galle Rd', 'rating': 4.5,
        'eta_minutes': 30, 'is_open_now': true, 'delivery_fee': deliveryFee, 'pickup_fee': 70.0, 'categories': [], 'items': [],
      };
      await show(tester, const RestaurantDetailScreen(restaurantId: 1));
    }

    testWidgets('its own delivery fee', (tester) async {
      await open(tester, 1150);
      expect(find.text('Fee: from Rs.1,150'), findsOneWidget);
      expect(find.textContaining('70%'), findsNothing);
    });

    testWidgets('the pickup fee when it has none', (tester) async {
      await open(tester, 0);
      expect(find.text('Fee: from Rs.70'), findsOneWidget);
    });
  });

  testWidgets('store fee is in rupees, or left to checkout', (tester) async {
    server.replies['/market/vendors/1/products'] = [];
    final store = {'id': 1, 'name': 'Fresh Mart', 'rating': 4.3, 'eta_minutes': 40, 'pickup_fee': 70.0};
    await show(tester, MarketVendorScreen(key: const ValueKey(1), vendor: {...store, 'delivery_fee': 250.0}));
    expect(find.text('Fee: from Rs.250'), findsOneWidget);
    await show(tester, MarketVendorScreen(key: const ValueKey(2), vendor: {...store, 'delivery_fee': 0}));
    expect(find.text('Fee: at checkout'), findsOneWidget);
  });

  group('waiting time on Add stops', () {
    for (final (policy, text) in [
      ({'free_minutes': 3, 'charge_per_minute': 5.0},
          'Waiting is free for the first 3 min at each stop. After that, Rs.5 is added for every minute.'),
      ({'free_minutes': 2, 'charge_per_minute': 7.5},
          'Waiting is free for the first 2 min at each stop. After that, Rs.7.50 is added for every minute.'),
      ({'free_minutes': 3, 'charge_per_minute': 0.0}, 'There is no charge for waiting at your stops.'),
      (null, 'A short wait at each stop is free. After that, a waiting charge is added for every minute.'),
    ]) {
      testWidgets('$policy', (tester) async {
        if (policy != null) server.replies['/bookings/stop-policy'] = policy;
        await show(tester, AddStopsScreen(pickup: kColomboPlaces.first));
        expect(find.text(text), findsOneWidget);
      });
    }
  });

  testWidgets('courier payment method is not red', (tester) async {
    await show(
        tester,
        CourierConfirmDetailsScreen(
          pickupDetails: {'place': kColomboPlaces[0], 'name': 'Nadeesha', 'phone': '0771234567'},
          dropDetails: {'place': kColomboPlaces[1], 'name': 'Ruwan', 'phone': '0770000000'},
          packages: const [{'weight_kg': 2.0, 'item_type': 'Documents'}],
        ));
    expect(colorOf(tester, 'Cash'), AppColors.textSecondary);
  });

  testWidgets('Mart order tags are coloured by status', (tester) async {
    server.replies['/market/orders'] = [
      for (final s in ['pending', 'ready_for_pickup', 'out_for_delivery', 'delivered', 'cancelled'])
        {'order_ref': 'MK_$s', 'status': s, 'final_amount': 2010.0},
    ];
    await show(tester, const MarketOrdersScreen());
    expect({
      for (final t in ['Pending', 'Ready For Pickup', 'Out For Delivery', 'Delivered', 'Cancelled']) t: colorOf(tester, t)
    }, {
      'Pending': AppColors.primary,
      'Ready For Pickup': AppColors.primary,
      'Out For Delivery': AppColors.warning,
      'Delivered': AppColors.success,
      'Cancelled': AppColors.error,
    });
  });

  testWidgets('Edit profile counts the real fields', (tester) async {
    server.replies['/customer/profile'] = {
      'full_name': 'Nadeesha',
      'profile_completeness': {'percent': 67, 'completed': ['full_name', 'email'], 'missing': ['profile_photo']},
    };
    await tester.runAsync(() => auth.updateProfile(fullName: 'Nadeesha'));
    await show(tester, const EditProfileScreen());
    expect(find.text('2 of 3 complete'), findsOneWidget);
  });
}
