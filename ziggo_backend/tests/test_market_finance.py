"""Finance > Market vendors: the list and one store's page open once a store has orders."""
import sys
from datetime import datetime, timezone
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
from app.database import AsyncSessionLocal, Base, engine, get_db
from app.models import Customer, MarketOrder, MarketOrderStatus, MarketVendor, User, UserRole
from app.services import finance_service as fin
from ziggo_admin_panel import routes as admin_routes

S = MarketOrderStatus
PHONE = "0779990700"
REF = "MOFIN"


async def _clean(db):
    await db.execute(delete(MarketOrder).where(MarketOrder.order_ref.like(f"{REF}%")))
    await db.execute(delete(MarketVendor).where(MarketVendor.name.like("Finance Test %")))
    users = select(User.id).where(User.phone_number == PHONE)
    await db.execute(delete(Customer).where(Customer.user_id.in_(users)))
    await db.execute(delete(User).where(User.phone_number == PHONE))
    await db.commit()


@pytest.fixture
async def store():
    await engine.dispose(close=False)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    async with AsyncSessionLocal() as db:
        await _clean(db)
        u = User(phone_number=PHONE, role=UserRole.CUSTOMER, full_name="Finance Customer")
        db.add(u)
        await db.flush()
        cust = Customer(user_id=u.id, wallet_balance=Decimal("0"))
        v = MarketVendor(name="Finance Test Store", is_active=True, commission_percentage=Decimal("12.50"))
        db.add_all([cust, v])
        await db.flush()
        now = datetime.now(timezone.utc)
        for n, status in enumerate([S.DELIVERED, S.CANCELLED, S.PENDING], 1):
            db.add(MarketOrder(
                order_ref=f"{REF}{n:03d}", customer_id=cust.id, vendor_id=v.id, status=status,
                total_amount=Decimal("680"), delivery_fee=Decimal("170"), final_amount=Decimal("850"),
                payment_method="cash", payment_status="pending", delivery_address="12 Main St",
                created_at=now, delivered_at=now if status == S.DELIVERED else None,
            ))
        await db.commit()
        try:
            yield SimpleNamespace(db=db, vendor=v)
        finally:
            await db.rollback()
            await _clean(db)
    await engine.dispose()


# Ziggo's share of a delivered order: 20% of the Rs.170 delivery fee plus the
# store's 12.5% of the Rs.680 items.
CUT = 34.0 + 85.0


async def test_vendor_list_counts_orders_with_the_store_commission(store):
    rows = await fin.vendor_finance_table(store.db)
    row = next(r for r in rows if r["vendor_id"] == store.vendor.id)
    assert (row["delivered"], row["cancelled"], row["pending_or_active"]) == (1, 1, 1)
    assert row["items_revenue"] == 680.0
    assert row["platform_commission"] == CUT


async def test_vendor_detail_uses_the_store_commission(store):
    data = await fin.vendor_finance_detail(store.db, store.vendor.id)
    assert data["totals"]["delivered"] == 1 and data["totals"]["cancelled"] == 1
    assert data["totals"]["platform_commission"] == CUT
    assert {o["ref"] for o in data["orders"]} == {f"{REF}001", f"{REF}002", f"{REF}003"}


async def _get(url):
    app = FastAPI()
    app.include_router(admin_routes.router, prefix="/admin")

    async def _admin(request: Request):
        admin = SimpleNamespace(id=1, role=UserRole.ADMIN, admin_role="superadmin", phone_number="0700000000",
                                full_name="Test Admin", email="admin@ziggo.com")
        request.state.admin = admin
        return admin

    async def _db():
        async with AsyncSessionLocal() as session:
            yield session

    app.dependency_overrides[get_db] = _db
    app.dependency_overrides[admin_routes.current_admin] = _admin
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as c:
        return await c.get(url)


async def test_market_finance_pages_open(store):
    r = await _get("/admin/finance/market")
    assert r.status_code == 200 and "Finance Test Store" in r.text
    r = await _get(f"/admin/finance/market/{store.vendor.id}")
    assert r.status_code == 200 and "Finance Test Store" in r.text and f"{REF}001" in r.text
