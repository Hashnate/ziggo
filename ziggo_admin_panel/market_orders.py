"""Admin tracking for Market orders, the Market side of food_tracking.py.

/admin/market-orders          every order received, live: where it is stuck
/admin/market-orders/feed     JSON for that page (polled)
/admin/market-orders/{id}     one order: live map, timeline, items, payment
/admin/market-orders/{id}/feed
/admin/market-orders/{id}/send-to-rider   offer it to the nearest rider again

Otherwise read-only. A Market order is never cancelled automatically, so one the store
doesn't answer stays pending until someone calls the store.

Not recorded for Market orders, so the pages say so instead of guessing: when a
rider accepted, when packing started, when and by whom an order was cancelled.

Per-order amounts are shown to every admin; totals only to super admins and
admins (routes.can_see_business_totals), as on the Food Orders page.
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
    Customer,
    Driver,
    MarketOrder,
    MarketOrderStatus,
    MarketVendor,
    Product,
    User,
)

from . import routes as adminp
from .food_tracking import (
    _aware,
    _colombo_day_start,
    _f,
    _iso,
    _minutes_since,
    _parse_date,
    _people,
    _rider_dict,
    human_minutes,
)

router = APIRouter()

S = MarketOrderStatus
FINISHED = (S.DELIVERED, S.CANCELLED)
NEWEST_FIRST = (MarketOrder.created_at.desc(), MarketOrder.id.desc())
PAGE_SIZE = 50
VIEWS = ("active", "attention", "delivered", "cancelled", "all")

# An active order is flagged once it has been at one step this many minutes.
ALERT_MIN = {
    "store": 5,              # the store's phone stops ringing then
    "packing": 60,
    "no_rider": 10,
    "to_store": 45,          # counted from "ready": when a rider accepted isn't recorded
    "store_delivers": 60,
    "delivering": 60,
    "pickup": 24 * 60,
}


def order_stage(o: MarketOrder, now: datetime) -> dict:
    """Where the order is, since when, and whether it is late. `key` drives the
    page's colours and counts."""
    st = o.status
    if st in FINISHED:
        key = "delivered" if st == S.DELIVERED else "cancelled"
        label = "Collected" if st == S.DELIVERED and o.is_self_pickup else key.capitalize()
        return {"key": key, "label": label, "active": False, "minutes": None, "alert": None}
    ready = o.ready_at or o.confirmed_at or o.created_at
    if st == S.PENDING:
        key, label, since, late = "store", "Waiting for store", o.created_at, "Store hasn't answered"
    elif st in (S.CONFIRMED, S.PROCESSING):
        key, label, since, late = "packing", "Being packed", o.confirmed_at or o.created_at, "Still being packed"
    elif st == S.READY_FOR_PICKUP and o.is_self_pickup:
        key, label, since, late = "pickup", "Ready for customer pickup", ready, "Customer hasn't collected it"
    elif st == S.READY_FOR_PICKUP and o.delivery_mode == "self":
        key, label, since, late = "store_delivers", "Store to deliver it", ready, "Store hasn't sent it out"
    elif st == S.READY_FOR_PICKUP and o.driver_id is None:
        key, label, since, late = "no_rider", "Finding a rider", ready, "No rider has accepted"
    elif st == S.READY_FOR_PICKUP:
        key, label, since, late = "to_store", "Rider going to store", ready, "Ready but not picked up"
    else:  # OUT_FOR_DELIVERY, and SHIPPED on old orders
        key, label, since, late = (
            "delivering", "On the way to customer", o.picked_up_at or ready, "Delivery is taking long")
    mins = _minutes_since(since, now)
    alert = f"{late} for {human_minutes(mins)}" if mins is not None and mins >= ALERT_MIN[key] else None
    return {"key": key, "label": label, "active": True, "minutes": mins, "alert": alert}


def _row(o: MarketOrder, now: datetime, customers: dict, riders: dict) -> dict:
    stage = order_stage(o, now)
    cname, cphone = customers.get(o.customer_id, (None, None))
    v = o.vendor
    rider = _rider_dict(riders.get(o.driver_id)) if o.driver_id else None
    return {
        "id": o.id,
        "ref": o.order_ref,
        "url": f"/admin/market-orders/{o.id}",
        "status": o.status.value,
        "stage": stage["key"],
        "stage_label": stage["label"],
        "waiting": human_minutes(stage["minutes"]),
        "alert": stage["alert"],
        "created_at": _iso(o.created_at),
        "store": {"id": v.id, "name": v.name, "phone": v.phone_number or ""} if v else None,
        "customer": cname or cphone or "Customer",
        "customer_phone": cphone or "",
        "rider": {"id": rider["id"], "name": rider["name"]} if rider else None,
        "self_pickup": bool(o.is_self_pickup),
        "store_delivers": o.delivery_mode == "self" and not o.is_self_pickup,
        "items": sum(i.quantity or 0 for i in o.items),
        "amount": _f(o.final_amount) or 0.0,
        "payment": payment_label(o.payment_method),
        "paid": o.payment_status or "",
        "cancel_reason": o.cancellation_reason if o.status == S.CANCELLED else None,
    }


def payment_label(method: Optional[str]) -> str:
    """Saved cards are stored as card_<id>."""
    return "card" if (method or "").startswith("card") else (method or "")


def _search_filter(q: str):
    like = f"%{q.strip()}%"
    cust_ids = select(Customer.id).join(User, User.id == Customer.user_id).where(
        or_(User.full_name.ilike(like), User.phone_number.ilike(like))
    )
    drv_ids = select(Driver.id).join(User, User.id == Driver.user_id).where(
        or_(User.full_name.ilike(like), User.phone_number.ilike(like), Driver.vehicle_number.ilike(like))
    )
    return or_(
        MarketOrder.order_ref.ilike(like),
        MarketOrder.customer_id.in_(cust_ids),
        MarketOrder.driver_id.in_(drv_ids),
    )


def _orders(*where):
    return (
        select(MarketOrder)
        .options(selectinload(MarketOrder.vendor), selectinload(MarketOrder.items))
        .where(*where)
        .order_by(*NEWEST_FIRST)
    )


@router.get("/market-orders", response_class=HTMLResponse)
async def market_orders_page(
    request: Request,
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(adminp.current_admin),
):
    vq = await db.execute(select(MarketVendor.id, MarketVendor.name).order_by(MarketVendor.name))
    return adminp.templates.TemplateResponse(
        request,
        "market_orders.html",
        {
            "request": request,
            "active_page": "market-orders",
            "stores": [{"id": i, "name": n} for i, n in vq.all()],
            "show_totals": adminp.can_see_business_totals(admin),
            "flag_after": {k: human_minutes(m) for k, m in ALERT_MIN.items()},
        },
    )


@router.get("/market-orders/feed")
async def market_orders_feed(
    view: str = "active",
    vendor_id: Optional[int] = None,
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
    scope = [MarketOrder.vendor_id == vendor_id] if vendor_id else []

    # Every active order, for the counts (few at a time).
    active = (await db.execute(_orders(MarketOrder.status.not_in(FINISHED), *scope))).scalars().all()
    stages = {o.id: order_stage(o, now) for o in active}
    counts = {k: 0 for k in ALERT_MIN}
    for st in stages.values():
        counts[st["key"]] += 1
    counts["active"] = len(active)
    counts["attention"] = sum(1 for st in stages.values() if st["alert"])

    filters = list(scope)
    if q and q.strip():
        filters.append(_search_filter(q))
    d_from, d_to = _parse_date(date_from), _parse_date(date_to)
    if d_from:
        filters.append(MarketOrder.created_at >= _colombo_day_start(d_from))
    if d_to:
        filters.append(MarketOrder.created_at < _colombo_day_start(d_to + timedelta(days=1)))

    if view in ("active", "attention"):
        orders = (await db.execute(_orders(MarketOrder.status.not_in(FINISHED), *filters))).scalars().all()
        if view == "attention":
            orders = [o for o in orders if order_stage(o, now)["alert"]]
        total, pages = len(orders), 1
    else:
        if view == "delivered":
            filters.append(MarketOrder.status == S.DELIVERED)
        elif view == "cancelled":
            filters.append(MarketOrder.status == S.CANCELLED)
        total = (await db.execute(select(func.count(MarketOrder.id)).where(*filters))).scalar() or 0
        pages = max(1, (total + PAGE_SIZE - 1) // PAGE_SIZE)
        orders = (await db.execute(
            _orders(*filters).offset((page - 1) * PAGE_SIZE).limit(PAGE_SIZE)
        )).scalars().all()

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

    if adminp.can_see_business_totals(admin):
        today = _colombo_day_start(datetime.now(adminp.COLOMBO_TZ).date())
        placed_today = MarketOrder.created_at >= today
        delivered_today = (
            MarketOrder.status == S.DELIVERED,
            func.coalesce(MarketOrder.delivered_at, MarketOrder.created_at) >= today,
        )
        received, delivered, sales, cancelled = (await db.execute(
            select(
                func.count(MarketOrder.id).filter(placed_today),
                func.count(MarketOrder.id).filter(*delivered_today),
                func.coalesce(func.sum(MarketOrder.final_amount).filter(*delivered_today), 0),
                func.count(MarketOrder.id).filter(MarketOrder.status == S.CANCELLED, placed_today),
            ).where(*scope)
        )).one()
        out["totals"] = {
            "received_today": received or 0,
            "delivered_today": delivered or 0,
            "sales_today": float(sales or 0),
            "cancelled_today": cancelled or 0,
        }
    return out


async def _load_order(db: AsyncSession, order_id: int) -> Optional[MarketOrder]:
    return (await db.execute(_orders(MarketOrder.id == order_id))).scalars().first()


@router.get("/market-orders/{order_id}", response_class=HTMLResponse)
async def market_order_page(
    order_id: int,
    request: Request,
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(adminp.current_admin),
):
    o = await _load_order(db, order_id)
    if o is None:
        return HTMLResponse("Market order not found", status_code=404)
    return adminp.templates.TemplateResponse(
        request,
        "market_order_detail.html",
        {
            "request": request,
            "active_page": "market-orders",
            "order_id": o.id,
            "order_ref": o.order_ref,
            "google_maps_api_key": (settings.GOOGLE_MAPS_BROWSER_KEY or settings.GOOGLE_MAPS_API_KEY or ""),
        },
    )


def _timeline(o: MarketOrder, rider_name: Optional[str]) -> list:
    by_store = o.delivery_mode == "self"
    steps = [
        ("placed", "Order placed", o.created_at, None),
        ("confirmed", "Store accepted", o.confirmed_at, None),
        ("ready", "Packed and ready", o.ready_at, None),
    ]
    if o.is_self_pickup:
        steps.append(("delivered", "Collected by customer", o.delivered_at, None))
    else:
        if not by_store:
            steps.append(("rider", "Rider accepted", None, rider_name))
        steps.append(("picked_up", "Sent out by the store" if by_store else "Picked up by rider", o.picked_up_at, None))
        steps.append(("delivered", "Delivered", o.delivered_at, "Delivered by the store" if by_store else None))

    out = [{"key": k, "label": label, "at": _iso(at), "done": at is not None or (k == "rider" and o.driver_id is not None),
            "note": note} for k, label, at, note in steps]
    reached = {
        S.CONFIRMED: "confirmed", S.PROCESSING: "confirmed", S.READY_FOR_PICKUP: "ready",
        S.OUT_FOR_DELIVERY: "picked_up", S.SHIPPED: "picked_up", S.DELIVERED: "delivered",
    }.get(o.status)
    # Every step before a reached one happened too, even if its time is missing.
    later_done = False
    for s in reversed(out):
        later_done = later_done or s["done"] or s["key"] == reached
        s["done"] = later_done
    if o.status == S.CANCELLED:
        out = [s for s in out if s["done"]]
        out.append({"key": "cancelled", "label": "Cancelled", "at": None, "done": True,
                    "note": o.cancellation_reason or None, "bad": True})
    return out


@router.get("/market-orders/{order_id}/feed")
async def market_order_feed(
    order_id: int,
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(adminp.current_admin),
):
    o = await _load_order(db, order_id)
    if o is None:
        return JSONResponse({"detail": "Market order not found"}, status_code=404)
    now = datetime.now(timezone.utc)
    customers, riders = await _people(db, [o])
    cname, cphone = customers.get(o.customer_id, (None, None))
    rider = _rider_dict(riders.get(o.driver_id)) if o.driver_id else None
    v = o.vendor

    product_ids = {i.product_id for i in o.items if i.product_id}
    products = {}
    if product_ids:
        pq = await db.execute(select(Product.id, Product.name, Product.unit).where(Product.id.in_(product_ids)))
        products = {pid: (name, unit) for pid, name, unit in pq.all()}

    items_total = sum(float(i.price_at_order or 0) * (i.quantity or 0) for i in o.items)
    fee, app_usage = _f(o.delivery_fee) or 0.0, _f(o.app_usage_charge) or 0.0
    points, total = _f(o.redeem_discount) or 0.0, _f(o.final_amount) or 0.0
    # The promo discount isn't stored on its own; it is what's left over.
    discount = max(0.0, round((_f(o.total_amount) or items_total) + fee + app_usage - points - total, 2))
    return {
        "server_time": now.isoformat(),
        "id": o.id,
        "ref": o.order_ref,
        "status": o.status.value,
        "stage": order_stage(o, now),
        "created_at": _iso(_aware(o.created_at)),
        "self_pickup": bool(o.is_self_pickup),
        "store_delivers": o.delivery_mode == "self" and not o.is_self_pickup,
        "store": {
            "id": v.id, "name": v.name, "address": v.address or "", "phone": v.phone_number or "",
            "lat": _f(v.lat), "lng": _f(v.lng), "has_owner": v.owner_id is not None,
        } if v else None,
        "customer": {"name": cname or "Customer", "phone": cphone or ""},
        "delivery": {
            "address": o.delivery_address or "", "lat": _f(o.delivery_lat), "lng": _f(o.delivery_lng),
            "instructions": o.instructions or "", "distance_km": _f(o.delivery_distance_km),
            "weight_kg": _f(o.total_weight_kg),
        },
        "rider": rider,
        "timeline": _timeline(o, rider["name"] if rider else None),
        "items": [
            {
                "name": products.get(i.product_id, (None, None))[0] or "Product no longer in the store",
                "unit": products.get(i.product_id, (None, None))[1] or "",
                "qty": i.quantity or 0,
                "price": _f(i.price_at_order) or 0.0,
            }
            for i in o.items
        ],
        "money": {
            "items": round(items_total, 2),
            "delivery_fee": fee,
            "app_usage": app_usage,
            "discount": discount,
            "promo_code": o.promo_code or "",
            "points": points,
            "gold_saving": _f(o.gold_discount) or 0.0,
            "total": total,
            "payment_method": payment_label(o.payment_method),
            "payment_status": o.payment_status or "",
        },
        "rating": {"stars": o.customer_rating, "feedback": o.customer_feedback or ""} if o.customer_rating else None,
        "cancel_reason": (o.cancellation_reason or "") if o.status == S.CANCELLED else None,
    }


@router.post("/market-orders/{order_id}/send-to-rider")
async def admin_market_order_send_to_rider(
    order_id: int,
    db: AsyncSession = Depends(get_db),
    _: User = Depends(adminp.current_admin),
):
    """Offer an order that has no rider to the nearest free delivery rider again, as the
    store's "find a rider" does. The rider still has to accept it."""
    from app.api.v1.market_vendor import resend_market_order
    from .live_jobs import offered_message

    o = (await db.execute(select(MarketOrder).where(MarketOrder.id == order_id))).scalars().first()
    v = await db.get(MarketVendor, o.vendor_id) if o and o.vendor_id else None
    if o is None or v is None:
        raise HTTPException(status_code=404, detail="Order not found")
    if o.is_self_pickup:
        raise HTTPException(status_code=400, detail="The customer is collecting this order.")
    if o.delivery_mode == "self":
        raise HTTPException(status_code=400, detail="The store is delivering this order itself.")
    offered = await resend_market_order(db, o, v)
    await db.commit()
    return JSONResponse({"ok": True, "offered": len(offered), "message": await offered_message(db, offered)})
