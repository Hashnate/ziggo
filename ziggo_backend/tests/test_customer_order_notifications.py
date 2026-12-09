"""A customer gets one plain phone notification per food / Mart order step.

Accepted, preparing, ready (finding a rider), rider on the way, delivered: each
step is one notification with the normal sound, worded for the customer, and
it replaces the order's previous notification in the tray. "No riders found"
is not pushed to the customer (the restaurant or store finds a rider), and a
rider is not pushed about their own status change.
"""
from datetime import datetime, timezone
from decimal import Decimal

import pytest
from sqlalchemy import delete, select

import app.models  # noqa: F401  (registers every table for create_all)
from app.api.v1 import food as food_api
from app.api.v1 import market_vendor as vendor_api
from app.api.v1 import restaurant as restaurant_api
from app.database import AsyncSessionLocal, Base, engine
from app.models import (
    Customer,
    FoodOrder,
    FoodOrderStatus,
    MarketOrder,
    MarketOrderStatus,
    MarketVendor,
    Notification,
    Restaurant,
    User,
    UserRole,
)
from app.services import fcm_service
from app.services.ws_manager import manager

PHONES = ["0779990711", "0779990712", "0779990713"]
REFS = ["FOTESTCN01", "FOTESTCN02", "MKTESTCN01"]


# ---- wording -----------------------------------------------------------------

@pytest.mark.parametrize(
    "event, payload, expected",
    [
        ("order_update", {"status": "confirmed"},
         ("Order accepted", "The restaurant accepted your order and will start preparing it soon.")),
        ("order_update", {"status": "preparing"},
         ("Your food is being prepared", "The restaurant has started cooking your order.")),
        ("order_update", {"status": "ready_for_pickup", "self_pickup": False},
         ("Your food is ready", "We're finding a rider to deliver it to you.")),
        ("order_update", {"status": "ready_for_pickup", "self_pickup": True},
         ("Order ready for pickup", "Your order is ready. You can collect it from the restaurant.")),
        ("order_update", {"status": "ready_for_pickup", "rider_assigned": True},
         ("Rider on the way", "A rider accepted your order and is heading to the restaurant.")),
        ("order_update", {"status": "out_for_delivery"},
         ("Order on the way", "Your rider has picked up your order and is on the way.")),
        ("order_update", {"status": "delivered"},
         ("Order completed", "Enjoy your meal! Thanks for ordering with Ziggo.")),
        ("order_update", {"status": "cancelled", "reason": "auto_cancel"},
         ("Order cancelled", "The restaurant didn't accept your order in time, so it was cancelled.")),
        ("order_update", {"status": "cancelled", "reason": "Out of stock"},
         ("Order cancelled", "The restaurant couldn't take your order. Reason: Out of stock")),
        ("order_update", {"status": "cancelled"},
         ("Order cancelled", "Your food order has been cancelled.")),
        ("market_order_update", {"status": "confirmed"},
         ("Order accepted", "The store accepted your order and is packing it.")),
        ("market_order_update", {"status": "processing"},
         ("Your order is being packed", "The store is getting your order ready.")),
        ("market_order_update", {"status": "ready_for_pickup", "delivery_mode": "marketplace"},
         ("Your order is ready", "We're finding a rider to deliver it to you.")),
        ("market_order_update", {"status": "ready_for_pickup", "delivery_mode": "self"},
         ("Your order is ready", "The store will deliver it to you.")),
        ("market_order_update", {"status": "ready_for_pickup", "self_pickup": True},
         ("Order ready for pickup", "Your order is ready. You can collect it from the store.")),
        ("market_order_update", {"status": "delivered"},
         ("Order completed", "Thanks for shopping with Ziggo.")),
    ],
)
def test_each_step_has_customer_wording(event, payload, expected):
    assert fcm_service._format(event, payload) == expected


# ---- sound, priority, tray entry ---------------------------------------------

class _FakeMessaging:
    def __init__(self):
        self.sent = []
        real = fcm_service.messaging
        for name in ("Message", "Notification", "AndroidConfig", "AndroidNotification",
                     "APNSConfig", "APNSPayload", "Aps", "ApsAlert"):
            setattr(self, name, getattr(real, name))

    def send(self, msg):
        self.sent.append(msg)


@pytest.fixture
def fake_messaging(monkeypatch):
    if fcm_service.messaging is None:
        pytest.skip("firebase-admin not installed")
    fake = _FakeMessaging()
    monkeypatch.setattr(fcm_service, "messaging", fake)
    monkeypatch.setattr(fcm_service, "_initialized", True)
    return fake


@pytest.mark.parametrize(
    "data, tag",
    [
        ({"event": "order_update", "food_order_id": 7, "status": "confirmed"}, "order_food_7"),
        ({"event": "order_update", "food_order_id": 7, "status": "ready_for_pickup"}, "order_food_7"),
        ({"event": "market_order_update", "market_order_id": 9, "status": "processing"}, "order_market_9"),
    ],
)
async def test_order_steps_are_plain_notifications_on_one_tray_entry(fake_messaging, data, tag):
    ok, _ = await fcm_service._send_to_token("tok", "Order accepted", "text", data)
    assert ok
    msg = fake_messaging.sent[0]
    n = msg.android.notification
    assert (n.channel_id, n.sound, n.priority, n.tag) == ("ziggo_general_alerts_v2", "default", "high", tag)
    assert msg.apns.payload.aps.sound == "default"
    assert msg.apns.headers["apns-collapse-id"] == tag


async def test_ride_requests_still_ring_the_ride_alarm(fake_messaging):
    await fcm_service._send_to_token(
        "tok", "New ride", "text", {"event": "new_ride_request", "booking_id": 5, "is_food": True},
    )
    msg = fake_messaging.sent[0]
    assert msg.notification is None and msg.android.priority == "high"
    assert msg.apns.payload.aps.sound == "ride_alert.caf"


# ---- the real flow: one push per step ----------------------------------------

async def _clean(db):
    users = select(User.id).where(User.phone_number.in_(PHONES))
    await db.execute(delete(FoodOrder).where(FoodOrder.order_ref.in_(REFS)))
    await db.execute(delete(MarketOrder).where(MarketOrder.order_ref.in_(REFS)))
    await db.execute(delete(Restaurant).where(Restaurant.owner_id.in_(users)))
    await db.execute(delete(MarketVendor).where(MarketVendor.owner_id.in_(users)))
    await db.execute(delete(Notification).where(Notification.user_id.in_(users)))
    await db.execute(delete(Customer).where(Customer.user_id.in_(users)))
    await db.execute(delete(User).where(User.phone_number.in_(PHONES)))
    await db.commit()


@pytest.fixture
async def world(monkeypatch):
    sent = []

    async def fake_send(user_id, event, payload, **kwargs):
        sent.append({"user_id": user_id, "event": event, "payload": payload, "push": kwargs.get("fcm", True)})

    async def no_riders(*args, **kwargs):
        return []

    monkeypatch.setattr(manager, "send", fake_send)
    monkeypatch.setattr(food_api, "find_all_nearby_drivers", no_riders)
    monkeypatch.setattr(vendor_api, "find_all_nearby_drivers", no_riders)

    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    async with AsyncSessionLocal() as db:
        await _clean(db)
        cust_user = User(phone_number=PHONES[0], role=UserRole.CUSTOMER, full_name="Amali")
        rest_owner = User(phone_number=PHONES[1], role=UserRole.RESTAURANT_OWNER, full_name="Kamal")
        shop_owner = User(phone_number=PHONES[2], role=UserRole.MARKET_OWNER, full_name="Nimali")
        db.add_all([cust_user, rest_owner, shop_owner])
        await db.flush()
        customer = Customer(user_id=cust_user.id, wallet_balance=Decimal("0.00"), loyalty_points=0)
        restaurant = Restaurant(name="Test Kitchen", owner_id=rest_owner.id, lat=6.9147, lng=79.8778)
        vendor = MarketVendor(name="Test Store", owner_id=shop_owner.id, lat=6.9147, lng=79.8778)
        db.add_all([customer, restaurant, vendor])
        await db.commit()
        try:
            yield {
                "db": db, "sent": sent, "customer": customer, "cust_user": cust_user,
                "rest_owner": rest_owner, "shop_owner": shop_owner,
                "restaurant": restaurant, "vendor": vendor,
            }
        finally:
            await db.rollback()
            await _clean(db)
    await engine.dispose()


def _customer_pushes(w):
    return [
        fcm_service._format(s["event"], s["payload"])
        for s in w["sent"]
        if s["user_id"] == w["cust_user"].id and s["push"] and fcm_service._format(s["event"], s["payload"])[0]
    ]


async def _food(w, ref, *, self_pickup=False):
    o = FoodOrder(
        order_ref=ref, customer_id=w["customer"].id, restaurant_id=w["restaurant"].id,
        status=FoodOrderStatus.PENDING, total_amount=Decimal("500.00"), delivery_fee=Decimal("100.00"),
        final_amount=Decimal("600.00"), payment_method="cash", payment_status="pending",
        delivery_address="1 Galle Road", delivery_lat=6.90, delivery_lng=79.85,
        is_self_pickup=self_pickup, created_at=datetime.now(timezone.utc),
    )
    w["db"].add(o)
    await w["db"].commit()
    return o


async def test_food_flow_is_one_plain_push_per_step(world):
    w = world
    o = await _food(w, "FOTESTCN01")
    owner = w["rest_owner"]
    await restaurant_api.accept_order(o.id, db=w["db"], user=owner)
    await restaurant_api.mark_preparing(o.id, db=w["db"], user=owner)
    await restaurant_api.mark_order_ready(o.id, db=w["db"], user=owner)

    assert _customer_pushes(w) == [
        ("Order accepted", "The restaurant accepted your order and will start preparing it soon."),
        ("Your food is being prepared", "The restaurant has started cooking your order."),
        ("Your food is ready", "We're finding a rider to deliver it to you."),
    ]
    no_rider = [s for s in w["sent"] if s["event"] == "no_drivers_available"]
    assert len(no_rider) == 1 and no_rider[0]["push"] is False, "the app still hears it, without a push"


async def test_self_pickup_ready_says_collect_it(world):
    w = world
    o = await _food(w, "FOTESTCN02", self_pickup=True)
    owner = w["rest_owner"]
    await restaurant_api.accept_order(o.id, db=w["db"], user=owner)
    await restaurant_api.mark_order_ready(o.id, db=w["db"], user=owner)

    assert _customer_pushes(w)[-1] == (
        "Order ready for pickup", "Your order is ready. You can collect it from the restaurant.",
    )
    assert not [s for s in w["sent"] if s["event"] == "no_drivers_available"]


async def test_market_flow_is_one_plain_push_per_step(world):
    w = world
    o = MarketOrder(
        order_ref="MKTESTCN01", customer_id=w["customer"].id, vendor_id=w["vendor"].id,
        status=MarketOrderStatus.PENDING, total_amount=Decimal("800.00"), delivery_fee=Decimal("100.00"),
        final_amount=Decimal("900.00"), payment_method="cash", payment_status="pending",
        delivery_address="1 Galle Road", delivery_lat=6.90, delivery_lng=79.85,
        created_at=datetime.now(timezone.utc),
    )
    w["db"].add(o)
    await w["db"].commit()
    owner = w["shop_owner"]
    await vendor_api.accept_order(o.id, db=w["db"], user=owner)
    await vendor_api.mark_preparing(o.id, db=w["db"], user=owner)
    await vendor_api.mark_ready(o.id, body={}, db=w["db"], user=owner)

    assert _customer_pushes(w) == [
        ("Order accepted", "The store accepted your order and is packing it."),
        ("Your order is being packed", "The store is getting your order ready."),
        ("Your order is ready", "We're finding a rider to deliver it to you."),
    ]
    no_rider = [s for s in w["sent"] if s["event"] == "no_drivers_available"]
    assert len(no_rider) == 1 and no_rider[0]["push"] is False
