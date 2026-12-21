"""Regression tests for Section 9 backend security and API fault fixes."""
from decimal import Decimal

import pytest
from fastapi import HTTPException
from sqlalchemy import delete, select

import app.models  # noqa: F401
from app.api.v1.auth import send_otp
from app.api.v1.bookings import (
    create_booking,
    get_booking,
    get_booking_messages,
    trigger_sos,
    update_booking_status,
)
from app.api.v1.market import (
    add_market_favorite,
    list_market_favorites,
    remove_market_favorite,
)
from app.database import AsyncSessionLocal, Base, engine
from app.models import (
    Booking,
    BookingMessage,
    BookingStatus,
    Customer,
    Driver,
    DriverStatus,
    EmergencyAlert,
    FareSetting,
    FavoriteMarketVendor,
    MarketVendor,
    OTPCode,
    User,
    UserRole,
)
from app.schemas import BookingCreate, BookingStatusUpdate, OTPRequest

PHONES = [
    "0778880101",  # customer A (owner)
    "0778880102",  # customer B (stranger)
    "0778880103",  # driver A (assigned)
    "0778880104",  # driver B (stranger)
    "0778880105",  # restaurant owner
]


async def _clean(db):
    users = select(User.id).where(User.phone_number.in_(PHONES))
    customers = select(Customer.id).where(Customer.user_id.in_(users))
    bookings = select(Booking.id).where(Booking.customer_id.in_(customers))
    await db.execute(delete(EmergencyAlert).where(EmergencyAlert.booking_id.in_(bookings)))
    await db.execute(delete(BookingMessage).where(BookingMessage.booking_id.in_(bookings)))
    await db.execute(delete(Booking).where(Booking.id.in_(bookings)))
    await db.execute(delete(FavoriteMarketVendor).where(FavoriteMarketVendor.customer_id.in_(customers)))
    await db.execute(delete(OTPCode).where(OTPCode.phone_number.in_(PHONES)))
    await db.execute(delete(Driver).where(Driver.user_id.in_(users)))
    await db.execute(delete(Customer).where(Customer.user_id.in_(users)))
    await db.execute(delete(User).where(User.phone_number.in_(PHONES)))
    await db.execute(delete(MarketVendor).where(MarketVendor.name == "__TEST_FAV_VENDOR__"))
    await db.commit()


async def _seed_actors(db):
    await _clean(db)
    ua = User(phone_number=PHONES[0], role=UserRole.CUSTOMER, full_name="Cust A", is_active=True, is_preregistered=True)
    ub = User(phone_number=PHONES[1], role=UserRole.CUSTOMER, full_name="Cust B", is_active=True)
    uda = User(phone_number=PHONES[2], role=UserRole.DRIVER, full_name="Drv A", is_active=True)
    udb = User(phone_number=PHONES[3], role=UserRole.DRIVER, full_name="Drv B", is_active=True)
    um = User(phone_number=PHONES[4], role=UserRole.RESTAURANT_OWNER, full_name="Merch", is_active=True)
    db.add_all([ua, ub, uda, udb, um])
    await db.flush()

    ca = Customer(user_id=ua.id, wallet_balance=Decimal("5000.00"))
    cb = Customer(user_id=ub.id, wallet_balance=Decimal("5000.00"))
    da = Driver(
        user_id=uda.id,
        status=DriverStatus.APPROVED,
        is_approved=True,
        is_online=True,
        vehicle_type="car",
        current_lat=Decimal("6.9150000"),
        current_lng=Decimal("79.8650000"),
    )
    db_drv = Driver(
        user_id=udb.id,
        status=DriverStatus.APPROVED,
        is_approved=True,
        is_online=True,
        vehicle_type="car",
    )
    db.add_all([ca, cb, da, db_drv])

    fs = (await db.execute(select(FareSetting).where(FareSetting.service_type == "car"))).scalars().first()
    if not fs:
        db.add(FareSetting(service_type="car", display_name="Car", base_fare=Decimal("200"), per_km_rate=Decimal("100"), min_fare=Decimal("250"), is_active=True))

    await db.commit()
    for obj in (ua, ub, uda, udb, um, ca, cb, da, db_drv):
        await db.refresh(obj)
    return ua, ub, uda, udb, um, ca, cb, da, db_drv


def _make_booking(customer_id: int, driver_id: int, status=BookingStatus.ACCEPTED, otp="4321"):
    return Booking(
        booking_ref="ZGTEST01",
        customer_id=customer_id,
        driver_id=driver_id,
        pickup_lat=Decimal("6.9000000"),
        pickup_lng=Decimal("79.8500000"),
        pickup_address="Pickup",
        drop_lat=Decimal("6.9300000"),
        drop_lng=Decimal("79.8700000"),
        drop_address="Drop",
        service_type="car",
        status=status,
        otp=otp,
        fare_amount=Decimal("500.00"),
        final_amount=Decimal("500.00"),
        payment_method="cash",
    )


@pytest.mark.asyncio
async def test_status_and_chat_authorization_and_otp_scoping():
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    async with AsyncSessionLocal() as db:
        ua, ub, uda, udb, um, ca, cb, da, _ = await _seed_actors(db)
        try:
            b = _make_booking(ca.id, da.id)
            db.add(b)
            await db.flush()
            db.add(BookingMessage(booking_id=b.id, sender_type="customer", message="On the way?"))
            await db.commit()
            await db.refresh(b)

            # Unrelated customer, unrelated driver, and merchant cannot change status
            for intruder in (ub, udb, um):
                with pytest.raises(HTTPException) as exc:
                    await update_booking_status(b.id, BookingStatusUpdate(status=BookingStatus.ARRIVED), db=db, user=intruder)
                assert exc.value.status_code == 403

            # Owner customer cannot jump trip to ARRIVED
            with pytest.raises(HTTPException) as exc:
                await update_booking_status(b.id, BookingStatusUpdate(status=BookingStatus.ARRIVED), db=db, user=ua)
            assert exc.value.status_code == 403

            # Assigned driver can move ACCEPTED -> ARRIVED, and OTP is hidden from driver
            resp_drv = await update_booking_status(b.id, BookingStatusUpdate(status=BookingStatus.ARRIVED), db=db, user=uda)
            assert resp_drv.status == BookingStatus.ARRIVED
            assert resp_drv.otp is None

            # Customer sees OTP via GET /bookings/{id}; driver does not; stranger gets 403
            resp_cust = await get_booking(b.id, db=db, user=ua)
            assert resp_cust.otp is not None
            resp_drv_get = await get_booking(b.id, db=db, user=uda)
            assert resp_drv_get.otp is None
            with pytest.raises(HTTPException) as exc:
                await get_booking(b.id, db=db, user=ub)
            assert exc.value.status_code == 403

            # Messages auth check
            for intruder in (ub, udb, um):
                with pytest.raises(HTTPException) as exc:
                    await get_booking_messages(b.id, db=db, current_user=intruder)
                assert exc.value.status_code == 403
            assert len(await get_booking_messages(b.id, db=db, current_user=ua)) == 1
            assert len(await get_booking_messages(b.id, db=db, current_user=uda)) == 1
        finally:
            await _clean(db)
    await engine.dispose()


@pytest.mark.asyncio
async def test_payment_validation_friend_fields_and_sos_fallback():
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    async with AsyncSessionLocal() as db:
        ua, _, _, _, _, ca, _, da, _ = await _seed_actors(db)
        try:
            # Unknown / points payment method refused
            for bad_pm in ("points", "free", "bogus"):
                with pytest.raises(HTTPException) as exc:
                    await create_booking(
                        BookingCreate(
                            service_type="car",
                            pickup_lat=6.9,
                            pickup_lng=79.85,
                            pickup_address="A",
                            drop_lat=6.93,
                            drop_lng=79.87,
                            drop_address="B",
                            payment_method=bad_pm,
                        ),
                        db=db,
                        user=ua,
                    )
                assert exc.value.status_code == 400

            # Friend fields mapped onto receiver_name / receiver_phone
            created = await create_booking(
                BookingCreate(
                    service_type="car",
                    pickup_lat=6.9,
                    pickup_lng=79.85,
                    pickup_address="A",
                    drop_lat=6.93,
                    drop_lng=79.87,
                    drop_address="B",
                    payment_method="cash",
                    friend_name="Amal",
                    friend_phone="0771112222",
                ),
                db=db,
                user=ua,
            )
            assert created.receiver_name == "Amal"
            assert created.receiver_phone == "0771112222"

            # Attach driver with live coords and test SOS fallback order
            bk = (await db.execute(select(Booking).where(Booking.id == created.id))).scalars().first()
            bk.driver_id = da.id
            await db.commit()

            # No coords in body -> falls back to driver's last-known position
            sos_drv = await trigger_sos(created.id, body={}, db=db, user=ua)
            alert_drv = (await db.execute(select(EmergencyAlert).where(EmergencyAlert.id == sos_drv["alert_id"]))).scalars().first()
            assert float(alert_drv.lat) == pytest.approx(6.915, abs=1e-4)
            assert float(alert_drv.lng) == pytest.approx(79.865, abs=1e-4)

            # Live coords in body -> prefers them
            sos_live = await trigger_sos(created.id, body={"lat": 6.921, "lng": 79.881}, db=db, user=ua)
            alert_live = (await db.execute(select(EmergencyAlert).where(EmergencyAlert.id == sos_live["alert_id"]))).scalars().first()
            assert float(alert_live.lat) == pytest.approx(6.921, abs=1e-4)
            assert float(alert_live.lng) == pytest.approx(79.881, abs=1e-4)
        finally:
            await _clean(db)
    await engine.dispose()


@pytest.mark.asyncio
async def test_send_otp_no_bypass_and_market_favorites():
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    async with AsyncSessionLocal() as db:
        ua, _, _, _, _, _, _, _, _ = await _seed_actors(db)
        try:
            # Even with is_preregistered=True, /auth/send-otp never bypasses OTP
            otp_resp = await send_otp(OTPRequest(phone_number=ua.phone_number), db=db)
            assert not otp_resp.otp_bypass
            assert otp_resp.access_token is None

            # Market favorites CRUD
            vendor = MarketVendor(name="__TEST_FAV_VENDOR__", is_active=True, is_open=True)
            db.add(vendor)
            await db.commit()
            await db.refresh(vendor)

            added = await add_market_favorite(vendor.id, db=db, user=ua)
            assert added["is_favorite"] is True
            assert any(v["id"] == vendor.id for v in await list_market_favorites(db=db, user=ua))

            # Idempotent re-add
            await add_market_favorite(vendor.id, db=db, user=ua)
            assert len([v for v in await list_market_favorites(db=db, user=ua) if v["id"] == vendor.id]) == 1

            removed = await remove_market_favorite(vendor.id, db=db, user=ua)
            assert removed["is_favorite"] is False
            assert not any(v["id"] == vendor.id for v in await list_market_favorites(db=db, user=ua))
        finally:
            await _clean(db)
    await engine.dispose()
