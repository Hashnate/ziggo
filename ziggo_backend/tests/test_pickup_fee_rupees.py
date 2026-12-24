"""The pickup fee is a fixed rupee amount per trip, once staff have entered one for the vehicle type.

Until then the older percentage of the driver's distance stays (test_fare_golden.py covers it).
A booking keeps the pickup fee it was booked with, and saving the short form on the Services page
leaves the prices it doesn't show as they are.
"""
import sys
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
import app.api.v1.public  # noqa: F401
from app.api.v1 import bookings
from app.database import AsyncSessionLocal, Base, engine, get_db
from app.models import Booking, Driver, FareSetting, User, UserRole
from app.services.auth_service import get_current_user
from app.services.fare_service import calculate_fare, calculate_fares_bulk
from fare_cases import FORT, _north, frozen_clock, install
from ziggo_admin_panel import routes as admin_routes

GALLE_FACE = (6.9271, 79.8612)


async def _setting(db, st):
    return (await db.execute(select(FareSetting).where(FareSetting.service_type == st)
                             .execution_options(populate_existing=True))).scalars().one()


@pytest.fixture
async def db():
    await engine.dispose(close=False)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    async with AsyncSessionLocal() as session:
        await install(session, "base")
        yield session
    await engine.dispose()


async def _quote(db, st="bike", **kw):
    with frozen_clock("10:15"):
        return await calculate_fare(db, st, *FORT, *GALLE_FACE, **kw)


async def _fee(db, amount, st="bike"):
    (await _setting(db, st)).pickup_fee_rs = None if amount is None else Decimal(str(amount))
    await db.commit()


def _client(user=None):
    app = FastAPI()
    app.include_router(bookings.router, prefix="/bookings")
    app.include_router(admin_routes.router, prefix="/admin")

    async def _db():
        async with AsyncSessionLocal() as session:
            yield session

    async def _me():
        async with AsyncSessionLocal() as session:
            return await session.get(User, user)

    async def _admin(request: Request):
        request.state.admin = SimpleNamespace(id=1, role=UserRole.ADMIN, admin_role="superadmin", email="a@z.lk",
                                              phone_number="0700000000", full_name="Test Admin")
        return request.state.admin

    app.dependency_overrides[get_db] = _db
    app.dependency_overrides[get_current_user] = _me
    app.dependency_overrides[admin_routes.current_admin] = _admin
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")


async def test_fixed_fee_is_the_same_wherever_the_driver_is(db):
    near, far = _north(FORT, 0.5), _north(FORT, 2.5)
    old = [await _quote(db, driver_accepted_lat=p[0], driver_accepted_lng=p[1]) for p in (near, far)]
    assert old[0]["pickup_fee"] != old[1]["pickup_fee"] and "pickup_fee_rs" not in old[0]

    await _fee(db, 0)
    free = await _quote(db)
    await _fee(db, "5")
    quotes = [await _quote(db)] + [await _quote(db, driver_accepted_lat=p[0], driver_accepted_lng=p[1])
                                   for p in (near, far)]
    for q in quotes:
        assert q["pickup_fee"] == 5
        assert round(q["final_amount"] - free["final_amount"], 2) == 5
        # Ziggo's commission is taken on it, as on the percentage fee (bike: 7.3%).
        assert q["platform_fee"] - free["platform_fee"] == pytest.approx(5 * 0.073, abs=0.011)

    with frozen_clock("10:15"):
        card = (await calculate_fares_bulk(db, ["bike", "tuk"], *FORT, *GALLE_FACE))
    assert {k: card["bike"][k] for k in quotes[0]} == quotes[0]
    assert "pickup_fee_rs" not in card["tuk"]           # no amount entered for tuk yet


async def test_charged_once_on_return_trips_and_never_on_rentals_or_courier(db):
    trips = {"return": {"trip_type": "return"}, "flash": {"is_flash": True, "parcel_weight_kg": 3.0},
             "rental": {"is_rental": True, "rental_hours": 3}, "courier": {"is_courier": True, "parcel_weight_kg": 3.0}}
    await _fee(db, 0)
    free = {k: (await _quote(db, **kw))["final_amount"] for k, kw in trips.items()}
    await _fee(db, 5)
    added = {k: round((await _quote(db, **kw))["final_amount"] - free[k], 2) for k, kw in trips.items()}
    assert added == {"return": 5, "flash": 5, "rental": 0, "courier": 0}


# Bike in fare_cases: 20% of Rs. 40 per km, and the nearest driver is 3 km away (Rs. 23.97).
@pytest.mark.parametrize("booked, later, charged", [(5, 50, 5), (None, 50, 23.97)])
async def test_a_booking_keeps_its_pickup_fee(db, booked, later, charged):
    """Booked, then the price is changed, then accepted, sent to a new address and completed."""
    await db.execute(delete(Booking))        # the setup's rider already has a trip
    await _fee(db, booked)
    rider = (await db.execute(select(User.id).where(User.role == UserRole.CUSTOMER))).scalar_one()
    driver = (await db.execute(select(Driver).join(User).where(User.full_name == "bike_3km"))).scalars().one()
    trip = {"service_type": "bike", "pickup_lat": FORT[0], "pickup_lng": FORT[1], "pickup_address": "Fort",
            "drop_lat": GALLE_FACE[0], "drop_lng": GALLE_FACE[1], "drop_address": "Galle Face",
            "payment_method": "cash"}
    async with _client(rider) as c:
        r = await c.post("/bookings", json=trip)
    assert r.status_code == 201, r.text
    bid = r.json()["id"]
    await _fee(db, later)

    async def fee_now():
        b = (await db.execute(select(Booking).where(Booking.id == bid).execution_options(populate_existing=True))).scalars().one()
        assert float(b.pickup_fee) == charged
        return b

    await fee_now()
    async with _client(driver.user_id) as c:
        r = await c.post(f"/bookings/{bid}/accept")
        assert r.status_code == 200, r.text
    await fee_now()
    async with _client(rider) as c:
        r = await c.patch(f"/bookings/{bid}/destination", json={"drop_lat": 6.90, "drop_lng": 79.87, "drop_address": "New"})
        assert r.status_code == 200, r.text
    await fee_now()
    async with _client(driver.user_id) as c:
        assert (await c.patch(f"/bookings/{bid}/status", json={"status": "arrived"})).status_code == 200
        b = await fee_now()
        r = await c.patch(f"/bookings/{bid}/status", json={"status": "started", "otp": b.otp})
        assert r.status_code == 200, r.text
        r = await c.patch(f"/bookings/{bid}/status", json={"status": "completed", "lat": GALLE_FACE[0], "lng": GALLE_FACE[1]})
        assert r.status_code == 200, r.text
    b = await fee_now()
    assert b.status.value == "completed"


async def test_services_page_leaves_the_prices_it_does_not_show(db):
    f = await _setting(db, "bike")
    f.pickup_fee_rs, f.passenger_deductible, f.discount_percentage = Decimal("5"), Decimal("0.2"), Decimal("3")
    f.rental_hourly_rate, f.search_radius_km, f.promo_message, f.is_truck = Decimal("600"), 3, "Hello", True
    await db.commit()
    form = {"display_name": "Bike", "capacity": 1, "description": "", "base_fare": 55, "per_km_rate": 43,
            "per_minute_rate": 5, "min_fare": 48, "platform_fee_percent": "7.3", "surge_multiplier": 1, "is_active": "on"}
    kept = ("pickup_fee", "pickup_fee_rs", "boost", "passenger_deductible", "discount_percentage",
            "rental_hourly_rate", "search_radius_km", "promo_message", "is_truck", "is_delivery")
    before = {k: getattr(f, k) for k in kept}
    async with _client() as c:
        page = (await c.get("/admin/services")).text
        assert '<input type="hidden" name="form" value="services">' in page
        r = await c.post(f"/admin/categories/{f.id}/edit", data={**form, "form": "services"})
        assert r.status_code == 303
        f = await _setting(db, "bike")
        assert f.base_fare == 55 and {k: getattr(f, k) for k in kept} == before

        # Categories shows them all, so there a cleared box clears the price.
        r = await c.post(f"/admin/categories/{f.id}/edit", data={**form, "pickup_fee_rs": "7.50", "boost": 0})
        assert r.status_code == 303
    f = await _setting(db, "bike")
    assert (f.pickup_fee_rs, f.boost, f.rental_hourly_rate, f.is_truck) == (Decimal("7.50"), 0, None, False)
    assert f.pickup_fee == before["pickup_fee"]


async def test_categories_and_fare_settings_ask_for_rupees(db):
    f = await _setting(db, "bike")
    async with _client() as c:
        for url in ("/admin/categories", "/admin/fare-settings"):
            page = (await c.get(url)).text
            assert "Pickup fee (Rs)" in page or "Pickup Fee (Rs)" in page
            assert "Pickup fee (%)" not in page and "Passenger Deductible (Rs)" not in page
            assert 'name="pickup_fee"' not in page
        form = {"id": f.id, "base_fare": 50, "per_km_rate": 40, "per_minute_rate": 2, "min_fare": 100,
                "platform_fee_percent": "7.3", "surge_multiplier": 1, "boost": 10, "passenger_deductible": 0}
        # Left empty: the vehicle type keeps its percentage.
        assert (await c.post("/admin/fare-settings/update", data={**form, "pickup_fee_rs": ""})).status_code == 303
        assert (await _setting(db, "bike")).pickup_fee_rs is None
        assert (await c.post("/admin/fare-settings/update", data={**form, "pickup_fee_rs": "5"})).status_code == 303
        assert (await _setting(db, "bike")).pickup_fee_rs == 5
        r = await c.post("/admin/categories/new", data={"service_type": "newtype", "display_name": "New type"})
        assert r.status_code == 303
    new = await _setting(db, "newtype")
    assert new.pickup_fee_rs == 0
    await db.delete(new)
    await db.commit()
