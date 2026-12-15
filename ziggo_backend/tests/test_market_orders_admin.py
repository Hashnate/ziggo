"""Admin > Market Orders: every order the stores receive, and where it is stuck."""
import sys
from datetime import datetime, timedelta, timezone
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
from app.models import (
    Customer,
    Driver,
    DriverStatus,
    MarketOrder,
    MarketOrderItem,
    MarketOrderStatus,
    MarketVendor,
    Product,
    User,
    UserRole,
)
from ziggo_admin_panel import food_tracking, market_orders
from ziggo_admin_panel import routes as admin_routes

S = MarketOrderStatus
PHONES = [f"07799906{i:02d}" for i in range(3)]
REF = "MOADM"


async def _clean(db):
    users = select(User.id).where(User.phone_number.in_(PHONES))
    await db.execute(delete(MarketOrder).where(MarketOrder.order_ref.like(f"{REF}%")))
    await db.execute(delete(MarketVendor).where(MarketVendor.name.like("Orders Test %")))
    await db.execute(delete(Driver).where(Driver.user_id.in_(users)))
    await db.execute(delete(Customer).where(Customer.user_id.in_(users)))
    await db.execute(delete(User).where(User.phone_number.in_(PHONES)))
    await db.commit()


@pytest.fixture
async def world():
    # An earlier test can leave pooled connections bound to its own event loop.
    await engine.dispose(close=False)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    async with AsyncSessionLocal() as db:
        await _clean(db)
        cust_u = User(phone_number=PHONES[0], role=UserRole.CUSTOMER, full_name="Amali Market")
        owner = User(phone_number=PHONES[1], role=UserRole.CUSTOMER, full_name="Store Owner")
        rider_u = User(phone_number=PHONES[2], role=UserRole.DRIVER, full_name="Rider Market")
        db.add_all([cust_u, owner, rider_u])
        await db.flush()
        customer = Customer(user_id=cust_u.id, wallet_balance=Decimal("0"))
        rider = Driver(user_id=rider_u.id, nic_number="990060000V", license_number="LICMO001", vehicle_type="bike",
                       vehicle_number="MO-0001", status=DriverStatus.APPROVED, is_approved=True, is_online=True,
                       driver_type="delivery", current_lat=Decimal("6.91"), current_lng=Decimal("79.87"))
        store = MarketVendor(name="Orders Test Store", is_active=True, owner_id=owner.id, phone_number="0112000000",
                             lat=Decimal("6.9147"), lng=Decimal("79.8778"))
        other = MarketVendor(name="Orders Test Other", is_active=True)
        db.add_all([customer, rider, store, other])
        await db.flush()
        rice = Product(vendor_id=store.id, name="Red Rice", price=Decimal("340"), unit="1 kg")
        db.add(rice)
        await db.commit()
        try:
            yield SimpleNamespace(db=db, customer=customer, rider=rider, store=store, other=other, rice=rice)
        finally:
            await db.rollback()
            await _clean(db)
    await engine.dispose()


async def _order(w, n, status, *, age_min=0, store=None, driver=None, **extra):
    """`age_min`: how long ago it was placed, and how long it has been at its step."""
    at = datetime.now(timezone.utc) - timedelta(minutes=age_min)
    accepted = status not in (S.PENDING, S.CANCELLED)
    ready = status in (S.READY_FOR_PICKUP, S.OUT_FOR_DELIVERY, S.DELIVERED)
    values = dict(
        order_ref=f"{REF}{n:03d}", customer_id=w.customer.id, vendor_id=(store or w.store).id, status=status,
        total_amount=Decimal("680"), delivery_fee=Decimal("170"), final_amount=Decimal("850"), payment_method="cash",
        payment_status="pending", delivery_address="12 Main St", delivery_lat=Decimal("6.9"),
        delivery_lng=Decimal("79.85"), driver_id=driver.id if driver else None, created_at=at,
        confirmed_at=at if accepted else None, ready_at=at if ready else None,
        picked_up_at=at if status in (S.OUT_FOR_DELIVERY, S.DELIVERED) else None,
        delivered_at=at if status == S.DELIVERED else None,
    )
    o = MarketOrder(**{**values, **extra})
    w.db.add(o)
    await w.db.flush()
    w.db.add(MarketOrderItem(order_id=o.id, product_id=w.rice.id, quantity=2, price_at_order=Decimal("340")))
    await w.db.commit()
    return o


async def _get(url, role="superadmin"):
    app = FastAPI()
    app.include_router(admin_routes.router, prefix="/admin")
    app.include_router(market_orders.router, prefix="/admin")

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
        return await c.get(url)


async def test_every_order_is_listed_at_its_step(world):
    w = world
    await _order(w, 1, S.PENDING, age_min=9)                                      # unanswered: late
    await _order(w, 2, S.PROCESSING, age_min=8)
    await _order(w, 3, S.READY_FOR_PICKUP, age_min=12)                            # no rider: late
    await _order(w, 4, S.READY_FOR_PICKUP, age_min=7, driver=w.rider)
    await _order(w, 5, S.READY_FOR_PICKUP, age_min=6, delivery_mode="self")       # the store delivers it
    await _order(w, 6, S.OUT_FOR_DELIVERY, age_min=5, driver=w.rider)
    await _order(w, 7, S.READY_FOR_PICKUP, age_min=90, is_self_pickup=True)       # a day to collect it: not late
    await _order(w, 8, S.DELIVERED, age_min=0, driver=w.rider)
    await _order(w, 9, S.CANCELLED, age_min=0, cancellation_reason="Out of stock")
    await _order(w, 10, S.PENDING, store=w.other)

    base = f"/admin/market-orders/feed?vendor_id={w.store.id}"
    j = (await _get(base)).json()
    assert j["counts"] == {"store": 1, "packing": 1, "no_rider": 1, "to_store": 1, "store_delivers": 1,
                           "delivering": 1, "pickup": 1, "active": 7, "attention": 2}
    stages = {r["ref"][-3:]: r["stage"] for r in j["rows"]}
    assert stages == {"001": "store", "002": "packing", "003": "no_rider", "004": "to_store",
                      "005": "store_delivers", "006": "delivering", "007": "pickup"}
    assert [r["ref"][-3:] for r in j["rows"]] == ["006", "005", "004", "002", "001", "003", "007"], "newest first"
    first = next(r for r in j["rows"] if r["ref"].endswith("001"))
    assert first["alert"] == "Store hasn't answered for 9 min"
    assert (first["store"]["name"], first["store"]["phone"]) == ("Orders Test Store", "0112000000")
    assert (first["customer"], first["customer_phone"], first["items"], first["amount"]) == (
        "Amali Market", PHONES[0], 2, 850.0)

    async def refs(q):
        return {r["ref"][-3:] for r in (await _get(f"{base}&{q}")).json()["rows"]}

    assert await refs("view=attention") == {"001", "003"}
    assert await refs("view=delivered") == {"008"}
    assert await refs("view=cancelled") == {"009"}
    assert len(await refs("view=all")) == 9
    assert await refs("view=all&q=Rider Market") == {"004", "006", "008"}
    assert await refs(f"view=all&q={PHONES[0]}") == await refs("view=all")
    assert await refs("view=all&date_to=2020-01-01") == set()


async def test_totals_are_for_admins_only(world):
    w = world
    await _order(w, 1, S.DELIVERED)
    await _order(w, 2, S.CANCELLED)
    await _order(w, 3, S.PENDING)
    await _order(w, 4, S.DELIVERED, age_min=3 * 24 * 60)
    url = f"/admin/market-orders/feed?vendor_id={w.store.id}"
    assert (await _get(url)).json()["totals"] == {
        "received_today": 3, "delivered_today": 1, "sales_today": 850.0, "cancelled_today": 1}
    staff = (await _get(url, "data_entry")).json()
    assert "totals" not in staff and len(staff["rows"]) == 1
    assert 'id="tSales"' in (await _get("/admin/market-orders")).text
    page = await _get("/admin/market-orders", "data_entry")
    assert page.status_code == 200 and 'id="tSales"' not in page.text


async def test_one_order(world):
    w = world
    o = await _order(w, 1, S.OUT_FOR_DELIVERY, driver=w.rider, payment_method="card_12", promo_code="SAVE50",
                     final_amount=Decimal("800"))
    page = await _get(f"/admin/market-orders/{o.id}")
    assert page.status_code == 200 and o.order_ref in page.text
    j = (await _get(f"/admin/market-orders/{o.id}/feed")).json()
    assert [(s["key"], s["done"]) for s in j["timeline"]] == [
        ("placed", True), ("confirmed", True), ("ready", True), ("rider", True), ("picked_up", True), ("delivered", False)]
    rider_step = j["timeline"][3]
    assert (rider_step["note"], rider_step["at"]) == ("Rider Market", None), "the accept time isn't recorded"
    assert j["items"] == [{"name": "Red Rice", "unit": "1 kg", "qty": 2, "price": 340.0}]
    m = j["money"]
    assert (m["items"], m["delivery_fee"], m["discount"], m["total"], m["payment_method"]) == (680, 170, 50, 800, "card")
    assert j["rider"]["lat"] and j["store"]["has_owner"] and j["cancel_reason"] is None
    assert (await _get("/admin/market-orders/999999999")).status_code == 404
    assert (await _get("/admin/market-orders/999999999/feed")).status_code == 404


async def test_timeline_by_delivery_type(world):
    w = world

    async def steps(o):
        j = (await _get(f"/admin/market-orders/{o.id}/feed")).json()
        return [s["label"] for s in j["timeline"] if s["done"]], [s["label"] for s in j["timeline"]], j

    own = await _order(w, 1, S.READY_FOR_PICKUP, delivery_mode="self")
    done, labels, j = await steps(own)
    assert labels == ["Order placed", "Store accepted", "Packed and ready", "Sent out by the store", "Delivered"]
    assert len(done) == 3 and j["store_delivers"]
    pickup = await _order(w, 2, S.DELIVERED, is_self_pickup=True, delivery_mode="self")
    done, labels, j = await steps(pickup)
    assert done == labels and labels[-1] == "Collected by customer" and not j["store_delivers"]
    gone = await _order(w, 3, S.CANCELLED, cancellation_reason="Customer cancelled the order")
    done, labels, j = await steps(gone)
    assert labels == ["Order placed", "Cancelled"] and j["cancel_reason"] == "Customer cancelled the order"
    # An order from before times were recorded still shows how far it got.
    old = await _order(w, 4, S.SHIPPED, confirmed_at=None)
    done, _, j = await steps(old)
    assert j["stage"]["key"] == "delivering" and len(done) == 5


async def test_links_to_the_page(world):
    w = world
    o = await _order(w, 1, S.READY_FOR_PICKUP, driver=w.rider)
    jobs = await food_tracking.driver_jobs(w.db)
    assert jobs[w.rider.id]["url"] == f"/admin/market-orders/{o.id}"
    page = await _get("/admin/market-orders")
    assert 'href="/admin/market-orders" class="sidebar-item active"' in page.text
    store = await _get(f"/admin/market/{w.store.id}")
    assert store.status_code == 200 and f"/admin/market-orders?view=all&vendor_id={w.store.id}" in store.text.replace("&amp;", "&")
