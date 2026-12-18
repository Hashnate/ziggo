"""Admin tracking for food orders.

/admin/food-orders          every order, live: where it is stuck, who has it
/admin/food-orders/feed     JSON for that page (polled)
/admin/food-orders/{id}     one order: live map with the rider, timeline,
                            dispatch history, items
/admin/food-orders/{id}/feed
/admin/food-orders/{id}/route          road polyline for the order's Live map
/admin/food-orders/{id}/send-to-rider   offer it to the nearest rider again
/admin/food-orders/{id}/cancel          admin cancels an active order (non-data-entry only)

driver_jobs() tells Live Tracking what each driver is doing right now.

Per-order amounts are shown to every admin, as on the Bookings page; totals
(delivered and cancelled counts, revenue) only to super admins and admins
(routes.can_see_business_totals).
"""
from datetime import datetime, timedelta, timezone
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse
from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.config import settings
from app.database import get_db
from app.models import (
    Booking,
    BookingStatus,
    Customer,
    Driver,
    FoodDispatchLog,
    FoodOrder,
    FoodOrderItem,
    FoodOrderStatus,
    MarketOrder,
    MarketOrderStatus,
    MenuItem,
    Restaurant,
    User,
)

from . import routes as adminp

router = APIRouter()

S = FoodOrderStatus
ACTIVE = (S.PENDING, S.CONFIRMED, S.PREPARING, S.READY_FOR_PICKUP, S.OUT_FOR_DELIVERY)
NEWEST_FIRST = (FoodOrder.created_at.desc(), FoodOrder.id.desc())  # every tab of the list
PAGE_SIZE = 50

# An active order is flagged once it has been at one step this many minutes.
RESTAURANT_WAIT_ALERT_MIN = 3        # auto_cancel ends it at 5
PREP_ALERT_MIN = 45
NO_RIDER_ALERT_MIN = 10
RIDER_TO_RESTAURANT_ALERT_MIN = 30
DELIVERY_ALERT_MIN = 60
PICKUP_UNCOLLECTED_ALERT_MIN = 60
OFFER_SECONDS = 30                   # the rider's popup, food._broadcast_to_riders
NO_OFFER_ON_RECORD = "Accepted without an offer on record"  # food._food_dispatch_answer_in

VIEWS = ("active", "attention", "delivered", "cancelled", "all")
CANCELLED_BY = {
    "restaurant": "the restaurant",
    "rider": "the rider",
    "system": "Ziggo (restaurant didn't answer)",
    "admin": "Ziggo admin",
}
TRIGGERS = {
    "ready": "Restaurant marked it ready",
    "new_order": "Sent at once (restaurant has no owner account)",
    "rebroadcast": "Restaurant sent it again",
    "admin": "Sent again by Ziggo admin",
}


def _iso(dt: Optional[datetime]) -> Optional[str]:
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.isoformat()


def _aware(dt: Optional[datetime]) -> Optional[datetime]:
    if dt is not None and dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt


def _minutes_since(dt: Optional[datetime], now: datetime) -> Optional[int]:
    dt = _aware(dt)
    if dt is None:
        return None
    return max(0, int((now - dt).total_seconds() // 60))


def human_minutes(m: Optional[int]) -> str:
    if m is None:
        return ""
    if m < 60:
        return f"{m} min"
    if m < 24 * 60:
        h, mm = divmod(m, 60)
        return f"{h} h {mm} min" if mm else f"{h} h"
    d = m // (24 * 60)
    return f"{d} day" if d == 1 else f"{d} days"


def _f(v) -> Optional[float]:
    return float(v) if v is not None else None


def order_stage(o: FoodOrder, now: datetime) -> dict:
    """Where the order is, since when, and whether it is late. `key` drives the
    page's colours and counts."""
    st = o.status
    if st == S.DELIVERED:
        return {"key": "delivered", "label": "Delivered", "active": False, "minutes": None, "alert": None}
    if st == S.CANCELLED:
        return {"key": "cancelled", "label": "Cancelled", "active": False, "minutes": None, "alert": None}
    if st == S.PENDING:
        key, label, since, limit, late = (
            "restaurant", "Waiting for restaurant", o.created_at, RESTAURANT_WAIT_ALERT_MIN,
            "Restaurant hasn't answered",
        )
    elif st in (S.CONFIRMED, S.PREPARING):
        key, label, since, limit, late = (
            "preparing", "Being prepared", o.confirmed_at or o.created_at, PREP_ALERT_MIN,
            "Still being prepared",
        )
    elif st == S.READY_FOR_PICKUP and o.is_self_pickup:
        key, label, since, limit, late = (
            "pickup", "Ready for customer pickup", o.ready_at or o.created_at,
            PICKUP_UNCOLLECTED_ALERT_MIN, "Customer hasn't collected it",
        )
    elif st == S.READY_FOR_PICKUP and o.driver_id is None:
        key, label, since, limit, late = (
            "no_rider", "Finding a rider", o.ready_at or o.created_at, NO_RIDER_ALERT_MIN,
            "No rider has accepted",
        )
    elif st == S.READY_FOR_PICKUP:
        key, label, since, limit, late = (
            "to_restaurant", "Rider going to restaurant", o.rider_assigned_at or o.ready_at or o.created_at,
            RIDER_TO_RESTAURANT_ALERT_MIN, "Rider hasn't picked it up",
        )
    else:  # OUT_FOR_DELIVERY
        key, label, since, limit, late = (
            "delivering", "On the way to customer", o.picked_up_at or o.created_at, DELIVERY_ALERT_MIN,
            "Delivery is taking long",
        )
    mins = _minutes_since(since, now)
    alert = f"{late} for {human_minutes(mins)}" if mins is not None and mins >= limit else None
    return {"key": key, "label": label, "active": True, "minutes": mins, "alert": alert}


async def _people(db: AsyncSession, orders) -> tuple[dict, dict]:
    """Customer {id: (name, phone)} and rider {id: Driver} for these orders."""
    cust_ids = {o.customer_id for o in orders if o.customer_id}
    drv_ids = {o.driver_id for o in orders if o.driver_id}
    customers, riders = {}, {}
    if cust_ids:
        q = await db.execute(
            select(Customer.id, User.full_name, User.phone_number)
            .join(User, User.id == Customer.user_id)
            .where(Customer.id.in_(cust_ids))
        )
        customers = {cid: (name, phone) for cid, name, phone in q.all()}
    if drv_ids:
        q = await db.execute(select(Driver).options(selectinload(Driver.user)).where(Driver.id.in_(drv_ids)))
        riders = {d.id: d for d in q.scalars().all()}
    return customers, riders


def _rider_dict(d: Optional[Driver]) -> Optional[dict]:
    if d is None:
        return None
    u = d.user
    return {
        "id": d.id,
        "name": ((u.full_name or u.phone_number) if u else None) or f"Driver #{d.id}",
        "phone": (u.phone_number if u else "") or "",
        "vehicle_type": d.vehicle_type or "",
        "vehicle_number": d.vehicle_number or "",
        "lat": _f(d.current_lat),
        "lng": _f(d.current_lng),
        "heading": _f(d.current_heading) or 0.0,
        "is_online": bool(d.is_online),
        "last_seen": _iso(d.last_location_update),
    }


def _row(o: FoodOrder, now: datetime, customers: dict, riders: dict) -> dict:
    stage = order_stage(o, now)
    cname, cphone = customers.get(o.customer_id, (None, None))
    r = o.restaurant
    rider = riders.get(o.driver_id) if o.driver_id else None
    return {
        "id": o.id,
        "ref": o.order_ref,
        "url": f"/admin/food-orders/{o.id}",
        "status": o.status.value,
        "stage": stage["key"],
        "stage_label": stage["label"],
        "minutes": stage["minutes"],
        "waiting": human_minutes(stage["minutes"]),
        "alert": stage["alert"],
        "created_at": _iso(o.created_at),
        "restaurant": {"id": r.id, "name": r.name} if r else None,
        "customer": cname or cphone or "Customer",
        "rider": {"id": rider.id, "name": _rider_dict(rider)["name"]} if rider else None,
        "self_pickup": bool(o.is_self_pickup),
        "items": sum(i.quantity or 0 for i in o.items),
        "amount": _f(o.final_amount) or 0.0,
        "payment": o.payment_method or "",
        "paid": o.payment_status or "",
        "cancel_reason": o.cancellation_reason if o.status == S.CANCELLED else None,
    }


def _colombo_day_start(d) -> datetime:
    return datetime(d.year, d.month, d.day, tzinfo=adminp.COLOMBO_TZ).astimezone(timezone.utc)


def _parse_date(s: Optional[str]):
    try:
        return datetime.strptime(s, "%Y-%m-%d").date() if s else None
    except ValueError:
        return None


async def _search_filter(db: AsyncSession, q: str):
    like = f"%{q.strip()}%"
    cust_ids = select(Customer.id).join(User, User.id == Customer.user_id).where(
        or_(User.full_name.ilike(like), User.phone_number.ilike(like))
    )
    drv_ids = select(Driver.id).join(User, User.id == Driver.user_id).where(
        or_(User.full_name.ilike(like), User.phone_number.ilike(like), Driver.vehicle_number.ilike(like))
    )
    return or_(
        FoodOrder.order_ref.ilike(like),
        FoodOrder.customer_id.in_(cust_ids),
        FoodOrder.driver_id.in_(drv_ids),
    )


@router.get("/food-orders", response_class=HTMLResponse)
async def food_orders_page(
    request: Request,
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(adminp.current_admin),
):
    rq = await db.execute(select(Restaurant.id, Restaurant.name).order_by(Restaurant.name))
    return adminp.templates.TemplateResponse(
        request,
        "food_orders.html",
        {
            "request": request,
            "active_page": "food-orders",
            "restaurants": [{"id": i, "name": n} for i, n in rq.all()],
            "show_totals": adminp.can_see_business_totals(admin),
            "thresholds": {
                "restaurant": RESTAURANT_WAIT_ALERT_MIN,
                "preparing": PREP_ALERT_MIN,
                "no_rider": NO_RIDER_ALERT_MIN,
                "to_restaurant": RIDER_TO_RESTAURANT_ALERT_MIN,
                "delivering": DELIVERY_ALERT_MIN,
                "pickup": PICKUP_UNCOLLECTED_ALERT_MIN,
            },
        },
    )


@router.get("/food-orders/feed")
async def food_orders_feed(
    view: str = "active",
    restaurant_id: Optional[int] = None,
    q: Optional[str] = None,
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
    page: int = 1,
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(adminp.current_admin),
):
    now = datetime.now(timezone.utc)
    view = view if view in VIEWS else "active"
    page = max(1, page)
    show_totals = adminp.can_see_business_totals(admin)

    scope = []
    if restaurant_id:
        scope.append(FoodOrder.restaurant_id == restaurant_id)

    # Every active order, for the counts and the attention list (few at a time).
    aq = await db.execute(
        select(FoodOrder)
        .options(selectinload(FoodOrder.restaurant), selectinload(FoodOrder.items))
        .where(FoodOrder.status.in_(ACTIVE), *scope)
        .order_by(*NEWEST_FIRST)
    )
    active = aq.scalars().all()
    stages = {o.id: order_stage(o, now) for o in active}
    counts = {k: 0 for k in ("restaurant", "preparing", "no_rider", "to_restaurant", "delivering", "pickup")}
    for st in stages.values():
        counts[st["key"]] += 1
    counts["active"] = len(active)
    counts["attention"] = sum(1 for st in stages.values() if st["alert"])

    filters = list(scope)
    narrowed = False
    if q and q.strip():
        filters.append(await _search_filter(db, q))
        narrowed = True
    d_from, d_to = _parse_date(date_from), _parse_date(date_to)
    if d_from:
        filters.append(FoodOrder.created_at >= _colombo_day_start(d_from))
        narrowed = True
    if d_to:
        filters.append(FoodOrder.created_at < _colombo_day_start(d_to + timedelta(days=1)))
        narrowed = True

    total = None
    if view in ("active", "attention"):
        if narrowed:
            fq = await db.execute(
                select(FoodOrder)
                .options(selectinload(FoodOrder.restaurant), selectinload(FoodOrder.items))
                .where(FoodOrder.status.in_(ACTIVE), *filters)
                .order_by(*NEWEST_FIRST)
            )
            orders = fq.scalars().all()
        else:
            orders = list(active)
        if view == "attention":
            orders = [o for o in orders if (stages.get(o.id) or order_stage(o, now))["alert"]]
        total = len(orders)
        pages = 1
    else:
        if view == "delivered":
            filters.append(FoodOrder.status == S.DELIVERED)
        elif view == "cancelled":
            filters.append(FoodOrder.status == S.CANCELLED)
        total = (await db.execute(select(func.count(FoodOrder.id)).where(*filters))).scalar() or 0
        pages = max(1, (total + PAGE_SIZE - 1) // PAGE_SIZE)
        lq = await db.execute(
            select(FoodOrder)
            .options(selectinload(FoodOrder.restaurant), selectinload(FoodOrder.items))
            .where(*filters)
            .order_by(*NEWEST_FIRST)
            .offset((page - 1) * PAGE_SIZE)
            .limit(PAGE_SIZE)
        )
        orders = lq.scalars().all()

    customers, riders = await _people(db, orders)
    out = {
        "view": view,
        "server_time": now.isoformat(),
        "counts": counts,
        "rows": [_row(o, now, customers, riders) for o in orders],
        "total": total,
        "page": page,
        "pages": pages,
    }

    if show_totals:
        today = _colombo_day_start(datetime.now(adminp.COLOMBO_TZ).date())
        tq = await db.execute(
            select(
                func.count(FoodOrder.id).filter(FoodOrder.status == S.DELIVERED, FoodOrder.delivered_at >= today),
                func.coalesce(func.sum(FoodOrder.final_amount).filter(
                    FoodOrder.status == S.DELIVERED, FoodOrder.delivered_at >= today), 0),
                func.count(FoodOrder.id).filter(
                    FoodOrder.status == S.CANCELLED,
                    func.coalesce(FoodOrder.cancelled_at, FoodOrder.created_at) >= today,
                ),
                func.count(FoodOrder.id).filter(
                    FoodOrder.status == S.CANCELLED,
                    func.coalesce(FoodOrder.cancelled_at, FoodOrder.created_at) >= today,
                    FoodOrder.cancellation_reason == "Restaurant did not respond in 5 minutes",
                ),
            ).where(*scope)
        )
        delivered, revenue, cancelled, auto_cancelled = tq.one()
        week = now - timedelta(days=7)
        mq = await db.execute(
            select(Restaurant.id, Restaurant.name, func.count(FoodOrder.id))
            .join(Restaurant, Restaurant.id == FoodOrder.restaurant_id)
            .where(
                FoodOrder.status == S.CANCELLED,
                FoodOrder.cancellation_reason == "Restaurant did not respond in 5 minutes",
                FoodOrder.created_at >= week,
                *scope,
            )
            .group_by(Restaurant.id, Restaurant.name)
            .order_by(func.count(FoodOrder.id).desc())
            .limit(5)
        )
        out["totals"] = {
            "delivered_today": delivered or 0,
            "revenue_today": float(revenue or 0),
            "cancelled_today": cancelled or 0,
            "auto_cancelled_today": auto_cancelled or 0,
            "missed_by_restaurant_7d": [
                {"id": rid, "name": name, "count": n} for rid, name, n in mq.all()
            ],
        }
    return out


async def _load_order(db: AsyncSession, order_id: int) -> Optional[FoodOrder]:
    q = await db.execute(
        select(FoodOrder)
        .options(
            selectinload(FoodOrder.restaurant),
            selectinload(FoodOrder.items),
        )
        .where(FoodOrder.id == order_id)
    )
    return q.scalars().first()


@router.get("/food-orders/{order_id}", response_class=HTMLResponse)
async def food_order_page(
    order_id: int,
    request: Request,
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(adminp.current_admin),
):
    o = await _load_order(db, order_id)
    if o is None:
        return HTMLResponse("Food order not found", status_code=404)
    return adminp.templates.TemplateResponse(
        request,
        "food_order_detail.html",
        {
            "request": request,
            "active_page": "food-orders",
            "order_id": o.id,
            "order_ref": o.order_ref,
            "can_cancel": adminp.can_see_business_totals(admin),
            "google_maps_api_key": (settings.GOOGLE_MAPS_BROWSER_KEY or settings.GOOGLE_MAPS_API_KEY or ""),
        },
    )


def _timeline(o: FoodOrder, first_dispatch: Optional[datetime], rider_name: Optional[str], owner_less: bool) -> list:
    steps = [("placed", "Order placed", o.created_at, None)]
    if owner_less:
        steps.append(("confirmed", "Accepted automatically", o.confirmed_at,
                      "This restaurant has no owner account"))
    else:
        steps.append(("confirmed", "Restaurant accepted", o.confirmed_at, None))
    steps.append(("ready", "Food ready", o.ready_at, None))
    if not o.is_self_pickup:
        steps.append(("dispatched", "Sent to riders", first_dispatch, None))
        steps.append(("rider", "Rider accepted", o.rider_assigned_at,
                      rider_name if o.driver_id else None))
        steps.append(("picked_up", "Picked up by rider", o.picked_up_at, None))
        steps.append(("delivered", "Delivered", o.delivered_at, None))
    else:
        steps.append(("delivered", "Collected by customer", o.delivered_at, None))

    out = [{"key": k, "label": label, "at": _iso(at), "done": at is not None, "note": note}
           for k, label, at, note in steps]
    # Every step before a done one happened too, even when its time wasn't
    # recorded (orders from before this tracking existed).
    later_done = False
    for s in reversed(out):
        if s["done"] or later_done or (s["key"] == "rider" and o.driver_id):
            s["done"] = True
            later_done = True
    if o.status == S.CANCELLED:
        by = CANCELLED_BY.get(o.cancelled_by or "")
        note = o.cancellation_reason or ""
        if by:
            note = f"{note} (by {by})" if note else f"By {by}"
        # Steps never reached are dropped, so the timeline ends at the cancel.
        out = [s for s in out if s["done"]]
        out.append({"key": "cancelled", "label": "Cancelled", "at": _iso(o.cancelled_at),
                    "done": True, "note": note or None, "bad": True})
    return out


@router.get("/food-orders/{order_id}/feed")
async def food_order_feed(
    order_id: int,
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(adminp.current_admin),
):
    from app.services import order_routes

    o = await _load_order(db, order_id)
    if o is None:
        return JSONResponse({"detail": "Food order not found"}, status_code=404)
    now = datetime.now(timezone.utc)
    customers, riders = await _people(db, [o])
    cname, cphone = customers.get(o.customer_id, (None, None))
    rider = riders.get(o.driver_id) if o.driver_id else None
    r = o.restaurant

    lq = await db.execute(
        select(FoodDispatchLog)
        .options(selectinload(FoodDispatchLog.driver).selectinload(Driver.user))
        .where(FoodDispatchLog.food_order_id == o.id)
        .order_by(FoodDispatchLog.created_at.asc(), FoodDispatchLog.id.asc())
    )
    logs = lq.scalars().all()
    # Rows of one dispatch share a trigger and were written in the same second.
    rounds: list[dict] = []
    for lg in logs:
        at = _aware(lg.created_at)
        cur = rounds[-1] if rounds else None
        if cur is None or cur["trigger_key"] != (lg.trigger or "") or abs((at - cur["_at"]).total_seconds()) > 2:
            cur = {
                "_at": at, "at": _iso(at), "trigger_key": lg.trigger or "",
                "trigger": TRIGGERS.get(lg.trigger or "", "Rider accepted"),
                "drivers": [], "no_driver": None,
            }
            rounds.append(cur)
        if lg.status == "no_driver":
            cur["no_driver"] = lg.reason
            continue
        status = lg.status
        if status == "offered" and (now - at).total_seconds() > OFFER_SECONDS:
            status = "no_response"
        resp = None
        if lg.responded_at and lg.reason != NO_OFFER_ON_RECORD:
            resp = max(0, int((_aware(lg.responded_at) - at).total_seconds()))
        d = _rider_dict(lg.driver) if lg.driver else None
        cur["drivers"].append({
            "driver_id": lg.driver_id,
            "name": d["name"] if d else "Removed driver",
            "phone": d["phone"] if d else "",
            "vehicle": f'{d["vehicle_type"]} · {d["vehicle_number"]}' if d else "",
            "status": status,
            "reason": lg.reason,
            "distance_km": _f(lg.distance_km),
            "response_seconds": resp,
        })
    for rd in rounds:
        rd.pop("_at", None)
        rd["drivers"].sort(key=lambda x: (x["name"] or "").casefold())

    item_ids = {i.menu_item_id for i in o.items if i.menu_item_id}
    names = {}
    if item_ids:
        nq = await db.execute(select(MenuItem.id, MenuItem.name).where(MenuItem.id.in_(item_ids)))
        names = dict(nq.all())

    stage = order_stage(o, now)
    rider_d = _rider_dict(rider)
    first_dispatch = _aware(logs[0].created_at) if logs and logs[0].trigger else None
    owner_less = r is not None and r.owner_id is None
    subtotal = sum(float(i.price_at_order or 0) * (i.quantity or 0) for i in o.items)
    return {
        "server_time": now.isoformat(),
        "id": o.id,
        "ref": o.order_ref,
        "status": o.status.value,
        "stage": stage,
        "can_cancel": o.status in ACTIVE and adminp.can_see_business_totals(admin),
        "route_version": order_routes.version(o),
        "created_at": _iso(o.created_at),
        "self_pickup": bool(o.is_self_pickup),
        "restaurant": {
            "id": r.id, "name": r.name, "address": r.address or "", "phone": r.phone_number or "",
            "lat": _f(r.lat), "lng": _f(r.lng), "has_owner": not owner_less,
        } if r else None,
        "customer": {"name": cname or "Customer", "phone": cphone or ""},
        "delivery": {
            "address": o.delivery_address or "", "lat": _f(o.delivery_lat), "lng": _f(o.delivery_lng),
            "instructions": o.instructions or "",
        },
        "rider": rider_d,
        "timeline": _timeline(o, first_dispatch, rider_d["name"] if rider_d else None, owner_less),
        "dispatch": rounds,
        "items": [
            {
                "name": names.get(i.menu_item_id) or "Item no longer on the menu",
                "qty": i.quantity or 0,
                "portion": i.portion or "",
                "price": _f(i.price_at_order) or 0.0,
                "notes": i.notes or "",
            }
            for i in o.items
        ],
        "money": {
            "items": round(subtotal, 2),
            "delivery_fee": _f(o.delivery_fee) or 0.0,
            "packing": _f(o.packing_charge) or 0.0,
            "app_usage": _f(o.app_usage_charge) or 0.0,
            "discount": _f(o.discount_amount) or 0.0,
            "promo_code": o.promo_code or "",
            "points": _f(o.redeem_discount) or 0.0,
            "total": _f(o.final_amount) or 0.0,
            "payment_method": o.payment_method or "",
            "payment_status": o.payment_status or "",
        },
        "rating": {"stars": o.customer_rating, "feedback": o.customer_feedback or ""} if o.customer_rating else None,
        "cancel": {
            "reason": o.cancellation_reason or "",
            "by": CANCELLED_BY.get(o.cancelled_by or "", ""),
            "at": _iso(o.cancelled_at),
        } if o.status == S.CANCELLED else None,
    }


@router.get("/food-orders/{order_id}/route")
async def food_order_route(
    order_id: int,
    db: AsyncSession = Depends(get_db),
    _: User = Depends(adminp.current_admin),
):
    """Road polyline for the Food Order Live map, cached on FoodOrder.delivery_route."""
    from app.services import order_routes

    o = await _load_order(db, order_id)
    if o is None:
        raise HTTPException(status_code=404, detail="Food order not found")
    if o.status not in ACTIVE or o.is_self_pickup:
        return {"version": order_routes.version(o), "leg": None, "route": None, "trip": None}
    stage = order_stage(o, datetime.now(timezone.utc))["key"]
    phase = {"to_restaurant": "to_pickup", "delivering": "to_drop"}.get(stage, "waiting")
    found = await order_routes.route_for(db, o, o.restaurant, phase)
    return {
        "version": found["version"],
        "leg": found["leg"],
        "route": adminp._route_for_map(found["route"]),
        "trip": adminp._route_for_map(found["trip"]),
    }


@router.post("/food-orders/{order_id}/send-to-rider")
async def admin_food_order_send_to_rider(
    order_id: int,
    db: AsyncSession = Depends(get_db),
    _: User = Depends(adminp.current_admin),
):
    """Offer an order that has no rider to the nearest free delivery rider again, as the
    restaurant's "find a rider" does. The rider still has to accept it."""
    from app.api.v1.food import resend_to_riders
    from .live_jobs import offered_message

    o = (await db.execute(select(FoodOrder).where(FoodOrder.id == order_id))).scalars().first()
    r = await db.get(Restaurant, o.restaurant_id) if o and o.restaurant_id else None
    if o is None or r is None:
        raise HTTPException(status_code=404, detail="Order not found")
    if o.is_self_pickup:
        raise HTTPException(status_code=400, detail="The customer is collecting this order.")
    offered = await resend_to_riders(db, o, r, trigger="admin")
    await db.commit()
    return JSONResponse({"ok": True, "offered": len(offered), "message": await offered_message(db, offered)})


async def _read_cancel_reason(request: Request) -> str:
    reason = "Cancelled by Ziggo Admin"
    try:
        ct = request.headers.get("content-type", "")
        if "application/json" in ct:
            body = await request.json()
            if isinstance(body, dict) and body.get("reason"):
                reason = str(body["reason"]).strip()
        else:
            form = await request.form()
            if form.get("reason"):
                reason = str(form["reason"]).strip()
    except Exception:
        pass
    return (reason or "Cancelled by Ziggo Admin")[:255]


@router.post("/food-orders/{order_id}/cancel")
async def admin_food_order_cancel(
    order_id: int,
    request: Request,
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(adminp.current_admin),
):
    """Cancel an active food order (Admin / Superadmin only), refunding wallet and
    redeemed loyalty points and notifying customer, restaurant, and rider."""
    from app.api.v1.restaurant import _refund_wallet_if_needed
    from app.models import Notification
    from app.services.loyalty_service import refund_redeemed_points
    from app.services.ws_manager import manager

    if not adminp.can_see_business_totals(admin):
        raise HTTPException(status_code=403, detail="Only admins can cancel food orders")

    reason = await _read_cancel_reason(request)
    o = (
        await db.execute(
            select(FoodOrder)
            .options(selectinload(FoodOrder.restaurant))
            .where(FoodOrder.id == order_id)
            .with_for_update()
        )
    ).scalars().first()
    if o is None:
        raise HTTPException(status_code=404, detail="Food order not found")
    if o.status not in ACTIVE:
        raise HTTPException(status_code=400, detail=f"Cannot cancel order: current status is {o.status.value}")

    o.status = S.CANCELLED
    o.cancelled_at = datetime.now(timezone.utc)
    o.cancelled_by = "admin"
    o.cancellation_reason = reason
    o.delivery_route = None

    await _refund_wallet_if_needed(db, o, reason="cancelled by admin")
    await refund_redeemed_points(
        db, o, source_kind="food_order", description=f"Refund — {o.order_ref} cancelled by admin"
    )
    await db.commit()
    await db.refresh(o)

    c = (await db.execute(select(Customer).where(Customer.id == o.customer_id))).scalars().first() if o.customer_id else None
    added_notifs = False
    if c:
        await manager.send(
            c.user_id,
            "order_update",
            {"food_order_id": o.id, "order_ref": o.order_ref, "status": o.status.value, "reason": reason, "cancelled_by": "admin"},
        )
        db.add(Notification(
            user_id=c.user_id,
            title="Order Cancelled by Admin",
            body=f"Order {o.order_ref} was cancelled by Ziggo Admin. Reason: {reason}",
            type="order_update",
        ))
        added_notifs = True
    if o.restaurant and o.restaurant.owner_id:
        await manager.send(
            o.restaurant.owner_id,
            "order_update",
            {"food_order_id": o.id, "order_ref": o.order_ref, "status": o.status.value, "audience": "merchant", "reason": reason},
        )
    if o.driver_id:
        drv = (await db.execute(select(Driver).where(Driver.id == o.driver_id))).scalars().first()
        if drv:
            await manager.send(
                drv.user_id,
                "order_update",
                {"food_order_id": o.id, "order_ref": o.order_ref, "status": o.status.value, "reason": reason},
            )
            db.add(Notification(
                user_id=drv.user_id,
                title="Order Cancelled by Admin",
                body=f"Order {o.order_ref} was cancelled by Ziggo Admin.",
                type="order_update",
            ))
            added_notifs = True
    if added_notifs:
        await db.commit()

    return JSONResponse({"ok": True, "status": o.status.value})


async def driver_jobs(db: AsyncSession) -> dict[int, dict]:
    """What each busy driver is doing, for Live Tracking: {driver_id: job}.
    A food delivery wins over anything else the driver holds."""
    jobs: dict[int, dict] = {}
    bq = await db.execute(
        select(Booking.driver_id, Booking.booking_ref, Booking.status, Booking.is_flash, Booking.is_courier)
        .where(
            Booking.driver_id.is_not(None),
            Booking.status.in_((BookingStatus.ACCEPTED, BookingStatus.ARRIVED, BookingStatus.STARTED)),
        )
    )
    for drv_id, ref, st, is_flash, is_courier in bq.all():
        kind = "courier" if is_courier else ("parcel" if is_flash else "ride")
        jobs[drv_id] = {"kind": kind, "ref": ref, "status": st.value, "label": st.value.replace("_", " ").title(),
                        "url": "/admin/bookings" if kind == "ride" else "/admin/flash"}
    mq = await db.execute(
        select(MarketOrder.driver_id, MarketOrder.id, MarketOrder.order_ref, MarketOrder.status)
        .where(
            MarketOrder.driver_id.is_not(None),
            MarketOrder.status.not_in((MarketOrderStatus.DELIVERED, MarketOrderStatus.CANCELLED)),
        )
    )
    for drv_id, oid, ref, st in mq.all():
        jobs[drv_id] = {"kind": "mart", "ref": ref, "status": st.value,
                        "label": st.value.replace("_", " ").title(), "url": f"/admin/market-orders/{oid}"}
    fq = await db.execute(
        select(FoodOrder.driver_id, FoodOrder.id, FoodOrder.order_ref, FoodOrder.status, Restaurant.name)
        .outerjoin(Restaurant, Restaurant.id == FoodOrder.restaurant_id)
        .where(FoodOrder.driver_id.is_not(None), FoodOrder.status.in_(ACTIVE))
    )
    for drv_id, oid, ref, st, rname in fq.all():
        jobs[drv_id] = {
            "kind": "food", "ref": ref, "status": st.value,
            "label": "Going to restaurant" if st == S.READY_FOR_PICKUP else "Delivering to customer",
            "restaurant": rname or "", "url": f"/admin/food-orders/{oid}",
        }
    return jobs


async def food_live_counts(db: AsyncSession) -> dict:
    """Food numbers for the Live Tracking cards."""
    q = await db.execute(
        select(
            func.count(FoodOrder.id).filter(FoodOrder.driver_id.is_not(None)),
            func.count(FoodOrder.id).filter(
                FoodOrder.driver_id.is_(None),
                FoodOrder.status == S.READY_FOR_PICKUP,
                FoodOrder.is_self_pickup == False,  # noqa: E712
            ),
        ).where(FoodOrder.status.in_((S.READY_FOR_PICKUP, S.OUT_FOR_DELIVERY)))
    )
    with_rider, waiting = q.one()
    return {"food_deliveries": with_rider or 0, "food_waiting_rider": waiting or 0}
