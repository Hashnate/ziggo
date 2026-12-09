"""Keeps a restaurant's or market stall's unanswered orders ringing, as on PickMe.

The new-order push rings the order bell once. While the order still waits for
Accept or Reject, its owner gets a `merchant_order_reminder` once a minute until
it is REMIND_FOR_SECONDS old. Food orders are auto-cancelled at
`auto_cancel.STALE_AFTER_SECONDS`, so their reminders say how long is left;
market orders have no auto-cancel and simply stop reminding.
"""
import math
from datetime import datetime, timedelta, timezone
from typing import Optional

from sqlalchemy import select

from ..models import FoodOrder, FoodOrderStatus, MarketOrder, MarketOrderStatus, MarketVendor, Restaurant
from .ws_manager import manager

REMIND_EVERY_SECONDS = 60
REMIND_FOR_SECONDS = 300

# (kind, order id) -> reminders already sent. Kept in memory: a restart can at
# most repeat one reminder per waiting order.
_sent: dict[tuple[str, int], int] = {}


def _aware(dt: datetime) -> datetime:
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


async def remind_pending_orders(
    db,
    now: Optional[datetime] = None,
    food_cancel_after_seconds: Optional[int] = None,
) -> int:
    now = now or datetime.now(timezone.utc)
    oldest = now - timedelta(seconds=REMIND_FOR_SECONDS)
    newest = now - timedelta(seconds=REMIND_EVERY_SECONDS)

    food = await db.execute(
        select(FoodOrder.id, FoodOrder.order_ref, FoodOrder.created_at, Restaurant.owner_id)
        .join(Restaurant, Restaurant.id == FoodOrder.restaurant_id)
        .where(
            FoodOrder.status == FoodOrderStatus.PENDING,
            FoodOrder.created_at > oldest,
            FoodOrder.created_at <= newest,
            Restaurant.owner_id.isnot(None),
        )
    )
    market = await db.execute(
        select(MarketOrder.id, MarketOrder.order_ref, MarketOrder.created_at, MarketVendor.owner_id)
        .join(MarketVendor, MarketVendor.id == MarketOrder.vendor_id)
        .where(
            MarketOrder.status == MarketOrderStatus.PENDING,
            MarketOrder.created_at > oldest,
            MarketOrder.created_at <= newest,
            MarketVendor.owner_id.isnot(None),
        )
    )

    waiting: set[tuple[str, int]] = set()
    sent = 0
    for kind, rows in (("food", food.all()), ("market", market.all())):
        for order_id, order_ref, created_at, owner_id in rows:
            key = (kind, order_id)
            waiting.add(key)
            age = (now - _aware(created_at)).total_seconds()
            due = int(age // REMIND_EVERY_SECONDS)
            if _sent.get(key, 0) >= due:
                continue
            _sent[key] = due
            payload = {f"{kind}_order_id": order_id, "order_ref": order_ref, "minutes_waiting": due}
            if kind == "food" and food_cancel_after_seconds:
                left = math.ceil((food_cancel_after_seconds - age) / 60)
                if left > 0:
                    payload["minutes_left"] = left
            await manager.send(owner_id, "merchant_order_reminder", payload)
            sent += 1

    for key in list(_sent):
        if key not in waiting:
            del _sent[key]
    return sent
