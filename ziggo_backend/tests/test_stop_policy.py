"""The free waiting time and charge the app shows on Add stops are the ones a booking is charged with."""
from decimal import Decimal

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import delete, select, update

import app.models  # noqa: F401  (registers every table for create_all)
import app.api.v1.public  # noqa: F401
from app.api.v1 import bookings
from app.database import AsyncSessionLocal, Base, engine, get_db
from app.models import Booking, BookingStatus, BookingStop, SystemSettings, User, UserRole
from app.services.auth_service import get_current_user
from fare_cases import FORT, install

GALLE_FACE = (6.9271, 79.8612)
STOP = {"lat": 6.9147, "lng": 79.8730, "address": "Borella"}


@pytest.fixture
async def db():
    await engine.dispose(close=False)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    async with AsyncSessionLocal() as session:
        await install(session, "base")
        await session.execute(delete(Booking))        # the setup's rider already has a trip
        await session.commit()
        yield session
    await engine.dispose()


def _client(user=None):
    app = FastAPI()
    app.include_router(bookings.router, prefix="/bookings")

    async def _db():
        async with AsyncSessionLocal() as session:
            yield session

    async def _me():
        async with AsyncSessionLocal() as session:
            return await session.get(User, user)

    app.dependency_overrides[get_db] = _db
    if user is not None:
        app.dependency_overrides[get_current_user] = _me
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")


@pytest.mark.parametrize("free, charge, shown", [
    (None, None, (3, 5)),
    (2, "7.50", (2, 7.5)),
    (10, "0", (10, 0)),
])
async def test_shown_policy_is_the_one_charged(db, free, charge, shown):
    if free is not None:
        ss = (await db.execute(select(SystemSettings).where(SystemSettings.id == 1))).scalars().one()
        ss.multi_stop_free_minutes, ss.multi_stop_excess_per_minute = free, Decimal(charge)
        await db.commit()
    rider = (await db.execute(select(User.id).where(User.role == UserRole.CUSTOMER))).scalar_one()

    async with _client(rider) as c:
        policy = (await c.get("/bookings/stop-policy")).json()
        assert policy == {"free_minutes": shown[0], "charge_per_minute": shown[1]}

        r = await c.post("/bookings", json={
            "service_type": "bike", "pickup_lat": FORT[0], "pickup_lng": FORT[1], "pickup_address": "Fort",
            "drop_lat": GALLE_FACE[0], "drop_lng": GALLE_FACE[1], "drop_address": "Galle Face",
            "payment_method": "cash", "stops": [STOP]})
        assert r.status_code == 201, r.text
        bid = r.json()["id"]

        async def booked():
            async with AsyncSessionLocal() as s:
                wait, rate = (await s.execute(
                    select(BookingStop.free_wait_seconds, BookingStop.excess_rate_per_minute)
                    .where(BookingStop.booking_id == bid))).one()
            return wait, float(rate)

        assert await booked() == (shown[0] * 60, shown[1])

        await db.execute(update(Booking).where(Booking.id == bid).values(status=BookingStatus.ACCEPTED))
        await db.commit()
        r = await c.patch(f"/bookings/{bid}/destination", json={
            "drop_lat": GALLE_FACE[0], "drop_lng": GALLE_FACE[1], "drop_address": "Galle Face", "stops": [STOP]})
        assert r.status_code == 200, r.text
        assert await booked() == (shown[0] * 60, shown[1])


async def test_defaults_without_settings_and_login_required(db):
    await db.execute(delete(SystemSettings))
    await db.commit()
    rider = (await db.execute(select(User.id).where(User.role == UserRole.CUSTOMER))).scalar_one()
    async with _client(rider) as c:
        assert (await c.get("/bookings/stop-policy")).json() == {"free_minutes": 3, "charge_per_minute": 5}
    async with _client() as c:
        assert (await c.get("/bookings/stop-policy")).status_code == 401
