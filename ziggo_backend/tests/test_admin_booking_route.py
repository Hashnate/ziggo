"""The admin Bookings map draws the route already stored for a ride
(GET /admin/bookings/{id}/route, route_service.stored) and never asks Google for it."""
import json
import re
import sys
from pathlib import Path
from types import SimpleNamespace

for _candidate in (str(Path(__file__).resolve().parents[2]), "/app"):
    if Path(_candidate, "ziggo_admin_panel").is_dir() and _candidate not in sys.path:
        sys.path.append(_candidate)

import httpx
from fastapi import FastAPI, Request
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

import app.models  # noqa: F401
from app.config import settings
from app.database import Base, get_db
from app.models import Booking, BookingStatus, Customer, Driver, DriverStatus, User, UserRole
from app.services import maps_service
from ziggo_admin_panel import routes as admin_routes

from test_booking_routes import _encode

PHONES = ["0779903001", "0779903002"]
PICKUP = (6.9147, 79.8778)
DROP = (6.8649, 79.8997)
TRIP = [PICKUP, (6.9, 79.88), (6.88, 79.89), DROP]
TO_PICKUP = [(6.923, 79.87), (6.918, 79.874), PICKUP]
TO_DROP = [(6.905, 79.881), (6.88, 79.89), DROP]


def _route(points, metres):
    return {"polyline": _encode(points), "distance_m": metres, "duration_s": metres // 8, "steps": []}


def _build_test_app(session_factory) -> FastAPI:
    app = FastAPI()
    app.include_router(admin_routes.router, prefix="/admin")

    async def _fake_admin(request: Request):
        admin = SimpleNamespace(id=1, role=UserRole.ADMIN, admin_role="admin", phone_number="0700000001",
                                full_name="Test Admin", email="admin@ziggo.com")
        request.state.admin = admin
        return admin

    async def _override_db():
        async with session_factory() as session:
            yield session

    app.dependency_overrides[get_db] = _override_db
    app.dependency_overrides[admin_routes.current_admin] = _fake_admin
    return app


async def _clean(db):
    users = select(User.id).where(User.phone_number.in_(PHONES))
    customers = select(Customer.id).where(Customer.user_id.in_(users))
    await db.execute(delete(Booking).where(Booking.customer_id.in_(customers)))
    await db.execute(delete(Driver).where(Driver.user_id.in_(users)))
    await db.execute(delete(Customer).where(Customer.user_id.in_(users)))
    await db.execute(delete(User).where(User.phone_number.in_(PHONES)))
    await db.commit()


def _points(route):
    return [tuple(p) for p in route["points"]]


async def test_admin_map_uses_the_stored_route(monkeypatch):
    async def no_google(points):
        raise AssertionError("the admin map must not ask Google")

    monkeypatch.setattr(maps_service, "route", no_google)

    local_engine = create_async_engine(settings.DATABASE_URL, future=True)
    session_factory = async_sessionmaker(local_engine, class_=AsyncSession, expire_on_commit=False)
    try:
        async with local_engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        async with session_factory() as db:
            await _clean(db)
            cust_u = User(phone_number=PHONES[0], role=UserRole.CUSTOMER, full_name="Route Customer")
            drv_u = User(phone_number=PHONES[1], role=UserRole.DRIVER, full_name="Route Driver")
            db.add_all([cust_u, drv_u])
            await db.flush()
            cust = Customer(user_id=cust_u.id)
            drv = Driver(user_id=drv_u.id, status=DriverStatus.APPROVED, is_approved=True, is_online=True,
                         vehicle_type="tuk", current_lat=TO_DROP[0][0], current_lng=TO_DROP[0][1])
            db.add_all([cust, drv])
            await db.flush()

            def ride(ref, status, trip_route, driver=True):
                return Booking(booking_ref=ref, customer_id=cust.id, driver_id=drv.id if driver else None,
                               service_type="tuk", status=status, payment_method="cash",
                               pickup_lat=PICKUP[0], pickup_lng=PICKUP[1], pickup_address="Borella",
                               drop_lat=DROP[0], drop_lng=DROP[1], drop_address="Nugegoda", trip_route=trip_route)

            trip = _route(TRIP, 6100)
            rides = {
                "searching": ride("ZGADMRT01", BookingStatus.SEARCHING, {"version": 1, "trip": trip}, driver=False),
                "accepted": ride("ZGADMRT02", BookingStatus.ACCEPTED, {
                    "version": 2, "trip": trip,
                    "live": {"leg": "to_pickup", "route": _route(TO_PICKUP, 1200), "reroutes": 0}}),
                "arrived_no_live": ride("ZGADMRT03", BookingStatus.ARRIVED, {"version": 1, "trip": trip}),
                "started": ride("ZGADMRT04", BookingStatus.STARTED, {
                    "version": 4, "trip": trip,
                    "live": {"leg": "to_drop", "route": _route(TO_DROP, 4000), "reroutes": 1}}),
                "started_old_leg": ride("ZGADMRT05", BookingStatus.STARTED, {
                    "version": 3, "trip": trip,
                    "live": {"leg": "to_pickup", "route": _route(TO_PICKUP, 1200), "reroutes": 0}}),
                "old_app": ride("ZGADMRT06", BookingStatus.ACCEPTED, None),
                "completed": ride("ZGADMRT07", BookingStatus.COMPLETED, None),
            }
            db.add_all(rides.values())
            await db.commit()
            ids = {name: b.id for name, b in rides.items()}

        app = _build_test_app(session_factory)
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1") as client:
            async def get(name):
                resp = await client.get(f"/admin/bookings/{ids[name]}/route")
                assert resp.status_code == 200
                return resp.json()

            r = await get("searching")
            assert (r["status"], r["leg"], r["version"]) == ("searching", "trip", 1)
            assert _points(r["route"]) == TRIP and r["route"]["distance_m"] == 6100
            assert "polyline" not in r["route"] and "steps" not in r["route"]

            r = await get("accepted")
            assert (r["leg"], r["version"]) == ("to_pickup", 2)
            assert _points(r["route"]) == TO_PICKUP
            assert _points(r["trip"]) == TRIP, "the planned trip is drawn while the driver is on the way"

            r = await get("arrived_no_live")
            assert (r["status"], r["leg"], r["route"]) == ("arrived", "to_pickup", None)
            assert _points(r["trip"]) == TRIP

            r = await get("started")
            assert (r["leg"], r["version"]) == ("to_drop", 4)
            assert _points(r["route"]) == TO_DROP

            r = await get("started_old_leg")
            assert (r["leg"], r["route"]) == ("to_drop", None), "a leg from an earlier stage is not this one"
            assert _points(r["trip"]) == TRIP

            r = await get("old_app")
            assert (r["leg"], r["route"], r["trip"], r["version"]) == ("to_pickup", None, None, 0)

            r = await get("completed")
            assert (r["leg"], r["route"], r["trip"]) == (None, None, None)

            assert (await client.get("/admin/bookings/987654321/route")).status_code == 404

            feed = (await client.get("/admin/bookings/feed")).json()
            versions = {b["id"]: b["route_version"] for b in feed["active_bookings"]}
            assert versions[ids["started"]] == 4 and versions[ids["old_app"]] == 0
            assert ids["completed"] not in versions
            recent = {b["id"]: b["route_version"] for b in feed["recent_bookings"]}
            assert recent[ids["completed"]] == 0

            page = await client.get("/admin/bookings")
            assert page.status_code == 200
            m = re.search(r'id="activeBookingsData">(.*?)</script>', page.text, re.S)
            on_page = {b["id"]: b["route_version"] for b in json.loads(m.group(1))}
            assert on_page[ids["accepted"]] == 2
    finally:
        async with session_factory() as db:
            await _clean(db)
        await local_engine.dispose()
