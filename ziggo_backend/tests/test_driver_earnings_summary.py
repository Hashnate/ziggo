"""Regression tests for driver earnings summary after office/wallet commission settlement."""
import asyncio
from decimal import Decimal

import app.models  # noqa: F401
from app.database import AsyncSessionLocal, Base, engine
from app.models import Booking, BookingStatus, Customer, Driver, DriverStatus, User, UserRole
from app.services.finance_service import (
    get_driver_earnings_summary,
    get_driver_outstanding_commission,
    record_driver_commission_payment,
)


async def _run_earnings_summary_test():
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    try:
        async with AsyncSessionLocal() as db:
            cust_user = User(phone_number="0779990801", role=UserRole.CUSTOMER, full_name="Cust")
            drv_user = User(phone_number="0779990802", role=UserRole.DRIVER, full_name="Muneer Test")
            db.add_all([cust_user, drv_user])
            await db.flush()

            cust = Customer(user_id=cust_user.id)
            drv = Driver(
                user_id=drv_user.id,
                status=DriverStatus.APPROVED,
                is_approved=True,
                vehicle_type="car",
            )
            db.add_all([cust, drv])
            await db.flush()

            # Cash ride: customer paid 1000, driver earned 850 -> owes 150 commission
            db.add(Booking(
                booking_ref="ZGSUMM01",
                customer_id=cust.id,
                driver_id=drv.id,
                service_type="car",
                status=BookingStatus.COMPLETED,
                payment_method="cash",
                pickup_lat=6.9147,
                pickup_lng=79.8778,
                pickup_address="Borella",
                drop_lat=6.8649,
                drop_lng=79.8997,
                drop_address="Nugegoda",
                fare_amount=Decimal("1000.00"),
                final_amount=Decimal("1000.00"),
                platform_fee=Decimal("150.00"),
                driver_earnings=Decimal("850.00"),
            ))
            await db.commit()

            before = await get_driver_earnings_summary(db, drv.id)
            assert before["collected"] == 1000.0
            assert before["earnings"] == 850.0
            assert before["lifetime_commission"] == 150.0
            assert before["commission_paid"] == 0.0
            assert before["outstanding_commission"] == 150.0
            assert before["commission"] == 150.0

            # Driver pays 150 at the Ziggo office
            await record_driver_commission_payment(
                db, drv.id, Decimal("150.00"), payment_method="Cash at office"
            )

            assert await get_driver_outstanding_commission(db, drv.id) == Decimal("0")
            after = await get_driver_earnings_summary(db, drv.id)
            assert after["outstanding_commission"] == 0.0
            assert after["commission"] == 0.0
            assert after["lifetime_commission"] == 150.0
            assert after["commission_paid"] == 150.0
            assert after["paid"] == 0.0
            assert after["pending"] == 0.0
    finally:
        await engine.dispose()


def test_driver_earnings_summary_clears_commission_after_office_payment():
    asyncio.run(_run_earnings_summary_test())
