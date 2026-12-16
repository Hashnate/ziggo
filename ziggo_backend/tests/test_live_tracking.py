"""Admin Live Tracking: driver counts, and every job on the road in one list."""
import re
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
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

import app.models  # noqa: F401
from app.config import settings
from app.database import AsyncSessionLocal, Base, engine, get_db
from app.models import (
    Booking,
    BookingStatus,
    BookingStop,
    Customer,
    Driver,
    DriverStatus,
    FoodDispatchLog,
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
from app.services import maps_service, order_routes, route_service
from app.services.ws_manager import manager
from ziggo_admin_panel import food_tracking, market_orders
from ziggo_admin_panel import routes as admin_routes


def _build_test_app(session_factory) -> FastAPI:
    app = FastAPI()
    for module in (admin_routes, food_tracking, market_orders):
        app.include_router(module.router, prefix="/admin")

    async def _fake_admin(request: Request):
        admin = SimpleNamespace(
            id=1,
            role=UserRole.ADMIN,
            admin_role="superadmin",
            phone_number="0700000000",
            full_name="Test Admin",
            email="admin@ziggo.com",
        )
        request.state.admin = admin
        return admin

    async def _override_db():
        async with session_factory() as session:
            yield session

    app.dependency_overrides[get_db] = _override_db
    app.dependency_overrides[admin_routes.current_admin] = _fake_admin
    return app


def _extract_span(html: str, element_id: str) -> str:
    m = re.search(rf'id="{re.escape(element_id)}"[^>]*>([^<]*)<', html)
    assert m is not None, f"element #{element_id} not found in HTML"
    return m.group(1).strip()


async def test_live_tracking_counts_only_approved_drivers():
    local_engine = create_async_engine(settings.DATABASE_URL, future=True)
    session_factory = async_sessionmaker(local_engine, class_=AsyncSession, expire_on_commit=False)
    phones = [f"0779900{i:03d}" for i in range(6)]
    try:
        async with local_engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)

        async with session_factory() as db:
            await db.execute(delete(User).where(User.phone_number.in_(phones)))
            await db.commit()

            specs = [
                (DriverStatus.APPROVED, True, True),
                (DriverStatus.APPROVED, True, False),
                (DriverStatus.APPROVED, True, False),
                (DriverStatus.PENDING, False, False),
                (DriverStatus.REJECTED, False, False),
                (DriverStatus.SUSPENDED, False, False),
            ]
            for idx, (status, is_approved, is_online) in enumerate(specs):
                user = User(
                    phone_number=phones[idx],
                    role=UserRole.DRIVER,
                    full_name=f"LT Driver {idx}",
                )
                db.add(user)
                await db.flush()
                db.add(Driver(
                    user_id=user.id,
                    nic_number=f"9900000{idx}V",
                    license_number=f"LICLT{idx:03d}",
                    vehicle_type="car",
                    vehicle_number=f"CARLT{idx:03d}",
                    status=status,
                    is_approved=is_approved,
                    is_online=is_online,
                ))
            await db.commit()

        app = _build_test_app(session_factory)
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1") as client:
            page_resp = await client.get("/admin/live-tracking")
            assert page_resp.status_code == 200
            html = page_resp.text
            assert _extract_span(html, "statOnline") == "1"
            assert _extract_span(html, "statOffline") == "2"
            assert _extract_span(html, "statTotal") == "3"
            assert _extract_span(html, "listOnlineCount") == "1"
            assert _extract_span(html, "listOfflineCount") == "2"

            feed_resp = await client.get("/admin/live-tracking/feed")
            assert feed_resp.status_code == 200
            feed = feed_resp.json()
            assert feed["totals"]["online"] == 1
            assert feed["totals"]["offline"] == 2
            assert feed["totals"]["total"] == 3
            assert len(feed["drivers"]) == 3
    finally:
        async with session_factory() as db:
            await db.execute(delete(User).where(User.phone_number.in_(phones)))
            await db.commit()
        await local_engine.dispose()


# ---------- jobs on the road ----------
PHONES = [f"0779911{i:03d}" for i in range(12)]
LAT, LNG = 6.9147, 79.8778


async def _clean(db):
    users = select(User.id).where(User.phone_number.in_(PHONES))
    customers = select(Customer.id).where(Customer.user_id.in_(users))
    await db.execute(delete(Booking).where(Booking.customer_id.in_(customers)))
    await db.execute(delete(FoodOrder).where(FoodOrder.customer_id.in_(customers)))
    await db.execute(delete(MarketOrder).where(MarketOrder.customer_id.in_(customers)))
    await db.execute(delete(Restaurant).where(Restaurant.name.like("Live Test %")))
    await db.execute(delete(MarketVendor).where(MarketVendor.name.like("Live Test %")))
    await db.execute(delete(Notification).where(Notification.user_id.in_(users)))
    await db.execute(delete(Driver).where(Driver.user_id.in_(users)))
    await db.execute(delete(Customer).where(Customer.user_id.in_(users)))
    await db.execute(delete(User).where(User.phone_number.in_(PHONES)))
    await db.commit()


@pytest.fixture
async def road(monkeypatch):
    sent = []

    async def fake_send(user_id, event, payload, **kwargs):
        sent.append((user_id, event, payload))

    async def fake_publish(*args, **kwargs):
        return None

    monkeypatch.setattr(manager, "send", fake_send)
    monkeypatch.setattr(manager, "publish", fake_publish)
    monkeypatch.setattr(manager, "_connections", {})

    await engine.dispose(close=False)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    async with AsyncSessionLocal() as db:
        await _clean(db)
        now = datetime.now(timezone.utc)
        cust = User(phone_number=PHONES[0], role=UserRole.CUSTOMER, full_name="Amali")
        db.add(cust)
        await db.flush()
        customer = Customer(user_id=cust.id, wallet_balance=Decimal("0"))
        restaurant = Restaurant(name="Live Test Kitchen", lat=LAT, lng=LNG, address="1 Galle Rd")
        vendor = MarketVendor(name="Live Test Store", lat=LAT, lng=LNG, address="2 Galle Rd")
        db.add_all([customer, restaurant, vendor])
        drivers = []
        for i in range(1, 6):
            u = User(phone_number=PHONES[i], role=UserRole.DRIVER, full_name=f"Live Driver {i}", rating=Decimal("4.8"))
            db.add(u)
            await db.flush()
            d = Driver(
                user_id=u.id, nic_number=f"9911{i:05d}V", license_number=f"LICRD{i:03d}", vehicle_type="tuk",
                vehicle_number=f"RD-{i:04d}", status=DriverStatus.APPROVED, is_approved=True, is_online=True,
                driver_type="delivery" if i == 5 else "ride",
                current_lat=Decimal(str(LAT + 0.01)), current_lng=Decimal(str(LNG)), last_location_update=now,
            )
            db.add(d)
            await db.flush()
            drivers.append(d)
        await db.commit()

        async def booking(ref, status, driver=None, **extra):
            b = Booking(
                booking_ref=ref, customer_id=customer.id, driver_id=driver.id if driver else None, status=status,
                pickup_lat=LAT, pickup_lng=LNG, pickup_address="Pickup Rd", drop_lat=LAT + 0.05, drop_lng=LNG,
                drop_address="Drop Rd", service_type="tuk", fare_amount=Decimal("500"), final_amount=Decimal("500"),
                booked_at=now - timedelta(minutes=3), accepted_at=now, arrived_at=now, started_at=now, **extra,
            )
            db.add(b)
            await db.commit()
            return b

        async def order(cls, ref, status, driver=None, ready_min=2, **extra):
            o = cls(
                order_ref=ref, customer_id=customer.id, driver_id=driver.id if driver else None, status=status,
                total_amount=Decimal("900"), delivery_fee=Decimal("150"), final_amount=Decimal("1050"),
                delivery_address="12 Temple Rd", delivery_lat=LAT + 0.02, delivery_lng=LNG, payment_method="cash",
                created_at=now - timedelta(minutes=ready_min + 5), ready_at=now - timedelta(minutes=ready_min),
                **({"restaurant_id": restaurant.id} if cls is FoodOrder else {"vendor_id": vendor.id}), **extra,
            )
            db.add(o)
            await db.commit()
            return o

        try:
            yield SimpleNamespace(
                db=db, now=now, sent=sent, customer=customer, drivers=drivers, booking=booking, order=order,
                restaurant=restaurant, vendor=vendor,
            )
        finally:
            await db.rollback()
            await _clean(db)
    await engine.dispose()


async def _call(method, url):
    transport = httpx.ASGITransport(app=_build_test_app(AsyncSessionLocal))
    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1") as client:
        return await client.request(method, url, headers={"Accept": "application/json"})


async def _jobs():
    resp = await _call("GET", "/admin/live-tracking/feed")
    assert resp.status_code == 200
    data = resp.json()
    return {j["ref"]: j for j in data["jobs"]}, data


async def test_every_service_on_the_road_is_listed(road):
    w = road
    d = w.drivers
    before = (await _jobs())[1]["totals"]
    ride = await w.booking("LTRIDE", BookingStatus.ACCEPTED, d[0], driver_accepted_lat=LAT + 0.02, driver_accepted_lng=LNG)
    w.db.add(BookingStop(booking_id=ride.id, order_index=0, address="Stop Rd", lat=LAT + 0.03, lng=LNG))
    await w.db.commit()
    await w.booking("LTFLASH", BookingStatus.ARRIVED, d[1], is_flash=True)
    await w.booking("LTCOUR", BookingStatus.STARTED, d[2], is_courier=True)
    await w.booking("LTDONE", BookingStatus.COMPLETED, d[3])
    food = await w.order(FoodOrder, "LTFOOD", FoodOrderStatus.OUT_FOR_DELIVERY, d[4], picked_up_at=w.now)
    await w.order(MarketOrder, "LTMART", MarketOrderStatus.READY_FOR_PICKUP, d[3], delivery_mode="marketplace")
    # Still with the restaurant, collected by the customer, or delivered by the store.
    await w.order(FoodOrder, "LTPREP", FoodOrderStatus.PREPARING)
    await w.order(FoodOrder, "LTPICK", FoodOrderStatus.READY_FOR_PICKUP, is_self_pickup=True)
    await w.order(MarketOrder, "LTSELF", MarketOrderStatus.OUT_FOR_DELIVERY, delivery_mode="self")

    jobs, data = await _jobs()
    added = {k: data["totals"][k] - before[k] for k in before}
    assert {r: (j["type"], j["phase"]) for r, j in jobs.items() if r.startswith("LT")} == {
        "LTRIDE": ("ride", "to_pickup"), "LTFLASH": ("flash", "at_pickup"), "LTCOUR": ("courier", "to_drop"),
        "LTFOOD": ("food", "to_drop"), "LTMART": ("mart", "to_pickup"),
    }
    r = jobs["LTRIDE"]
    assert r["driver"]["id"] == d[0].id and r["driver"]["rating"] == 4.8 and r["driver"]["vehicle_number"] == "RD-0001"
    assert r["pickup"]["address"] == "Pickup Rd" and r["drop"]["lat"] == pytest.approx(LAT + 0.05)
    assert r["stops"] == [{"address": "Stop Rd", "lat": pytest.approx(LAT + 0.03), "lng": LNG, "done": False}]
    assert r["start"]["lat"] == pytest.approx(LAT + 0.02)
    assert r["amount"] == 500 and r["can_cancel"] and not r["can_send"] and r["attention"] is None
    assert r["steps"][r["steps_done"] - 1] == "Driver assigned"
    f = jobs["LTFOOD"]
    assert f["pickup"]["name"] == "Live Test Kitchen" and f["url"] == f"/admin/food-orders/{food.id}"
    assert not f["can_cancel"] and not f["can_send"] and f["amount_label"] == "Order"
    assert [added[f"{k}_jobs"] for k in ("ride", "flash", "courier", "food", "mart")] == [1, 1, 1, 1, 1]
    assert added["jobs"] == 5 and added["attention"] == 0


async def test_jobs_without_a_driver_come_first_and_need_attention(road):
    w = road
    before = (await _jobs())[1]["totals"]
    await w.booking("LTSTART", BookingStatus.STARTED, w.drivers[0])
    await w.booking("LTSRCH", BookingStatus.SEARCHING)
    later = w.now + timedelta(hours=5)
    await w.booking("LTLATER", BookingStatus.SEARCHING, scheduled_at=later)
    await w.booking("LTDUE", BookingStatus.SEARCHING, scheduled_at=later, scheduled_dispatch_sent=True, dispatch_started_at=w.now)
    await w.order(FoodOrder, "LTWAIT", FoodOrderStatus.READY_FOR_PICKUP, ready_min=6)
    await w.order(FoodOrder, "LTLATE", FoodOrderStatus.READY_FOR_PICKUP, ready_min=12)

    jobs, data = await _jobs()
    assert "LTLATER" not in jobs and jobs["LTDUE"]["phase"] == "waiting"
    assert jobs["LTSRCH"]["attention"] == "No driver yet, 3 min" and jobs["LTSRCH"]["driver"] is None
    assert jobs["LTWAIT"]["attention"] == "No rider yet, 6 min" and jobs["LTWAIT"]["can_send"]
    assert jobs["LTLATE"]["attention"] == "No rider has accepted for 12 min"
    refs = [j["ref"] for j in data["jobs"]]
    assert all(refs.index("LTSTART") > refs.index(r) for r in ("LTSRCH", "LTDUE", "LTWAIT", "LTLATE"))
    assert data["totals"]["attention"] - before["attention"] == 4
    assert data["totals"]["waiting_rider"] - before["waiting_rider"] == 2


async def test_parked_and_out_of_reach_drivers_are_told_apart(road):
    w = road
    parked, lost = w.drivers[0], w.drivers[1]
    for d in (parked, lost):
        d.last_location_update = w.now - timedelta(minutes=20)
    await w.booking("LTPARK", BookingStatus.ACCEPTED, parked)
    await w.booking("LTLOST", BookingStatus.ACCEPTED, lost)
    manager._connections[parked.user_id] = {object()}  # the app is connected, the driver stands still

    jobs, data = await _jobs()
    assert jobs["LTPARK"]["attention"] is None and jobs["LTPARK"]["driver"]["connected"]
    assert jobs["LTLOST"]["attention"] == "No GPS from the driver for 20 min"
    by_id = {d["id"]: d for d in data["drivers"]}
    assert by_id[parked.id]["connected"] is True and by_id[lost.id]["connected"] is False


async def test_next_trip_waits_for_the_one_before(road):
    w = road
    await w.booking("LTNOW", BookingStatus.STARTED, w.drivers[0])
    await w.booking("LTNEXT", BookingStatus.ACCEPTED, w.drivers[0])
    jobs, _ = await _jobs()
    assert jobs["LTNEXT"]["queued"] and jobs["LTNEXT"]["stage"] == "Finishing another trip first"
    assert not jobs["LTNOW"]["queued"] and jobs["LTNOW"]["stage"] == "On trip"


async def test_admin_sends_a_food_order_to_the_nearest_rider(road):
    w = road
    rider = w.drivers[4]
    o = await w.order(FoodOrder, "LTSEND", FoodOrderStatus.READY_FOR_PICKUP)
    url = f"/admin/food-orders/{o.id}/send-to-rider"
    resp = await _call("POST", url)
    assert resp.status_code == 200
    assert resp.json() == {"ok": True, "offered": 1, "message": "Offer sent to Live Driver 5. They have 30 seconds to accept."}
    assert [(u, p["food_order_id"]) for u, e, p in w.sent if e == "new_ride_request"] == [(rider.user_id, o.id)]
    logs = (await w.db.execute(select(FoodDispatchLog).where(FoodDispatchLog.food_order_id == o.id))).scalars().all()
    assert [(x.driver_id, x.status, x.trigger) for x in logs] == [(rider.id, "offered", "admin")]

    o.driver_id = rider.id  # accepted meanwhile: a second click offers it to nobody
    await w.db.commit()
    w.sent.clear()
    resp = await _call("POST", url)
    assert resp.status_code == 400 and "already accepted" in resp.json()["detail"] and not w.sent

    prep = await w.order(FoodOrder, "LTEARLY", FoodOrderStatus.PREPARING)
    assert (await _call("POST", f"/admin/food-orders/{prep.id}/send-to-rider")).status_code == 400
    own = await w.order(FoodOrder, "LTOWN", FoodOrderStatus.READY_FOR_PICKUP, is_self_pickup=True)
    assert (await _call("POST", f"/admin/food-orders/{own.id}/send-to-rider")).status_code == 400
    assert (await _call("POST", "/admin/food-orders/999999999/send-to-rider")).status_code == 404
    assert not w.sent


async def test_admin_sends_a_mart_order_to_the_nearest_rider(road):
    w = road
    rider = w.drivers[4]
    o = await w.order(MarketOrder, "LTMSEND", MarketOrderStatus.READY_FOR_PICKUP, delivery_mode="marketplace")
    resp = await _call("POST", f"/admin/market-orders/{o.id}/send-to-rider")
    assert resp.status_code == 200 and resp.json()["offered"] == 1
    assert [(u, p["market_order_id"]) for u, e, p in w.sent if e == "new_ride_request"] == [(rider.user_id, o.id)]

    rider.is_online = False
    await w.db.commit()
    resp = await _call("POST", f"/admin/market-orders/{o.id}/send-to-rider")
    assert resp.json()["offered"] == 0 and resp.json()["message"].startswith("No free delivery rider")

    own = await w.order(MarketOrder, "LTMOWN", MarketOrderStatus.READY_FOR_PICKUP, delivery_mode="self")
    assert (await _call("POST", f"/admin/market-orders/{own.id}/send-to-rider")).status_code == 400


# ---------- the roads drawn for each job ----------
def _polyline(points):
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


@pytest.fixture
def google(monkeypatch):
    """Google's answer: a road with a bend in it, so it is never the straight line."""
    asked = []

    async def route(points):
        if google.down:
            return None
        asked.append([(round(a, 3), round(b, 3)) for a, b in points])
        (a, b), (c, d) = points[0], points[-1]
        bent = [points[0], ((a + c) / 2, (b + d) / 2 + 0.004), points[-1]]
        return {"polyline": _polyline(bent), "distance_m": 2500, "duration_s": 400, "steps": [{"instruction": "Left"}]}

    google = SimpleNamespace(asked=asked, down=False)
    monkeypatch.setattr(maps_service, "route", route)
    for memo in (order_routes._failures, order_routes._last_reroute, route_service._failures):
        memo.clear()
    return google


async def _road(kind, job_id):
    resp = await _call("GET", f"/admin/live-tracking/jobs/{kind}/{job_id}/route")
    assert resp.status_code == 200, resp.text
    return resp.json()


SHOP, HOME = (LAT, LNG), (round(LAT + 0.02, 3), LNG)
at = lambda *p: [(round(a, 3), round(b, 3)) for a, b in p]


@pytest.mark.parametrize("cls,kind", [(FoodOrder, "food"), (MarketOrder, "mart")])
async def test_a_delivery_follows_the_road_and_asks_google_once_per_leg(road, google, cls, kind):
    w = road
    ready, out = (
        (FoodOrderStatus.READY_FOR_PICKUP, FoodOrderStatus.OUT_FOR_DELIVERY) if kind == "food"
        else (MarketOrderStatus.READY_FOR_PICKUP, MarketOrderStatus.OUT_FOR_DELIVERY)
    )
    o = await w.order(cls, "LTROAD", ready, delivery_mode="marketplace") if kind == "mart" else await w.order(cls, "LTROAD", ready)
    waiting = await _road(kind, o.id)
    assert waiting["leg"] is None and waiting["route"] is None and len(waiting["trip"]["points"]) == 3
    assert google.asked == [at(SHOP, HOME)]

    rider = w.drivers[4]  # 1.1 km north of the shop
    o.driver_id = rider.id
    await w.db.commit()
    coming = await _road(kind, o.id)
    assert coming["leg"] == "to_pickup" and len(coming["route"]["points"]) == 3 and coming["trip"] == waiting["trip"]
    assert google.asked[1:] == [at((LAT + 0.01, LNG), SHOP)]
    assert (await _road(kind, o.id)) == coming  # a second admin, or a refresh
    assert len(google.asked) == 2
    job = (await _jobs())[0]["LTROAD"]
    assert job["route_version"] == coming["version"] == 2

    # Sets off from the shop: the road worked out before is used, not asked for again.
    rider.current_lat = Decimal(str(LAT))
    o.status = out
    await w.db.commit()
    going = await _road(kind, o.id)
    assert going["leg"] == "to_drop" and going["route"] == waiting["trip"] and len(google.asked) == 2

    # Takes another road: asked again, but not more than once a minute.
    rider.current_lat, rider.current_lng = Decimal(str(LAT + 0.01)), Decimal(str(LNG - 0.01))
    await w.db.commit()
    moved = await _road(kind, o.id)
    assert moved["route"] != going["route"] and google.asked[2:] == [at((LAT + 0.01, LNG - 0.01), HOME)]
    rider.current_lng = Decimal(str(LNG - 0.02))
    await w.db.commit()
    assert (await _road(kind, o.id)) == moved and len(google.asked) == 3

    await w.db.refresh(o)
    assert "steps" not in o.delivery_route["trip"]
    await order_routes.forget_finished(w.db)
    await w.db.refresh(o)
    assert o.delivery_route
    o.status = type(o.status).DELIVERED
    await w.db.commit()
    await order_routes.forget_finished(w.db)
    await w.db.refresh(o)
    assert o.delivery_route is None


async def test_another_rider_gets_their_own_road_to_the_shop(road, google):
    w = road
    first, second = w.drivers[4], w.drivers[3]
    second.current_lng = Decimal(str(LNG + 0.02))
    o = await w.order(FoodOrder, "LTSWAP", FoodOrderStatus.READY_FOR_PICKUP, first)
    a = await _road("food", o.id)
    o.driver_id = second.id
    await w.db.commit()
    b = await _road("food", o.id)
    assert b["leg"] == "to_pickup" and b["route"] != a["route"] and b["trip"] == a["trip"]
    assert google.asked == [at(SHOP, HOME), at((LAT + 0.01, LNG), SHOP), at((LAT + 0.01, LNG + 0.02), SHOP)]


async def test_no_road_from_google_is_not_asked_for_over_and_over(road, google):
    w = road
    google.down = True
    o = await w.order(FoodOrder, "LTDOWN", FoodOrderStatus.READY_FOR_PICKUP, w.drivers[4])
    for _ in range(2):
        assert await _road("food", o.id) == {"version": 0, "leg": "to_pickup", "route": None, "trip": None}
    google.down = False
    assert (await _road("food", o.id))["trip"] is None and not google.asked  # still inside the 30 s pause
    order_routes._failures.clear()
    assert (await _road("food", o.id))["trip"] is not None
    assert (await _call("GET", "/admin/live-tracking/jobs/food/999999999/route")).status_code == 404
    assert (await _call("GET", "/admin/live-tracking/jobs/boat/1/route")).status_code == 404


async def test_a_ride_shares_its_road_with_the_apps(road, google):
    w = road
    b = await w.booking("LTSHARE", BookingStatus.SEARCHING)
    waiting = await _road("ride", b.id)
    assert waiting["leg"] == "trip" and len(waiting["trip"]["points"]) == 3 and len(google.asked) == 1

    b.status, b.driver_id = BookingStatus.ACCEPTED, w.drivers[0].id
    await w.db.commit()
    coming = await _road("ride", b.id)
    assert coming["leg"] == "to_pickup" and coming["route"] and coming["trip"] == waiting["trip"] and len(google.asked) == 2
    # The apps get the same road without another question to Google.
    await w.db.refresh(b)
    assert (await route_service.route_for(w.db, b))["version"] == coming["version"] and len(google.asked) == 2

    # Accepted before anybody looked: the trip is added without making the apps fetch again.
    late = await w.booking("LTOLD", BookingStatus.ACCEPTED, w.drivers[1])
    await route_service.route_for(w.db, late)
    version = route_service.version(late)
    seen = await _road("ride", late.id)
    assert seen["trip"] and seen["version"] == version
