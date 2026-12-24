"""Finance > Customer spend: real amounts, search, dates, the Excel file, and who may open it."""
import io
import sys
from datetime import date, datetime, timezone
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
from app.database import AsyncSessionLocal, Base, engine, get_db
from app.models import Booking, BookingStatus, Customer, User, UserRole
from app.services import finance_service as fin
from ziggo_admin_panel import routes as admin_routes

PHONES = ["0779990801", "+94779990802"]
REF = "CSPND"


async def _clean(db):
    users = select(User.id).where(User.phone_number.in_(PHONES))
    await db.execute(delete(Booking).where(Booking.booking_ref.like(f"{REF}%")))
    await db.execute(delete(Customer).where(Customer.user_id.in_(users)))
    await db.execute(delete(User).where(User.phone_number.in_(PHONES)))
    await db.commit()


@pytest.fixture
async def world():
    await engine.dispose(close=False)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    async with AsyncSessionLocal() as db:
        await _clean(db)
        a = User(phone_number=PHONES[0], role=UserRole.CUSTOMER, full_name="Spendtest Amali")
        b = User(phone_number=PHONES[1], role=UserRole.CUSTOMER, full_name="=1+1 Spendtest")
        db.add_all([a, b])
        await db.flush()
        amali = Customer(user_id=a.id, wallet_balance=Decimal("250"))
        other = Customer(user_id=b.id, wallet_balance=Decimal("0"))
        db.add_all([amali, other])
        await db.flush()

        def ride(n, cust, amount, at, status=BookingStatus.COMPLETED, flash=False):
            return Booking(
                booking_ref=f"{REF}{n:03d}", customer_id=cust.id, status=status, is_flash=flash, service_type="tuk",
                pickup_address="A", pickup_lat=Decimal("6.9"), pickup_lng=Decimal("79.8"),
                drop_address="B", drop_lat=Decimal("6.95"), drop_lng=Decimal("79.85"),
                fare_amount=Decimal(amount), final_amount=Decimal(amount), payment_method="cash",
                booked_at=at, completed_at=at if status == BookingStatus.COMPLETED else None,
            )

        db.add_all([
            # 19:00 UTC on 9 March is 00:30 on 10 March in Sri Lanka.
            ride(1, amali, "500", datetime(2026, 3, 9, 19, 0, tzinfo=timezone.utc)),
            ride(2, amali, "300", datetime(2026, 3, 20, 6, 0, tzinfo=timezone.utc)),
            ride(3, amali, "182.37", datetime(2026, 3, 20, 6, 0, tzinfo=timezone.utc), flash=True),
            ride(4, amali, "999", datetime(2026, 3, 20, 6, 0, tzinfo=timezone.utc), status=BookingStatus.CANCELLED),
            ride(5, other, "100", datetime(2026, 4, 1, 6, 0, tzinfo=timezone.utc)),
        ])
        await db.commit()
        try:
            yield SimpleNamespace(db=db, amali=amali, other=other)
        finally:
            await db.rollback()
            await _clean(db)
    await engine.dispose()


async def _get(url, role="superadmin", **params):
    app = FastAPI()
    app.include_router(admin_routes.router, prefix="/admin")

    @app.exception_handler(admin_routes._AdminForbidden)
    async def _forbidden(request, exc):
        from fastapi.responses import PlainTextResponse
        return PlainTextResponse("forbidden", status_code=403)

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
        return await c.get(url, params=params)


async def _row(w, start=None, end=None):
    rows = await fin.customer_finance_table(w.db, start, end)
    return next((r for r in rows if r["customer_id"] == w.amali.id), None)


async def test_period_uses_sri_lanka_days_and_finished_orders(world):
    full = await _row(world)
    assert (full["rides"], full["ride_spend"], full["flash_spend"], full["total_spend"]) == (2, 800.0, 182.37, 982.37)
    assert await _row(world, date(2026, 3, 9), date(2026, 3, 9)) is None
    assert (await _row(world, date(2026, 3, 10), date(2026, 3, 10)))["total_spend"] == 500.0
    assert (await _row(world, start=date(2026, 3, 11)))["total_spend"] == 482.37
    assert (await _row(world, end=date(2026, 3, 11)))["wallet_balance"] == 250.0


@pytest.mark.parametrize("q", ["spendtest  AMALI", "0779990801", "+94 77 999 0801", "77999080"])
async def test_search_finds_name_or_any_way_of_writing_the_phone(world, q):
    rows = fin.filter_customers(await fin.customer_finance_table(world.db), q)
    assert world.amali.id in [r["customer_id"] for r in rows]


async def test_page_shows_amounts_and_keeps_the_filters(world):
    r = await _get("/admin/finance/customers", q="0779990801", start="2026-03-01", end="2026-03-31")
    assert r.status_code == 200
    assert "Spendtest Amali" in r.text and "Rs.982" in r.text and "Rs.250" in r.text
    assert "export/excel?q=0779990801&amp;start=2026-03-01&amp;end=2026-03-31" in r.text
    r = await _get("/admin/finance/customers", q="nobody has this name", start="rubbish", page=-4)
    assert r.status_code == 200 and "No customers match this search." in r.text
    r = await _get(f"/admin/finance/customers/{world.amali.id}")
    assert r.status_code == 200 and "Rs.982" in r.text


async def test_excel_matches_the_page_and_names_stay_text(world):
    r = await _get("/admin/finance/customers/export/excel", q="spendtest")
    assert r.status_code == 200
    ws = openpyxl.load_workbook(io.BytesIO(r.content)).active
    rows = [[c.value for c in row] for row in ws.iter_rows(min_row=5)]
    assert [x[0] for x in rows] == ["Spendtest Amali", "=1+1 Spendtest", "Total"]
    assert ws["A6"].data_type == "s"
    assert [x[2] for x in rows] == [982.37, 100, 1082.37]


@pytest.mark.parametrize("path", [
    "customers", "customers/export/excel", "customers/1", "restaurants", "restaurants/1", "market", "market/1",
])
async def test_data_entry_is_refused(world, path):
    assert (await _get(f"/admin/finance/{path}", role="data_entry")).status_code == 403


async def test_customer_page_total_counts_every_order(world):
    at = datetime(2026, 5, 1, 6, 0, tzinfo=timezone.utc)
    world.db.add_all([
        Booking(booking_ref=f"{REF}{n}", customer_id=world.amali.id, status=BookingStatus.COMPLETED, is_flash=False,
                fare_amount=Decimal("10"), final_amount=Decimal("10"), booked_at=at, completed_at=at)
        for n in range(100, 205)
    ])
    await world.db.commit()
    data = await fin.customer_finance_detail(world.db, world.amali.id)
    assert data["totals"]["total_spend"] == (await _row(world))["total_spend"] == 2032.37
