"""When one driver accepts a ride, other alerted drivers must have their
pending request cards and ringing alarms stopped silently — without showing
a "Ride taken / Another driver accepted" notification banner.
"""
import asyncio
from types import SimpleNamespace

import pytest
from sqlalchemy import delete, select

import app.models  # noqa: F401
from app.api.v1.bookings import accept_booking
from app.database import AsyncSessionLocal, Base, engine
from app.models import (
    Booking,
    BookingDispatchLog,
    BookingStatus,
    Customer,
    Driver,
    DriverStatus,
    Notification,
    User,
    UserRole,
)
from app.services import fcm_service
from app.services.ws_manager import manager

PHONES = [f"07799904{i:02d}" for i in range(1, 6)]
PICKUP = (6.9147, 79.8778)
DROP = (6.8649, 79.8997)


async def _clean(db):
    users = select(User.id).where(User.phone_number.in_(PHONES))
    customers = select(Customer.id).where(Customer.user_id.in_(users))
    drivers = select(Driver.id).where(Driver.user_id.in_(users))
    await db.execute(delete(BookingDispatchLog).where(BookingDispatchLog.driver_id.in_(drivers)))
    await db.execute(delete(Booking).where(Booking.customer_id.in_(customers)))
    await db.execute(delete(Notification).where(Notification.user_id.in_(users)))
    await db.execute(delete(Driver).where(Driver.user_id.in_(users)))
    await db.execute(delete(Customer).where(Customer.user_id.in_(users)))
    await db.execute(delete(User).where(User.phone_number.in_(PHONES)))
    await db.commit()


@pytest.mark.parametrize("event", ["ride_taken", "order_taken", "market_order_taken"])
def test_silent_taken_events_have_no_banner_text(event):
    assert fcm_service._format(event, {"booking_id": 1}) == ("", "")


@pytest.mark.parametrize("event", ["ride_taken", "order_taken", "market_order_taken"])
async def test_fire_and_forget_still_dispatches_silent_stop_signal(monkeypatch, event):
    dispatched = []

    async def fake_send_to_user(db, user_id, title, body, data=None):
        dispatched.append((user_id, title, body, data))
        return True

    monkeypatch.setattr(fcm_service, "_initialized", True)
    monkeypatch.setattr(fcm_service, "send_to_user", fake_send_to_user)

    fcm_service.fire_and_forget(42, event, {"booking_id": 99, "booking_ref": "ZG12345678"})
    # Yield to the scheduled background task.
    await asyncio.sleep(0)
    await asyncio.sleep(0)

    assert len(dispatched) == 1
    uid, title, body, data = dispatched[0]
    assert uid == 42
    assert (title, body) == ("", "")
    assert data["event"] == event
    assert data["booking_id"] == 99


async def test_fire_and_forget_still_skips_unmapped_events(monkeypatch):
    dispatched = []

    async def fake_send_to_user(*args, **kwargs):
        dispatched.append(args)
        return True

    monkeypatch.setattr(fcm_service, "_initialized", True)
    monkeypatch.setattr(fcm_service, "send_to_user", fake_send_to_user)

    fcm_service.fire_and_forget(42, "driver_location_update", {"lat": 6.9, "lng": 79.8})
    await asyncio.sleep(0)

    assert dispatched == []


async def test_send_to_token_ride_taken_is_silent_data_only(monkeypatch):
    sent_messages = []

    class _StubMsg:
        def __init__(self, **kwargs):
            for k, v in kwargs.items():
                setattr(self, k, v)

    stub_messaging = SimpleNamespace(
        Message=_StubMsg,
        Notification=_StubMsg,
        AndroidConfig=_StubMsg,
        AndroidNotification=_StubMsg,
        APNSConfig=_StubMsg,
        APNSPayload=_StubMsg,
        Aps=_StubMsg,
        ApsAlert=_StubMsg,
        send=lambda msg: sent_messages.append(msg),
    )

    monkeypatch.setattr(fcm_service, "_initialized", True)
    monkeypatch.setattr(fcm_service, "messaging", stub_messaging)

    ok, err = await fcm_service._send_to_token(
        "tok-other-driver",
        "",
        "",
        {"event": "ride_taken", "booking_id": 123, "booking_ref": "ZG00000123"},
    )
    assert (ok, err) == (True, None)
    assert len(sent_messages) == 1

    msg = sent_messages[0]
    assert getattr(msg, "notification", None) is None
    assert "title" not in msg.data
    assert "body" not in msg.data
    assert msg.data["event"] == "ride_taken"
    assert msg.data["booking_id"] == "123"
    assert msg.android.priority == "high"
    assert msg.apns.headers == {"apns-push-type": "background", "apns-priority": "5"}
    assert msg.apns.payload.aps.content_available is True
    assert msg.apns.payload.aps.alert is None
    assert msg.apns.payload.aps.sound is None

    # Sanity-check new_ride_request still carries title/body and alert headers.
    sent_messages.clear()
    ok, err = await fcm_service._send_to_token(
        "tok-driver",
        "New ride request",
        "Rs.300 • Borella → Nugegoda",
        {"event": "new_ride_request", "booking_id": 123},
    )
    assert (ok, err) == (True, None)
    req_msg = sent_messages[0]
    assert req_msg.data["title"] == "New ride request"
    assert req_msg.data["body"] == "Rs.300 • Borella → Nugegoda"
    assert req_msg.apns.headers == {"apns-priority": "10"}
    assert req_msg.apns.payload.aps.sound == "ride_alert.caf"
    assert req_msg.apns.payload.aps.alert.title == "New ride request"


async def test_accept_booking_silently_stops_all_other_alerted_drivers(monkeypatch):
    sent = []

    async def fake_send(user_id, event, payload):
        sent.append((user_id, event, payload))
        return {"sockets": 1, "delivered": 1, "fcm_dispatched": False}

    async def fake_publish(*args, **kwargs):
        return None

    monkeypatch.setattr(manager, "send", fake_send)
    monkeypatch.setattr(manager, "publish", fake_publish)

    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    try:
        async with AsyncSessionLocal() as db:
            await _clean(db)
            try:
                cust_u = User(phone_number=PHONES[0], role=UserRole.CUSTOMER, full_name="Amali")
                d1_u = User(phone_number=PHONES[1], role=UserRole.DRIVER, full_name="Nimal")
                d2_u = User(phone_number=PHONES[2], role=UserRole.DRIVER, full_name="Kamal")
                d3_u = User(phone_number=PHONES[3], role=UserRole.DRIVER, full_name="Sunil")
                db.add_all([cust_u, d1_u, d2_u, d3_u])
                await db.flush()

                cust = Customer(user_id=cust_u.id)
                # d1 & d2 are nearby idle drivers; d3 is a back-to-back / moved driver
                # who was alerted at booking time (logged in BookingDispatchLog).
                d1 = Driver(
                    user_id=d1_u.id,
                    status=DriverStatus.APPROVED,
                    is_approved=True,
                    is_online=True,
                    vehicle_type="tuk",
                    current_lat=6.915,
                    current_lng=79.878,
                )
                d2 = Driver(
                    user_id=d2_u.id,
                    status=DriverStatus.APPROVED,
                    is_approved=True,
                    is_online=True,
                    vehicle_type="tuk",
                    current_lat=6.916,
                    current_lng=79.879,
                )
                d3 = Driver(
                    user_id=d3_u.id,
                    status=DriverStatus.APPROVED,
                    is_approved=True,
                    is_online=True,
                    vehicle_type="tuk",
                    current_lat=7.25,
                    current_lng=80.10,
                )
                db.add_all([cust, d1, d2, d3])
                await db.flush()

                ride = Booking(
                    booking_ref="ZGTESTST01",
                    customer_id=cust.id,
                    service_type="tuk",
                    status=BookingStatus.SEARCHING,
                    pickup_lat=PICKUP[0],
                    pickup_lng=PICKUP[1],
                    pickup_address="Borella",
                    drop_lat=DROP[0],
                    drop_lng=DROP[1],
                    drop_address="Nugegoda",
                    payment_method="cash",
                )
                db.add(ride)
                await db.flush()

                db.add_all([
                    BookingDispatchLog(booking_id=ride.id, driver_id=d1.id, was_alerted=True, status="offered"),
                    BookingDispatchLog(booking_id=ride.id, driver_id=d2.id, was_alerted=True, status="offered"),
                    BookingDispatchLog(booking_id=ride.id, driver_id=d3.id, was_alerted=True, status="offered"),
                ])
                await db.commit()

                await accept_booking(ride.id, db, d1_u)

                ride_taken_targets = {uid for uid, ev, _ in sent if ev == "ride_taken"}
                assert {d2_u.id, d3_u.id}.issubset(ride_taken_targets)
                assert d1_u.id not in ride_taken_targets

                # No DB Notification rows created for the other drivers.
                other_notices = await db.execute(
                    select(Notification).where(Notification.user_id.in_([d2_u.id, d3_u.id]))
                )
                assert other_notices.scalars().all() == []
            finally:
                await db.rollback()
                await _clean(db)
    finally:
        await engine.dispose()
