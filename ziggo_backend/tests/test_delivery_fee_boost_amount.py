"""Unit tests verifying restaurant and market Delivery Fee and Boost use flat Rs. amounts."""
import asyncio
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
import unittest

from app.api.v1.bookings import (
    _food_order_to_booking_response,
    _market_order_to_booking_response,
)
from app.api.v1.food import _compute_food_delivery_fee
from app.models.food import FoodOrderStatus
from app.models.market import MarketOrderStatus
from app.services.market_delivery_service import compute_delivery_fee, quote


class _FakeExecuteResult:
    def scalars(self):
        return self

    def first(self):
        return None


class _FakeAsyncDB:
    async def execute(self, *_args, **_kwargs):
        return _FakeExecuteResult()


class DeliveryFeeAndBoostAmountTests(unittest.TestCase):
    def test_food_delivery_fee_and_boost_use_flat_rupees(self):
        restaurant = SimpleNamespace(
            delivery_fee=Decimal("150.00"),
            pickup_fee=Decimal("70.00"),
            per_km_rate=Decimal("40.00"),
            boost=Decimal("50.00"),
        )
        # With items_subtotal = 2000, dist_km = 3.0:
        # 150 (flat delivery_fee) + 40 * 3.0 + 50 (flat boost) = 320
        fee = _compute_food_delivery_fee(restaurant, Decimal("2000.00"), 3.0)
        self.assertEqual(fee, Decimal("320"))

        # Changing items_subtotal must not change fee when delivery_fee > 0
        fee_higher_cart = _compute_food_delivery_fee(restaurant, Decimal("5000.00"), 3.0)
        self.assertEqual(fee_higher_cart, Decimal("320"))

    def test_food_zero_delivery_fee_falls_back_to_pickup_rs_with_flat_boost(self):
        restaurant = SimpleNamespace(
            delivery_fee=Decimal("0.00"),
            pickup_fee=Decimal("130.00"),
            per_km_rate=Decimal("40.00"),
            boost=Decimal("120.00"),
        )
        # 130 (flat pickup_fee > 100) + 40 * 2.0 + 120 (flat boost > 100) = 330
        fee = _compute_food_delivery_fee(restaurant, Decimal("1000.00"), 2.0)
        self.assertEqual(fee, Decimal("330"))

        # Changing items_subtotal must not change fee when pickup_fee is flat Rs.
        fee_higher_cart = _compute_food_delivery_fee(restaurant, Decimal("5000.00"), 2.0)
        self.assertEqual(fee_higher_cart, Decimal("330"))

    def test_market_delivery_fee_and_boost_use_flat_rupees(self):
        # distance_km=4 -> 2 km over FREE_KM (2km) * 40 = 80
        # base_fee_override=180 (flat) + 80 + boost=40 (flat) = 300
        fee = compute_delivery_fee(
            distance_km=4.0,
            weight_kg=Decimal("2.0"),
            base_fee_override=Decimal("180.00"),
            pickup_fee=Decimal("70.00"),
            per_km_rate=Decimal("40.00"),
            boost=Decimal("40.00"),
            items_subtotal=Decimal("2500.00"),
        )
        self.assertEqual(fee, Decimal("300"))

        # Quote wrapper must pass the same flat values
        product = SimpleNamespace(price=Decimal("1250.00"), weight_kg=Decimal("1.0"))
        q = quote(
            vendor_lat=6.9271,
            vendor_lng=79.8612,
            drop_lat=6.9271,
            drop_lng=79.8612,
            lines=[(product, 2)],
            delivery_radius_km=Decimal("8.0"),
            base_fee_override=Decimal("220.00"),
            pickup_fee=Decimal("70.00"),
            per_km_rate=Decimal("40.00"),
            boost=Decimal("60.00"),
        )
        # 0 km distance -> base 220 + boost 60 = 280
        self.assertEqual(q["fee"], Decimal("280"))

    def test_market_zero_delivery_fee_falls_back_to_pickup_rs_with_flat_boost(self):
        # base_fee_override=0 -> falls back to flat pickup_fee=140 (> 100)
        # dist 2km (<= FREE_KM) -> 0 distance extra, boost=150 (flat) -> 290
        fee = compute_delivery_fee(
            distance_km=2.0,
            weight_kg=Decimal("1.0"),
            base_fee_override=Decimal("0.00"),
            pickup_fee=Decimal("140.00"),
            per_km_rate=Decimal("40.00"),
            boost=Decimal("150.00"),
            items_subtotal=Decimal("1000.00"),
        )
        self.assertEqual(fee, Decimal("290"))

    def test_booking_responses_use_flat_boost_amount(self):
        now = datetime.now(timezone.utc)
        food_order = SimpleNamespace(
            id=1,
            order_ref="FOOD-1",
            status=FoodOrderStatus.CONFIRMED,
            delivered_at=None,
            picked_up_at=None,
            confirmed_at=now,
            created_at=now,
            driver_id=None,
            customer_id=None,
            total_amount=Decimal("2000.00"),
            delivery_fee=Decimal("250.00"),
            discount_amount=Decimal("0.00"),
            final_amount=Decimal("2250.00"),
            payment_method="cash",
            payment_status="pending",
            delivery_lat=Decimal("6.9300"),
            delivery_lng=Decimal("79.8650"),
            delivery_address="Colombo",
            waive_delivery_cut=False,
            restaurant=SimpleNamespace(
                name="Test Rest",
                address="Main St",
                lat=Decimal("6.9271"),
                lng=Decimal("79.8612"),
                pickup_fee=Decimal("85.00"),
                boost=Decimal("125.00"),
            ),
        )
        food_resp = asyncio.run(_food_order_to_booking_response(_FakeAsyncDB(), food_order))
        self.assertEqual(food_resp.boost, 125.0)
        self.assertEqual(food_resp.pickup_fee, 85.0)

        market_order = SimpleNamespace(
            id=2,
            order_ref="MKT-2",
            status=MarketOrderStatus.CONFIRMED,
            delivered_at=None,
            picked_up_at=None,
            confirmed_at=now,
            created_at=now,
            driver_id=None,
            customer_id=None,
            total_amount=Decimal("3000.00"),
            delivery_fee=Decimal("300.00"),
            redeem_discount=Decimal("0.00"),
            gold_discount=Decimal("0.00"),
            final_amount=Decimal("3300.00"),
            payment_method="cash",
            payment_status="pending",
            delivery_lat=Decimal("6.9300"),
            delivery_lng=Decimal("79.8650"),
            delivery_address="Colombo",
            delivery_distance_km=Decimal("1.5"),
            waive_delivery_cut=False,
            vendor=SimpleNamespace(
                name="Test Market",
                address="Market St",
                lat=Decimal("6.9271"),
                lng=Decimal("79.8612"),
                pickup_fee=Decimal("95.00"),
                boost=Decimal("175.00"),
            ),
        )
        market_resp = asyncio.run(_market_order_to_booking_response(_FakeAsyncDB(), market_order))
        self.assertEqual(market_resp.boost, 175.0)
        self.assertEqual(market_resp.pickup_fee, 95.0)

    def test_admin_templates_use_amount_not_percent_for_delivery_fee_and_boost(self):
        templates_dir = Path("/app/ziggo_admin_panel/templates")
        if not templates_dir.exists():
            templates_dir = Path(__file__).resolve().parents[2] / "ziggo_admin_panel" / "templates"

        for fname in ("restaurant_new.html", "restaurants.html", "market_new.html", "market.html"):
            html = (templates_dir / fname).read_text(encoding="utf-8")
            self.assertNotIn("Delivery Fee (%)", html, fname)
            self.assertNotIn("Pickup Fee (%)", html, fname)
            self.assertNotIn("Boost (%)", html, fname)
            self.assertIn("Delivery Fee (Rs.)", html, fname)
            self.assertIn("Pickup Fee (Rs.)", html, fname)
            self.assertIn("Boost (Rs.)", html, fname)

            # Verify no max="100" remains on delivery_fee, pickup_fee, or boost inputs
            for line in html.splitlines():
                if 'name="delivery_fee"' in line or 'name="pickup_fee"' in line or 'name="boost"' in line:
                    self.assertNotIn('max="100"', line, f"{fname}: {line}")


if __name__ == "__main__":
    unittest.main()
