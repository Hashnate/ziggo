"""The driver export counts the trips a driver drove.

It used to show ``User.total_rides``, which only goes up for the customer of a
trip, so drivers with earnings were exported with 0 rides.
"""
import csv
import io
import sys
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

for _candidate in (str(Path(__file__).resolve().parents[2]), "/app"):
    if Path(_candidate, "ziggo_admin_panel").is_dir() and _candidate not in sys.path:
        sys.path.append(_candidate)

import httpx
import openpyxl
import pytest
from fastapi import FastAPI, Request
from sqlalchemy import delete, select

import app.models  # noqa: F401  (registers every table for create_all)
import app.api.v1.public  # noqa: F401  (driver applications, shown on the drivers page)
from app.database import AsyncSessionLocal, Base, engine, get_db
from app.models import (
    Booking,
    BookingStatus,
    Customer,
    Driver,
    DriverStatus,
    FoodOrder,
    FoodOrderStatus,
    MarketOrder,
    MarketOrderStatus,
    MarketVendor,
    Restaurant,
    User,
    UserRole,
)
from ziggo_admin_panel import routes as admin_routes

PHONES = [f"07799907{i:02d}" for i in range(3)]
REF = "DEXP"
XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


async def _clean(db):
    users = select(User.id).where(User.phone_number.in_(PHONES))
    await db.execute(delete(Booking).where(Booking.booking_ref.like(f"{REF}%")))
    await db.execute(delete(FoodOrder).where(FoodOrder.order_ref.like(f"{REF}%")))
    await db.execute(delete(MarketOrder).where(MarketOrder.order_ref.like(f"{REF}%")))
    await db.execute(delete(MarketVendor).where(MarketVendor.name == "Export Test Store"))
    await db.execute(delete(Restaurant).where(Restaurant.name == "Export Test Kitchen"))
    await db.execute(delete(Driver).where(Driver.user_id.in_(users)))
    await db.execute(delete(Customer).where(Customer.user_id.in_(users)))
    await db.execute(delete(User).where(User.phone_number.in_(PHONES)))
    await db.commit()


@pytest.fixture
async def client():
    # An earlier test can leave pooled connections bound to its own event loop.
    await engine.dispose(close=False)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    async with AsyncSessionLocal() as db:
        await _clean(db)
        # The busy driver's counter says 0. The idle one has 8 rides as a passenger.
        busy_u = User(phone_number=PHONES[0], role=UserRole.DRIVER, full_name="=Export Busy", total_rides=0)
        idle_u = User(phone_number=PHONES[1], role=UserRole.DRIVER, full_name="Export Idle", total_rides=8)
        cust_u = User(phone_number=PHONES[2], role=UserRole.CUSTOMER, full_name="Export Customer")
        db.add_all([busy_u, idle_u, cust_u])
        await db.flush()
        busy = Driver(user_id=busy_u.id, nic_number="200012345678", license_number="B1", vehicle_type="tuk",
                      vehicle_number="EX-0001", status=DriverStatus.APPROVED, is_approved=True,
                      total_earnings=Decimal("950.50"))
        idle = Driver(user_id=idle_u.id, nic_number="990080001V", license_number="B2", vehicle_type="tuk",
                      vehicle_number="EX-0002", status=DriverStatus.APPROVED, is_approved=True)
        customer = Customer(user_id=cust_u.id, wallet_balance=Decimal("0"))
        kitchen = Restaurant(name="Export Test Kitchen", owner_id=None, is_active=True, is_open=True)
        store = MarketVendor(name="Export Test Store", is_active=True)
        db.add_all([busy, idle, customer, kitchen, store])
        await db.flush()

        statuses = [BookingStatus.COMPLETED, BookingStatus.COMPLETED, BookingStatus.CANCELLED, BookingStatus.STARTED]
        db.add_all([
            Booking(booking_ref=f"{REF}{n}", customer_id=customer.id, driver_id=busy.id, status=s)
            for n, s in enumerate(statuses)
        ])
        db.add_all([
            FoodOrder(order_ref=f"{REF}F{n}", customer_id=customer.id, restaurant_id=kitchen.id, driver_id=busy.id,
                      status=s, total_amount=Decimal("500"), final_amount=Decimal("500"), payment_method="cash")
            for n, s in enumerate([FoodOrderStatus.DELIVERED, FoodOrderStatus.CANCELLED])
        ])
        db.add(MarketOrder(order_ref=f"{REF}M0", customer_id=customer.id, vendor_id=store.id, driver_id=busy.id,
                           status=MarketOrderStatus.DELIVERED, final_amount=Decimal("300")))
        await db.commit()

    app = FastAPI()
    app.include_router(admin_routes.router, prefix="/admin")

    async def _db():
        async with AsyncSessionLocal() as session:
            yield session

    async def _admin(request: Request):
        admin = SimpleNamespace(id=1, role=UserRole.ADMIN, admin_role="admin", phone_number="0700000001",
                                full_name="Test Admin", email="admin@ziggo.com")
        request.state.admin = admin
        return admin

    app.dependency_overrides[get_db] = _db
    app.dependency_overrides[admin_routes.current_admin] = _admin
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as c:
            yield c
    finally:
        async with AsyncSessionLocal() as db:
            await _clean(db)
        await engine.dispose()


def _by_vehicle(header, rows):
    return {r["Vehicle No"]: r for r in (dict(zip(header, row)) for row in rows)}


async def test_csv_counts_completed_trips(client):
    r = await client.get("/admin/drivers/export?status=approved")
    assert r.status_code == 200
    header, *rows = csv.reader(io.StringIO(r.text))
    assert all(len(row) == len(header) for row in rows)
    drivers = _by_vehicle(header, rows)

    busy = drivers["EX-0001"]
    assert (busy["Total Rides"], busy["Deliveries"], busy["Total Earnings (Rs.)"]) == ("2", "2", "950.5")
    # Rides taken as a passenger are not rides driven.
    idle = drivers["EX-0002"]
    assert (idle["Total Rides"], idle["Deliveries"], idle["Total Earnings (Rs.)"]) == ("0", "0", "0.0")


async def test_filtered_excel_counts_trips_and_keeps_text(client):
    r = await client.get("/admin/drivers/export?status=approved&search=EX-0001&format=xlsx")
    assert r.status_code == 200
    assert r.headers["content-type"].startswith(XLSX)
    assert "ziggo-drivers-approved.xlsx" in r.headers["content-disposition"]

    ws = openpyxl.load_workbook(io.BytesIO(r.content)).active
    header = [c.value for c in ws[1]]
    assert ws.max_row == 2  # the search filter applies
    row = {h: c for h, c in zip(header, ws[2])}
    assert (row["Total Rides"].value, row["Deliveries"].value) == (2, 2)
    assert row["Total Earnings (Rs.)"].value == 950.5

    # Text stays text: no date from "5/8", no 2E+11, no lost leading zero, no formula.
    assert row["Phone"].value == PHONES[0]
    assert row["NIC"].value == "200012345678"
    assert row["Completed Fields"].value == "5/8"
    assert row["Name"].value == "=Export Busy"
    assert row["Name"].data_type == "s"


async def test_filtered_page_offers_excel_and_csv(client):
    r = await client.get("/admin/drivers", params={"status": "approved", "search": "A & B"})
    assert r.status_code == 200
    page = r.text.replace("&amp;", "&")
    assert 'href="/admin/drivers/export?status=approved&search=A%20%26%20B&format=xlsx"' in page
    assert 'href="/admin/drivers/export?status=approved&search=A%20%26%20B"' in page
