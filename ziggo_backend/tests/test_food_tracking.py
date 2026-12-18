"""Admin tracking for food orders.

Every dispatch of a food order is recorded (the delivery rider offered it, the
ones passed over and why, or that nobody could be offered it), and so are the
rider's answer, the time a rider took it and when and by whom it was cancelled.
The admin Food Orders pages and Live Tracking show it.
"""
import sys
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

for _candidate in (str(Path(__file__).resolve().parents[2]), "/app"):
    if Path(_candidate, "ziggo_admin_panel").is_dir() and _candidate not in sys.path:
        sys.path.append(_candidate)

import httpx
import pytest
from fastapi import FastAPI, Request
from sqlalchemy import delete, select

import app.models  # noqa: F401  (registers every table for create_all)
from app.api.v1 import food as food_api
from app.api.v1 import restaurant as restaurant_api
from app.database import AsyncSessionLocal, Base, engine, get_db
from app.models import (
    Customer,
    Driver,
    DriverStatus,
    FoodDispatchLog,
    FoodOrder,
    FoodOrderItem,
    FoodOrderStatus,
    LoyaltyTransaction,
    MenuItem,
    Notification,
    Restaurant,
    User,
    UserRole,
    WalletTransaction,
)
from app.services import maps_service, order_routes
from app.services.ws_manager import manager
from ziggo_admin_panel import food_tracking
from ziggo_admin_panel import routes as admin_routes

PHONES = [f"07799907{i:02d}" for i in range(10)]
REFS = [f"FOTRACK{i:03d}" for i in range(10)]
REST_LAT, REST_LNG = 6.9147, 79.8778


async def _clean(db):
    users = select(User.id).where(User.phone_number.in_(PHONES))
    custs = select(Customer.id).where(Customer.user_id.in_(users))
    await db.execute(delete(FoodOrder).where(FoodOrder.order_ref.in_(REFS)))
    await db.execute(delete(Restaurant).where(Restaurant.name.like("Track Test %")))
    await db.execute(delete(LoyaltyTransaction).where(LoyaltyTransaction.customer_id.in_(custs)))
    await db.execute(delete(WalletTransaction).where(WalletTransaction.user_id.in_(users)))
    await db.execute(delete(Notification).where(Notification.user_id.in_(users)))
    await db.execute(delete(Driver).where(Driver.user_id.in_(users)))
    await db.execute(delete(Customer).where(Customer.user_id.in_(users)))
    await db.execute(delete(User).where(User.phone_number.in_(PHONES)))
    await db.commit()


async def _driver(db, idx, *, kind="delivery", online=True, km_north=0.0, lat=REST_LAT):
    u = User(phone_number=PHONES[idx], role=UserRole.DRIVER, full_name=f"Rider {idx}")
    db.add(u)
    await db.flush()
    d = Driver(
        user_id=u.id, nic_number=f"99007{idx:02d}00V", license_number=f"LICFT{idx:03d}",
        vehicle_type="bike", vehicle_number=f"FT-{idx:04d}", status=DriverStatus.APPROVED,
        is_approved=True, is_online=online, driver_type=kind,
        current_lat=Decimal(str(round(lat + km_north / 111.0, 7))), current_lng=Decimal(str(REST_LNG)),
    )
    db.add(d)
    await db.flush()
    return u, d


@pytest.fixture
async def world(monkeypatch):
    sent = []

    async def fake_send(user_id, event, payload, **kwargs):
        sent.append((user_id, event, payload))

    async def fake_publish(*args, **kwargs):
        return None

    monkeypatch.setattr(manager, "send", fake_send)
    monkeypatch.setattr(manager, "publish", fake_publish)

    # An earlier test can leave pooled connections bound to its own event loop.
    await engine.dispose(close=False)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    async with AsyncSessionLocal() as db:
        await _clean(db)
        cust_user = User(phone_number=PHONES[0], role=UserRole.CUSTOMER, full_name="Amali")
        owner = User(phone_number=PHONES[1], role=UserRole.RESTAURANT_OWNER, full_name="Kamal")
        db.add_all([cust_user, owner])
        await db.flush()
        customer = Customer(user_id=cust_user.id, wallet_balance=Decimal("0"))
        restaurant = Restaurant(name="Track Test Kitchen", owner_id=owner.id, lat=REST_LAT, lng=REST_LNG)
        ownerless = Restaurant(name="Track Test No Owner", owner_id=None, lat=REST_LAT, lng=REST_LNG)
        no_location = Restaurant(name="Track Test No Map", owner_id=owner.id)
        db.add_all([customer, restaurant, ownerless, no_location])
        await db.flush()
        item = MenuItem(restaurant_id=restaurant.id, name="Kottu", price=Decimal("750.00"))
        db.add(item)
        # Delivery riders: 1 km (nearest, gets it), 3 km (passed over), 40 km
        # (too far), offline at 2 km; a ride driver at 0.5 km is never logged.
        near_u, near = await _driver(db, 2, km_north=1)
        _, second = await _driver(db, 3, km_north=3)
        _, far = await _driver(db, 4, km_north=40)
        _, offline = await _driver(db, 5, km_north=2, online=False)
        _, ride = await _driver(db, 6, kind="ride", km_north=0.5)
        await db.commit()
        try:
            yield SimpleNamespace(
                db=db, sent=sent, customer=customer, cust_user=cust_user, owner=owner,
                restaurant=restaurant, ownerless=ownerless, no_location=no_location, item=item,
                near_u=near_u, near=near, second=second, far=far, offline=offline, ride=ride,
            )
        finally:
            await db.rollback()
            await _clean(db)
    await engine.dispose()


async def _order(w, ref, *, restaurant=None, status=FoodOrderStatus.READY_FOR_PICKUP, age_min=0,
                 driver=None, self_pickup=False, **extra):
    now = datetime.now(timezone.utc)
    r = restaurant or w.restaurant
    o = FoodOrder(
        order_ref=ref, customer_id=w.customer.id, restaurant_id=r.id, status=status,
        total_amount=Decimal("750.00"), delivery_fee=Decimal("150.00"), final_amount=Decimal("900.00"),
        payment_method="cash", payment_status="pending", is_self_pickup=self_pickup,
        delivery_address="12 Galle Rd", delivery_lat=Decimal("6.9000000"), delivery_lng=Decimal("79.8500000"),
        created_at=now - timedelta(minutes=age_min),
        confirmed_at=now - timedelta(minutes=age_min) if status != FoodOrderStatus.PENDING else None,
        ready_at=now - timedelta(minutes=age_min) if status in (
            FoodOrderStatus.READY_FOR_PICKUP, FoodOrderStatus.OUT_FOR_DELIVERY, FoodOrderStatus.DELIVERED) else None,
        driver_id=driver.id if driver else None,
        **extra,
    )
    w.db.add(o)
    await w.db.flush()
    w.db.add(FoodOrderItem(order_id=o.id, menu_item_id=w.item.id, quantity=1, price_at_order=Decimal("750.00")))
    await w.db.commit()
    return o


async def _logs(w, order_id):
    q = await w.db.execute(
        select(FoodDispatchLog).where(FoodDispatchLog.food_order_id == order_id).order_by(FoodDispatchLog.id)
        .execution_options(populate_existing=True)
    )
    return q.scalars().all()


# ---- recording ------------------------------------------------------------

async def test_dispatch_records_offer_and_passed_over_delivery_riders(world):
    w = world
    o = await _order(w, REFS[0])
    await food_api._broadcast_to_riders(w.db, o, w.restaurant, w.cust_user, 1, Decimal("150"))
    await w.db.commit()

    offers = [s for s in w.sent if s[1] == "new_ride_request"]
    assert [s[0] for s in offers] == [w.near_u.id], "dispatch itself is unchanged: nearest delivery rider only"

    by_driver = {lg.driver_id: lg for lg in await _logs(w, o.id)}
    assert w.ride.id not in by_driver, "ride drivers can't take food, so they aren't listed"
    assert by_driver[w.near.id].status == "offered"
    assert by_driver[w.near.id].trigger == "ready"
    assert float(by_driver[w.near.id].distance_km) == pytest.approx(1.0, abs=0.05)
    assert by_driver[w.second.id].status == "skipped"
    assert by_driver[w.second.id].reason == "A nearer delivery driver was offered the order"
    assert by_driver[w.far.id].status == "skipped" and by_driver[w.far.id].reason.startswith("Too Far")
    assert by_driver[w.offline.id].status == "skipped" and by_driver[w.offline.id].reason.startswith("Offline")


async def test_dispatch_with_nobody_to_offer_records_why(world):
    w = world
    o = await _order(w, REFS[1], restaurant=w.no_location)
    await food_api._broadcast_to_riders(w.db, o, w.no_location, w.cust_user, 1, Decimal("150"), trigger="rebroadcast")
    await w.db.commit()
    (lg,) = await _logs(w, o.id)
    assert (lg.status, lg.driver_id, lg.trigger) == ("no_driver", None, "rebroadcast")
    assert lg.reason == "The restaurant has no map location"

    for d in (w.near, w.second):
        d.is_online = False
    await w.db.commit()
    o2 = await _order(w, REFS[2])
    await food_api._broadcast_to_riders(w.db, o2, w.restaurant, w.cust_user, 1, Decimal("150"))
    await w.db.commit()
    rows = await _logs(w, o2.id)
    assert [r.status for r in rows if r.driver_id is None] == ["no_driver"]
    assert "No free, online delivery driver within 10 km" in rows[-1].reason


async def test_accept_and_decline_are_recorded(world):
    w = world
    o = await _order(w, REFS[3])
    await food_api._broadcast_to_riders(w.db, o, w.restaurant, w.cust_user, 1, Decimal("150"))
    await w.db.commit()

    await food_api.decline_food_order(o.id, db=w.db, user=w.near_u)
    offered = [lg for lg in await _logs(w, o.id) if lg.driver_id == w.near.id]
    assert offered[0].status == "declined" and offered[0].responded_at is not None

    # Accepting with no open offer still records who took it.
    res = await food_api.accept_food_order(o.id, db=w.db, user=w.near_u)
    assert res["ok"]
    order = (await w.db.execute(select(FoodOrder).where(FoodOrder.id == o.id).execution_options(populate_existing=True))).scalars().one()
    assert order.driver_id == w.near.id and order.rider_assigned_at is not None
    accepted = [lg for lg in await _logs(w, o.id) if lg.status == "accepted"]
    assert len(accepted) == 1 and accepted[0].driver_id == w.near.id


async def test_cancel_time_and_who(world):
    w = world
    o = await _order(w, REFS[4], status=FoodOrderStatus.PENDING)
    await restaurant_api.reject_order(o.id, body={"reason": "Closing early"}, db=w.db, user=w.owner)
    o = (await w.db.execute(select(FoodOrder).where(FoodOrder.id == o.id).execution_options(populate_existing=True))).scalars().one()
    assert o.cancelled_by == "restaurant" and o.cancelled_at is not None

    o2 = await _order(w, REFS[5], driver=w.near)
    await food_api.update_food_order_status(o2.id, body={"status": "cancelled"}, db=w.db, user=w.near_u)
    o2 = (await w.db.execute(select(FoodOrder).where(FoodOrder.id == o2.id).execution_options(populate_existing=True))).scalars().one()
    assert o2.cancelled_by == "rider" and o2.cancelled_at is not None


# ---- admin pages ------------------------------------------------------------

def _admin_app(role="superadmin") -> FastAPI:
    app = FastAPI()
    app.include_router(admin_routes.router, prefix="/admin")
    app.include_router(food_tracking.router, prefix="/admin")

    async def _fake_admin(request: Request):
        admin = SimpleNamespace(id=1, role=UserRole.ADMIN, admin_role=role, phone_number="0700000000",
                                full_name="Test Admin", email="admin@ziggo.com")
        request.state.admin = admin
        return admin

    async def _db():
        async with AsyncSessionLocal() as session:
            yield session

    app.dependency_overrides[get_db] = _db
    app.dependency_overrides[admin_routes.current_admin] = _fake_admin
    return app


async def _get(app, url):
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1") as c:
        return await c.get(url)


async def _post(app, url, json=None):
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1") as c:
        return await c.post(url, json=json)


async def test_feed_stages_attention_and_totals(world):
    w = world
    rid = w.restaurant.id
    await _order(w, REFS[0], status=FoodOrderStatus.PENDING, age_min=4)                   # late answer
    await _order(w, REFS[1], status=FoodOrderStatus.CONFIRMED, age_min=5)                 # preparing, fine
    stuck = await _order(w, REFS[2], age_min=25)                                          # no rider, late
    await _order(w, REFS[3], driver=w.near, age_min=2,
                 rider_assigned_at=datetime.now(timezone.utc))                            # rider going
    await _order(w, REFS[4], status=FoodOrderStatus.OUT_FOR_DELIVERY, driver=w.second,
                 picked_up_at=datetime.now(timezone.utc) - timedelta(minutes=5))          # on the way
    await _order(w, REFS[5], age_min=3, self_pickup=True)                                 # pickup
    await _order(w, REFS[6], status=FoodOrderStatus.DELIVERED, delivered_at=datetime.now(timezone.utc))
    await _order(w, REFS[7], status=FoodOrderStatus.CANCELLED,
                 cancellation_reason="Restaurant did not respond in 5 minutes",
                 cancelled_by="system", cancelled_at=datetime.now(timezone.utc))

    r = await _get(_admin_app(), f"/admin/food-orders/feed?restaurant_id={rid}")
    assert r.status_code == 200
    j = r.json()
    c = j["counts"]
    assert (c["restaurant"], c["preparing"], c["no_rider"], c["to_restaurant"], c["delivering"], c["pickup"]) == (1, 1, 1, 1, 1, 1)
    assert c["active"] == 6 and c["attention"] == 2
    newest_first = [REFS[4], REFS[3], REFS[5], REFS[0], REFS[1], REFS[2]]
    assert [row["ref"] for row in j["rows"]] == newest_first
    searched = (await _get(_admin_app(), f"/admin/food-orders/feed?restaurant_id={rid}&q=FOTRACK")).json()
    assert [row["ref"] for row in searched["rows"]] == newest_first, "a search keeps the same order"
    assert {row["ref"] for row in j["rows"] if row["alert"]} == {REFS[0], REFS[2]}
    assert j["totals"]["delivered_today"] == 1 and j["totals"]["auto_cancelled_today"] == 1
    assert j["totals"]["revenue_today"] == 900.0
    assert j["totals"]["missed_by_restaurant_7d"][0]["name"] == "Track Test Kitchen"

    att = (await _get(_admin_app(), f"/admin/food-orders/feed?view=attention&restaurant_id={rid}")).json()
    assert [row["ref"] for row in att["rows"]] == [REFS[0], REFS[2]]
    found = (await _get(_admin_app(), f"/admin/food-orders/feed?view=all&q=Rider 3")).json()
    assert [row["ref"] for row in found["rows"]] == [REFS[4]], "search finds orders by rider name"
    cancelled = (await _get(_admin_app(), f"/admin/food-orders/feed?view=cancelled&restaurant_id={rid}")).json()
    assert [row["ref"] for row in cancelled["rows"]] == [REFS[7]]

    # Data entry staff see the orders but no business totals.
    de = (await _get(_admin_app("data_entry"), f"/admin/food-orders/feed?restaurant_id={rid}")).json()
    assert "totals" not in de and de["counts"]["active"] == 6
    page = await _get(_admin_app("data_entry"), "/admin/food-orders")
    assert page.status_code == 200 and 'id="tRevenue"' not in page.text
    page = await _get(_admin_app(), "/admin/food-orders")
    assert 'id="tRevenue"' in page.text

    detail = await _get(_admin_app(), f"/admin/food-orders/{stuck.id}")
    assert detail.status_code == 200 and REFS[2] in detail.text


async def test_order_detail_feed(world):
    w = world
    # The rider offered the order is logged first; the page still lists A-Z.
    w.near_u.full_name = "zara Near"
    o = await _order(w, REFS[0], restaurant=w.ownerless)
    await food_api._broadcast_to_riders(w.db, o, w.ownerless, w.cust_user, 1, Decimal("150"), trigger="new_order")
    await w.db.commit()
    await food_api.accept_food_order(o.id, db=w.db, user=w.near_u)

    j = (await _get(_admin_app(), f"/admin/food-orders/{o.id}/feed")).json()
    assert j["stage"]["key"] == "to_restaurant"
    assert j["restaurant"]["has_owner"] is False
    assert j["rider"]["id"] == w.near.id and j["rider"]["lat"] is not None
    steps = {s["key"]: s for s in j["timeline"]}
    assert steps["confirmed"]["label"] == "Accepted automatically"
    assert steps["dispatched"]["done"] and steps["rider"]["done"] and steps["rider"]["at"]
    assert not steps["picked_up"]["done"] and not steps["delivered"]["done"]
    (rnd,) = j["dispatch"]
    assert rnd["trigger"].startswith("Sent at once")
    names = [d["name"] for d in rnd["drivers"]]
    assert len(names) > 1 and names == sorted(names, key=str.casefold) and names[-1] == "zara Near"
    near = next(d for d in rnd["drivers"] if d["driver_id"] == w.near.id)
    assert near["status"] == "accepted" and near["response_seconds"] is not None
    assert j["items"][0]["name"] == "Kottu" and j["money"]["total"] == 900.0

    missing = await _get(_admin_app(), "/admin/food-orders/99999999/feed")
    assert missing.status_code == 404


async def test_old_cancelled_order_timeline(world):
    w = world
    o = await _order(w, REFS[1], status=FoodOrderStatus.CANCELLED, cancellation_reason="Item out of stock",
                     driver=w.near, picked_up_at=datetime.now(timezone.utc))
    j = (await _get(_admin_app(), f"/admin/food-orders/{o.id}/feed")).json()
    keys = [s["key"] for s in j["timeline"]]
    assert keys[-1] == "cancelled" and "delivered" not in keys
    steps = {s["key"]: s for s in j["timeline"]}
    assert steps["dispatched"]["done"] and steps["dispatched"]["at"] is None, "done before tracking began"
    assert j["dispatch"] == []


async def test_live_tracking_shows_what_drivers_are_doing(world):
    w = world
    o = await _order(w, REFS[0], status=FoodOrderStatus.OUT_FOR_DELIVERY, driver=w.near)
    await _order(w, REFS[1], age_min=1)  # waiting for a rider

    feed = (await _get(_admin_app(), "/admin/live-tracking/feed")).json()
    by_id = {d["id"]: d for d in feed["drivers"]}
    job = by_id[w.near.id]["job"]
    assert job["kind"] == "food" and job["ref"] == REFS[0] and job["url"] == f"/admin/food-orders/{o.id}"
    assert job["restaurant"] == "Track Test Kitchen"
    assert by_id[w.second.id]["job"] is None
    assert by_id[w.near.id]["driver_type"] == "delivery"
    assert feed["totals"]["food_deliveries"] >= 1 and feed["totals"]["food_waiting_rider"] >= 1

    page = await _get(_admin_app(), "/admin/live-tracking")
    assert page.status_code == 200 and 'id="statFood"' in page.text


async def test_a_logging_failure_never_stops_dispatch(world, monkeypatch):
    w = world

    async def failing_rows(*a, **k):
        raise RuntimeError("log table unavailable")

    monkeypatch.setattr(food_api, "_add_food_dispatch_rows", failing_rows)
    o = await _order(w, REFS[8])
    await food_api._broadcast_to_riders(w.db, o, w.restaurant, w.cust_user, 1, Decimal("150"))
    await w.db.commit()  # the caller's transaction is still usable
    assert [s[0] for s in w.sent if s[1] == "new_ride_request"] == [w.near_u.id]
    assert await _logs(w, o.id) == []


def _encode_poly(points):
    out, last = "", (0, 0)
    for lat, lng in points:
        here = (round(lat * 1e5), round(lng * 1e5))
        for v in (here[0] - last[0], here[1] - last[1]):
            v = ~(v << 1) if v < 0 else v << 1
            while v >= 0x20:
                out += chr((0x20 | (v & 0x1F)) + 63)
                v >>= 5
            out += chr(v + 63)
        last = here
    return out


async def test_food_order_road_route(world, monkeypatch):
    w = world
    asked = []
    order_routes._failures.clear()
    order_routes._last_reroute.clear()

    async def fake_route(points):
        asked.append(points)
        (a, b), (c, d) = points[0], points[-1]
        bent = [points[0], ((a + c) / 2, (b + d) / 2 + 0.004), points[-1]]
        return {"polyline": _encode_poly(bent), "distance_m": 2500, "duration_s": 420, "steps": [{"x": 1}]}

    monkeypatch.setattr(maps_service, "route", fake_route)
    o = await _order(w, REFS[9], status=FoodOrderStatus.READY_FOR_PICKUP)

    r1 = await _get(_admin_app(), f"/admin/food-orders/{o.id}/route")
    assert r1.status_code == 200
    j1 = r1.json()
    assert j1["version"] == 1 and j1["trip"] is not None
    assert len(j1["trip"]["points"]) == 3 and len(asked) == 1

    # Cached on FoodOrder.delivery_route: second fetch does not call Google again.
    r2 = await _get(_admin_app(), f"/admin/food-orders/{o.id}/route")
    assert r2.status_code == 200 and r2.json()["version"] == 1 and len(asked) == 1

    feed = (await _get(_admin_app(), f"/admin/food-orders/{o.id}/feed")).json()
    assert feed["route_version"] == 1 and feed["can_cancel"] is True


async def test_admin_cancel_food_order_permissions_and_refunds(world):
    w = world
    o = await _order(
        w, REFS[9], status=FoodOrderStatus.READY_FOR_PICKUP, driver=w.near,
        redeem_points=100, redeem_discount=Decimal("50.00"),
        delivery_route={"version": 1, "trip": {"polyline": "abc"}},
    )
    o.payment_method = "wallet"
    o.payment_status = "paid"
    await w.db.commit()

    # Data entry cannot see Cancel button or call cancel endpoint.
    de_page = await _get(_admin_app("data_entry"), f"/admin/food-orders/{o.id}")
    assert de_page.status_code == 200 and 'id="cancelOrderBtn"' not in de_page.text
    de_feed = (await _get(_admin_app("data_entry"), f"/admin/food-orders/{o.id}/feed")).json()
    assert de_feed["can_cancel"] is False
    denied = await _post(_admin_app("data_entry"), f"/admin/food-orders/{o.id}/cancel", json={"reason": "Test"})
    assert denied.status_code == 403

    # Admin sees Cancel button and can cancel with refunds + notifications.
    adm_page = await _get(_admin_app("admin"), f"/admin/food-orders/{o.id}")
    assert adm_page.status_code == 200 and 'id="cancelOrderBtn"' in adm_page.text
    res = await _post(_admin_app("admin"), f"/admin/food-orders/{o.id}/cancel", json={"reason": "Test order"})
    assert res.status_code == 200 and res.json() == {"ok": True, "status": "cancelled"}

    refreshed = (await w.db.execute(select(FoodOrder).where(FoodOrder.id == o.id).execution_options(populate_existing=True))).scalars().one()
    assert refreshed.status == FoodOrderStatus.CANCELLED
    assert refreshed.cancelled_by == "admin" and refreshed.cancellation_reason == "Test order"
    assert refreshed.payment_status == "refunded" and refreshed.redeem_points == 0
    assert refreshed.delivery_route is None

    cust = (await w.db.execute(select(Customer).where(Customer.id == w.customer.id).execution_options(populate_existing=True))).scalars().one()
    assert cust.wallet_balance == Decimal("900.00") and cust.loyalty_points == 100

    feed = (await _get(_admin_app("admin"), f"/admin/food-orders/{o.id}/feed")).json()
    assert feed["can_cancel"] is False
    assert feed["cancel"]["by"] == "Ziggo admin" and feed["cancel"]["reason"] == "Test order"
    assert {s[0] for s in w.sent if s[1] == "order_update"} == {w.cust_user.id, w.owner.id, w.near_u.id}

    again = await _post(_admin_app("superadmin"), f"/admin/food-orders/{o.id}/cancel", json={"reason": "Twice"})
    assert again.status_code == 400
