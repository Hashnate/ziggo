"""What is on the road right now, for the admin Live Tracking page.

live_jobs() puts rides, courier and Flash parcels, food and Mart deliveries into one
shape, so the page can list them, draw them and open any of them the same way:

  phase      "waiting" (nobody has it yet), "to_pickup", "at_pickup" or "to_drop"
  attention  why someone should look at it, or None
  steps/step the job's four steps and how many are done

Food and Mart orders appear once they are ready for a rider; while the restaurant or
store still has them they are on the Food Orders and Market Orders pages.
"""
from datetime import datetime
from typing import Optional

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.models import (
    Booking,
    BookingStatus,
    Customer,
    Driver,
    FoodOrder,
    MarketOrder,
    User,
)
from app.services import order_routes, route_service

from . import food_tracking, market_orders
from .food_tracking import _f, _iso, _minutes_since, _people, _rider_dict, human_minutes

B = BookingStatus

# A driver on a job whose app is not connected and has sent no GPS for this long.
NO_SIGNAL_MIN = 5

STEPS = {
    "ride": ("Booking requested", "Driver assigned", "Customer picked up", "Trip completed"),
    "courier": ("Parcel booked", "Courier assigned", "Parcel picked up", "Delivered"),
    "flash": ("Flash booked", "Rider assigned", "Item picked up", "Delivered"),
    "food": ("Order ready", "Rider assigned", "Food picked up", "Delivered"),
    "mart": ("Order ready", "Rider assigned", "Order picked up", "Delivered"),
}
STEPS_DONE = {"waiting": 1, "to_pickup": 2, "at_pickup": 2, "to_drop": 3}
ORDER_PHASES = {
    "no_rider": "waiting",
    "to_restaurant": "to_pickup",
    "to_store": "to_pickup",
    "delivering": "to_drop",
}


def _driver(d: Optional[Driver], connected: set) -> Optional[dict]:
    out = _rider_dict(d)
    if out is not None:
        out["rating"] = round(float(d.user.rating or 0), 1) if d.user else 0.0
        out["connected"] = d.user_id in connected
    return out


def _no_signal(d: Optional[Driver], connected: set, now: datetime) -> Optional[str]:
    if d is None or d.user_id in connected:
        return None
    mins = _minutes_since(d.last_location_update, now)
    if mins is None:
        return "The driver's phone has sent no location"
    return f"No GPS from the driver for {human_minutes(mins)}" if mins >= NO_SIGNAL_MIN else None


def _place(name: Optional[str], address: Optional[str], lat, lng) -> dict:
    return {"name": name or "", "address": address or "", "lat": _f(lat), "lng": _f(lng)}


def _job(kind: str, obj_id: int, ref: str, phase: str, **extra) -> dict:
    return {
        "key": f"{kind}-{obj_id}",
        "type": kind,
        "id": obj_id,
        "ref": ref or f"#{obj_id}",
        "phase": phase,
        "steps": list(STEPS[kind]),
        "steps_done": STEPS_DONE[phase],
        "stops": [],
        "start": None,
        "distance_km": None,
        "duration_min": None,
        "route_version": 0,
        "queued": False,  # its driver is finishing another trip first
        "can_cancel": False,
        "can_send": False,
        **extra,
    }


def _booking_job(b: Booking, finishing_other: bool, now: datetime, connected: set) -> dict:
    kind = "courier" if b.is_courier else ("flash" if b.is_flash else "ride")
    parcel = kind != "ride"
    if b.status == B.SEARCHING:
        phase, label, since = "waiting", "Looking for a driver", b.dispatch_started_at or b.booked_at
    elif b.status == B.ACCEPTED:
        phase, since = "to_pickup", b.accepted_at
        label = "Finishing another trip first" if finishing_other else "Driver heading to pickup"
    elif b.status == B.ARRIVED:
        phase, label, since = "at_pickup", "Driver at pickup", b.arrived_at
    else:
        phase, label, since = "to_drop", ("In transit" if parcel else "On trip"), b.started_at
    minutes = _minutes_since(since, now)
    customer = b.customer.user if b.customer else None
    if phase == "waiting":
        attention = f"No driver yet, {human_minutes(minutes)}" if minutes else "No driver yet"
    else:
        attention = _no_signal(b.driver, connected, now)
    return _job(
        kind, b.id, b.booking_ref, phase,
        label="Rental" if b.is_rental else {"ride": "Ride", "courier": "Courier", "flash": "Flash"}[kind],
        status=b.status.value,
        stage=label,
        waiting=human_minutes(minutes) if minutes else "",
        since=_iso(since),
        attention=attention,
        pickup=_place(None, b.pickup_address, b.pickup_lat, b.pickup_lng),
        drop=_place(None, b.drop_address, b.drop_lat, b.drop_lng),
        stops=[
            {"address": s.address or "", "lat": _f(s.lat), "lng": _f(s.lng), "done": s.departed_at is not None}
            for s in b.stops if s.lat is not None and s.lng is not None
        ],
        start=_place(None, None, b.driver_accepted_lat, b.driver_accepted_lng) if b.driver_accepted_lat is not None else None,
        customer=((customer.full_name or customer.phone_number) if customer else None) or "Customer",
        service=b.service_type or "",
        driver=_driver(b.driver, connected),
        amount=_f(b.final_amount) or 0.0,
        amount_label="Fare" if kind == "ride" else "Charge",
        distance_km=_f(b.distance_km),
        duration_min=b.duration_min,
        route_version=route_service.version(b),
        queued=phase == "to_pickup" and finishing_other,
        can_cancel=True,
        url={"ride": "/admin/bookings", "courier": "/admin/courier", "flash": "/admin/flash"}[kind],
    )


def _order_job(kind: str, o, stage: dict, shop, people: tuple[dict, dict], now: datetime, connected: set) -> dict:
    customers, riders = people
    rider = riders.get(o.driver_id) if o.driver_id else None
    phase = ORDER_PHASES[stage["key"]]
    name, phone = customers.get(o.customer_id, (None, None))
    attention = stage["alert"] or _no_signal(rider, connected, now)
    if phase == "waiting" and not attention:
        attention = f"No rider yet, {human_minutes(stage['minutes'])}" if stage["minutes"] else "No rider yet"
    return _job(
        kind, o.id, o.order_ref, phase,
        label="Food" if kind == "food" else "Mart",
        status=o.status.value,
        stage=stage["label"],
        waiting=human_minutes(stage["minutes"]) if stage["minutes"] else "",
        since=None,
        attention=attention,
        pickup=_place(
            shop.name if shop else ("Restaurant" if kind == "food" else "Store"),
            shop.address if shop else "", shop.lat if shop else None, shop.lng if shop else None),
        drop=_place(None, o.delivery_address, o.delivery_lat, o.delivery_lng),
        customer=name or phone or "Customer",
        service="",
        driver=_driver(rider, connected),
        amount=_f(o.final_amount) or 0.0,
        amount_label="Order",
        route_version=order_routes.version(o),
        can_send=phase == "waiting",
        url=f"/admin/{'food' if kind == 'food' else 'market'}-orders/{o.id}",
    )


async def live_jobs(db: AsyncSession, now: datetime, connected: set) -> list[dict]:
    """Every job on the road, those needing attention first, then the newest.
    `connected` holds the user ids whose app is connected (ws_manager)."""
    q = await db.execute(
        select(Booking)
        .options(
            selectinload(Booking.customer).selectinload(Customer.user),
            selectinload(Booking.driver).selectinload(Driver.user),
            selectinload(Booking.stops),
        )
        .where(
            Booking.status.in_((B.SEARCHING, B.ACCEPTED, B.ARRIVED, B.STARTED)),
            # A scheduled trip is not on the road until it starts looking for a driver.
            or_(
                Booking.status != B.SEARCHING,
                Booking.scheduled_at.is_(None),
                Booking.scheduled_dispatch_sent == True,  # noqa: E712
            ),
        )
        .order_by(Booking.id.desc())
    )
    bookings = q.scalars().all()
    busy = {b.driver_id: b.id for b in bookings if b.driver_id and b.status in (B.ARRIVED, B.STARTED)}
    jobs = [
        _booking_job(b, busy.get(b.driver_id, b.id) != b.id, now, connected)
        for b in bookings
    ]

    q = await db.execute(
        select(FoodOrder)
        .options(selectinload(FoodOrder.restaurant))
        .where(FoodOrder.status.in_(food_tracking.ACTIVE))
        .order_by(FoodOrder.id.desc())
    )
    food = [(o, food_tracking.order_stage(o, now)) for o in q.scalars().all()]
    q = await db.execute(
        select(MarketOrder)
        .options(selectinload(MarketOrder.vendor))
        .where(MarketOrder.status.not_in(market_orders.FINISHED))
        .order_by(MarketOrder.id.desc())
    )
    mart = [(o, market_orders.order_stage(o, now)) for o in q.scalars().all()]
    # A store delivering an order itself has no rider to show on the map.
    food = [(o, s) for o, s in food if s["key"] in ORDER_PHASES]
    mart = [(o, s) for o, s in mart if s["key"] in ORDER_PHASES and o.delivery_mode != "self"]
    people = await _people(db, [o for o, _ in food + mart])
    jobs += [_order_job("food", o, s, o.restaurant, people, now, connected) for o, s in food]
    jobs += [_order_job("mart", o, s, o.vendor, people, now, connected) for o, s in mart]
    jobs.sort(key=lambda j: j["attention"] is None)
    return jobs


async def road_route(db: AsyncSession, kind: str, job_id: int, now: datetime) -> Optional[dict]:
    """The roads to draw for one job: {"version", "leg", "route", "trip"}, or None when
    there is no such job. Asks Google for a road nobody has worked out yet, once."""
    if kind in ("ride", "courier", "flash"):
        b = await db.get(Booking, job_id)
        return await route_service.for_admin(db, b) if b else None
    if kind == "food":
        q = select(FoodOrder).options(selectinload(FoodOrder.restaurant)).where(FoodOrder.id == job_id)
        stage_of = food_tracking.order_stage
    elif kind == "mart":
        q = select(MarketOrder).options(selectinload(MarketOrder.vendor)).where(MarketOrder.id == job_id)
        stage_of = market_orders.order_stage
    else:
        return None
    o = (await db.execute(q)).scalars().first()
    if o is None:
        return None
    shop = o.restaurant if kind == "food" else o.vendor
    return await order_routes.route_for(db, o, shop, ORDER_PHASES.get(stage_of(o, now)["key"]))


def job_totals(jobs: list[dict]) -> dict:
    out = {f"{kind}_jobs": sum(1 for j in jobs if j["type"] == kind) for kind in STEPS}
    out["jobs"] = len(jobs)
    out["attention"] = sum(1 for j in jobs if j["attention"])
    out["waiting_rider"] = sum(1 for j in jobs if j["can_send"])
    return out


async def offered_message(db: AsyncSession, drivers: list) -> str:
    """What to tell the admin after sending an order to riders again."""
    if not drivers:
        return "No free delivery rider is online nearby. Try again in a few minutes."
    q = await db.execute(select(User.full_name, User.phone_number).where(User.id == drivers[0].user_id))
    name, phone = q.one()
    return f"Offer sent to {name or phone}. They have 30 seconds to accept."
