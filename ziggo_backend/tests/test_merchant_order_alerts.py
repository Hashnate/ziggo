"""Restaurants and market stalls are alerted to new orders like drivers are to rides.

New and still-waiting orders ring the merchant order bell on its own channel, the
owner is reminded once a minute while an order waits, customers can no longer
cancel a food order, and Accept / Reject can be tapped twice or race the
auto-cancel sweep without an error or a double refund.
"""
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest
from fastapi import HTTPException
from sqlalchemy import delete, select

import app.models  # noqa: F401  (registers every table for create_all)
from app.api.v1 import market_vendor as vendor_api
from app.api.v1 import restaurant as restaurant_api
from app.api.v1.food import FOOD_CANCEL_REFUSED, cancel_food_order
from app.database import AsyncSessionLocal, Base, engine
from app.models import (
    Customer,
    FoodOrder,
    FoodOrderStatus,
    LoyaltyTransaction,
    MarketOrder,
    MarketOrderStatus,
    MarketVendor,
    Notification,
    Restaurant,
    User,
    UserRole,
    WalletTransaction,
)
from app.services import auto_cancel, fcm_service, merchant_order_alerts
from app.services.ws_manager import manager

PHONES = ["0779990701", "0779990702", "0779990703"]
REFS = ["FOTESTMA01", "FOTESTMA02", "FOTESTMA03", "MKTESTMA01", "MKTESTMA02"]


async def _clean(db):
    users = select(User.id).where(User.phone_number.in_(PHONES))
    customers = select(Customer.id).where(Customer.user_id.in_(users))
    await db.execute(delete(FoodOrder).where(FoodOrder.order_ref.in_(REFS)))
    await db.execute(delete(MarketOrder).where(MarketOrder.order_ref.in_(REFS)))
    await db.execute(delete(Restaurant).where(Restaurant.owner_id.in_(users)))
    await db.execute(delete(MarketVendor).where(MarketVendor.owner_id.in_(users)))
    await db.execute(delete(LoyaltyTransaction).where(LoyaltyTransaction.customer_id.in_(customers)))
    await db.execute(delete(WalletTransaction).where(WalletTransaction.user_id.in_(users)))
    await db.execute(delete(Notification).where(Notification.user_id.in_(users)))
    await db.execute(delete(Customer).where(Customer.user_id.in_(users)))
    await db.execute(delete(User).where(User.phone_number.in_(PHONES)))
    await db.commit()


@pytest.fixture
async def world(monkeypatch):
    sent = []

    async def fake_send(user_id, event, payload, **kwargs):
        sent.append((user_id, event, payload))

    monkeypatch.setattr(manager, "send", fake_send)
    merchant_order_alerts._sent.clear()

    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    async with AsyncSessionLocal() as db:
        await _clean(db)
        cust_user = User(phone_number=PHONES[0], role=UserRole.CUSTOMER, full_name="Amali")
        rest_owner = User(phone_number=PHONES[1], role=UserRole.RESTAURANT_OWNER, full_name="Kamal")
        shop_owner = User(phone_number=PHONES[2], role=UserRole.MARKET_OWNER, full_name="Nimali")
        db.add_all([cust_user, rest_owner, shop_owner])
        await db.flush()
        customer = Customer(user_id=cust_user.id, wallet_balance=Decimal("1000.00"), loyalty_points=0)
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


async def _food(w, ref, *, age_s=0, paid_wallet=False, redeem_points=0):
    o = FoodOrder(
        order_ref=ref, customer_id=w["customer"].id, restaurant_id=w["restaurant"].id,
        status=FoodOrderStatus.PENDING, total_amount=Decimal("500.00"), delivery_fee=Decimal("100.00"),
        final_amount=Decimal("600.00"), payment_method="wallet" if paid_wallet else "cash",
        payment_status="paid" if paid_wallet else "pending", redeem_points=redeem_points,
        created_at=datetime.now(timezone.utc) - timedelta(seconds=age_s),
    )
    w["db"].add(o)
    await w["db"].commit()
    return o


async def _market(w, ref, *, age_s=0, redeem_points=0):
    o = MarketOrder(
        order_ref=ref, customer_id=w["customer"].id, vendor_id=w["vendor"].id,
        status=MarketOrderStatus.PENDING, total_amount=Decimal("800.00"), delivery_fee=Decimal("0.00"),
        final_amount=Decimal("800.00"), payment_method="cash", payment_status="pending",
        redeem_points=redeem_points, created_at=datetime.now(timezone.utc) - timedelta(seconds=age_s),
    )
    w["db"].add(o)
    await w["db"].commit()
    return o


# ---- push wording and channel ------------------------------------------------

def test_new_order_push_text():
    payload = {"food_order_id": 7, "order_ref": "FO1A2B3C4D", "items_count": 3, "final_amount": 1250.0}
    assert fcm_service._format("new_food_order", payload) == (
        "New food order", "3 items • Rs.1,250 • FO1A2B3C4D. Tap to accept or reject.",
    )
    assert fcm_service._format("new_market_order", {**payload, "items_count": 1})[0] == "New market order"
    assert fcm_service._format("new_market_order", {"items_count": 1, "final_amount": 90})[1] == \
        "1 item • Rs.90. Tap to accept or reject."


def test_reminder_and_merchant_update_text():
    assert fcm_service._format("merchant_order_reminder", {"order_ref": "FO1", "minutes_left": 3}) == (
        "Order waiting for you", "FO1 is waiting. Accept or reject it — it is cancelled in 3 min.",
    )
    assert fcm_service._format("merchant_order_reminder", {"order_ref": "MK1"})[1] == \
        "MK1 is waiting. Accept or reject it."
    assert fcm_service._format(
        "order_update", {"order_ref": "FO1", "status": "out_for_delivery", "audience": "merchant"},
    ) == ("Order update", "Order FO1 is now out for delivery.")
    assert fcm_service._format(
        "market_order_update", {"status": "cancelled", "audience": "merchant", "message": "The customer cancelled order MK1."},
    ) == ("Order cancelled", "The customer cancelled order MK1.")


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


@pytest.mark.parametrize("event", ["new_food_order", "merchant_order_reminder"])
async def test_new_order_rings_the_merchant_bell(fake_messaging, event):
    ok, err = await fcm_service._send_to_token(
        "tok", "New food order", "3 items", {"event": event, "food_order_id": 7, "order_ref": "FO1"},
    )
    assert (ok, err) == (True, None)
    msg = fake_messaging.sent[0]
    assert msg.notification.title == "New food order"
    n = msg.android.notification
    assert (n.channel_id, n.sound, n.priority, n.tag) == (
        "ziggo_merchant_orders_v1", "order_alert", "max", "merchant_food_7",
    )
    assert msg.apns.payload.aps.sound == "order_alert.caf"
    assert msg.apns.headers["apns-collapse-id"] == "merchant_food_7"


async def test_android_v11_plus_merchant_order_is_data_only_for_doze(fake_messaging):
    ok, err = await fcm_service._send_to_token(
        "tok", "New food order", "3 items",
        {"event": "new_food_order", "food_order_id": 7, "order_ref": "FO1"},
        app_platform="android",
        app_version="1.1.11",
    )
    assert (ok, err) == (True, None)
    msg = fake_messaging.sent[0]
    assert msg.notification is None
    assert msg.android.priority == "high"
    assert msg.android.notification is None
    assert msg.data["event"] == "new_food_order"
    assert msg.data["title"] == "New food order"
    assert msg.apns.payload.aps.sound == "order_alert.caf"


async def test_reminder_with_minutes_waiting_uses_distinct_collapse_id(fake_messaging):
    await fcm_service._send_to_token(
        "tok", "Order waiting for you", "FO1 is waiting",
        {"event": "merchant_order_reminder", "food_order_id": 7, "minutes_waiting": 2},
        app_platform="ios",
        app_version="1.1.11",
    )
    msg = fake_messaging.sent[0]
    assert msg.apns.headers["apns-collapse-id"] == "merchant_food_7_r2"
    assert msg.android.notification.tag == "merchant_food_7_r2"


async def test_merchant_order_answered_is_silent_data_only(fake_messaging):
    assert fcm_service._format("merchant_order_answered", {"food_order_id": 7}) == ("", "")
    ok, err = await fcm_service._send_to_token(
        "tok", "", "", {"event": "merchant_order_answered", "food_order_id": 7, "status": "confirmed"},
    )
    assert (ok, err) == (True, None)
    msg = fake_messaging.sent[0]
    assert msg.notification is None
    assert msg.android.priority == "high"
    assert msg.apns.headers["apns-push-type"] == "background"


async def test_send_to_user_fans_out_to_multiple_devices_and_prunes_dead_only(world, monkeypatch):
    from app.models import UserPushToken

    if fcm_service.messaging is None:
        pytest.skip("firebase-admin not installed")

    db, owner = world["db"], world["rest_owner"]
    owner.notification_token = "tok-dead"
    owner.app_platform = "android"
    owner.app_version = "1.1.10"
    db.add_all([
        UserPushToken(user_id=owner.id, token="tok-dead", platform="android", app_version="1.1.10"),
        UserPushToken(user_id=owner.id, token="tok-android-11", platform="android", app_version="1.1.11"),
        UserPushToken(user_id=owner.id, token="tok-ios-11", platform="ios", app_version="1.1.11"),
    ])
    await db.commit()

    delivered = []

    class _FakeMultiMessaging(_FakeMessaging):
        def send(self, msg):
            if msg.token == "tok-dead":
                raise RuntimeError("Requested entity was not found (UNREGISTERED)")
            delivered.append((msg.token, msg.notification is None))

    monkeypatch.setattr(fcm_service, "messaging", _FakeMultiMessaging())
    monkeypatch.setattr(fcm_service, "_initialized", True)

    ok = await fcm_service.send_to_user(
        db, owner.id, "New food order", "1 item",
        {"event": "new_food_order", "food_order_id": 42, "order_ref": "FO42"},
    )
    assert ok is True
    assert delivered == [("tok-android-11", True), ("tok-ios-11", False)]

    await db.refresh(owner)
    assert owner.notification_token in ("tok-android-11", "tok-ios-11")
    rem = (await db.execute(select(UserPushToken.token).where(UserPushToken.user_id == owner.id))).scalars().all()
    assert set(rem) == {"tok-android-11", "tok-ios-11"}


async def test_owner_updates_are_quiet_and_replace_the_order_alert(fake_messaging):
    await fcm_service._send_to_token(
        "tok", "Order cancelled", "MK1 was cancelled",
        {"event": "market_order_update", "market_order_id": 9, "status": "cancelled", "audience": "merchant"},
    )
    n = fake_messaging.sent[0].android.notification
    assert (n.channel_id, n.sound, n.tag) == ("ziggo_general_alerts_v2", "default", "merchant_market_9")


# ---- customers can't cancel food orders --------------------------------------

async def test_customer_cannot_cancel_a_food_order(world):
    o = await _food(world, REFS[0], paid_wallet=True)
    with pytest.raises(HTTPException) as e:
        await cancel_food_order(o.id, world["db"], world["cust_user"])
    assert (e.value.status_code, e.value.detail) == (403, FOOD_CANCEL_REFUSED)
    await world["db"].refresh(o)
    assert o.status == FoodOrderStatus.PENDING


# ---- accept / reject ---------------------------------------------------------

async def test_restaurant_accept_twice_is_fine(world):
    db, owner = world["db"], world["rest_owner"]
    o = await _food(world, REFS[0])
    assert await restaurant_api.accept_order(o.id, db, owner) == {"ok": True, "status": "confirmed"}
    world["sent"].clear()
    assert await restaurant_api.accept_order(o.id, db, owner) == {"ok": True, "status": "confirmed"}
    assert world["sent"] == [], "a second tap doesn't tell the customer again"


async def test_restaurant_cannot_accept_an_auto_cancelled_order(world):
    db = world["db"]
    o = await _food(world, REFS[0], age_s=400)
    await auto_cancel._run_once()
    with pytest.raises(HTTPException) as e:
        await restaurant_api.accept_order(o.id, db, world["rest_owner"])
    assert e.value.status_code == 409
    assert e.value.detail == f"Order {REFS[0]} can't be accepted any more: Restaurant did not respond in 5 minutes."
    assert await restaurant_api.reject_order(o.id, {"reason": "Busy"}, db, world["rest_owner"]) == \
        {"ok": True, "status": "cancelled"}


async def test_auto_cancel_tells_the_restaurant(world):
    o = await _food(world, REFS[0], age_s=400)
    await auto_cancel._run_once()
    to_owner = [(ev, p) for uid, ev, p in world["sent"] if uid == world["rest_owner"].id]
    assert to_owner == [("order_update", {
        "food_order_id": o.id, "order_ref": REFS[0], "status": "cancelled", "reason": "auto_cancel",
        "audience": "merchant",
        "message": f"{REFS[0]} was cancelled because it wasn't accepted within 5 minutes.",
    })]


async def test_restaurant_reject_refunds_wallet_and_points_once(world):
    db, owner, customer = world["db"], world["rest_owner"], world["customer"]
    o = await _food(world, REFS[0], paid_wallet=True, redeem_points=40)
    res = await restaurant_api.reject_order(o.id, {"reason": "Item out of stock"}, db, owner)
    assert res == {"ok": True, "status": "cancelled"}
    await db.refresh(customer)
    assert (customer.wallet_balance, customer.loyalty_points) == (Decimal("1600.00"), 40)
    assert await restaurant_api.reject_order(o.id, {"reason": "Again"}, db, owner) == res
    await db.refresh(customer)
    assert (customer.wallet_balance, customer.loyalty_points) == (Decimal("1600.00"), 40), "no double refund"


async def test_restaurant_cannot_reject_an_accepted_order(world):
    db, owner = world["db"], world["rest_owner"]
    o = await _food(world, REFS[0])
    await restaurant_api.accept_order(o.id, db, owner)
    with pytest.raises(HTTPException) as e:
        await restaurant_api.reject_order(o.id, {"reason": "Busy"}, db, owner)
    assert e.value.detail == f"Order {REFS[0]} is already accepted, so it can't be rejected."


async def test_market_accept_twice_and_reject_refunds_points(world):
    db, owner, customer = world["db"], world["shop_owner"], world["customer"]
    a = await _market(world, REFS[3])
    assert await vendor_api.accept_order(a.id, db, owner) == {"ok": True, "status": "confirmed"}
    assert await vendor_api.accept_order(a.id, db, owner) == {"ok": True, "status": "confirmed"}
    r = await _market(world, REFS[4], redeem_points=25)
    assert await vendor_api.reject_order(r.id, {"reason": "Out of stock"}, db, owner) == \
        {"ok": True, "status": "cancelled"}
    await db.refresh(customer)
    assert customer.loyalty_points == 25
    with pytest.raises(HTTPException) as e:
        await vendor_api.accept_order(r.id, db, owner)
    assert e.value.detail == f"Order {REFS[4]} can't be accepted any more: Out of stock."


# ---- reminders ---------------------------------------------------------------

async def test_waiting_orders_are_reminded_once_a_minute(world):
    db, sent = world["db"], world["sent"]
    food = await _food(world, REFS[0])
    shop = await _market(world, REFS[3])
    t0 = food.created_at

    async def remind(after_s):
        sent.clear()
        await merchant_order_alerts.remind_pending_orders(
            db, now=t0 + timedelta(seconds=after_s), food_cancel_after_seconds=300,
        )
        return [(uid, ev, p) for uid, ev, p in sent]

    assert await remind(45) == [], "nothing in the first minute: the new-order push just rang"
    first = await remind(75)
    assert first == [
        (world["rest_owner"].id, "merchant_order_reminder",
         {"food_order_id": food.id, "order_ref": REFS[0], "minutes_waiting": 1, "minutes_left": 4}),
        (world["shop_owner"].id, "merchant_order_reminder",
         {"market_order_id": shop.id, "order_ref": REFS[3], "minutes_waiting": 1}),
    ]
    assert await remind(105) == [], "once a minute, not every sweep"
    assert [p["minutes_left"] for _, _, p in await remind(135) if "food_order_id" in p] == [3]

    await restaurant_api.accept_order(food.id, db, world["rest_owner"])
    assert [p.get("market_order_id") for _, ev, p in await remind(195) if ev == "merchant_order_reminder"] == [shop.id]
    assert ("food", food.id) not in merchant_order_alerts._sent, "answered orders are forgotten"
    assert await remind(320) == [], "reminders stop after five minutes"
