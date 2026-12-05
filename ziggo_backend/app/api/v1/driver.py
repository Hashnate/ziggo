import json
import os
import secrets
from datetime import datetime, timedelta, timezone
from decimal import Decimal

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, UploadFile
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select, func, or_

from ...database import get_db
from ...models import Driver, DriverDocument, DriverStatus, FareSetting, Notification, User, DriverVehicle, Booking, BookingStatus
from ...schemas import (
    DriverLocationUpdate,
    DriverOnlineToggle,
    DriverProfileResponse,
    DriverRegisterRequest,
    DriverVehicleCreate,
    DriverVehicleResponse,
    DriverVehicleSelectRequest,
)
from ...services.auth_service import get_current_user, require_role
from ...services.fare_service import haversine_km
from ...services.gender_service import (
    FEMALE,
    FEMALE_PASSENGERS_SCOOTER_ONLY,
    apply_driver_gender,
    female_passengers_only,
    is_lady_driver_service,
)
from ...services.ws_manager import manager

router = APIRouter()


VALID_VEHICLE_TYPES = {"bike", "tuk", "car", "van", "truck"}


async def _is_valid_vehicle_type(db: AsyncSession, vt: str) -> bool:
    if not vt:
        return False
    vt = vt.strip().lower()
    if vt in VALID_VEHICLE_TYPES:
        return True
    from ...models import FareSetting
    fs = (await db.execute(select(FareSetting).where(FareSetting.service_type == vt))).scalars().first()
    return fs is not None


async def _get_driver(db: AsyncSession, user: User) -> Driver:
    q = await db.execute(select(Driver).where(Driver.user_id == user.id))
    d = q.scalars().first()
    if not d:
        raise HTTPException(status_code=404, detail="Driver profile not found")
    return d


def _is_complete(d: Driver) -> bool:
    if d.is_approved or (d.status and getattr(d.status, "value", str(d.status)) == "approved"):
        return True
    return bool(d.vehicle_type and d.vehicle_number and d.license_number and d.nic_number)


def _to_response(user: User, d: Driver, paid_payouts: float = 0.0, pending_payout: float = 0.0, peaks: list = None) -> DriverProfileResponse:
    peak_active = False
    is_curr_peak = False
    start_h = None
    end_h = None
    extra_amt = 0.0
    if peaks:
        from datetime import datetime, timezone, timedelta
        colombo_tz = timezone(timedelta(hours=5, minutes=30))
        current_time_str = datetime.now(colombo_tz).strftime("%H:%M")
        active_peaks = [p for p in peaks if p.is_active and (not p.vehicle_category or p.vehicle_category == d.vehicle_type)]
        peak_active = len(active_peaks) > 0
        curr_active_peaks = []
        for ap in active_peaks:
            in_peak = False
            start = ap.start_time
            end = ap.end_time
            if not start and ap.start_hour is not None:
                start = f"{ap.start_hour:02d}:00"
            if not end and ap.end_hour is not None:
                end = f"{ap.end_hour:02d}:00"
            if start and end:
                if start <= end:
                    in_peak = start <= current_time_str < end
                else:
                    in_peak = current_time_str >= start or current_time_str < end
            if in_peak:
                curr_active_peaks.append(ap)
        
        if curr_active_peaks:
            is_curr_peak = True
            start_h = curr_active_peaks[0].start_hour
            end_h = curr_active_peaks[0].end_hour
            extra_amt = float(curr_active_peaks[0].extra_amount or 0.0)
        elif active_peaks:
            start_h = active_peaks[0].start_hour
            end_h = active_peaks[0].end_hour
            extra_amt = float(active_peaks[0].extra_amount or 0.0)


    return DriverProfileResponse(
        id=d.id,
        full_name=user.full_name,
        phone_number=user.phone_number,
        profile_photo=user.profile_photo,
        vehicle_type=d.vehicle_type,
        driver_type=d.driver_type,
        vehicle_number=d.vehicle_number,
        vehicle_model=d.vehicle_model,
        vehicle_color=d.vehicle_color,
        nic_number=d.nic_number,
        license_number=d.license_number,
        is_online=d.is_online,
        is_approved=d.is_approved,
        profile_complete=_is_complete(d),
        status=d.status.value if d.status else None,
        rating=float(user.rating) if user.rating else None,
        today_earnings=float(d.today_earnings or 0),
        today_rides=d.today_rides or 0,
        total_earnings=float(d.total_earnings or 0),
        acceptance_rate=float(d.acceptance_rate or 100),
        relative_name=d.relative_name,
        relative_contact=d.relative_contact,
        relative_relationship=d.relative_relationship,
        paid_payouts=paid_payouts,
        pending_payout=pending_payout,
        peak_is_active=peak_active,
        peak_start_hour=start_h,
        peak_end_hour=end_h,
        peak_extra_amount=extra_amt,
        is_currently_peak=is_curr_peak,
        bank_name=d.bank_name,
        account_holder_name=d.account_holder_name,
        account_number=d.account_number,
        branch_name=d.branch_name,
        gender=user.gender,
        female_passengers_only=female_passengers_only(d),
    )


@router.get("/nearby")
async def list_nearby_drivers(
    lat: float = Query(...),
    lng: float = Query(...),
    radius_km: float | None = Query(None, ge=0.5, le=50.0),
    vehicle_type: str | None = Query(None),
    db: AsyncSession = Depends(get_db),
    _: User = Depends(get_current_user),
):
    """Return online + approved drivers within their category search radius (or radius_km) of the given point.

    Used by the customer map to render moving vehicle pins around the pickup.
    Returns minimal data — id, vehicle_type, coords, distance — no PII.
    """
    from ...models import FareSetting, SystemSettings
    fs_q = await db.execute(select(FareSetting))
    fare_settings = {}
    for fs in fs_q.scalars().all():
        if fs.service_type:
            r_val = fs.search_radius_km
            fare_settings[fs.service_type.lower().strip()] = r_val
            if fs.display_name:
                fare_settings[fs.display_name.lower().strip()] = r_val

    ss_q = await db.execute(select(SystemSettings).where(SystemSettings.id == 1))
    ss = ss_q.scalars().first()
    default_radius = float(ss.driver_search_radius_km) if (ss and ss.driver_search_radius_km is not None) else 15.0

    stmt = select(Driver).where(
        Driver.is_online == True,  # noqa: E712
        Driver.status == DriverStatus.APPROVED,
    )
    if vehicle_type:
        vt_clean = vehicle_type.lower().strip()
        stmt = stmt.where(func.lower(Driver.vehicle_type) == vt_clean)
    q = await db.execute(stmt)
    drivers = q.scalars().all()

    out = []
    for d in drivers:
        if d.current_lat is None or d.current_lng is None:
            continue
        dist = haversine_km(lat, lng, float(d.current_lat), float(d.current_lng))

        v_type = (d.vehicle_type or "").lower().strip()
        cat_radius_val = fare_settings.get(v_type)
        cat_radius = float(cat_radius_val) if (cat_radius_val is not None and cat_radius_val > 0) else default_radius

        effective_radius = cat_radius if radius_km is None else min(radius_km, cat_radius)
        if dist > effective_radius:
            continue
        out.append({
            "id": d.id,
            "vehicle_type": d.vehicle_type,
            "lat": float(d.current_lat),
            "lng": float(d.current_lng),
            "heading": float(d.current_heading) if d.current_heading is not None else 0.0,
            "distance_km": round(dist, 2),
            "search_radius_km": round(effective_radius, 1),
        })
    out.sort(key=lambda r: r["distance_km"])
    return out


@router.get("/me", response_model=DriverProfileResponse)
async def get_my_driver_profile(
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_role("driver")),
):
    d = await _get_driver(db, user)
    from ...services.finance_service import get_driver_payout_stats
    stats = await get_driver_payout_stats(db, d.id)
    from ...models import PeakHourSetting
    peaks_q = await db.execute(select(PeakHourSetting).order_by(PeakHourSetting.display_order, PeakHourSetting.id))
    peaks = peaks_q.scalars().all()
    return _to_response(user, d, paid_payouts=stats["paid"], pending_payout=stats["pending"], peaks=peaks)



# Fallback rate card when no FareSetting row exists for the driver's vehicle.
_FARE_DEFAULTS = {
    "bike":  {"base": 60,  "per_km": 35,  "per_min": 2, "min": 100},
    "tuk":   {"base": 80,  "per_km": 55,  "per_min": 3, "min": 150},
    "car":   {"base": 150, "per_km": 80,  "per_min": 4, "min": 250},
    "van":   {"base": 250, "per_km": 120, "per_min": 5, "min": 400},
    "truck": {"base": 500, "per_km": 200, "per_min": 6, "min": 750},
}


@router.get("/earnings-summary")
async def get_my_earnings_summary(
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_role("driver")),
):
    """Lifetime money split for the in-app Earnings page — total collected,
    admin commission, and the driver's net earnings (plus paid/pending)."""
    d = await _get_driver(db, user)
    from ...services.finance_service import get_driver_earnings_summary
    return await get_driver_earnings_summary(db, d.id)


@router.get("/wallet")
async def get_my_wallet(
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_role("driver")),
):
    """Bonus wallet: money Ziggo gave the driver that pays their commission
    automatically until it expires. It can't be withdrawn."""
    d = await _get_driver(db, user)
    from ...services.driver_wallet_service import driver_wallet, settle
    await settle(db, [d.id])
    return await driver_wallet(db, d.id)


@router.get("/fare-card")
async def get_my_fare_card(
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_role("driver")),
):
    """The live, admin-editable rate card for the driver's own vehicle type,
    plus a worked example so the driver sees exactly how a fare — and their
    share of it — is calculated. Read-only mirror of the booking fare engine."""
    d = await _get_driver(db, user)
    service_type = d.vehicle_type or "car"

    fs = (
        await db.execute(
            select(FareSetting).where(FareSetting.service_type == service_type)
        )
    ).scalars().first()

    if fs:
        base = float(fs.base_fare or 0)
        per_km = float(fs.per_km_rate or 0)
        per_min = float(fs.per_minute_rate or 0)
        min_fare = float(fs.min_fare or 0)
        platform_pct = float(fs.platform_fee_percent or 15)
        surge = float(fs.surge_multiplier or 1)
        pickup_fee = float(fs.pickup_fee or 0)
        boost = float(fs.boost or 0)
        passenger_deductible = float(fs.passenger_deductible or 0)
        display_name = fs.display_name or service_type
    else:
        dft = _FARE_DEFAULTS.get(service_type, _FARE_DEFAULTS["car"])
        base, per_km, per_min, min_fare = dft["base"], dft["per_km"], dft["per_min"], dft["min"]
        platform_pct, surge = 15.0, 1.0
        pickup_fee, boost, passenger_deductible = 0.0, 0.0, 0.0
        display_name = service_type

    # Worked example — a typical 5 km / 15 min trip.
    ex_km, ex_min = 5.0, 15.0
    raw = (base + pickup_fee + per_km * ex_km + per_min * ex_min) * surge
    fare = max(raw, min_fare) + boost
    gross = fare + passenger_deductible
    platform_fee = round(gross * (platform_pct / 100.0), 2)
    driver_earnings = round(gross - platform_fee, 2)

    return {
        "service_type": service_type,
        "display_name": display_name,
        "base_fare": round(base, 2),
        "per_km_rate": round(per_km, 2),
        "per_minute_rate": round(per_min, 2),
        "min_fare": round(min_fare, 2),
        "pickup_fee": round(pickup_fee, 2),
        "boost": round(boost, 2),
        "passenger_deductible": round(passenger_deductible, 2),
        "surge_multiplier": round(surge, 2),
        "platform_fee_percent": round(platform_pct, 2),
        "driver_share_percent": round(100 - platform_pct, 2),
        "example": {
            "distance_km": ex_km,
            "duration_min": ex_min,
            "gross_total": round(gross, 2),
            "platform_fee": platform_fee,
            "driver_earnings": driver_earnings,
        },
    }


@router.post("/register", response_model=DriverProfileResponse)
async def register_driver(
    body: DriverRegisterRequest,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_role("driver")),
):
    """Submitted right after the driver's first OTP login.

    Collects vehicle + license + NIC details so the admin has enough info to
    approve the driver. Until this is done, the driver cannot go online.
    """
    if not await _is_valid_vehicle_type(db, body.vehicle_type):
        raise HTTPException(
            status_code=400,
            detail="Invalid vehicle_type",
        )
    refusal = apply_driver_gender(user, body.nic_number, body.gender)
    if refusal:
        raise HTTPException(status_code=400, detail=refusal)

    d = await _get_driver(db, user)

    # Update user
    user.full_name = body.full_name
    if body.email:
        user.email = body.email

    # Process referral code if provided and not already applied
    if body.referral_code and user.referred_by_user_id is None:
        referrer_q = await db.execute(select(User).where(User.referral_code == body.referral_code))
        referrer = referrer_q.scalars().first()
        if not referrer:
            raise HTTPException(status_code=400, detail="Invalid referral code")
        if referrer.id == user.id:
            raise HTTPException(status_code=400, detail="You cannot refer yourself")

        user.referred_by_user_id = referrer.id
        from ...models import ReferralBonus, ReferralKind, ReferralStatus, SystemSettings
        ss_q = await db.execute(select(SystemSettings).where(SystemSettings.id == 1))
        ss = ss_q.scalars().first()
        ref_amt = ss.referral_referrer_amount if (ss and ss.referral_referrer_amount is not None) else Decimal("300.00")
        refd_amt = ss.referral_referred_amount if (ss and ss.referral_referred_amount is not None) else Decimal("300.00")

        bonus = ReferralBonus(
            referrer_user_id=referrer.id,
            referred_user_id=user.id,
            kind=ReferralKind.credit,
            referrer_amount=ref_amt,
            referred_amount=refd_amt,
            status=ReferralStatus.pending,
            trigger_description="Referral bonus — driver completed first order"
        )
        db.add(bonus)

    # Uniqueness check for nic, license, vehicle_number (allow re-submit by same driver)
    for field, value in [
        (Driver.nic_number, body.nic_number),
        (Driver.license_number, body.license_number),
        (Driver.vehicle_number, body.vehicle_number),
    ]:
        clash = (
            await db.execute(select(Driver).where(field == value, Driver.id != d.id))
        ).scalars().first()
        if clash:
            raise HTTPException(
                status_code=409,
                detail=f"{field.key} '{value}' already registered to another driver",
            )

    d.nic_number = body.nic_number
    d.license_number = body.license_number
    d.vehicle_type = body.vehicle_type
    d.vehicle_number = body.vehicle_number
    d.vehicle_model = body.vehicle_model
    d.vehicle_color = body.vehicle_color
    d.relative_name = body.relative_name
    d.relative_contact = body.relative_contact
    d.relative_relationship = body.relative_relationship
    if body.driver_type:
        d.driver_type = body.driver_type

    v_num = (body.vehicle_number or "").strip().upper()
    d.vehicle_number = v_num

    # Ensure primary DriverVehicle record is synced without duplicating
    import re
    norm_v_num = re.sub(r'[^A-Z0-9]', '', v_num)
    all_veh_q = await db.execute(
        select(DriverVehicle).where(DriverVehicle.driver_id == d.id)
    )
    all_vehs = list(all_veh_q.scalars().all())

    matching_veh = None
    for veh in all_vehs:
        if re.sub(r'[^A-Z0-9]', '', (veh.vehicle_number or '').upper()) == norm_v_num:
            matching_veh = veh
            break

    if not matching_veh and len(all_vehs) == 1:
        matching_veh = all_vehs[0]

    if matching_veh:
        matching_veh.vehicle_type = body.vehicle_type.strip().lower()
        matching_veh.vehicle_number = v_num
        matching_veh.vehicle_model = body.vehicle_model
        matching_veh.vehicle_color = body.vehicle_color
        matching_veh.is_active = True
        for other_v in all_vehs:
            if other_v.id != matching_veh.id:
                other_v.is_active = False
    else:
        new_v = DriverVehicle(
            driver_id=d.id,
            vehicle_type=body.vehicle_type.strip().lower(),
            vehicle_number=v_num,
            vehicle_model=body.vehicle_model,
            vehicle_color=body.vehicle_color,
            is_approved=bool(d.is_approved),
            is_active=True,
            approved_at=d.approved_at,
        )
        db.add(new_v)
        for other_v in all_vehs:
            other_v.is_active = False

    # Stay in PENDING; admin will approve.
    if d.status == DriverStatus.PENDING:
        pass

    await db.commit()
    await db.refresh(d)
    await db.refresh(user)

    # Broadcast to admin live feed
    try:
        await manager.publish("admin_live", "driver_joined", {
            "driver_id": d.id,
            "driver_name": user.full_name or "New Driver",
            "phone": user.phone_number,
            "vehicle_number": d.vehicle_number or "",
            "vehicle_type": d.vehicle_type or "",
            "status": d.status.value if hasattr(d.status, "value") else str(d.status),
        })
    except Exception as e:
        print(f"[ws] driver_joined publish error: {e}")

    return _to_response(user, d)


@router.post("/location")
async def update_location(
    body: DriverLocationUpdate,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_role("driver")),
):
    d = await _get_driver(db, user)
    d.current_lat = Decimal(str(body.lat))
    d.current_lng = Decimal(str(body.lng))
    if body.heading is not None:
        d.current_heading = Decimal(str(body.heading))
    d.last_location_update = datetime.now(timezone.utc)
    if d.is_online:
        from ...services.driver_wallet_service import ping_online_session
        await ping_online_session(db, d.id)
    await db.commit()

    # Push to the admin live-tracking channel so the map can update without polling.
    await manager.publish("admin_live", "driver_location_update", {
        "id": d.id,
        "name": user.full_name or "Driver",
        "phone": user.phone_number or "",
        "vehicle_type": d.vehicle_type or "car",
        "vehicle_number": d.vehicle_number or "",
        "lat": float(d.current_lat),
        "lng": float(d.current_lng),
        "heading": float(d.current_heading) if d.current_heading is not None else 0.0,
        "is_online": bool(d.is_online),
        "last_seen": d.last_location_update.isoformat(),
    })

    # Find active booking and push update to customer
    from ...models import Booking, BookingStatus, Customer
    q_b = await db.execute(
        select(Booking)
        .where(
            Booking.driver_id == d.id,
            Booking.status.in_([BookingStatus.ACCEPTED, BookingStatus.ARRIVED, BookingStatus.STARTED])
        )
    )
    active_b = q_b.scalars().first()
    if active_b and active_b.customer_id:
        q_c = await db.execute(select(Customer).where(Customer.id == active_b.customer_id))
        cust = q_c.scalars().first()
        if cust:
            await manager.send(cust.user_id, "driver_location_update", {
                "booking_id": active_b.id,
                "lat": float(d.current_lat),
                "lng": float(d.current_lng),
                "heading": float(d.current_heading) if d.current_heading is not None else 0.0,
            })

    # A new road route for the trip once the driver has left the drawn one.
    try:
        from ...services import route_service
        await route_service.check_off_route(db, d, float(body.lat), float(body.lng))
    except Exception as e:
        print(f"[route] off-route check failed: {e!r}")
    return {"ok": True}


@router.post("/online")
async def toggle_online(
    body: DriverOnlineToggle,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_role("driver")),
):
    d = await _get_driver(db, user)
    if body.is_online:
        if not _is_complete(d):
            raise HTTPException(
                status_code=400,
                detail="Complete your driver registration first.",
            )
        if not d.is_approved:
            raise HTTPException(
                status_code=403,
                detail="Your account is pending admin approval.",
            )
        # Check outstanding commission to auto-deactivate/prevent going online
        from ...services.finance_service import check_and_deactivate_driver
        is_suspended = await check_and_deactivate_driver(db, d.id)
        if is_suspended or d.status == DriverStatus.SUSPENDED:
            raise HTTPException(
                status_code=403,
                detail="Your account is deactivated due to outstanding commission. Please settle it.",
            )
    d.is_online = body.is_online
    from ...services.driver_wallet_service import start_online_session, end_online_session
    if body.is_online:
        await start_online_session(db, d.id)
    else:
        await end_online_session(db, d.id)
    await db.commit()

    # Broadcast so the admin live map can swap the marker style instantly.
    await manager.publish("admin_live", "driver_status_update", {
        "id": d.id,
        "is_online": bool(d.is_online),
        "lat": float(d.current_lat) if d.current_lat is not None else None,
        "lng": float(d.current_lng) if d.current_lng is not None else None,
    })
    return {"is_online": d.is_online}


# ---------- BRD: Driver KYC document upload UI ----------
# Where uploads land. Lives under the admin-panel static volume so the
# admin can view the same files in the browser without extra plumbing. The
# admin_panel is now a top-level package alongside `app/`.
def _find_admin_panel_dir() -> str:
    curr = os.path.abspath(__file__)
    for _ in range(10):
        curr = os.path.dirname(curr)
        candidate = os.path.join(curr, "ziggo_admin_panel")
        if os.path.isdir(candidate):
            return candidate
    return os.path.join(
        os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))),
        "ziggo_admin_panel"
    )

_ADMIN_PANEL_DIR = _find_admin_panel_dir()
_DOC_UPLOAD_DIR = os.path.join(_ADMIN_PANEL_DIR, "static", "uploads", "driver_docs")
try:
    os.makedirs(_DOC_UPLOAD_DIR, exist_ok=True)
except OSError:
    pass
_VALID_DOC_TYPES = {"nic_front", "nic_back", "license_front", "license_back", "vehicle_reg", "insurance", "year_license", "eco_test", "vehicle_front", "vehicle_back", "vehicle_side"}
_ALLOWED_EXTS = {".jpg", ".jpeg", ".png", ".webp", ".pdf", ".avif"}
_MAX_DOC_BYTES = 25 * 1024 * 1024  # 25 MB

async def _save_doc(file: UploadFile, doc_type: str) -> str:
    if not file.filename:
        raise HTTPException(status_code=400, detail="No filename")
    ext = os.path.splitext(file.filename)[1].lower()
    if ext not in _ALLOWED_EXTS:
        raise HTTPException(status_code=400, detail="Must be JPG, PNG, WEBP, PDF, or AVIF")
    data = await file.read()
    if len(data) == 0:
        raise HTTPException(status_code=400, detail="Empty file")
    if len(data) > _MAX_DOC_BYTES:
        raise HTTPException(status_code=400, detail="File must be under 25 MB")
    fname = f"{doc_type}_{secrets.token_hex(8)}{ext}"
    fpath = os.path.join(_DOC_UPLOAD_DIR, fname)
    with open(fpath, "wb") as f:
        f.write(data)
    return f"/static/uploads/driver_docs/{fname}"


@router.post("/documents")
async def upload_driver_document(
    document_type: str = Form(...),
    document: UploadFile = File(...),
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_role("driver")),
):
    """Driver uploads (or replaces) a KYC document.

    A doc that admin has already verified is locked — re-upload is rejected
    with 409. Replacing a still-pending doc wipes nothing extra (it's already
    unverified). The old file isn't deleted from disk (keeps an audit trail in
    case the driver disputes a rejection).
    """
    doc_type = document_type.strip().lower()
    if doc_type not in _VALID_DOC_TYPES:
        raise HTTPException(
            status_code=400,
            detail=f"document_type must be one of {sorted(_VALID_DOC_TYPES)}",
        )

    dq = await db.execute(select(Driver).where(Driver.user_id == user.id))
    d = dq.scalars().first()
    if not d:
        raise HTTPException(status_code=404, detail="Driver profile not found")

    # Upsert by (driver_id, document_type)
    exq = await db.execute(
        select(DriverDocument).where(
            DriverDocument.driver_id == d.id,
            DriverDocument.document_type == doc_type,
        )
    )
    existing = exq.scalars().first()
    if existing and existing.is_verified:
        raise HTTPException(
            status_code=409,
            detail="This document is already verified and can't be replaced. Contact support to change it.",
        )

    url = await _save_doc(document, doc_type)

    if existing:
        existing.document_url = url
        existing.is_verified = False
        existing.verified_by = None
        existing.verified_at = None
        existing.uploaded_at = datetime.now(timezone.utc)
        doc = existing
    else:
        doc = DriverDocument(
            driver_id=d.id,
            document_type=doc_type,
            document_url=url,
            is_verified=False,
        )
        db.add(doc)
    await db.commit()
    await db.refresh(doc)
    return {
        "id": doc.id,
        "document_type": doc.document_type,
        "document_url": doc.document_url,
        "is_verified": doc.is_verified,
        "uploaded_at": doc.uploaded_at.isoformat() if doc.uploaded_at else None,
    }


@router.get("/documents")
async def list_my_documents(
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_role("driver")),
):
    """List this driver's documents — each of the 4 expected types is
    returned, even if not yet uploaded, so the UI can render placeholders."""
    dq = await db.execute(select(Driver).where(Driver.user_id == user.id))
    d = dq.scalars().first()
    if not d:
        raise HTTPException(status_code=404, detail="Driver profile not found")

    q = await db.execute(
        select(DriverDocument).where(DriverDocument.driver_id == d.id)
    )
    by_type = {row.document_type: row for row in q.scalars().all()}
    out = []
    for kind in ("nic_front", "nic_back", "license_front", "license_back", "vehicle_reg", "insurance", "year_license", "eco_test", "vehicle_front", "vehicle_back", "vehicle_side"):
        row = by_type.get(kind)
        out.append({
            "document_type": kind,
            "id": row.id if row else None,
            "document_url": row.document_url if row else None,
            "is_verified": bool(row.is_verified) if row else False,
            "uploaded_at": row.uploaded_at.isoformat() if (row and row.uploaded_at) else None,
            "verified_at": row.verified_at.isoformat() if (row and row.verified_at) else None,
        })
    return out


_PROFILE_PHOTO_DIR = os.path.join(_ADMIN_PANEL_DIR, "static", "uploads", "drivers")
try:
    os.makedirs(_PROFILE_PHOTO_DIR, exist_ok=True)
except OSError:
    pass


async def _save_profile_photo(asset: UploadFile) -> str:
    ext = os.path.splitext(asset.filename or "")[1].lower()
    if ext not in {".jpg", ".jpeg", ".png", ".webp", ".avif"}:
        raise HTTPException(status_code=400, detail="Photo must be JPG, PNG, WEBP, or AVIF")
    data = await asset.read()
    if not data:
        raise HTTPException(status_code=400, detail="Empty file")
    if len(data) > 5 * 1024 * 1024:
        raise HTTPException(status_code=400, detail="Photo must be under 5 MB")
    from ...utils.image import process_image_upload
    data = process_image_upload(data, is_profile=True)
    import secrets
    fname = f"profile_{secrets.token_hex(8)}{ext}"
    fpath = os.path.join(_PROFILE_PHOTO_DIR, fname)
    with open(fpath, "wb") as f:
        f.write(data)
    return f"/static/uploads/drivers/{fname}"



@router.post("/profile-photo")
async def upload_profile_photo(
    photo: UploadFile = File(...),
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_role("driver")),
):
    """Driver uploads their profile photo."""
    url = await _save_profile_photo(photo)
    user.profile_photo = url
    await db.commit()
    await db.refresh(user)
    return {"ok": True, "profile_photo": url}



class SettleCommissionBody(BaseModel):
    card_id: int | None = None
    amount: float | None = None

@router.post("/settle-commission")
async def settle_commission(
    body: SettleCommissionBody = None,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_role("driver")),
):
    """Settle outstanding commission by card. Card and wallet earnings already
    count against commission automatically (see finance_service.get_driver_balance),
    so there is no separate offset; anything else is paid at the office."""
    d = await _get_driver(db, user)
    from ...services.finance_service import COMMISSION_PAYMENT, get_driver_outstanding_commission
    from ...services.ipay_service import SETTLE_COMMISSION_AT_OFFICE, card_payments_available

    commission = await get_driver_outstanding_commission(db, d.id)
    if commission <= 0:
        raise HTTPException(status_code=400, detail="No commission to settle")

    settle_amount = commission
    if body and body.amount is not None and body.amount > 0:
        settle_amount = min(Decimal(str(body.amount)), commission)

    if not (body and body.card_id is not None) or not card_payments_available():
        raise HTTPException(status_code=400, detail=SETTLE_COMMISSION_AT_OFFICE)
    from ...models import Customer, CustomerCard, DriverPayout
    cq = await db.execute(select(Customer).where(Customer.user_id == user.id))
    customer = cq.scalars().first()
    if not customer:
        raise HTTPException(status_code=404, detail="Customer/Payment profile not found")

    card_q = await db.execute(
        select(CustomerCard).where(CustomerCard.id == body.card_id, CustomerCard.customer_id == customer.id)
    )
    card = card_q.scalars().first()
    if not card:
        raise HTTPException(status_code=404, detail="Selected card not found")

    from ...services.ipay_service import charge_tokenized_card
    import secrets
    order_id = "SC" + secrets.token_hex(6).upper()
    res = await charge_tokenized_card(
        customer_token=card.customer_token,
        amount=settle_amount,
        order_id=order_id,
        items=f"Admin Commission Settlement ({order_id})",
    )
    if not res.get("success"):
        raise HTTPException(status_code=400, detail=res.get("message", "Payment failed"))

    db.add(DriverPayout(
        driver_id=d.id,
        user_id=d.user_id,
        amount=settle_amount,
        kind=COMMISSION_PAYMENT,
        description=f"Commission settled (Card payment ref {order_id})",
    ))
    await db.commit()

    # Lift a commission block once the debt is back under the limit
    from ...services.finance_service import check_and_deactivate_driver
    await check_and_deactivate_driver(db, d.id)

    return {"ok": True, "settled_amount": float(settle_amount)}


@router.get("/incentives")
async def get_driver_incentives(
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_role("driver")),
):
    """Get list of all active driver incentive tiers."""
    from ...models import DriverIncentive, Driver, Booking, BookingStatus, FoodOrder, FoodOrderStatus, MarketOrder, MarketOrderStatus
    from datetime import timedelta
    from sqlalchemy import func

    # Get the driver
    dq = await db.execute(select(Driver).where(Driver.user_id == user.id))
    drv = dq.scalars().first()
    if not drv:
        raise HTTPException(status_code=404, detail="Driver profile not found")

    colombo_tz = timezone(timedelta(hours=5, minutes=30))
    now_colombo = datetime.now(colombo_tz)
    midnight_colombo = datetime(now_colombo.year, now_colombo.month, now_colombo.day, tzinfo=colombo_tz)

    q = await db.execute(
        select(DriverIncentive)
        .where(DriverIncentive.is_active == True)
        .order_by(DriverIncentive.trips_required)
    )
    rows = q.scalars().all()

    results = []
    for r in rows:
        limit_days = r.limit_days or 1
        if limit_days <= 1:
            # Use today_rides directly for 1-day incentives
            rides_completed = drv.today_rides or 0
        else:
            # Calculate the start of the window in UTC
            start_date_colombo = midnight_colombo - timedelta(days=limit_days - 1)
            start_date_utc = start_date_colombo.astimezone(timezone.utc)
            
            b_count_q = await db.execute(
                select(func.count(Booking.id)).where(
                    Booking.driver_id == drv.id,
                    Booking.status == BookingStatus.COMPLETED,
                    Booking.completed_at >= start_date_utc
                )
            )
            b_count = b_count_q.scalar() or 0

            f_count_q = await db.execute(
                select(func.count(FoodOrder.id)).where(
                    FoodOrder.driver_id == drv.id,
                    FoodOrder.status == FoodOrderStatus.DELIVERED,
                    FoodOrder.delivered_at >= start_date_utc
                )
            )
            f_count = f_count_q.scalar() or 0

            m_count_q = await db.execute(
                select(func.count(MarketOrder.id)).where(
                    MarketOrder.driver_id == drv.id,
                    MarketOrder.status == MarketOrderStatus.DELIVERED,
                    MarketOrder.delivered_at >= start_date_utc
                )
            )
            m_count = m_count_q.scalar() or 0

            rides_completed = b_count + f_count + m_count

        results.append({
            "id": r.id,
            "title": r.title,
            "limit_days": r.limit_days,
            "trips_required": r.trips_required,
            "reward_amount": float(r.reward_amount),
            "rides_completed": rides_completed,
        })
    return results

class DriverBankUpdateRequest(BaseModel):
    bank_name: str
    account_holder_name: str
    account_number: str
    branch_name: str

@router.post("/bank-details", response_model=DriverProfileResponse)
async def update_bank_details(
    body: DriverBankUpdateRequest,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_role("driver")),
):
    d = await _get_driver(db, user)
    d.bank_name = body.bank_name.strip()
    d.account_holder_name = body.account_holder_name.strip()
    d.account_number = body.account_number.strip()
    d.branch_name = body.branch_name.strip()
    await db.commit()
    await db.refresh(d)
    await db.refresh(user)

    from ...services.finance_service import get_driver_payout_stats
    stats = await get_driver_payout_stats(db, d.id)
    from ...models import PeakHourSetting
    peaks_q = await db.execute(select(PeakHourSetting).order_by(PeakHourSetting.display_order, PeakHourSetting.id))
    peaks = peaks_q.scalars().all()
    return _to_response(user, d, paid_payouts=stats["paid"], pending_payout=stats["pending"], peaks=peaks)


class FemalePassengersOnlyRequest(BaseModel):
    enabled: bool


@router.post("/female-passengers-only", response_model=DriverProfileResponse)
async def set_female_passengers_only(
    body: FemalePassengersOnlyRequest,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_role("driver")),
):
    d = await _get_driver(db, user)
    if body.enabled and (user.gender != FEMALE or not is_lady_driver_service(d.vehicle_type)):
        raise HTTPException(status_code=400, detail=FEMALE_PASSENGERS_SCOOTER_ONLY)
    d.female_passengers_only = body.enabled
    await db.commit()
    await db.refresh(d)
    await db.refresh(user)

    from ...services.finance_service import get_driver_payout_stats
    stats = await get_driver_payout_stats(db, d.id)
    from ...models import PeakHourSetting
    peaks_q = await db.execute(select(PeakHourSetting).order_by(PeakHourSetting.display_order, PeakHourSetting.id))
    peaks = peaks_q.scalars().all()
    return _to_response(user, d, paid_payouts=stats["paid"], pending_payout=stats["pending"], peaks=peaks)


@router.get("/notifications")
async def list_driver_notifications(
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_role("driver")),
):
    q = await db.execute(
        select(Notification)
        .where(
            Notification.user_id == user.id,
            or_(Notification.type.is_(None), Notification.type != "broadcast_sms"),
        )
        .order_by(Notification.id.desc())
        .limit(100)
    )
    rows = q.scalars().all()
    return [
        {
            "id": n.id,
            "title": n.title,
            "body": n.body,
            "type": n.type,
            "data": n.data,
            "is_read": n.is_read,
            "created_at": n.created_at.isoformat() if n.created_at else None,
        }
        for n in rows
    ]


@router.post("/notifications/{nid}/read")
async def mark_driver_notification_read(
    nid: int,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_role("driver")),
):
    q = await db.execute(
        select(Notification).where(Notification.id == nid, Notification.user_id == user.id)
    )
    n = q.scalars().first()
    if not n:
        raise HTTPException(status_code=404, detail="Notification not found")
    n.is_read = True
    await db.commit()
    return {"status": "ok"}


@router.post("/notifications/read-all")
async def mark_all_driver_notifications_read(
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_role("driver")),
):
    from sqlalchemy import update
    await db.execute(
        update(Notification)
        .where(
            Notification.user_id == user.id,
            Notification.is_read == False,
            or_(Notification.type.is_(None), Notification.type != "broadcast_sms"),
        )
        .values(is_read=True)
    )
    await db.commit()
    return {"status": "ok"}


# ---------- Multi-Vehicle Management APIs ----------

def _vehicle_to_dict(v: DriverVehicle) -> dict:
    return {
        "id": v.id,
        "driver_id": v.driver_id,
        "vehicle_type": v.vehicle_type,
        "vehicle_number": v.vehicle_number,
        "vehicle_model": v.vehicle_model,
        "vehicle_color": v.vehicle_color,
        "vehicle_year": v.vehicle_year,
        "vehicle_photo_url": v.vehicle_photo_url,
        "registration_doc_url": v.registration_doc_url,
        "insurance_doc_url": v.insurance_doc_url,
        "revenue_license_doc_url": v.revenue_license_doc_url,
        "is_approved": bool(v.is_approved),
        "is_active": bool(v.is_active),
        "rejection_reason": v.rejection_reason,
        "approved_at": v.approved_at.isoformat() if v.approved_at else None,
        "created_at": v.created_at.isoformat() if v.created_at else None,
    }


@router.get("/vehicles")
async def get_driver_vehicles(
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_role("driver")),
):
    """List all vehicles registered under the authenticated driver."""
    d = await _get_driver(db, user)
    stmt = select(DriverVehicle).where(DriverVehicle.driver_id == d.id).order_by(DriverVehicle.created_at.asc())
    res = await db.execute(stmt)
    vehicles = res.scalars().all()

    # Legacy fallback: if driver has vehicle details but no driver_vehicles row yet, auto-create it
    if not vehicles and (d.vehicle_number or d.vehicle_type):
        v_num = (d.vehicle_number or "").strip().upper() or "PENDING"
        v_type = (d.vehicle_type or "bike").strip().lower() or "bike"
        new_v = DriverVehicle(
            driver_id=d.id,
            vehicle_type=v_type,
            vehicle_number=v_num,
            vehicle_model=d.vehicle_model,
            vehicle_color=d.vehicle_color,
            vehicle_year=d.vehicle_year,
            vehicle_photo_url=d.vehicle_photo_url,
            is_approved=bool(d.is_approved),
            is_active=True,
            approved_at=d.approved_at,
        )
        db.add(new_v)
        await db.commit()
        await db.refresh(new_v)
        vehicles = [new_v]

    return [_vehicle_to_dict(v) for v in vehicles]


@router.post("/vehicles")
async def add_driver_vehicle(
    body: DriverVehicleCreate,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_role("driver")),
):
    """Driver adds a new vehicle (e.g. Tuk-Tuk or Bike) to their profile for admin review."""
    vt = body.vehicle_type.lower().strip()
    if not await _is_valid_vehicle_type(db, vt):
        raise HTTPException(
            status_code=400,
            detail="Invalid vehicle_type",
        )

    v_num = body.vehicle_number.strip().upper()
    if not v_num:
        raise HTTPException(status_code=400, detail="vehicle_number is required")

    d = await _get_driver(db, user)

    import re
    norm_v_num = re.sub(r'[^A-Z0-9]', '', v_num)

    # Check if driver already registered this exact plate (normalized)
    all_my_veh = list((await db.execute(select(DriverVehicle).where(DriverVehicle.driver_id == d.id))).scalars().all())
    for my_v in all_my_veh:
        if re.sub(r'[^A-Z0-9]', '', (my_v.vehicle_number or '').upper()) == norm_v_num:
            raise HTTPException(
                status_code=409,
                detail=f"You have already added vehicle '{v_num}' to your profile",
            )

    # Plate collision check across other drivers
    other_vehs = (await db.execute(
        select(DriverVehicle).where(DriverVehicle.driver_id != d.id)
    )).scalars().all()
    for ov in other_vehs:
        if re.sub(r'[^A-Z0-9]', '', (ov.vehicle_number or '').upper()) == norm_v_num:
            raise HTTPException(
                status_code=409,
                detail=f"Vehicle number '{v_num}' is already registered to another driver",
            )

    is_first = len(all_my_veh) == 0

    new_vehicle = DriverVehicle(
        driver_id=d.id,
        vehicle_type=vt,
        vehicle_number=v_num,
        vehicle_model=body.vehicle_model.strip() if body.vehicle_model else None,
        vehicle_color=body.vehicle_color.strip() if body.vehicle_color else None,
        vehicle_year=body.vehicle_year,
        vehicle_photo_url=body.vehicle_photo_url,
        registration_doc_url=body.registration_doc_url,
        insurance_doc_url=body.insurance_doc_url,
        revenue_license_doc_url=body.revenue_license_doc_url,
        is_approved=False,
        is_active=is_first,
    )
    db.add(new_vehicle)
    await db.commit()
    await db.refresh(new_vehicle)
    return _vehicle_to_dict(new_vehicle)


@router.post("/vehicles/{vehicle_id}/select")
async def select_active_vehicle(
    vehicle_id: int,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_role("driver")),
):
    """Switch active vehicle. Only allowed when driver is not currently on an active trip."""
    d = await _get_driver(db, user)

    # Ensure no active rides
    active_b = await db.execute(
        select(Booking).where(
            Booking.driver_id == d.id,
            Booking.status.in_([BookingStatus.ACCEPTED, BookingStatus.ARRIVED, BookingStatus.STARTED]),
        )
    )
    if active_b.scalars().first():
        raise HTTPException(status_code=400, detail="Cannot switch vehicle while on an active trip")

    v_q = await db.execute(
        select(DriverVehicle).where(
            DriverVehicle.id == vehicle_id,
            DriverVehicle.driver_id == d.id,
        )
    )
    v = v_q.scalars().first()
    if not v:
        raise HTTPException(status_code=404, detail="Vehicle not found on your profile")

    if not v.is_approved:
        raise HTTPException(
            status_code=400,
            detail="This vehicle is pending admin approval and cannot be activated yet",
        )

    # Set all other vehicles to inactive, this one to active
    all_veh_q = await db.execute(
        select(DriverVehicle).where(DriverVehicle.driver_id == d.id)
    )
    for other_v in all_veh_q.scalars().all():
        other_v.is_active = (other_v.id == v.id)

    # Sync to Driver table for backward-compatible dispatch & tracking
    d.vehicle_type = v.vehicle_type
    d.vehicle_number = v.vehicle_number
    if v.vehicle_model:
        d.vehicle_model = v.vehicle_model
    if v.vehicle_color:
        d.vehicle_color = v.vehicle_color
    if v.vehicle_year:
        d.vehicle_year = v.vehicle_year
    if v.vehicle_photo_url:
        d.vehicle_photo_url = v.vehicle_photo_url

    await db.commit()
    await db.refresh(v)
    await db.refresh(d)
    return {
        "status": "success",
        "message": f"Active vehicle switched to {v.vehicle_type.upper()} ({v.vehicle_number})",
        "active_vehicle": _vehicle_to_dict(v),
    }


@router.post("/vehicles/{vehicle_id}/documents")
async def upload_vehicle_document(
    vehicle_id: int,
    doc_type: str = Form(..., description="registration | insurance | revenue_license | vehicle_photo"),
    document: UploadFile = File(...),
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_role("driver")),
):
    """Upload a vehicle-specific document (CR book, insurance, revenue license, or photo)."""
    d = await _get_driver(db, user)
    v_q = await db.execute(
        select(DriverVehicle).where(
            DriverVehicle.id == vehicle_id,
            DriverVehicle.driver_id == d.id,
        )
    )
    v = v_q.scalars().first()
    if not v:
        raise HTTPException(status_code=404, detail="Vehicle not found on your profile")

    kind = doc_type.strip().lower()
    valid_kinds = {"registration", "insurance", "revenue_license", "vehicle_photo"}
    if kind not in valid_kinds:
        raise HTTPException(status_code=400, detail=f"doc_type must be one of {sorted(valid_kinds)}")

    url = await _save_doc(document, f"vehicle_{v.id}_{kind}")

    if kind == "registration":
        v.registration_doc_url = url
    elif kind == "insurance":
        v.insurance_doc_url = url
    elif kind == "revenue_license":
        v.revenue_license_doc_url = url
    elif kind == "vehicle_photo":
        v.vehicle_photo_url = url

    # If updating docs, require re-approval
    v.is_approved = False
    await db.commit()
    await db.refresh(v)
    return {
        "status": "success",
        "doc_type": kind,
        "url": url,
        "vehicle": _vehicle_to_dict(v),
    }


@router.delete("/vehicles/{vehicle_id}")
async def delete_driver_vehicle(
    vehicle_id: int,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_role("driver")),
):
    """Delete an unapproved or inactive secondary vehicle."""
    d = await _get_driver(db, user)

    v_q = await db.execute(
        select(DriverVehicle).where(
            DriverVehicle.id == vehicle_id,
            DriverVehicle.driver_id == d.id,
        )
    )
    v = v_q.scalars().first()
    if not v:
        raise HTTPException(status_code=404, detail="Vehicle not found")

    if v.is_active:
        raise HTTPException(
            status_code=400,
            detail="Cannot delete your currently active vehicle. Switch to another vehicle first.",
        )

    await db.delete(v)
    await db.commit()
    return {"status": "success", "message": "Vehicle removed successfully"}







# ── Outstanding ride offer ──────────────────────────────────────────────────
#
# A ride request otherwise exists only as a transient WebSocket event or a
# notification tap. If the app was asleep when the request came in and the
# tap didn't route (or the driver just opened the app from the home screen),
# there was no way to see the offer at all. Dispatch already records one
# Notification row per driver per offer, so the app can ask for its current
# one whenever it opens or resumes — the way Uber's driver app does.

_REQUEST_NOTIFICATION_TYPES = ("ride_request", "flash_request", "rental_request", "courier_request", "next_ride_request")
_OFFER_WINDOW_SECONDS = 120   # matches the search auto-cancel window
_OFFER_ACCEPT_SECONDS = 30    # matches expires_in_seconds at dispatch


@router.get("/pending-request")
async def get_pending_request(
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_role("driver")),
):
    """The driver's most recent still-open ride offer, in the same shape as the
    `new_ride_request` WebSocket payload, or null."""
    from sqlalchemy.orm import selectinload
    from ...models import BookingDispatchLog, Customer
    from ...services.matching_service import strictly_busy_driver_ids

    driver = await _get_driver(db, user)
    if driver.id in await strictly_busy_driver_ids(db):
        return None

    now = datetime.now(timezone.utc)
    since = now - timedelta(seconds=_OFFER_WINDOW_SECONDS)
    nq = await db.execute(
        select(Notification)
        .where(
            Notification.user_id == user.id,
            Notification.type.in_(_REQUEST_NOTIFICATION_TYPES),
            Notification.created_at >= since,
        )
        .order_by(Notification.created_at.desc())
        .limit(5)
    )
    for n in nq.scalars().all():
        n_data = json.loads(n.data or "{}")
        try:
            booking_id = int(n_data.get("booking_id"))
        except (TypeError, ValueError):
            continue

        dl_q = await db.execute(
            select(BookingDispatchLog.status).where(
                BookingDispatchLog.booking_id == booking_id,
                BookingDispatchLog.driver_id == driver.id,
            )
        )
        dl_statuses = set(dl_q.scalars().all())
        if any(
            s in ("declined", "accepted", "missed", "timed_out", "disqualified")
            for s in dl_statuses
        ):
            continue

        bq = await db.execute(
            select(Booking)
            .options(selectinload(Booking.stops), selectinload(Booking.customer).selectinload(Customer.user))
            .where(Booking.id == booking_id)
        )
        b = bq.scalars().first()
        if not b or b.status != BookingStatus.SEARCHING:
            continue

        offered_at = n.created_at if n.created_at.tzinfo else n.created_at.replace(tzinfo=timezone.utc)
        elapsed = (now - offered_at).total_seconds()
        # A driver opening the app late still gets a usable countdown rather
        # than a sheet that dismisses itself the instant it appears.
        remaining = max(10, int(_OFFER_ACCEPT_SECONDS - elapsed))

        cu = b.customer.user if b.customer else None
        is_b2b = (n.type == "next_ride_request") or bool(n_data.get("is_back_to_back"))
        return {
            "booking_id": b.id,
            "booking_ref": b.booking_ref,
            "pickup_address": b.pickup_address,
            "pickup_lat": float(b.pickup_lat),
            "pickup_lng": float(b.pickup_lng),
            "drop_address": b.drop_address,
            "drop_lat": float(b.drop_lat),
            "drop_lng": float(b.drop_lng),
            "distance_km": float(b.distance_km or 0),
            "duration_min": b.duration_min,
            "service_type": b.service_type,
            "trip_type": b.trip_type or "one_way",
            "fare": float(b.final_amount or 0),
            "driver_earnings": float(b.driver_earnings or 0),
            "payment_method": b.payment_method,
            "customer_name": cu.full_name if cu else "Customer",
            "customer_phone": cu.phone_number if cu else "",
            "expires_in_seconds": remaining,
            "is_flash": bool(b.is_flash),
            "lady_driver_requested": bool(b.lady_driver_requested),
            "parcel_type": b.parcel_type,
            "parcel_weight_kg": float(b.parcel_weight_kg) if b.parcel_weight_kg else None,
            "receiver_name": b.receiver_name,
            "receiver_phone": b.receiver_phone,
            "parcel_instructions": b.parcel_instructions,
            "is_rental": bool(b.is_rental),
            "rental_hours": b.rental_hours,
            "is_courier": bool(b.is_courier),
            "courier_eta_days": b.courier_eta_days,
            "is_back_to_back": is_b2b,
            "stop_count": b.stop_count or 0,
            "stops": [
                {"order_index": s.order_index, "lat": float(s.lat), "lng": float(s.lng), "address": s.address or ""}
                for s in (b.stops or [])
            ],
        }
    return None
