"""Dashboard summaries for every Ziggo service, not just rides.

build_summary() gives the /admin/dashboard page:
  services   one row per service: in progress now, today, and the last N days
  attention  queues someone should act on (SOS, stuck orders, applications…)
  people     customers, drivers, restaurants and stores
  chart      daily sales per service for the stacked chart

Commission is Ziggo's share, worked out as on the Finance pages (finance_service):
the platform fee on trips, the merchant's commission plus the cut of the delivery
fee on food and Mart, the booking fee on event tickets, and all of a Gold payment.

Completed/cancelled counts, sales and commission are only filled in when show_totals
(routes.can_see_business_totals: super admins and admins, never data entry).

Days are Sri Lanka calendar days. An order counts on the day it finished:
completed/delivered for done, cancelled for cancelled (placed, where no cancel
time is stored).
"""
from datetime import datetime, timedelta, timezone

from sqlalchemy import Date, cast, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import joinedload

from app.models import (
    Booking,
    BookingStatus,
    Complaint,
    Customer,
    Driver,
    DriverStatus,
    EmergencyAlert,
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
    WalletTopupRequest,
    WalletTransaction,
)

from app.services.finance_service import _food_split, _market_split

from .food_tracking import ACTIVE as FOOD_ACTIVE, order_stage

COLOMBO_TZ = timezone(timedelta(hours=5, minutes=30))
B = BookingStatus
MART_FINISHED = (MarketOrderStatus.DELIVERED, MarketOrderStatus.CANCELLED)
# Drivers' maps show a reported incident for an hour (GET /incidents, misc.py);
# older ones keep status "active" but nobody sees them.
INCIDENT_LIVE_MINUTES = 60

# Chart series in the palette's fixed order (checked with the dataviz validator).
CHART_SERIES = [
    ("rides", "Rides & rentals", "#257de0"),
    ("parcels", "Flash & courier", "#f47230"),
    ("food", "Food", "#00b894"),
    ("mart", "Mart", "#f2a600"),
    ("other", "Events & Gold", "#ee7fac"),
]

RIDES = (Booking.is_flash.is_not(True), Booking.is_courier.is_not(True), Booking.is_rental.is_not(True))
RENTALS = (Booking.is_flash.is_not(True), Booking.is_courier.is_not(True), Booking.is_rental.is_(True))
FLASH = (Booking.is_flash.is_(True), Booking.is_courier.is_not(True))
COURIER = (Booking.is_courier.is_(True),)


def windows(days: int, now: datetime | None = None):
    """(now, Sri Lanka today as a date, start of today, start of the N-day window), in UTC."""
    now = now or datetime.now(timezone.utc)
    lk_today = now.astimezone(COLOMBO_TZ).date()
    today = datetime(lk_today.year, lk_today.month, lk_today.day, tzinfo=COLOMBO_TZ).astimezone(timezone.utc)
    return now, lk_today, today, today - timedelta(days=days - 1)


def _period_cols(count_col, amount_col, done, done_at, cancelled, cancelled_at, today, period):
    """today done, today cancelled, today sales, period done, period cancelled, period sales."""
    return (
        func.count(count_col).filter(done, done_at >= today),
        func.count(count_col).filter(cancelled, cancelled_at >= today),
        func.coalesce(func.sum(amount_col).filter(done, done_at >= today), 0),
        func.count(count_col).filter(done, done_at >= period),
        func.count(count_col).filter(cancelled, cancelled_at >= period),
        func.coalesce(func.sum(amount_col).filter(done, done_at >= period), 0),
    )


def _fee_cols(fee_col, done, done_at, today, period):
    """today commission, period commission, where an order stores Ziggo's fee."""
    return tuple(func.coalesce(func.sum(fee_col).filter(done, done_at >= since), 0) for since in (today, period))


async def _merchant_commission(db: AsyncSession, model, merchant, split, done_status, today, period):
    """The same pair for food and Mart, where it comes from the merchant's rate."""
    done_at = func.coalesce(model.delivered_at, model.created_at)
    rows = (await db.execute(
        select(model, done_at >= today).options(joinedload(merchant))
        .where(model.status == done_status, done_at >= period)
    )).all()
    cuts = [(split(o)[1], is_today) for o, is_today in rows]
    return sum(c for c, is_today in cuts if is_today), sum(c for c, _ in cuts)


def _row(key, name, icon, url, live, note, alert, totals, commission, show_totals) -> dict:
    row = {"key": key, "name": name, "icon": icon, "url": url,
           "live": live, "live_note": note, "live_alert": alert}
    if show_totals:
        td, tc, ts, pd, pc, ps = totals
        finished = pd + (pc or 0)
        row.update({
            "today_done": td, "today_cancelled": tc, "today_sales": float(ts or 0),
            "period_done": pd, "period_cancelled": pc, "period_sales": float(ps or 0),
            "cancel_rate": round(100 * pc / finished) if pc is not None and finished else None,
            "today_commission": float(commission[0] or 0), "period_commission": float(commission[1] or 0),
        })
    return row


async def _services(db: AsyncSession, now, today, period, show_totals: bool, food_attention: int) -> list:
    rows = []
    b_done = Booking.status == B.COMPLETED
    b_cancel = Booking.status == B.CANCELLED
    b_done_at = func.coalesce(Booking.completed_at, Booking.booked_at)
    b_cols = _period_cols(Booking.id, Booking.final_amount, b_done, b_done_at,
                          b_cancel, func.coalesce(Booking.cancelled_at, Booking.booked_at), today, period)
    # A scheduled booking waits as SEARCHING until its time; it isn't late yet.
    due = or_(Booking.scheduled_at.is_(None), Booking.scheduled_at <= now)
    for key, name, icon, url, where in (
        ("rides", "Rides", "fa-car", "/admin/bookings", RIDES),
        ("rentals", "Rentals", "fa-key", "/admin/bookings", RENTALS),
        ("flash", "Flash parcels", "fa-bolt", "/admin/flash", FLASH),
        ("courier", "Courier", "fa-box", "/admin/courier", COURIER),
    ):
        searching, scheduled, on_trip, fee_today, fee_period, *totals = (await db.execute(
            select(
                func.count(Booking.id).filter(Booking.status == B.SEARCHING, due),
                func.count(Booking.id).filter(Booking.status == B.SEARCHING, ~due),
                func.count(Booking.id).filter(Booking.status.in_((B.ACCEPTED, B.ARRIVED, B.STARTED))),
                *_fee_cols(Booking.platform_fee, b_done, b_done_at, today, period),
                *b_cols,
            ).where(*where)
        )).one()
        note = [text for n, text in (
            (searching, f"{searching} looking for a driver"),
            (on_trip, f"{on_trip} with a driver"),
            (scheduled, f"{scheduled} scheduled"),
        ) if n]
        rows.append(_row(key, name, icon, url, searching + on_trip, " · ".join(note), bool(searching),
                         totals, (fee_today, fee_period), show_totals))

    f_done = FoodOrder.status == FoodOrderStatus.DELIVERED
    f_cancel = FoodOrder.status == FoodOrderStatus.CANCELLED
    live, *totals = (await db.execute(select(
        func.count(FoodOrder.id).filter(FoodOrder.status.in_(FOOD_ACTIVE)),
        *_period_cols(FoodOrder.id, FoodOrder.final_amount,
                      f_done, func.coalesce(FoodOrder.delivered_at, FoodOrder.created_at),
                      f_cancel, func.coalesce(FoodOrder.cancelled_at, FoodOrder.created_at), today, period),
    ))).one()
    commission = (0, 0) if not show_totals else await _merchant_commission(
        db, FoodOrder, FoodOrder.restaurant, _food_split, FoodOrderStatus.DELIVERED, today, period)
    rows.append(_row("food", "Food", "fa-utensils", "/admin/food-orders", live,
                     f"{food_attention} need attention" if food_attention else "", bool(food_attention),
                     totals, commission, show_totals))

    m_done = MarketOrder.status == MarketOrderStatus.DELIVERED
    m_cancel = MarketOrder.status == MarketOrderStatus.CANCELLED
    live, waiting, *totals = (await db.execute(select(
        func.count(MarketOrder.id).filter(MarketOrder.status.not_in(MART_FINISHED)),
        func.count(MarketOrder.id).filter(MarketOrder.status == MarketOrderStatus.PENDING),
        *_period_cols(MarketOrder.id, MarketOrder.final_amount,
                      m_done, func.coalesce(MarketOrder.delivered_at, MarketOrder.created_at),
                      m_cancel, MarketOrder.created_at, today, period),
    ))).one()
    commission = (0, 0) if not show_totals else await _merchant_commission(
        db, MarketOrder, MarketOrder.vendor, _market_split, MarketOrderStatus.DELIVERED, today, period)
    rows.append(_row("mart", "Mart", "fa-store", "/admin/market-orders", live,
                     f"{waiting} waiting for the store" if waiting else "", bool(waiting),
                     totals, commission, show_totals))

    e_ok = EventOrder.status == EventOrderStatus.CONFIRMED
    e_cancel = EventOrder.status == EventOrderStatus.CANCELLED
    unpaid, fee_today, fee_period, *totals = (await db.execute(select(
        func.count(EventOrder.id).filter(EventOrder.status == EventOrderStatus.PENDING),
        *_fee_cols(EventOrder.convenience_fee, e_ok, EventOrder.created_at, today, period),
        *_period_cols(EventOrder.id, EventOrder.total_amount,
                      e_ok, EventOrder.created_at, e_cancel, EventOrder.created_at, today, period),
    ))).one()
    upcoming = (await db.execute(select(func.count(Event.id)).where(Event.starts_at >= now))).scalar() or 0
    note = [text for n, text in (
        (unpaid, f"{unpaid} awaiting payment"),
        (upcoming, f"{upcoming} upcoming event{'s' if upcoming != 1 else ''}"),
    ) if n]
    rows.append(_row("events", "Event tickets", "fa-ticket-alt", "/admin/events", None,
                     " · ".join(note), False, totals, (fee_today, fee_period), show_totals))

    gold = WalletTransaction.reference_id == "GOLD"
    td, ts, pd, ps = (await db.execute(select(
        func.count(WalletTransaction.id).filter(gold, WalletTransaction.created_at >= today),
        func.coalesce(func.sum(WalletTransaction.amount).filter(gold, WalletTransaction.created_at >= today), 0),
        func.count(WalletTransaction.id).filter(gold, WalletTransaction.created_at >= period),
        func.coalesce(func.sum(WalletTransaction.amount).filter(gold, WalletTransaction.created_at >= period), 0),
    ))).one()
    rows.append(_row("gold", "Gold membership", "fa-crown", "/admin/finance", None, "", False,
                     (td, None, ts, pd, None, ps), (ts, ps), show_totals))
    return rows


async def _chart(db: AsyncSession, lk_today, period, days: int) -> dict:
    by_series: dict[str, dict] = {k: {} for k, _, _ in CHART_SERIES}

    async def add(series, day_col, amount_col, *where):
        lk_day = cast(func.timezone("Asia/Colombo", day_col), Date).label("d")
        rows = (await db.execute(
            select(lk_day, func.coalesce(func.sum(amount_col), 0))
            .where(day_col >= period, *where).group_by(lk_day)
        )).all()
        for d, amount in rows:
            by_series[series][d] = by_series[series].get(d, 0.0) + float(amount or 0)

    b_day = func.coalesce(Booking.completed_at, Booking.booked_at)
    b_done = Booking.status == B.COMPLETED
    await add("rides", b_day, Booking.final_amount, b_done, Booking.is_flash.is_not(True), Booking.is_courier.is_not(True))
    await add("parcels", b_day, Booking.final_amount, b_done, or_(Booking.is_flash.is_(True), Booking.is_courier.is_(True)))
    await add("food", func.coalesce(FoodOrder.delivered_at, FoodOrder.created_at), FoodOrder.final_amount,
              FoodOrder.status == FoodOrderStatus.DELIVERED)
    await add("mart", func.coalesce(MarketOrder.delivered_at, MarketOrder.created_at), MarketOrder.final_amount,
              MarketOrder.status == MarketOrderStatus.DELIVERED)
    await add("other", EventOrder.created_at, EventOrder.total_amount, EventOrder.status == EventOrderStatus.CONFIRMED)
    await add("other", WalletTransaction.created_at, WalletTransaction.amount, WalletTransaction.reference_id == "GOLD")

    day_list = [lk_today - timedelta(days=i) for i in range(days - 1, -1, -1)]
    datasets = [
        {"key": k, "label": label, "color": color,
         "data": [round(by_series[k].get(d, 0.0), 2) for d in day_list]}
        for k, label, color in CHART_SERIES
    ]
    return {
        "labels": [d.strftime("%b %d") if days > 7 else d.strftime("%a %d") for d in day_list],
        "datasets": datasets,
        "total": round(sum(sum(s["data"]) for s in datasets), 2),
    }


async def _attention(db: AsyncSession, now, show_totals: bool, food_attention: int) -> list:
    from app.api.v1.public import ContactMessage, DemoRequest, PartnerApplication

    items = [
        ("sos", "Open SOS alerts", "/admin/emergencies", "critical",
         select(func.count(EmergencyAlert.id)).where(EmergencyAlert.status == "open")),
        ("food", "Food orders stuck at a step", "/admin/food-orders?view=attention", "serious", food_attention),
        ("rides", "Trips looking for a driver now", "/admin/bookings", "warning",
         select(func.count(Booking.id)).where(
             Booking.status == B.SEARCHING,
             or_(Booking.scheduled_at.is_(None), Booking.scheduled_at <= now))),
        ("mart", "Mart orders waiting for the store", "/admin/market-orders?stage=store", "warning",
         select(func.count(MarketOrder.id)).where(MarketOrder.status == MarketOrderStatus.PENDING)),
        ("incidents", "Incidents drivers reported in the last hour", "/admin/incidents", "warning",
         select(func.count(Incident.id)).where(
             Incident.status == "active",
             Incident.created_at >= now - timedelta(minutes=INCIDENT_LIVE_MINUTES))),
        ("support", "Open support tickets", "/admin/support", "warning",
         select(func.count(Complaint.id)).where(
             or_(Complaint.status.in_(("open", "pending")), Complaint.status.is_(None)))),
        ("topups", "Wallet top-ups to approve", "/admin/topups", "warning",
         select(func.count(WalletTopupRequest.id)).where(WalletTopupRequest.status == "pending")),
        ("drivers", "Driver applications to review", "/admin/drivers?status=pending", "info",
         select(func.count(Driver.id)).where(
             or_(Driver.status == DriverStatus.PENDING, Driver.is_approved == False),  # noqa: E712
             Driver.vehicle_number.isnot(None), Driver.vehicle_number != "")),
        ("partners", "Unread partner applications", "/admin/partner-applications", "info",
         select(func.count(PartnerApplication.id)).where(PartnerApplication.is_read == False)),  # noqa: E712
        ("inbox", "Unread website messages", "/admin/inbox", "info",
         select(func.count(ContactMessage.id)).where(ContactMessage.is_read == False)),  # noqa: E712
        ("demo", "Unread demo requests", "/admin/demo-requests", "info",
         select(func.count(DemoRequest.id)).where(DemoRequest.is_read == False)),  # noqa: E712
        ("ownerless", "Restaurants without an owner account", "/admin/restaurants", "info",
         select(func.count(Restaurant.id)).where(Restaurant.owner_id.is_(None), Restaurant.is_active == True)),  # noqa: E712
    ]
    out = []
    for key, label, url, level, stmt in items:
        if key == "topups" and not show_totals:
            continue
        n = stmt if isinstance(stmt, int) else ((await db.execute(stmt)).scalar() or 0)
        out.append({"key": key, "label": label, "url": url, "level": level, "count": n})
    return out


async def _people(db: AsyncSession, today, period) -> dict:
    customers, new_today, new_period = (await db.execute(
        select(
            func.count(Customer.id),
            func.count(Customer.id).filter(User.created_at >= today),
            func.count(Customer.id).filter(User.created_at >= period),
        ).join(User, User.id == Customer.user_id)
    )).one()
    approved = Driver.status == DriverStatus.APPROVED
    online = Driver.is_online == True  # noqa: E712
    delivery = Driver.driver_type == "delivery"
    drivers, delivery_drivers, online_ride, online_delivery = (await db.execute(select(
        func.count(Driver.id).filter(approved),
        func.count(Driver.id).filter(approved, delivery),
        func.count(Driver.id).filter(approved, online, or_(Driver.driver_type.is_(None), ~delivery)),
        func.count(Driver.id).filter(approved, online, delivery),
    ))).one()
    restaurants, restaurants_open = (await db.execute(select(
        func.count(Restaurant.id),
        func.count(Restaurant.id).filter(Restaurant.is_active == True, Restaurant.is_open == True),  # noqa: E712
    ))).one()
    stores, stores_active = (await db.execute(select(
        func.count(MarketVendor.id),
        func.count(MarketVendor.id).filter(MarketVendor.is_active == True),  # noqa: E712
    ))).one()
    return {
        "customers": customers, "customers_new_today": new_today, "customers_new_period": new_period,
        "drivers": drivers, "delivery_drivers": delivery_drivers,
        "online_ride": online_ride, "online_delivery": online_delivery,
        "online": online_ride + online_delivery,
        "restaurants": restaurants, "restaurants_open": restaurants_open,
        "stores": stores, "stores_active": stores_active,
    }


async def build_summary(db: AsyncSession, days: int, show_totals: bool, now: datetime | None = None) -> dict:
    now, lk_today, today, period = windows(days, now)
    active_food = (await db.execute(select(FoodOrder).where(FoodOrder.status.in_(FOOD_ACTIVE)))).scalars().all()
    food_attention = sum(1 for o in active_food if order_stage(o, now)["alert"])

    services = await _services(db, now, today, period, show_totals, food_attention)
    attention = await _attention(db, now, show_totals, food_attention)
    out = {
        "days": days,
        "services": services,
        "attention": attention,
        "attention_total": sum(a["count"] for a in attention if a["level"] != "info"),
        "people": await _people(db, today, period),
        "live_total": sum(r["live"] or 0 for r in services),
        "searching": next(a["count"] for a in attention if a["key"] == "rides"),
    }
    if show_totals:
        totals = {
            k: sum(r[k] or 0 for r in services)
            for k in ("today_done", "today_cancelled", "today_sales", "today_commission",
                      "period_done", "period_cancelled", "period_sales", "period_commission")
        }
        finished = totals["period_done"] + totals["period_cancelled"]
        totals["cancel_rate"] = round(100 * totals["period_cancelled"] / finished) if finished else None
        out["totals"] = totals
        out["chart"] = await _chart(db, lk_today, period, days)
    return out
