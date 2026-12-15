"""The admin dashboard summarises every service, not only rides.

The numbers are compared before and after adding known records, so rows other
tests leave in the database don't matter.
"""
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
import app.api.v1.public  # noqa: F401  (website messages, demo requests, partner applications)
from app.database import AsyncSessionLocal, Base, engine, get_db
from app.models import (
    Booking,
    BookingStatus,
    Customer,
    Driver,
    DriverStatus,
    Event,
    EventOrder,
    EventOrderStatus,
    FoodOrder,
    FoodOrderStatus,
    Incident,
    MarketOrder,
    MarketOrderStatus,
    MarketVendor,
    Restaurant,
    User,
    UserRole,
    WalletTransaction,
)
from ziggo_admin_panel import routes as admin_routes
from ziggo_admin_panel.dashboard_summary import COLOMBO_TZ, build_summary

PHONES = [f"07799908{i:02d}" for i in range(6)]
REF = "DSUM"


async def _clean(db):
    users = select(User.id).where(User.phone_number.in_(PHONES))
    await db.execute(delete(Booking).where(Booking.booking_ref.like(f"{REF}%")))
    await db.execute(delete(FoodOrder).where(FoodOrder.order_ref.like(f"{REF}%")))
    await db.execute(delete(MarketOrder).where(MarketOrder.order_ref.like(f"{REF}%")))
    await db.execute(delete(EventOrder).where(EventOrder.order_ref.like(f"{REF}%")))
    await db.execute(delete(Event).where(Event.name.like("Dash Test %")))
    await db.execute(delete(MarketVendor).where(MarketVendor.name.like("Dash Test %")))
    await db.execute(delete(Restaurant).where(Restaurant.name.like("Dash Test %")))
    await db.execute(delete(WalletTransaction).where(WalletTransaction.user_id.in_(users)))
    await db.execute(delete(Incident).where(Incident.reported_by_user_id.in_(users)))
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
        try:
            yield SimpleNamespace(db=db)
        finally:
            await db.rollback()
            await _clean(db)
    await engine.dispose()


async def _people(db):
    cu = User(phone_number=PHONES[0], role=UserRole.CUSTOMER, full_name="Dash Customer")
    du = User(phone_number=PHONES[1], role=UserRole.DRIVER, full_name="Dash Rider")
    db.add_all([cu, du])
    await db.flush()
    customer = Customer(user_id=cu.id, wallet_balance=Decimal("0"))
    rider = Driver(user_id=du.id, nic_number="990080000V", license_number="LICDS001", vehicle_type="bike",
                   vehicle_number="DS-0001", status=DriverStatus.APPROVED, is_approved=True, is_online=True,
                   driver_type="delivery")
    restaurant = Restaurant(name="Dash Test Kitchen", owner_id=None, is_active=True, is_open=True,
                            commission_percentage=Decimal("10"))
    vendor = MarketVendor(name="Dash Test Store", is_active=True, commission_percentage=Decimal("5"))
    event = Event(name="Dash Test Concert", starts_at=datetime.now(timezone.utc) + timedelta(days=5))
    db.add_all([customer, rider, restaurant, vendor, event])
    await db.flush()
    return SimpleNamespace(cu=cu, customer=customer, rider=rider, restaurant=restaurant, vendor=vendor, event=event)


def _booking(p, n, status, *, flash=False, courier=False, rental=False, amount=None, **times):
    return Booking(
        booking_ref=f"{REF}{n:04d}", customer_id=p.customer.id, status=status,
        is_flash=flash, is_courier=courier, is_rental=rental,
        pickup_lat=Decimal("6.9"), pickup_lng=Decimal("79.85"), drop_lat=Decimal("6.95"), drop_lng=Decimal("79.86"),
        final_amount=Decimal(str(amount)) if amount is not None else None, **times,
    )


def _food(p, n, status, amount=900, delivery_fee=Decimal("0"), **extra):
    return FoodOrder(
        order_ref=f"{REF}F{n:03d}", customer_id=p.customer.id, restaurant_id=p.restaurant.id, status=status,
        total_amount=Decimal(str(amount)), delivery_fee=delivery_fee, final_amount=Decimal(str(amount)),
        payment_method="cash", payment_status="pending", **extra,
    )


def _row(s, key):
    return next(r for r in s["services"] if r["key"] == key)


def _attention(s, key):
    return next((a["count"] for a in s["attention"] if a["key"] == key), None)


def _delta(before, after, key, field):
    return (_row(after, key)[field] or 0) - (_row(before, key)[field] or 0)


async def test_every_service_is_counted(world):
    db = world.db
    before = await build_summary(db, 7, True)
    before_30 = await build_summary(db, 30, True)
    p = await _people(db)
    now = datetime.now(timezone.utc)
    db.add_all([
        _booking(p, 1, BookingStatus.COMPLETED, amount=1000, completed_at=now, platform_fee=Decimal("80")),
        _booking(p, 2, BookingStatus.CANCELLED, cancelled_at=now, platform_fee=Decimal("99")),
        _booking(p, 3, BookingStatus.SEARCHING),
        _booking(p, 4, BookingStatus.SEARCHING, scheduled_at=now + timedelta(hours=2)),
        _booking(p, 5, BookingStatus.COMPLETED, rental=True, amount=5000, platform_fee=Decimal("400"),
                 booked_at=now - timedelta(days=3), completed_at=now - timedelta(days=3)),
        _booking(p, 6, BookingStatus.COMPLETED, flash=True, amount=400, completed_at=now, platform_fee=Decimal("60")),
        _booking(p, 7, BookingStatus.STARTED, courier=True),
        _booking(p, 8, BookingStatus.COMPLETED, amount=700,
                 booked_at=now - timedelta(days=10), completed_at=now - timedelta(days=10)),
        _food(p, 1, FoodOrderStatus.DELIVERED, delivered_at=now, delivery_fee=Decimal("100")),
        _food(p, 2, FoodOrderStatus.READY_FOR_PICKUP, created_at=now - timedelta(minutes=30),
              ready_at=now - timedelta(minutes=25)),
        _food(p, 3, FoodOrderStatus.CANCELLED, cancelled_at=now, cancelled_by="system"),
        MarketOrder(order_ref=f"{REF}M001", customer_id=p.customer.id, vendor_id=p.vendor.id,
                    status=MarketOrderStatus.PENDING, final_amount=Decimal("300")),
        MarketOrder(order_ref=f"{REF}M002", customer_id=p.customer.id, vendor_id=p.vendor.id,
                    status=MarketOrderStatus.DELIVERED, final_amount=Decimal("2000"),
                    delivery_fee=Decimal("200"), delivered_at=now),
        EventOrder(order_ref=f"{REF}E001", customer_id=p.customer.id, event_id=p.event.id,
                   status=EventOrderStatus.CONFIRMED, total_amount=Decimal("1500"), convenience_fee=Decimal("15")),
        EventOrder(order_ref=f"{REF}E002", customer_id=p.customer.id, event_id=p.event.id,
                   status=EventOrderStatus.PENDING, total_amount=Decimal("1500")),
        WalletTransaction(user_id=p.cu.id, amount=Decimal("500"), reference_id="GOLD"),
        # Drivers see an incident for an hour; an old one still marked active isn't counted.
        Incident(reported_by_user_id=p.rider.user_id, kind="accident", lat=Decimal("6.9"), lng=Decimal("79.86")),
        Incident(reported_by_user_id=p.rider.user_id, kind="police", lat=Decimal("6.9"), lng=Decimal("79.86"),
                 created_at=now - timedelta(hours=3)),
    ])
    await db.commit()
    after = await build_summary(db, 7, True)

    # Rides: one completed and one cancelled today; one waiting; a scheduled one isn't waiting yet.
    assert _delta(before, after, "rides", "live") == 1
    assert _delta(before, after, "rides", "today_done") == 1
    assert _delta(before, after, "rides", "today_cancelled") == 1
    assert _delta(before, after, "rides", "today_sales") == 1000
    assert _delta(before, after, "rides", "period_done") == 1  # the 10-day-old ride is outside 7 days
    assert "scheduled" in _row(after, "rides")["live_note"]
    assert _attention(after, "rides") - _attention(before, "rides") == 1
    assert after["searching"] - before["searching"] == 1

    assert _delta(before, after, "rentals", "today_done") == 0
    assert _delta(before, after, "rentals", "period_sales") == 5000
    assert _delta(before, after, "flash", "today_sales") == 400
    assert _delta(before, after, "courier", "live") == 1

    assert _delta(before, after, "food", "live") == 1
    assert _delta(before, after, "food", "today_done") == 1
    assert _delta(before, after, "food", "today_cancelled") == 1
    assert _delta(before, after, "food", "today_sales") == 900
    assert _attention(after, "food") - _attention(before, "food") == 1
    assert _row(after, "food")["live_alert"] is True

    assert _delta(before, after, "mart", "live") == 1
    assert _delta(before, after, "mart", "today_sales") == 2000
    assert _attention(after, "mart") - _attention(before, "mart") == 1

    assert _row(after, "events")["live"] is None
    assert "awaiting payment" in _row(after, "events")["live_note"]
    assert _delta(before, after, "events", "today_done") == 1
    assert _delta(before, after, "events", "today_sales") == 1500
    assert _delta(before, after, "gold", "today_sales") == 500
    assert _row(after, "gold")["today_cancelled"] is None

    assert after["totals"]["today_sales"] - before["totals"]["today_sales"] == 1000 + 400 + 900 + 2000 + 1500 + 500
    assert after["live_total"] - before["live_total"] == 1 + 1 + 1 + 1  # ride, courier, food, Mart

    # Commission follows the Finance rules: the trip's platform fee, the merchant's rate
    # on the items plus 20% of the delivery fee, the ticket booking fee, all of Gold.
    assert _delta(before, after, "rides", "today_commission") == pytest.approx(80)
    assert _delta(before, after, "rentals", "today_commission") == 0
    assert _delta(before, after, "rentals", "period_commission") == pytest.approx(400)
    assert _delta(before, after, "flash", "today_commission") == pytest.approx(60)
    assert _delta(before, after, "food", "today_commission") == pytest.approx(800 * 0.10 + 100 * 0.20)
    assert _delta(before, after, "mart", "today_commission") == pytest.approx(1800 * 0.05 + 200 * 0.20)
    assert _delta(before, after, "events", "today_commission") == pytest.approx(15)
    assert _delta(before, after, "gold", "today_commission") == pytest.approx(500)
    assert after["totals"]["today_commission"] - before["totals"]["today_commission"] == pytest.approx(
        80 + 60 + 100 + 130 + 15 + 500)

    # Chart: today's bar gained the same sales, split by service; the rental sits 3 days back.
    def series(s, key):
        return next(d for d in s["chart"]["datasets"] if d["key"] == key)["data"]
    assert len(after["chart"]["labels"]) == 7
    assert series(after, "rides")[-1] - series(before, "rides")[-1] == 1000
    assert series(after, "rides")[-4] - series(before, "rides")[-4] == 5000
    assert series(after, "parcels")[-1] - series(before, "parcels")[-1] == 400
    assert series(after, "food")[-1] - series(before, "food")[-1] == 900
    assert series(after, "mart")[-1] - series(before, "mart")[-1] == 2000
    assert series(after, "other")[-1] - series(before, "other")[-1] == 2000

    # People and partners.
    assert after["people"]["customers"] - before["people"]["customers"] == 1
    assert after["people"]["online_delivery"] - before["people"]["online_delivery"] == 1
    assert after["people"]["restaurants_open"] - before["people"]["restaurants_open"] == 1
    assert _attention(after, "ownerless") - _attention(before, "ownerless") == 1
    assert _attention(after, "incidents") - _attention(before, "incidents") == 1

    # 30 days takes in the older ride.
    after_30 = await build_summary(db, 30, True)
    assert _delta(before_30, after_30, "rides", "period_done") == 2
    assert len(after_30["chart"]["labels"]) == 30


async def test_days_are_sri_lanka_days(world):
    db = world.db
    p = await _people(db)
    now = datetime.now(timezone.utc)
    lk_midnight = datetime.combine(now.astimezone(COLOMBO_TZ).date(), datetime.min.time(), COLOMBO_TZ)
    before = await build_summary(db, 7, True, now=now)
    # 23:30 last night in Sri Lanka is 18:00 UTC: yesterday, although UTC calls it the same date.
    late = lk_midnight - timedelta(minutes=30)
    db.add(_booking(p, 20, BookingStatus.COMPLETED, amount=250, booked_at=late, completed_at=late))
    await db.commit()
    after = await build_summary(db, 7, True, now=now)
    assert _delta(before, after, "rides", "today_done") == 0
    assert _delta(before, after, "rides", "period_done") == 1
    rides_after = next(d for d in after["chart"]["datasets"] if d["key"] == "rides")["data"]
    rides_before = next(d for d in before["chart"]["datasets"] if d["key"] == "rides")["data"]
    assert rides_after[-2] - rides_before[-2] == 250
    assert rides_after[-1] == rides_before[-1]


async def test_data_entry_gets_no_totals(world):
    s = await build_summary(world.db, 7, False)
    assert "chart" not in s and "totals" not in s
    assert all("today_sales" not in r and "period_done" not in r and "today_commission" not in r for r in s["services"])
    assert _attention(s, "topups") is None
    assert _attention(s, "sos") is not None
    full = await build_summary(world.db, 7, True)
    assert _attention(full, "topups") is not None


# ---- the page ---------------------------------------------------------------

def _admin_app(role="superadmin") -> FastAPI:
    app = FastAPI()
    app.include_router(admin_routes.router, prefix="/admin")

    async def _fake_admin(request: Request):
        admin = SimpleNamespace(id=1, role=UserRole.ADMIN, admin_role=role, phone_number="0700000000",
                                full_name="Test Admin", email="admin@ziggo.com")
        request.state.admin = admin
        return admin

    async def _db():
        async with AsyncSessionLocal() as session:
            yield session

    app.dependency_overrides[get_db] = _db
    app.dependency_overrides[admin_routes.current_admin] = _fake_admin
    return app


async def _get(app, url):
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1") as c:
        return await c.get(url)


async def test_dashboard_page(world):
    p = await _people(world.db)
    world.db.add(_food(p, 9, FoodOrderStatus.READY_FOR_PICKUP, created_at=datetime.now(timezone.utc) - timedelta(hours=2)))
    await world.db.commit()

    r = await _get(_admin_app(), "/admin/dashboard")
    assert r.status_code == 200
    html = r.text
    for text in ("Every service", "Flash parcels", "Courier", "Rentals", "Food", "Mart", "Event tickets",
                 "Gold membership", "Needs attention", "Food orders stuck at a step", "Sales by service",
                 'id="salesChartData"', "Sales today", "Cancel rate", "Commission",
                 "Wallet top-ups to approve"):
        assert text in html, text

    r30 = await _get(_admin_app("admin"), "/admin/dashboard?days=30")
    assert r30.status_code == 200 and "Last 30 days" in r30.text
    odd = await _get(_admin_app(), "/admin/dashboard?days=99")
    assert odd.status_code == 200 and '<option value="7" selected>' in odd.text

    de = await _get(_admin_app("data_entry"), "/admin/dashboard")
    assert de.status_code == 200
    for text in ("Every service", "Food orders stuck at a step", "Needs attention", "Drivers online"):
        assert text in de.text, text
    for text in ("Sales by service", 'id="salesChartData"', "Sales today", "Cancel rate", "Commission", "Finance Detail",
                 "Wallet top-ups to approve", "chart.js"):
        assert text not in de.text, text
