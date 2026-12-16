"""Road routes of food and Mart deliveries, for the admin Live Tracking map.

The rider's app works out its own route and keeps it on the phone, so the server had no
road to draw and the map showed a straight line. A route is worked out here only when an
admin has the map open (GET /admin/live-tracking/jobs/{kind}/{id}/route), at most once
per leg, and kept on the order for everyone else who looks:

food_orders.delivery_route / market_orders.delivery_route = {
    "version": n,       # goes up whenever the route changes
    "trip": route,      # shop -> customer, reused when the rider sets off from the shop
    "live": {"leg": "to_pickup" | "to_drop", "driver_id", "route", "reroutes": n},
}
The same shape as bookings.trip_route (route_service), without the turn-by-turn steps.
Deleted by the auto-cancel sweep (forget_finished) once the order is over: Google's terms
allow keeping a route only for a limited time.
"""
import asyncio
import time
from typing import Optional

from sqlalchemy import null, select, update

from ..models import Driver, FoodOrder, FoodOrderStatus, MarketOrder, MarketOrderStatus
from . import maps_service
from .route_service import (
    AT_POINT_KM,
    MAX_REROUTES,
    OFF_ROUTE_M,
    REROUTE_GAP_SECONDS,
    RETRY_AFTER_FAILURE_SECONDS,
    START_AT_PICKUP_KM,
    _km,
    _point,
)

LEGS = ("to_pickup", "to_drop")
FINISHED = (
    (FoodOrder, (FoodOrderStatus.DELIVERED, FoodOrderStatus.CANCELLED)),
    (MarketOrder, (MarketOrderStatus.DELIVERED, MarketOrderStatus.CANCELLED)),
)

_locks: dict[tuple, asyncio.Lock] = {}
_failures: dict[tuple, float] = {}
_last_reroute: dict[tuple, float] = {}


def version(o) -> int:
    return int((o.delivery_route or {}).get("version") or 0)


def _off(point: tuple[float, float], route: dict) -> bool:
    points = maps_service.decode_polyline(route.get("polyline") or "")
    return maps_service.distance_to_route_m(point[0], point[1], points) > OFF_ROUTE_M


async def _ask(key: tuple, leg: str, points: list) -> Optional[dict]:
    failed = _failures.get((*key, leg))
    if failed is not None and time.monotonic() - failed < RETRY_AFTER_FAILURE_SECONDS:
        return None
    found = await maps_service.route(points)
    if found is None:
        _failures[(*key, leg)] = time.monotonic()
        return None
    return {k: v for k, v in found.items() if k != "steps"}


async def route_for(db, o, shop, phase: Optional[str]) -> dict:
    """The roads to draw for a food or Mart order now, working out what is missing:
    {"version", "leg", "route", "trip"}. `phase` is the job's phase on Live Tracking
    ("waiting", "to_pickup" or "to_drop"); anything else only returns what is stored."""
    key = (o.__tablename__, o.id)
    async with _locks.setdefault(key, asyncio.Lock()):
        await db.refresh(o, ["delivery_route", "driver_id"])
        data = dict(o.delivery_route or {})
        before = (data.get("trip"), data.get("live"))
        leg = phase if phase in LEGS else None
        store = _point(shop.lat, shop.lng) if shop else None
        customer = _point(o.delivery_lat, o.delivery_lng)
        rider = None
        if o.driver_id:
            q = await db.execute(select(Driver.current_lat, Driver.current_lng).where(Driver.id == o.driver_id))
            rider = _point(*(q.first() or (None, None)))

        live = data.get("live") or {}
        if live.get("leg") != leg or live.get("driver_id") != o.driver_id:
            live = {}
        # Once the rider has left the shop only the road still ahead is drawn.
        near_shop = rider is None or store is None or _km(rider, store) <= START_AT_PICKUP_KM
        if not data.get("trip") and store and customer and (phase in ("waiting", "to_pickup") or (leg == "to_drop" and not live and near_shop)):
            if _km(store, customer) >= AT_POINT_KM:
                data["trip"] = await _ask(key, "trip", [store, customer])
        trip = data.get("trip")

        target = store if leg == "to_pickup" else customer
        if leg and rider and target:
            route, reroutes = live.get("route"), int(live.get("reroutes") or 0)
            if route is None:
                if leg == "to_drop" and trip and (near_shop or not _off(rider, trip)):
                    route = trip
                elif _km(rider, target) >= AT_POINT_KM:
                    route = await _ask(key, leg, [rider, target])
            elif _off(rider, route) and _km(rider, target) >= AT_POINT_KM and reroutes < MAX_REROUTES:
                # They took another road. At most once a minute, as for rides.
                if time.monotonic() - _last_reroute.get(key, float("-inf")) >= REROUTE_GAP_SECONDS:
                    _last_reroute[key] = time.monotonic()
                    found = await _ask(key, leg, [rider, target])
                    if found:
                        route, reroutes = found, reroutes + 1
            live = {"leg": leg, "driver_id": o.driver_id, "route": route, "reroutes": reroutes} if route else {}
        data["live"] = live or None

        if (data.get("trip"), data["live"]) != before and (data.get("trip") or data["live"]):
            data["version"] = int(data.get("version") or 0) + 1
            o.delivery_route = data
            await db.commit()
        return {"version": int(data.get("version") or 0), "leg": leg, "route": live.get("route"), "trip": data.get("trip")}


async def forget_finished(db) -> int:
    """Auto-cancel sweep: delete the routes of orders that are over."""
    gone = 0
    for model, finished in FINISHED:
        res = await db.execute(
            update(model)
            .where(model.delivery_route.isnot(None), model.status.in_(finished))
            .values(delivery_route=null())
            .execution_options(synchronize_session=False)
        )
        gone += res.rowcount
    await db.commit()
    if max(len(_locks), len(_failures), len(_last_reroute)) > 2000:
        for memo in (_failures, _last_reroute):
            memo.clear()
        for key in [k for k, lock in _locks.items() if not lock.locked()]:
            del _locks[key]
    return gone
