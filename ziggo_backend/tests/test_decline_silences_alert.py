"""Declining a ride/food/market offer must:
1. Silently stop the ringing alarm / notification / overlay on that driver's
   devices (without affecting other drivers).
2. Prevent GET /driver/pending-request from returning a booking the driver
   already declined.
"""
import asyncio
from sqlalchemy import delete, select

import app.models  # noqa: F401
from app.api.v1.bookings import decline_booking
from app.api.v1.driver import get_pending_request
from app.api.v1.food import decline_food_order
from app.api.v1.market import decline_market_order
from app.database import AsyncSessionLocal, Base, engine
from app.models import (
    Booking,
    BookingDispatchLog,
    BookingStatus,
    Customer,
    Driver,
    DriverStatus,
    FoodOrder,
    FoodOrderStatus,
    MarketOrder,
    MarketOrderStatus,
    Notification,
    User,
    UserRole,
)
from app.services.ws_manager import manager

PHONES = [f"07799906{i:02d}" for i in range(1, 5)]


async def _clean(db):
    users = select(User.id).where(User.phone_number.in_(PHONES))
    customers = select(Customer.id).where(Customer.user_id.in_(users))
    drivers = select(Driver.id).where(Driver.user_id.in_(users))
    await db.execute(delete(BookingDispatchLog).where(BookingDispatchLog.driver_id.in_(drivers)))
    await db.execute(delete(FoodOrder).where(FoodOrder.customer_id.in_(customers)))
    await db.execute(delete(MarketOrder).where(MarketOrder.customer_id.in_(customers)))
    await db.execute(delete(Booking).where(Booking.customer_id.in_(customers)))
    await db.execute(delete(Notification).where(Notification.user_id.in_(users)))
    await db.execute(delete(Driver).where(Driver.user_id.in_(users)))
    await db.execute(delete(Customer).where(Customer.user_id.in_(users)))
    await db.execute(delete(User).where(User.phone_number.in_(PHONES)))
    await db.commit()


async def test_decline_booking_silences_driver_and_hides_pending_request():
    sent = []
    orig_send = manager.send

    async def fake_send(user_id, event, payload):
        sent.append((user_id, event, payload))
        return {"sockets": 1, "delivered": 1, "fcm_dispatched": False}

    manager.send = fake_send
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    try:
        async with AsyncSessionLocal() as db:
            await _clean(db)
            try:
                cust_u = User(phone_number=PHONES[0], role=UserRole.CUSTOMER, full_name="Cust")
                d1_u = User(phone_number=PHONES[1], role=UserRole.DRIVER, full_name="Driver1")
                d2_u = User(phone_number=PHONES[2], role=UserRole.DRIVER, full_name="Driver2")
                db.add_all([cust_u, d1_u, d2_u])
                await db.flush()

                cust = Customer(user_id=cust_u.id)
                d1 = Driver(
                    user_id=d1_u.id,
                    status=DriverStatus.APPROVED,
                    is_approved=True,
                    is_online=True,
                    vehicle_type="tuk",
                )
                d2 = Driver(
                    user_id=d2_u.id,
                    status=DriverStatus.APPROVED,
                    is_approved=True,
                    is_online=True,
                    vehicle_type="tuk",
                )
                db.add_all([cust, d1, d2])
                await db.flush()

                ride = Booking(
                    booking_ref="ZGTESTDC01",
                    customer_id=cust.id,
                    service_type="tuk",
                    status=BookingStatus.SEARCHING,
                    pickup_lat=6.9147,
                    pickup_lng=79.8778,
                    pickup_address="Borella",
                    drop_lat=6.8649,
                    drop_lng=79.8997,
                    drop_address="Nugegoda",
                    payment_method="cash",
                )
                db.add(ride)
                await db.flush()

                db.add_all([
                    BookingDispatchLog(booking_id=ride.id, driver_id=d1.id, was_alerted=True, status="offered"),
                    BookingDispatchLog(booking_id=ride.id, driver_id=d2.id, was_alerted=True, status="offered"),
                    Notification(
                        user_id=d1_u.id,
                        title="New ride request",
                        body="Borella -> Nugegoda",
                        type="ride_request",
                        data=f'{{"booking_id":{ride.id}}}',
                    ),
                    Notification(
                        user_id=d2_u.id,
                        title="New ride request",
                        body="Borella -> Nugegoda",
                        type="ride_request",
                        data=f'{{"booking_id":{ride.id}}}',
                    ),
                ])
                await db.commit()

                # Before decline, both drivers can recover the pending request.
                p1_before = await get_pending_request(db=db, user=d1_u)
                assert p1_before is not None and p1_before["booking_id"] == ride.id

                res = await decline_booking(ride.id, db=db, user=d1_u)
                assert res == {"ok": True, "status": BookingStatus.SEARCHING.value}

                # Only d1 receives the silent ride_taken stop signal.
                assert sent == [(d1_u.id, "ride_taken", {"booking_id": ride.id, "booking_ref": ride.booking_ref})]

                # d1 no longer gets the declined ride back on resume; d2 still does.
                assert await get_pending_request(db=db, user=d1_u) is None
                p2_after = await get_pending_request(db=db, user=d2_u)
                assert p2_after is not None and p2_after["booking_id"] == ride.id
            finally:
                await db.rollback()
                await _clean(db)
    finally:
        manager.send = orig_send
        await engine.dispose()


async def test_decline_booking_creates_log_if_missing_and_hides_pending_request():
    sent = []
    orig_send = manager.send

    async def fake_send(user_id, event, payload):
        sent.append((user_id, event, payload))
        return {"sockets": 1, "delivered": 1, "fcm_dispatched": False}

    manager.send = fake_send
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    try:
        async with AsyncSessionLocal() as db:
            await _clean(db)
            try:
                cust_u = User(phone_number=PHONES[0], role=UserRole.CUSTOMER, full_name="Cust")
                d1_u = User(phone_number=PHONES[1], role=UserRole.DRIVER, full_name="Driver1")
                db.add_all([cust_u, d1_u])
                await db.flush()

                cust = Customer(user_id=cust_u.id)
                d1 = Driver(
                    user_id=d1_u.id,
                    status=DriverStatus.APPROVED,
                    is_approved=True,
                    is_online=True,
                    vehicle_type="tuk",
                )
                db.add_all([cust, d1])
                await db.flush()

                ride = Booking(
                    booking_ref="ZGTESTDC02",
                    customer_id=cust.id,
                    service_type="tuk",
                    status=BookingStatus.SEARCHING,
                    pickup_lat=6.9147,
                    pickup_lng=79.8778,
                    pickup_address="Borella",
                    drop_lat=6.8649,
                    drop_lng=79.8997,
                    drop_address="Nugegoda",
                    payment_method="cash",
                )
                db.add(ride)
                await db.flush()

                # Scheduled-dispatch case: Notification exists, no BookingDispatchLog row yet.
                db.add(
                    Notification(
                        user_id=d1_u.id,
                        title="New ride request",
                        body="Borella -> Nugegoda",
                        type="ride_request",
                        data=f'{{"booking_id":{ride.id}}}',
                    )
                )
                await db.commit()

                await decline_booking(ride.id, db=db, user=d1_u)
                log_q = await db.execute(
                    select(BookingDispatchLog).where(
                        BookingDispatchLog.booking_id == ride.id,
                        BookingDispatchLog.driver_id == d1.id,
                    )
                )
                log = log_q.scalars().first()
                assert log is not None and log.status == "declined"
                assert await get_pending_request(db=db, user=d1_u) is None
                assert sent == [(d1_u.id, "ride_taken", {"booking_id": ride.id, "booking_ref": ride.booking_ref})]
            finally:
                await db.rollback()
                await _clean(db)
    finally:
        manager.send = orig_send
        await engine.dispose()


async def test_decline_food_and_market_orders_silence_driver():
    sent = []
    orig_send = manager.send

    async def fake_send(user_id, event, payload):
        sent.append((user_id, event, payload))
        return {"sockets": 1, "delivered": 1, "fcm_dispatched": False}

    manager.send = fake_send
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    try:
        async with AsyncSessionLocal() as db:
            await _clean(db)
            try:
                cust_u = User(phone_number=PHONES[0], role=UserRole.CUSTOMER, full_name="Cust")
                d1_u = User(phone_number=PHONES[1], role=UserRole.DRIVER, full_name="Driver1")
                db.add_all([cust_u, d1_u])
                await db.flush()

                cust = Customer(user_id=cust_u.id)
                d1 = Driver(
                    user_id=d1_u.id,
                    status=DriverStatus.APPROVED,
                    is_approved=True,
                    is_online=True,
                    vehicle_type="bike",
                    driver_type="food",
                )
                db.add_all([cust, d1])
                await db.flush()

                food_order = FoodOrder(
                    order_ref="FOTESTDC01",
                    customer_id=cust.id,
                    status=FoodOrderStatus.READY_FOR_PICKUP,
                )
                market_order = MarketOrder(
                    order_ref="MKTESTDC01",
                    customer_id=cust.id,
                    status=MarketOrderStatus.READY_FOR_PICKUP,
                )
                db.add_all([food_order, market_order])
                await db.commit()

                f_res = await decline_food_order(food_order.id, db=db, user=d1_u)
                m_res = await decline_market_order(market_order.id, db=db, user=d1_u)
                assert f_res["ok"] is True
                assert m_res["ok"] is True
                assert sent == [
                    (d1_u.id, "order_taken", {"food_order_id": food_order.id, "order_ref": "FOTESTDC01"}),
                    (d1_u.id, "market_order_taken", {"market_order_id": market_order.id, "order_ref": "MKTESTDC01"}),
                ]
            finally:
                await db.rollback()
                await _clean(db)
    finally:
        manager.send = orig_send
        await engine.dispose()


if __name__ == "__main__":
    async def _run_all():
        await test_decline_booking_silences_driver_and_hides_pending_request()
        await test_decline_booking_creates_log_if_missing_and_hides_pending_request()
        await test_decline_food_and_market_orders_silence_driver()
        print("ALL 3 DECLINE TESTS PASSED")

    asyncio.run(_run_all())
