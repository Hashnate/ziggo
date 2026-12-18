"""Firebase Cloud Messaging — server-side push notifications.

Activated when FIREBASE_CREDENTIALS_PATH points at a valid service-account
JSON file. When unset or invalid, every public function is a graceful no-op
and the rest of the app keeps working unchanged. The WebSocket channel
remains the primary realtime path; FCM is the fallback for backgrounded /
killed apps where the WS is dead.

Public API:
  init()                          — called once at FastAPI startup
  is_enabled()                    — quick guard for hot paths
  send_to_user(db, user_id, ...)  — look up the token and push
  fire_and_forget(user_id, ...)   — fire from sync contexts (ws_manager hook)
"""
from __future__ import annotations

import asyncio
import os
from typing import Iterable, Optional

from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from ..config import settings
from ..database import AsyncSessionLocal
from ..models import User, UserPushToken


# Heavy import — keep behind a guard so the rest of the app boots without it.
try:
    import firebase_admin
    from firebase_admin import credentials, messaging
    _firebase_lib_available = True
except Exception:
    firebase_admin = None  # type: ignore
    credentials = None  # type: ignore
    messaging = None  # type: ignore
    _firebase_lib_available = False


_initialized: bool = False
_init_error: Optional[str] = None
# Error substrings that mean "this token is dead, stop trying" — used so we
# can null the column and stop retrying on every event. Matched case-INSENSITIVELY
# against f"{type(e).__name__}: {e}", so these cover firebase-admin's exception
# class names (UnregisteredError, SenderIdMismatchError) and message text alike.
_DEAD_TOKEN_CODES = (
    "unregistered",
    "registration-token-not-registered",
    "not found",
    "senderidmismatch",
    "invalid-registration-token",
)


def init() -> None:
    """Initialise the Firebase Admin SDK. Safe to call repeatedly."""
    global _initialized, _init_error
    if _initialized:
        return

    if not _firebase_lib_available:
        _init_error = "firebase-admin not installed (pip install firebase-admin)"
        print(f"[fcm] disabled: {_init_error}")
        return

    path = settings.FIREBASE_CREDENTIALS_PATH
    if not path:
        _init_error = "FIREBASE_CREDENTIALS_PATH not set"
        print(f"[fcm] disabled: {_init_error}")
        return
    if not os.path.isfile(path):
        _init_error = f"credentials file not found at {path}"
        print(f"[fcm] disabled: {_init_error}")
        return

    try:
        cred = credentials.Certificate(path)
        firebase_admin.initialize_app(cred)
        _initialized = True
        print(f"[fcm] initialised from {path}")
    except Exception as e:
        _init_error = f"{type(e).__name__}: {e}"
        print(f"[fcm] disabled: init failed — {_init_error}")


def is_enabled() -> bool:
    return _initialized


# Event types whose notification should be HIGH priority and play a sound —
# things the user genuinely needs to act on (ride requests, ride state). For
# anything else we still send a notification but at default priority so it
# doesn't wake the phone unnecessarily.
_URGENT_EVENTS = {
    "new_ride_request",
}

# A customer's food / Mart order steps (accepted, preparing, ready, rider on
# the way, ...) are plain notifications with the normal sound, one per step.
# Each order keeps a single tray entry that the next step replaces.
ORDER_UPDATE_EVENTS = {"food_order_update", "order_update", "market_order_update"}

# Silent data-only control events sent via FCM to wake backgrounded/killed
# devices (e.g. stopping a ringing ride alert) without showing any banner.
_SILENT_DATA_EVENTS = {
    "ride_taken",
    "order_taken",
    "market_order_taken",
    "merchant_order_answered",
}

# Android builds at or above this version wake firebaseMessagingBackgroundHandler
# for merchant alerts and render the alarm locally, so they receive data-only
# high-priority FCM payloads to pierce Doze mode reliably.
_MERCHANT_DATA_ONLY_MIN_VERSION = (1, 1, 11)


def _version_gte(raw: Optional[str], minimum: tuple[int, ...]) -> bool:
    """Compare a semver-like app version string against a minimum tuple."""
    if not raw:
        return False
    clean = raw.strip().lstrip("vV").split("+", 1)[0]
    parts: list[int] = []
    for seg in clean.split("."):
        if not seg.isdigit():
            return False
        parts.append(int(seg))
    if not parts:
        return False
    while len(parts) < len(minimum):
        parts.append(0)
    return tuple(parts[: len(minimum)]) >= minimum

# A restaurant or market stall's new and still-unanswered orders ring with the
# merchant order bell on their own channel, never the driver's ride alarm. The
# app creates this channel (sound order_alert, alarm stream). Apps from before
# it existed fall back to the manifest's default channel, so they still get a
# notification with the normal sound.
MERCHANT_ORDER_EVENTS = {"new_food_order", "new_market_order", "merchant_order_reminder"}
MERCHANT_ORDER_CHANNEL = "ziggo_merchant_orders_v1"
MERCHANT_ORDER_SOUND = "order_alert"


def _order_tag(prefix: str, payload: dict) -> Optional[str]:
    if payload.get("food_order_id"):
        return f"{prefix}_food_{payload['food_order_id']}"
    if payload.get("market_order_id"):
        return f"{prefix}_market_{payload['market_order_id']}"
    return None


def merchant_tag(payload: dict) -> Optional[str]:
    """One tray entry per order: a reminder or the cancel notice replaces it."""
    return _order_tag("merchant", payload)


def customer_order_tag(payload: dict) -> Optional[str]:
    """One tray entry per order on the customer's phone; each step replaces it."""
    return _order_tag("order", payload)


async def _send_to_token(
    token: str,
    title: str,
    body: str,
    data: Optional[dict] = None,
    *,
    app_platform: Optional[str] = None,
    app_version: Optional[str] = None,
) -> tuple[bool, Optional[str]]:
    """Returns (ok, error_string). firebase-admin is sync — run in a thread.

    Plays the system default notification sound on both platforms. For Android
    we mark urgent events as HIGH priority so the notification breaks through
    Do-Not-Disturb / heads-up display rather than being silently appended to
    the tray.
    """
    if not _initialized:
        return False, "not initialised"

    event = (data or {}).get("event")
    status = str((data or {}).get("status", "")).lower()
    is_cancelled = status in ("cancelled", "canceled") or bool(event and "cancel" in str(event).lower())
    merchant_alarm = event in MERCHANT_ORDER_EVENTS
    for_merchant = merchant_alarm or (data or {}).get("audience") == "merchant"
    urgent = (event in _URGENT_EVENTS) and not is_cancelled and not for_merchant

    # iOS: the app installs ride_alert.caf / order_alert.caf into its
    # Library/Sounds folder at launch (FcmService._installIosNotificationSounds),
    # which is where APNs looks for custom sounds. Older builds without the
    # files just get the default tone — APNs falls back rather than failing.
    if merchant_alarm:
        android_sound = MERCHANT_ORDER_SOUND
        android_channel = MERCHANT_ORDER_CHANNEL
        ios_sound = f"{MERCHANT_ORDER_SOUND}.caf"
    elif urgent:
        android_sound = "ride_alert"
        android_channel = "ziggo_ride_alarm_v16"
        ios_sound = "ride_alert.caf"
    else:
        android_sound = "default"
        android_channel = "ziggo_general_alerts_v2"
        ios_sound = "default"

    # Always mirror non-empty title/body into `data` so the client-side
    # background and foreground handlers have access to complete notification
    # information. Silent control events omit title/body so foreground handlers
    # exit early without displaying a visible notification.
    payload_data = {k: str(v) for k, v in (data or {}).items()}
    is_silent_control = event in _SILENT_DATA_EVENTS
    if not is_silent_control:
        payload_data["title"] = title
        payload_data["body"] = body

    req_id = (
        payload_data.get("booking_id")
        or payload_data.get("food_order_id")
        or payload_data.get("market_order_id")
    )
    offer_collapse_id = (
        f"ride_offer_{req_id}"
        if req_id and str(req_id) not in ("0", "None", "")
        and (event == "new_ride_request" or is_cancelled)
        and not is_silent_control
        else None
    )
    merchant_android_bg = (
        (app_platform or "").lower() == "android"
        and _version_gte(app_version, _MERCHANT_DATA_ONLY_MIN_VERSION)
        and (merchant_alarm or (for_merchant and event in ORDER_UPDATE_EVENTS))
    )

    if event == "new_ride_request" or is_silent_control or merchant_android_bg:
        # Android: High-priority DATA-ONLY payload so that Android's FCM client
        # immediately wakes up firebaseMessagingBackgroundHandler (even in Doze).
        # For new_ride_request: displays incoming ride alarm overlay.
        # For merchant_android_bg (Android >= 1.1.11): rings order bell / clears it.
        # For silent control events: stops ringing alarms without showing a banner.
        apns_headers = (
            {"apns-push-type": "background", "apns-priority": "5"}
            if is_silent_control
            else {"apns-priority": "10"}
        )
        if offer_collapse_id:
            apns_headers["apns-collapse-id"] = offer_collapse_id
        show_ios_alert = event == "new_ride_request" or merchant_android_bg
        msg = messaging.Message(
            token=token,
            data=payload_data,
            android=messaging.AndroidConfig(
                priority="high",
            ),
            apns=messaging.APNSConfig(
                headers=apns_headers,
                payload=messaging.APNSPayload(
                    aps=messaging.Aps(
                        sound=ios_sound if show_ios_alert else None,
                        content_available=True,
                        alert=messaging.ApsAlert(title=title, body=body) if show_ios_alert else None,
                    ),
                ),
            ),
        )
    else:
        apns_headers = {"apns-priority": "10"}
        if offer_collapse_id:
            apns_headers["apns-collapse-id"] = offer_collapse_id
        if for_merchant:
            tag = merchant_tag(payload_data)
            if tag and event == "merchant_order_reminder" and payload_data.get("minutes_waiting"):
                # Give each minute reminder its own tag/collapse-id so iOS and
                # legacy Android actually ring again instead of silently replacing.
                tag = f"{tag}_r{payload_data['minutes_waiting']}"
        elif event in ORDER_UPDATE_EVENTS:
            tag = customer_order_tag(payload_data)
        else:
            tag = None
        if tag:
            apns_headers["apns-collapse-id"] = tag
        msg = messaging.Message(
            token=token,
            notification=messaging.Notification(title=title, body=body),
            data=payload_data,
            android=messaging.AndroidConfig(
                priority="high",
                notification=messaging.AndroidNotification(
                    # Android references res/raw assets WITHOUT extension.
                    sound=android_sound,
                    # Channel id — once created, the channel's sound is fixed.
                    channel_id=android_channel,
                    priority="max" if (urgent or merchant_alarm) else "high",
                    visibility="public",
                    tag=tag,
                ),
            ),
            apns=messaging.APNSConfig(
                headers=apns_headers,
                payload=messaging.APNSPayload(
                    aps=messaging.Aps(
                        sound=ios_sound,
                        content_available=True,
                        alert=messaging.ApsAlert(title=title, body=body),
                    ),
                ),
            ),
        )
    try:
        await asyncio.to_thread(messaging.send, msg)
        return True, None
    except Exception as e:
        return False, f"{type(e).__name__}: {e}"


async def send_to_user(
    db: AsyncSession,
    user_id: int,
    title: str,
    body: str,
    data: Optional[dict] = None,
) -> bool:
    """Look up the user's stored FCM token and push. Returns True on success.

    Every outcome is logged so a "the driver didn't get notified" report can
    be diagnosed straight from container logs. Tag: `[fcm]`.
    """
    if not _initialized:
        print(f"[fcm] skip user_id={user_id}: SDK not initialised")
        return False
    from ..models import SystemSettings
    ss_q = await db.execute(select(SystemSettings).where(SystemSettings.id == 1))
    ss = ss_q.scalars().first()
    if ss and not ss.push_notifications_enabled:
        print(f"[fcm] skip user_id={user_id}: push notifications disabled in system settings")
        return False

    q = await db.execute(select(User).where(User.id == user_id))
    user = q.scalars().first()
    if user is None:
        print(f"[fcm] skip user_id={user_id}: user not found")
        return False

    targets: dict[str, tuple[Optional[str], Optional[str]]] = {}
    legacy_token = (user.notification_token or "").strip()
    if legacy_token:
        targets[legacy_token] = (user.app_platform, user.app_version)

    tok_q = await db.execute(select(UserPushToken).where(UserPushToken.user_id == user_id))
    for row in tok_q.scalars().all():
        t = (row.token or "").strip()
        if t:
            targets[t] = (row.platform or user.app_platform, row.app_version or user.app_version)

    if not targets:
        print(f"[fcm] skip user_id={user_id} ({user.phone_number}): NO TOKEN registered — driver must log into the FCM-enabled app build")
        return False

    any_ok = False
    dead_tokens: list[str] = []
    for tok, (plat, ver) in targets.items():
        ok, err = await _send_to_token(
            tok, title, body, data, app_platform=plat, app_version=ver,
        )
        if ok:
            any_ok = True
        elif err and any(c in err.lower() for c in _DEAD_TOKEN_CODES):
            dead_tokens.append(tok)
            print(f"[fcm] cleared DEAD token user_id={user_id} ({user.phone_number}): {err}")
        else:
            print(f"[fcm] FAIL user_id={user_id} ({user.phone_number}): {err}")

    if dead_tokens:
        await db.execute(
            delete(UserPushToken).where(
                UserPushToken.user_id == user_id,
                UserPushToken.token.in_(dead_tokens),
            )
        )
        if legacy_token in dead_tokens:
            surviving = next((t for t in targets if t not in dead_tokens), None)
            await db.execute(
                update(User).where(User.id == user_id).values(notification_token=surviving)
            )
        await db.commit()

    if any_ok:
        print(f"[fcm] ok user_id={user_id} ({user.phone_number}) title={title!r}")
    return any_ok


async def send_to_users(
    db: AsyncSession,
    user_ids: Iterable[int],
    title: str,
    body: str,
    data: Optional[dict] = None,
) -> int:
    """Send push notification to multiple users using FCM batch multicast."""
    if not _initialized:
        return 0

    from ..models import SystemSettings, User

    # 1. Check system-wide push notification setting once
    ss_q = await db.execute(select(SystemSettings).where(SystemSettings.id == 1))
    ss = ss_q.scalars().first()
    if ss and not ss.push_notifications_enabled:
        print("[fcm] skip bulk send: push notifications disabled in system settings")
        return 0

    user_id_list = list(user_ids)
    if not user_id_list:
        return 0

    # 2. Fetch all valid tokens for the target users (both legacy column and per-device table)
    stmt = select(User.notification_token).where(
        User.id.in_(user_id_list),
        User.notification_token.isnot(None),
        User.notification_token != "",
    )
    res = await db.execute(stmt)
    valid_tokens = [tok.strip() for tok in res.scalars().all() if (tok or "").strip()]
    pt_res = await db.execute(
        select(UserPushToken.token).where(UserPushToken.user_id.in_(user_id_list))
    )
    valid_tokens.extend(tok.strip() for tok in pt_res.scalars().all() if (tok or "").strip())

    if not valid_tokens:
        print(f"[fcm] bulk send: 0 registered tokens found for {len(user_id_list)} users")
        return 0

    # Deduplicate tokens while preserving order
    valid_tokens = list(dict.fromkeys(valid_tokens))

    payload_data = {k: str(v) for k, v in (data or {}).items()}
    event = (data or {}).get("event")
    urgent = event in _URGENT_EVENTS

    android_channel = "ziggo_ride_alarm_v16" if urgent else "ziggo_general_alerts_v2"
    android_sound = "ride_alert" if urgent else "default"
    ios_sound = "ride_alert.caf" if urgent else "default"

    total_delivered = 0
    dead_tokens: list[str] = []
    chunk_size = 500  # Firebase max multicast limit per batch

    for i in range(0, len(valid_tokens), chunk_size):
        chunk = valid_tokens[i : i + chunk_size]
        msg = messaging.MulticastMessage(
            tokens=chunk,
            notification=messaging.Notification(title=title, body=body),
            data=payload_data,
            android=messaging.AndroidConfig(
                priority="high",
                notification=messaging.AndroidNotification(
                    sound=android_sound,
                    channel_id=android_channel,
                    priority="max" if urgent else "high",
                    visibility="public",
                ),
            ),
            apns=messaging.APNSConfig(
                headers={"apns-priority": "10"},
                payload=messaging.APNSPayload(
                    aps=messaging.Aps(
                        sound=ios_sound,
                        content_available=True,
                        alert=messaging.ApsAlert(title=title, body=body),
                    ),
                ),
            ),
        )

        try:
            batch_resp = await asyncio.to_thread(messaging.send_each_for_multicast, msg)
            total_delivered += batch_resp.success_count
            print(
                f"[fcm] bulk multicast batch {i // chunk_size + 1}: {batch_resp.success_count}/{len(chunk)} delivered"
            )

            for idx, resp in enumerate(batch_resp.responses):
                if not resp.success and resp.exception:
                    err = f"{type(resp.exception).__name__}: {resp.exception}"
                    if any(c in err.lower() for c in _DEAD_TOKEN_CODES):
                        dead_tokens.append(chunk[idx])
        except Exception as e:
            print(f"[fcm] bulk multicast batch exception: {type(e).__name__}: {e}")

    if dead_tokens:
        try:
            await db.execute(
                delete(UserPushToken).where(UserPushToken.token.in_(dead_tokens))
            )
            await db.execute(
                update(User)
                .where(User.notification_token.in_(dead_tokens))
                .values(notification_token=None)
            )
            await db.commit()
            print(f"[fcm] bulk cleared {len(dead_tokens)} dead token(s)")
        except Exception as e:
            print(f"[fcm] error clearing dead tokens: {e}")

    return total_delivered


def fire_and_forget(user_id: int, event: str, payload: dict) -> None:
    """Sync entry-point used by ws_manager.send() to piggyback FCM on every
    WS event. Owns its own DB session so it doesn't borrow the request one.

    Logs every dispatch decision so logs alone are enough to debug
    "the driver didn't get notified" reports.
    """
    if not _initialized:
        print(f"[fcm] piggyback skip event={event} user_id={user_id}: SDK not initialised")
        return

    title, body = _format(event, payload)
    if not title and event not in _SILENT_DATA_EVENTS:
        # Event has no notification mapping (e.g. driver_location_update) —
        # this is intentional, don't spam the log.
        return

    print(f"[fcm] piggyback dispatch event={event} user_id={user_id}")

    async def _run() -> None:
        try:
            async with AsyncSessionLocal() as db:
                await send_to_user(
                    db, user_id, title, body,
                    {"event": event, **{k: v for k, v in payload.items() if isinstance(v, (str, int, float, bool))}},
                )
        except Exception as e:
            # Don't let a piggyback failure crash the WS handler.
            print(f"[fcm] piggyback EXCEPTION event={event} user_id={user_id}: {type(e).__name__}: {e}")

    try:
        asyncio.create_task(_run())
    except RuntimeError as e:
        print(f"[fcm] piggyback skip event={event} user_id={user_id}: no running loop ({e})")


# Map WS events → user-visible notification text. Add new entries as new
# realtime events are introduced. Events not in this map skip FCM entirely
# (they still go via WebSocket as normal).
def _short_addr(value) -> str:
    """First segment of an address, trimmed — banners have little room."""
    if not value:
        return ""
    first = str(value).split(",")[0].strip()
    return first[:28] + "…" if len(first) > 28 else first


_ORDER_STEPS = {
    "food": {
        "confirmed": ("Order accepted", "The restaurant accepted your order and will start preparing it soon."),
        "preparing": ("Your food is being prepared", "The restaurant has started cooking your order."),
        "out_for_delivery": ("Order on the way", "Your rider has picked up your order and is on the way."),
        "delivered": ("Order completed", "Enjoy your meal! Thanks for ordering with Ziggo."),
    },
    "market": {
        "confirmed": ("Order accepted", "The store accepted your order and is packing it."),
        "processing": ("Your order is being packed", "The store is getting your order ready."),
        "out_for_delivery": ("Order on the way", "Your order is on the way to you."),
        "shipped": ("Order on the way", "Your order is on the way to you."),
        "delivered": ("Order completed", "Thanks for shopping with Ziggo."),
    },
}


def _customer_order_text(kind: str, payload: dict) -> tuple[str, str]:
    """One plain notification per order step, in words a customer understands."""
    place = "restaurant" if kind == "food" else "store"
    status = str(payload.get("status", "")).lower()
    if status in ("cancelled", "canceled"):
        reason = str(payload.get("reason") or "").strip()
        if reason == "auto_cancel":
            return ("Order cancelled", f"The {place} didn't accept your order in time, so it was cancelled.")
        if reason:
            return ("Order cancelled", f"The {place} couldn't take your order. Reason: {reason}")
        return ("Order cancelled", f"Your {kind} order has been cancelled.")
    if payload.get("rider_assigned"):
        return ("Rider on the way", f"A rider accepted your order and is heading to the {place}.")
    if status == "ready_for_pickup":
        if payload.get("self_pickup"):
            return ("Order ready for pickup", f"Your order is ready. You can collect it from the {place}.")
        if payload.get("delivery_mode") == "self":
            return ("Your order is ready", "The store will deliver it to you.")
        title = "Your food is ready" if kind == "food" else "Your order is ready"
        return (title, "We're finding a rider to deliver it to you.")
    step = _ORDER_STEPS[kind].get(status)
    if step:
        return step
    return ("Order update", f"Your {kind} order is now {status.replace('_', ' ')}.")


def _format(event: str, payload: dict) -> tuple[str, str]:
    if event == "new_ride_request":
        # Short ride summary on the banner so the driver knows what they're
        # being offered before tapping. Falls back gracefully — food/market
        # dispatches ride the same event but carry no fare/distance.
        if payload.get("is_food") or payload.get("is_market"):
            title = "New delivery request"
            vendor = payload.get("restaurant_name") or payload.get("vendor_name") or ""
            pickup = vendor or _short_addr(payload.get("pickup_address"))
            drop = _short_addr(payload.get("drop_address"))
            body = " → ".join(x for x in (pickup, drop) if x) or "Tap to view"
        else:
            title = "New ride request"
            bits = []
            fare = payload.get("fare")
            if fare:
                bits.append(f"Rs.{int(float(fare))}")
            dist = payload.get("distance_km")
            if dist:
                bits.append(f"{float(dist):.1f} km")
            route = " → ".join(
                x for x in (_short_addr(payload.get("pickup_address")),
                            _short_addr(payload.get("drop_address"))) if x
            )
            if route:
                bits.append(route)
            body = " • ".join(bits) or "Tap to accept"
        return (title, body)
    if event == "booking_cancelled":
        reason = payload.get("reason")
        ref = payload.get("booking_ref")
        cancelled_by = payload.get("cancelled_by")
        by_str = "Ziggo Admin" if cancelled_by == "admin" else "the customer"
        if reason:
            return ("Ride Cancelled", f"{by_str} cancelled the ride: {reason}")
        if ref:
            return ("Ride Cancelled", f"Booking {ref} was cancelled by {by_str}.")
        return ("Ride Cancelled", f"The ride request was cancelled by {by_str}.")
    if event == "destination_updated":
        return ("Trip Updated", "The customer has added a stop or changed the destination.")
    if event == "booking_update":
        status = payload.get("status", "")
        if status == "accepted":
            return ("Driver assigned", "A driver has accepted your ride.")
        if status == "arrived":
            otp = payload.get("otp", "")
            otp_msg = f" Use OTP {otp} to start the trip." if otp else ""
            return ("Driver has arrived", f"Your driver is at the pickup point.{otp_msg}")
        if status == "started":
            return ("Ride started", "Enjoy your trip!")
        if status == "completed":
            return ("Ride completed", "Thanks for riding with Ziggo.")
        if status == "cancelled":
            reason = payload.get("reason")
            cancelled_by = payload.get("cancelled_by")
            if reason == "search_timeout":
                return ("", "")
            if cancelled_by == "customer":
                if reason:
                    return ("Ride Cancelled by Customer", f"Reason: {reason}")
                return ("Ride Cancelled by Customer", "The customer has cancelled the ride.")
            elif cancelled_by == "driver":
                if reason:
                    return ("Ride Cancelled by Driver", f"Reason: {reason}")
                return ("Ride Cancelled", "The driver has cancelled the ride.")
            else:
                if reason:
                    return ("Ride Cancelled", f"Reason: {reason}")
                return ("Ride Cancelled", "Your ride has been cancelled.")
    if event == "no_drivers_available":
        return ("No drivers found", "We couldn't find a driver nearby. Please try again.")
    if event == "chat_message":
        sender = payload.get("sender_type", "User").capitalize()
        message = payload.get("message", "Sent you a message")
        return (f"New message from {sender}", message)
    if event in ("new_food_order", "new_market_order"):
        title = "New food order" if event == "new_food_order" else "New market order"
        bits = []
        items = int(payload.get("items_count") or 0)
        if items:
            bits.append(f"{items} item{'' if items == 1 else 's'}")
        if payload.get("final_amount") is not None:
            bits.append(f"Rs.{int(float(payload['final_amount'])):,}")
        if payload.get("order_ref"):
            bits.append(str(payload["order_ref"]))
        summary = " • ".join(bits)
        return (title, f"{summary}. Tap to accept or reject." if summary else "Tap to accept or reject.")
    if event == "merchant_order_reminder":
        ref = payload.get("order_ref") or "An order"
        body = f"{ref} is waiting. Accept or reject it"
        left = payload.get("minutes_left")
        if left:
            body += f" — it is cancelled in {int(left)} min."
        else:
            body += "."
        return ("Order waiting for you", body)
    if payload.get("audience") == "merchant" and event in ("order_update", "market_order_update"):
        ref = payload.get("order_ref")
        label = f"Order {ref}" if ref else "An order"
        status = str(payload.get("status", "")).lower()
        if status in ("cancelled", "canceled"):
            return ("Order cancelled", payload.get("message") or f"{label} was cancelled.")
        return ("Order update", f"{label} is now {status.replace('_', ' ')}.")
    if event in ("food_order_update", "order_update"):
        return _customer_order_text("food", payload)
    if event == "market_order_update":
        return _customer_order_text("market", payload)
    if event in _SILENT_DATA_EVENTS:
        # Silent control events stop the other drivers' alarm in the background
        # isolate without triggering any foreground or tray notification.
        return ("", "")
    return ("", "")
