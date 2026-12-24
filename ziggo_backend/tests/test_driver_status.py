"""Suspended drivers read "Suspended" everywhere and are not counted as new applicants;
settling commission does not lift a suspension made by staff; Flash and Courier show
their real revenue, but not to data entry staff."""
import csv
import io
import re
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
from sqlalchemy import delete, func, select

import app.models  # noqa: F401  (registers every table for create_all)
import app.api.v1.public  # noqa: F401  (tables the drivers page and the dashboard read)
from app.database import AsyncSessionLocal, Base, engine, get_db
from app.models import Booking, BookingStatus, Customer, Driver, DriverStatus, DriverVehicle, User, UserRole
from app.services.finance_service import check_and_deactivate_driver
from ziggo_admin_panel import routes as admin_routes
from ziggo_admin_panel.dashboard_summary import build_summary

# name: (status, is_approved, what the panel should call it)
DRIVERS = {
    "Statustest Newbie": (DriverStatus.PENDING, False, "Pending Review"),
    "Statustest Bystaff": (DriverStatus.SUSPENDED, False, "Suspended"),
    "Statustest Settled": (DriverStatus.APPROVED, False, "Suspended"),  # left by the old settlement code
    "Statustest Unpaid": (DriverStatus.SUSPENDED, True, "Suspended"),
    "Statustest Working": (DriverStatus.APPROVED, True, "Offline"),
}
PHONES = [f"07799906{i:02d}" for i in range(len(DRIVERS) + 1)]
REF = "DSTAT"


async def _clean(db):
    users = select(User.id).where(User.phone_number.in_(PHONES))
    drivers = select(Driver.id).where(Driver.user_id.in_(users))
    await db.execute(delete(Booking).where(Booking.booking_ref.like(f"{REF}%")))
    await db.execute(delete(DriverVehicle).where(DriverVehicle.driver_id.in_(drivers)))
    await db.execute(delete(Driver).where(Driver.user_id.in_(users)))
    await db.execute(delete(Customer).where(Customer.user_id.in_(users)))
    await db.execute(delete(User).where(User.phone_number.in_(PHONES)))
    await db.commit()


async def _pending_count(db):
    return next((a["count"] for a in (await build_summary(db, days=7, show_totals=True))["attention"]
                 if a["key"] == "drivers"), 0)


@pytest.fixture
async def world():
    await engine.dispose(close=False)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    async with AsyncSessionLocal() as db:
        await _clean(db)
        before = await _pending_count(db)
        drivers = {}
        for i, (name, (status, approved, _)) in enumerate(DRIVERS.items()):
            user = User(phone_number=PHONES[i], role=UserRole.DRIVER, full_name=name)
            db.add(user)
            await db.flush()
            d = Driver(user_id=user.id, nic_number=f"99006000{i}V", license_number=f"DST{i}", vehicle_type="tuk",
                       vehicle_number=f"ST-000{i}", status=status, is_approved=approved)
            db.add(d)
            await db.flush()
            db.add(DriverVehicle(driver_id=d.id, vehicle_type="tuk", vehicle_number=d.vehicle_number,
                                 is_approved=False, is_active=True))
            drivers[name] = d
        await db.commit()
        try:
            yield SimpleNamespace(db=db, drivers=drivers, before=before)
        finally:
            await db.rollback()
            await _clean(db)
    await engine.dispose()


async def _get(url, role="superadmin", **params):
    app = FastAPI()
    app.include_router(admin_routes.router, prefix="/admin")

    async def _admin(request: Request):
        admin = SimpleNamespace(id=1, role=UserRole.ADMIN, admin_role=role, phone_number="0700000000",
                                full_name="Test Admin", email="admin@ziggo.com")
        request.state.admin = admin
        return admin

    async def _db():
        async with AsyncSessionLocal() as session:
            yield session

    app.dependency_overrides[get_db] = _db
    app.dependency_overrides[admin_routes.current_admin] = _admin
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as c:
        r = await c.get(url, params=params)
    assert r.status_code == 200, r.text[:500]
    return r


def _badges(html, name_to_badge):
    """The status badge in each driver's table row."""
    found = {}
    for row in re.findall(r"<tr\b.*?</tr>", html, re.S):
        name = next((n for n in name_to_badge if n in row), None)
        if name:
            found[name] = next(b for b in ("Pending", "Suspended", "Online", "Offline", "Verified")
                               if re.search(rf">\s*{b}\s*</span>", row))
    return found


async def test_drivers_page_badges_and_filters(world):
    want = {n: label.replace(" Review", "") for n, (_, _, label) in DRIVERS.items()}
    assert _badges((await _get("/admin/drivers", search="Statustest")).text, DRIVERS) == want
    for status, label in (("pending", "Pending"), ("suspended", "Suspended")):
        shown = _badges((await _get("/admin/drivers", search="Statustest", status=status)).text, DRIVERS)
        assert shown == {n: b for n, b in want.items() if b == label}


async def test_drivers_export_says_the_same(world):
    def rows(r):
        return {row["Name"]: row["Status"] for row in csv.DictReader(io.StringIO(r.text.lstrip("\ufeff")))}

    want = {n: label for n, (_, _, label) in DRIVERS.items()}
    assert rows(await _get("/admin/drivers/export", search="Statustest")) == want
    for status, label in (("pending", "Pending Review"), ("suspended", "Suspended")):
        r = await _get("/admin/drivers/export", search="Statustest", status=status)
        assert rows(r) == {n: s for n, s in want.items() if s == label}
        assert status in r.headers["content-disposition"]


async def test_vehicles_page_agrees_with_the_drivers_page(world):
    shown = _badges((await _get("/admin/vehicles", search="Statustest")).text, DRIVERS)
    assert {n for n, b in shown.items() if b == "Suspended"} == {
        n for n, (_, _, label) in DRIVERS.items() if label == "Suspended"}


async def test_only_new_applicants_wait_for_review(world):
    assert await _pending_count(world.db) == world.before + 1


async def test_paying_commission_only_lifts_the_commission_block(world):
    for name, status in (("Statustest Bystaff", DriverStatus.SUSPENDED), ("Statustest Unpaid", DriverStatus.APPROVED)):
        d = world.drivers[name]
        await check_and_deactivate_driver(world.db, d.id)
        await world.db.refresh(d)
        assert d.status == status, name


@pytest.mark.parametrize("page,flag", [("flash", "is_flash"), ("courier", "is_courier")])
async def test_parcel_revenue_is_real_and_hidden_from_data_entry(world, page, flag):
    db = world.db
    cu = User(phone_number=PHONES[-1], role=UserRole.CUSTOMER, full_name="Statustest Customer")
    db.add(cu)
    await db.flush()
    customer = Customer(user_id=cu.id)
    db.add(customer)
    await db.flush()
    for n, (status, amount) in enumerate(((BookingStatus.COMPLETED, "7150.40"), (BookingStatus.CANCELLED, "999"))):
        db.add(Booking(booking_ref=f"{REF}{n}", customer_id=customer.id, status=status, service_type="bike",
                       pickup_lat=Decimal("6.9"), pickup_lng=Decimal("79.8"), drop_lat=Decimal("6.95"),
                       drop_lng=Decimal("79.85"), final_amount=Decimal(amount), payment_method="cash", **{flag: True}))
    await db.commit()
    total = (await db.execute(select(func.sum(Booking.final_amount)).where(
        getattr(Booking, flag).is_(True), Booking.status == BookingStatus.COMPLETED))).scalar()

    html = (await _get(f"/admin/{page}")).text
    assert "Revenue (Lifetime)" in html and f"Rs.{total:,.0f}<" in html
    assert "Revenue (Lifetime)" in (await _get(f"/admin/{page}", role="admin")).text
    assert "Revenue (Lifetime)" not in (await _get(f"/admin/{page}", role="data_entry")).text
