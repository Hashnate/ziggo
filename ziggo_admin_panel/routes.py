"""Server-rendered admin panel with real DB queries + simple session auth."""
import asyncio
import logging
import time
from datetime import datetime, timezone, timedelta
from typing import Optional
import os
import re
import urllib.parse
from decimal import Decimal, InvalidOperation

from fastapi import APIRouter, Request, Form, Depends, HTTPException, UploadFile, File
from fastapi.responses import HTMLResponse, RedirectResponse, JSONResponse, StreamingResponse
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel
from itsdangerous import URLSafeSerializer, BadSignature
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select, func, desc, or_, and_
from sqlalchemy.orm import selectinload

logger = logging.getLogger(__name__)

from app.config import settings
from app.database import get_db
from app.services import customer_map_service, maps_service, route_service
from app.services.driver_status import (
    is_suspended,
    is_waiting_review,
    suspended_clause,
    waiting_review_clause,
)
from app.services.gender_service import (
    apply_nic_gender,
    female_passengers_only,
    gender_from_nic,
    gender_label,
    set_admin_gender,
)
from app.models import (
    User,
    UserRole,
    Customer,
    Driver,
    DriverStatus,
    Booking,
    BookingStatus,
)
from sqlalchemy import Column, Integer, String, Boolean, DateTime, ForeignKey
from app.models.user import Base

try:
    from app.models.user import DriverVehicle
except ImportError:
    try:
        from app.models import DriverVehicle
    except ImportError:
        DriverVehicle = None

if DriverVehicle is None:
    class DriverVehicle(Base):
        __tablename__ = "driver_vehicles"
        __table_args__ = {'extend_existing': True}

        id = Column(Integer, primary_key=True, index=True)
        driver_id = Column(Integer, ForeignKey("drivers.id", ondelete="CASCADE"), index=True, nullable=False)
        vehicle_type = Column(String(20), nullable=False)  # bike, tuk, car, van, truck
        vehicle_number = Column(String(20), index=True, nullable=False)
        vehicle_model = Column(String(100), nullable=True)
        vehicle_color = Column(String(50), nullable=True)
        vehicle_year = Column(Integer, nullable=True)
        vehicle_photo_url = Column(String(255), nullable=True)
        registration_doc_url = Column(String(255), nullable=True)
        insurance_doc_url = Column(String(255), nullable=True)
        revenue_license_doc_url = Column(String(255), nullable=True)
        is_approved = Column(Boolean, default=False, nullable=False)
        is_active = Column(Boolean, default=False, nullable=False)
        rejection_reason = Column(String(255), nullable=True)
        approved_at = Column(DateTime(timezone=True), nullable=True)
        created_at = Column(DateTime(timezone=True), server_default=func.now())

        driver = relationship("Driver", back_populates="vehicles")

        @property
        def user(self):
            return self.driver.user if self.driver else None

router = APIRouter()

current_dir = os.path.dirname(os.path.abspath(__file__))
templates = Jinja2Templates(directory=os.path.join(current_dir, "templates"))

COLOMBO_TZ = timezone(timedelta(hours=5, minutes=30))


def to_colombo_dt(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    if not isinstance(dt, datetime):
        return dt
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(COLOMBO_TZ)


def format_colombo_dt(dt: datetime | None, fmt: str = "%Y-%m-%d %H:%M") -> str:
    if not dt:
        return ""
    c_dt = to_colombo_dt(dt)
    if isinstance(c_dt, datetime):
        return c_dt.strftime(fmt)
    if hasattr(dt, "strftime"):
        return dt.strftime(fmt)
    return str(dt)


def colombo_today_utc_bounds() -> tuple[datetime, datetime]:
    """Return (start_utc, end_utc) for the current calendar day in Asia/Colombo."""
    today_lk_date = datetime.now(COLOMBO_TZ).date()
    start_utc = datetime.combine(today_lk_date, datetime.min.time(), tzinfo=COLOMBO_TZ).astimezone(timezone.utc)
    return start_utc, start_utc + timedelta(days=1)


def format_number(value, decimals: Optional[int] = None):
    """Comma every three digits: 200000 -> "200,000". Without `decimals` a number keeps
    the decimals it has (Decimal("1500.00") -> "1,500.00", 3 -> "3"). None counts as 0;
    anything that isn't a number is shown unchanged."""
    if value is None or value == "":
        value = 0
    if isinstance(value, str):
        try:
            value = Decimal(value)
        except InvalidOperation:
            return value
    if isinstance(value, bool) or not isinstance(value, (int, float, Decimal)):
        return value
    if decimals is None:
        if isinstance(value, Decimal):
            decimals = max(0, -value.as_tuple().exponent) if value.is_finite() else 0
        elif isinstance(value, float):
            decimals = 0 if value.is_integer() else 2
        else:
            decimals = 0
    return f"{value:,.{decimals}f}"


templates.env.filters["colombo_dt"] = format_colombo_dt
templates.env.filters["num"] = format_number
templates.env.filters["to_colombo"] = to_colombo_dt
templates.env.globals["gender_from_nic"] = gender_from_nic
templates.env.globals["is_suspended"] = is_suspended
templates.env.globals["is_waiting_review"] = is_waiting_review

UPLOAD_DIR = os.path.join(current_dir, "static", "uploads", "drivers")
CATEGORY_UPLOAD_DIR = os.path.join(current_dir, "static", "uploads", "categories")
VEHICLE_UPLOAD_DIR = os.path.join(current_dir, "static", "uploads", "vehicles")
BRANDING_UPLOAD_DIR = os.path.join(current_dir, "static", "uploads", "branding")
RESTAURANT_UPLOAD_DIR = os.path.join(current_dir, "static", "uploads", "restaurants")
PRODUCT_UPLOAD_DIR = os.path.join(current_dir, "static", "uploads", "items")
JOB_UPLOAD_DIR = os.path.join(current_dir, "static", "uploads", "jobs")
MENU_ITEM_UPLOAD_DIR = os.path.join(current_dir, "static", "uploads", "menu_items")

for _d in (UPLOAD_DIR, CATEGORY_UPLOAD_DIR, VEHICLE_UPLOAD_DIR, BRANDING_UPLOAD_DIR, RESTAURANT_UPLOAD_DIR, PRODUCT_UPLOAD_DIR, JOB_UPLOAD_DIR, MENU_ITEM_UPLOAD_DIR):
    try:
        os.makedirs(_d, exist_ok=True)
    except OSError:
        pass
ALLOWED_PHOTO_EXTS = {".jpg", ".jpeg", ".png", ".webp", ".avif"}
MAX_PHOTO_BYTES = 5 * 1024 * 1024  # 5 MB


async def _save_job_poster_image(photo: UploadFile | None) -> str | None:
    if photo is None or not photo.filename:
        return None
    ext = os.path.splitext(photo.filename)[1].lower()
    if ext not in ALLOWED_PHOTO_EXTS:
        raise HTTPException(status_code=400, detail="Poster image must be JPG, PNG, WEBP, or AVIF")
    data = await photo.read()
    if len(data) == 0:
        return None
    if len(data) > MAX_PHOTO_BYTES:
        raise HTTPException(status_code=400, detail="Poster image must be under 5 MB")
    from app.utils.image import process_image_upload
    data = process_image_upload(data, is_profile=False)
    import secrets
    fname = f"{secrets.token_hex(8)}{ext}"
    fpath = os.path.join(JOB_UPLOAD_DIR, fname)
    with open(fpath, "wb") as f:
        f.write(data)
    return f"/static/uploads/jobs/{fname}"


async def _save_restaurant_image(photo: UploadFile | None) -> str | None:
    if photo is None or not photo.filename:
        return None
    ext = os.path.splitext(photo.filename)[1].lower()
    if ext not in ALLOWED_PHOTO_EXTS:
        raise HTTPException(status_code=400, detail="Image must be JPG, PNG, WEBP, or AVIF")
    data = await photo.read()
    if len(data) == 0:
        return None
    if len(data) > MAX_PHOTO_BYTES:
        raise HTTPException(status_code=400, detail="Image must be under 5 MB")
    from app.utils.image import process_image_upload
    data = process_image_upload(data, is_profile=False)
    import secrets
    fname = f"{secrets.token_hex(8)}{ext}"
    fpath = os.path.join(RESTAURANT_UPLOAD_DIR, fname)
    with open(fpath, "wb") as f:
        f.write(data)
    return f"/static/uploads/restaurants/{fname}"


async def _save_menu_item_image(photo: UploadFile | None) -> str | None:
    if photo is None or not photo.filename:
        return None
    ext = os.path.splitext(photo.filename)[1].lower()
    if ext not in ALLOWED_PHOTO_EXTS:
        raise HTTPException(status_code=400, detail="Image must be JPG, PNG, WEBP, or AVIF")
    data = await photo.read()
    if len(data) == 0:
        return None
    if len(data) > MAX_PHOTO_BYTES:
        raise HTTPException(status_code=400, detail="Image must be under 5 MB")
    from app.utils.image import process_image_upload
    data = process_image_upload(data, is_profile=False)
    import secrets
    fname = f"{secrets.token_hex(8)}{ext}"
    fpath = os.path.join(MENU_ITEM_UPLOAD_DIR, fname)
    with open(fpath, "wb") as f:
        f.write(data)
    return f"/static/uploads/menu_items/{fname}"


async def _save_product_image(photo: UploadFile | None) -> str | None:
    if photo is None or not photo.filename:
        return None
    ext = os.path.splitext(photo.filename)[1].lower()
    if ext not in ALLOWED_PHOTO_EXTS:
        raise HTTPException(status_code=400, detail="Image must be JPG, PNG, WEBP, or AVIF")
    data = await photo.read()
    if len(data) == 0:
        return None
    if len(data) > MAX_PHOTO_BYTES:
        raise HTTPException(status_code=400, detail="Image must be under 5 MB")
    from app.utils.image import process_image_upload
    data = process_image_upload(data, is_profile=False)
    import secrets
    fname = f"{secrets.token_hex(8)}{ext}"
    fpath = os.path.join(PRODUCT_UPLOAD_DIR, fname)
    with open(fpath, "wb") as f:
        f.write(data)
    return f"/static/uploads/items/{fname}"



DOC_UPLOAD_DIR = os.path.join(current_dir, "static", "uploads", "driver_docs")
try:
    os.makedirs(DOC_UPLOAD_DIR, exist_ok=True)
except OSError:
    pass
ALLOWED_DOC_EXTS = {".jpg", ".jpeg", ".png", ".webp", ".pdf", ".avif"}
MAX_DOC_BYTES = 8 * 1024 * 1024  # 8 MB


async def _save_uploaded_photo(photo: UploadFile | None) -> str | None:
    """Save an uploaded driver photo and return its public URL path.

    Returns None if no file was uploaded. Raises HTTPException for invalid type

    or oversize files so the admin sees a clear error.
    """
    if photo is None or not photo.filename:
        return None
    ext = os.path.splitext(photo.filename)[1].lower()
    if ext not in ALLOWED_PHOTO_EXTS:
        raise HTTPException(status_code=400, detail="Image must be JPG, PNG, WEBP, or AVIF")
    data = await photo.read()
    if len(data) == 0:
        return None
    if len(data) > MAX_PHOTO_BYTES:
        raise HTTPException(status_code=400, detail="Image must be under 5 MB")
    from app.utils.image import process_image_upload
    data = process_image_upload(data, is_profile=True)
    import secrets
    fname = f"{secrets.token_hex(8)}{ext}"
    fpath = os.path.join(UPLOAD_DIR, fname)
    with open(fpath, "wb") as f:
        f.write(data)
    return f"/static/uploads/drivers/{fname}"


async def _save_uploaded_doc(doc: UploadFile | None, doc_type: str) -> str | None:
    if doc is None or not doc.filename:
        return None
    ext = os.path.splitext(doc.filename)[1].lower()
    if ext not in ALLOWED_DOC_EXTS:
        raise HTTPException(status_code=400, detail="Document must be JPG, PNG, WEBP, PDF, or AVIF")
    data = await doc.read()
    if len(data) == 0:
        return None
    if len(data) > MAX_DOC_BYTES:
        raise HTTPException(status_code=400, detail="Document must be under 25 MB")
    import secrets
    fname = f"{doc_type}_{secrets.token_hex(8)}{ext}"
    fpath = os.path.join(DOC_UPLOAD_DIR, fname)
    with open(fpath, "wb") as f:
        f.write(data)
    return f"/static/uploads/driver_docs/{fname}"


async def _save_vendor_doc(doc: UploadFile | None, doc_type: str) -> str | None:
    if doc is None or not doc.filename:
        return None
    ext = os.path.splitext(doc.filename)[1].lower()
    if ext not in ALLOWED_DOC_EXTS:
        raise HTTPException(status_code=400, detail="Document must be JPG, PNG, WEBP, PDF, or AVIF")
    data = await doc.read()
    if len(data) == 0:
        return None
    if len(data) > MAX_DOC_BYTES:
        raise HTTPException(status_code=400, detail="Document must be under 8 MB")
    import secrets
    fname = f"{doc_type}_{secrets.token_hex(8)}{ext}"
    vendor_docs_dir = os.path.join(current_dir, "static", "uploads", "vendor_docs")
    os.makedirs(vendor_docs_dir, exist_ok=True)
    fpath = os.path.join(vendor_docs_dir, fname)
    with open(fpath, "wb") as f:
        f.write(data)
    return f"/static/uploads/vendor_docs/{fname}"


async def _save_category_image(photo: UploadFile | None) -> str | None:
    if photo is None or not photo.filename:
        return None
    ext = os.path.splitext(photo.filename)[1].lower()
    if ext not in ALLOWED_PHOTO_EXTS:
        raise HTTPException(status_code=400, detail="Image must be JPG, PNG, WEBP, or AVIF")
    data = await photo.read()
    if len(data) == 0:
        return None
    if len(data) > MAX_PHOTO_BYTES:
        raise HTTPException(status_code=400, detail="Image must be under 5 MB")
    from app.utils.image import process_image_upload
    data = process_image_upload(data, is_profile=False)
    import secrets
    fname = f"{secrets.token_hex(8)}{ext}"
    fpath = os.path.join(CATEGORY_UPLOAD_DIR, fname)
    with open(fpath, "wb") as f:
        f.write(data)
    return f"/static/uploads/categories/{fname}"


async def _save_vehicle_photo(photo: UploadFile | None) -> str | None:
    if photo is None or not photo.filename:
        return None
    ext = os.path.splitext(photo.filename)[1].lower()
    if ext not in ALLOWED_PHOTO_EXTS:
        raise HTTPException(status_code=400, detail="Photo must be JPG, PNG, WEBP, or AVIF")
    data = await photo.read()
    if len(data) == 0:
        return None
    if len(data) > MAX_PHOTO_BYTES:
        raise HTTPException(status_code=400, detail="Photo must be under 5 MB")
    from app.utils.image import process_image_upload
    data = process_image_upload(data, is_profile=False)
    import secrets
    fname = f"{secrets.token_hex(8)}{ext}"
    fpath = os.path.join(VEHICLE_UPLOAD_DIR, fname)
    with open(fpath, "wb") as f:
        f.write(data)
    return f"/static/uploads/vehicles/{fname}"


# Favicons are allowed to be .ico in addition to the usual image types.
ALLOWED_BRANDING_EXTS = ALLOWED_PHOTO_EXTS | {".ico", ".svg"}


async def _save_branding_asset(asset: UploadFile | None, label: str) -> str | None:
    if asset is None or not asset.filename:
        return None
    ext = os.path.splitext(asset.filename)[1].lower()
    if ext not in ALLOWED_BRANDING_EXTS:
        raise HTTPException(
            status_code=400, detail=f"{label} must be JPG, PNG, WEBP, AVIF, SVG or ICO"
        )
    data = await asset.read()
    if len(data) == 0:
        return None
    if len(data) > MAX_PHOTO_BYTES:
        raise HTTPException(status_code=400, detail=f"{label} must be under 5 MB")
    if ext not in {".svg", ".ico"}:
        from app.utils.image import process_image_upload
        data = process_image_upload(data, is_profile=False)
    import secrets
    fname = f"{secrets.token_hex(8)}{ext}"
    fpath = os.path.join(BRANDING_UPLOAD_DIR, fname)
    with open(fpath, "wb") as f:
        f.write(data)
    return f"/static/uploads/branding/{fname}"

SESSION_COOKIE = "ziggo_admin"
_serializer = URLSafeSerializer(settings.SECRET_KEY, salt="ziggo-admin")


def _make_session(user_id: int) -> str:
    return _serializer.dumps({"uid": user_id})


def _read_session(token: str):
    try:
        data = _serializer.loads(token)
        return int(data.get("uid"))
    except (BadSignature, ValueError, TypeError):
        return None


class _AdminRedirect(Exception):
    """Raised by current_admin when the session is missing/invalid.

    Caught by an exception handler that returns a real 303 RedirectResponse.
    """


class _AdminForbidden(Exception):
    """Raised by role checks when the authenticated admin lacks permissions."""


async def current_admin(request: Request, db: AsyncSession = Depends(get_db)) -> User:
    token = request.cookies.get(SESSION_COOKIE)
    if not token:
        raise _AdminRedirect()
    uid = _read_session(token)
    if not uid:
        raise _AdminRedirect()
    q = await db.execute(select(User).where(User.id == uid, User.role == UserRole.ADMIN))
    admin = q.scalars().first()
    if not admin:
        raise _AdminRedirect()
    request.state.admin = admin
    return admin


async def require_superadmin(request: Request, admin: User = Depends(current_admin)) -> User:
    if (admin.admin_role or "admin") != "superadmin":
        raise _AdminForbidden()
    return admin


async def require_superadmin_or_admin(request: Request, admin: User = Depends(current_admin)) -> User:
    if (admin.admin_role or "admin") not in ("superadmin", "admin"):
        raise _AdminForbidden()
    return admin


def can_see_business_totals(admin: Optional[User]) -> bool:
    """Totals such as all bookings, completed, cancelled and revenue are for
    super admins and admins only. Data entry staff work with single records and
    never see them, the same rule as the Dashboard and the Finance menu."""
    return admin is not None and (admin.admin_role or "admin") in ("superadmin", "admin")


# ---------- Auth ----------
_FAILED_LOGIN_ATTEMPTS: dict[str, tuple[int, float]] = {}
_LOCKOUT_DURATION_SECONDS = 900  # 15 minutes lockout duration


@router.get("/login", response_class=HTMLResponse)
async def admin_login_get(request: Request):
    return templates.TemplateResponse(request, "login.html", {"request": request, "error": None})


@router.post("/login")
async def admin_login_post(
    request: Request,
    phone_number: str = Form(...),
    password: str = Form(...),
    db: AsyncSession = Depends(get_db),
):
    """Dev login: phone + 'admin123'. Seed script creates admin@0700000000 by default."""
    s = await _get_or_create_settings(db)
    max_attempts = s.max_login_attempts or 5
    now = time.time()
    entry = _FAILED_LOGIN_ATTEMPTS.get(phone_number)
    if entry:
        attempts, last_attempt = entry
        if now - last_attempt > _LOCKOUT_DURATION_SECONDS:
            attempts = 0
            _FAILED_LOGIN_ATTEMPTS.pop(phone_number, None)
    else:
        attempts, last_attempt = 0, now

    if attempts >= max_attempts:
        minutes_left = max(1, int((_LOCKOUT_DURATION_SECONDS - (now - last_attempt)) // 60) + 1)
        return templates.TemplateResponse(
            request, "login.html",
            {"request": request, "error": f"Account locked due to too many failed attempts. Try again in {minutes_left} minute(s) or reset password below.", "phone_number": phone_number},
            status_code=403,
        )

    q = await db.execute(
        select(User).where(User.phone_number == phone_number, User.role == UserRole.ADMIN)
    )
    user = q.scalars().first()
    expected = user.password if (user and user.password) else "admin123"
    if not user or password != expected:
        _FAILED_LOGIN_ATTEMPTS[phone_number] = (attempts + 1, now)
        return templates.TemplateResponse(
            request, "login.html",
            {"request": request, "error": "Invalid credentials", "phone_number": phone_number},
            status_code=401,
        )
    
    _FAILED_LOGIN_ATTEMPTS.pop(phone_number, None)
    resp = RedirectResponse(url="/admin/dashboard", status_code=303)
    timeout_mins = s.session_timeout_minutes or 30
    resp.set_cookie(SESSION_COOKIE, _make_session(user.id), httponly=True, max_age=60 * timeout_mins)
    return resp


@router.get("/logout")
async def admin_logout():
    resp = RedirectResponse(url="/admin/login", status_code=303)
    resp.delete_cookie(SESSION_COOKIE)
    return resp


@router.post("/forgot-password/send-otp")
async def admin_forgot_password_send_otp(
    phone_number: str = Form(...),
    db: AsyncSession = Depends(get_db),
):
    from app.services.auth_service import create_and_send_otp
    q = await db.execute(
        select(User).where(User.phone_number == phone_number, User.role == UserRole.ADMIN)
    )
    user = q.scalars().first()
    if not user:
        return {"ok": False, "detail": "Admin phone number not found"}
    
    code = await create_and_send_otp(db, phone_number)
    return {
        "ok": True,
        "message": "OTP sent successfully",
        "dev_otp": code if settings.DEV_MODE else None,
    }


@router.post("/forgot-password/reset")
async def admin_forgot_password_reset(
    phone_number: str = Form(...),
    otp: str = Form(...),
    new_password: str = Form(...),
    db: AsyncSession = Depends(get_db),
):
    from app.services.auth_service import verify_otp_code
    s = await _get_or_create_settings(db)
    min_len = s.min_password_length or 6
    if len(new_password) < min_len:
        return {"ok": False, "detail": f"Password must be at least {min_len} characters long"}

    q = await db.execute(
        select(User).where(User.phone_number == phone_number, User.role == UserRole.ADMIN)
    )
    user = q.scalars().first()
    if not user:
        return {"ok": False, "detail": "Admin phone number not found"}
    
    ok = await verify_otp_code(db, phone_number, otp)
    if not ok:
        return {"ok": False, "detail": "Invalid or expired OTP"}
    
    user.password = new_password
    await db.commit()
    _FAILED_LOGIN_ATTEMPTS.pop(phone_number, None)
    return {"ok": True, "message": "Password reset successful"}


# ---------- Pages ----------
@router.get("/dashboard", response_class=HTMLResponse)
async def admin_dashboard(
    request: Request,
    days: int = 7,
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(current_admin),
):
    from app.models import FareSetting, FoodOrder, FoodOrderStatus, MarketOrder, MarketOrderStatus, PromoCode, WalletTransaction
    from .dashboard_summary import build_summary

    if days not in (7, 30):
        days = 7
    show_totals = can_see_business_totals(admin)
    summary = await build_summary(db, days, show_totals)

    revenue = None
    if show_totals:
        # All-time sales across every service (rides and parcels, food, Mart, Gold).
        _rev_rides = (await db.execute(select(func.coalesce(func.sum(Booking.final_amount), 0)).where(Booking.status == BookingStatus.COMPLETED))).scalar() or 0
        if float(_rev_rides) == 0:
            all_drivers_earnings = (await db.execute(select(func.coalesce(func.sum(Driver.total_earnings), 0)))).scalar() or 0
            if float(all_drivers_earnings) > 0:
                # 25% commission is added, so total ride gmv is 1.25 * all_drivers_earnings
                _rev_rides = float(all_drivers_earnings) * 1.25
        _rev_food = (await db.execute(select(func.coalesce(func.sum(FoodOrder.final_amount), 0)).where(FoodOrder.status == FoodOrderStatus.DELIVERED))).scalar() or 0
        _rev_market = (await db.execute(select(func.coalesce(func.sum(MarketOrder.final_amount), 0)).where(MarketOrder.status == MarketOrderStatus.DELIVERED))).scalar() or 0
        _rev_gold = (await db.execute(select(func.coalesce(func.sum(WalletTransaction.amount), 0)).where(WalletTransaction.reference_id == "GOLD"))).scalar() or 0
        revenue = float(_rev_rides) + float(_rev_food) + float(_rev_market) + float(_rev_gold)

    avg_surge = (await db.execute(select(func.coalesce(func.avg(FareSetting.surge_multiplier), 1)))).scalar()
    active_promos = (await db.execute(select(func.count(PromoCode.id)).where(PromoCode.is_active == True))).scalar() or 0  # noqa: E712

    return templates.TemplateResponse(
        request, "dashboard.html",
        {
            "request": request,
            "active_page": "dashboard",
            "days": days,
            "show_totals": show_totals,
            "summary": summary,
            "stats": {
                "revenue": revenue,
                "avg_surge": float(avg_surge or 1),
                "active_promos": active_promos,
            },
        },
    )


DRIVER_GENDER_FILTERS = ("female", "male", "unknown")

DRIVER_REQUIRED_FIELDS = [
    ("full_name", "Full Name", lambda d, u: bool(u and u.full_name and u.full_name.strip())),
    ("photo", "Profile Photo", lambda d, u: bool((u and u.profile_photo) or (d and d.vehicle_photo_url))),
    ("nic_number", "NIC Number", lambda d, u: bool(d and d.nic_number and d.nic_number.strip())),
    ("license_number", "Driving License", lambda d, u: bool(d and d.license_number and d.license_number.strip())),
    ("vehicle_type", "Vehicle Type", lambda d, u: bool(d and d.vehicle_type and d.vehicle_type.strip())),
    ("vehicle_number", "Vehicle Plate No", lambda d, u: bool(d and d.vehicle_number and d.vehicle_number.strip())),
    ("vehicle_model", "Vehicle Model", lambda d, u: bool(d and d.vehicle_model and d.vehicle_model.strip())),
    ("vehicle_color", "Vehicle Color", lambda d, u: bool(d and d.vehicle_color and d.vehicle_color.strip())),
]

DRIVER_REQUIRED_DOCS = [
    ("nic_front", "NIC Front"),
    ("nic_back", "NIC Back"),
    ("license_front", "Driving License Front"),
    ("license_back", "Driving License Back"),
    ("insurance", "Insurance"),
    ("year_license", "Revenue License"),
    ("vehicle_front", "Vehicle Photo (Front)"),
    ("vehicle_back", "Vehicle Photo (Back)"),
]


def calculate_driver_completion(driver, user, uploaded_doc_types: set):
    """Calculate profile fields and uploaded KYC documents completion percentage for a driver."""
    done_fields = [label for key, label, fn in DRIVER_REQUIRED_FIELDS if fn(driver, user)]
    missing_fields = [label for key, label, fn in DRIVER_REQUIRED_FIELDS if not fn(driver, user)]

    done_docs = [label for dt, label in DRIVER_REQUIRED_DOCS if dt in uploaded_doc_types]
    missing_docs = [label for dt, label in DRIVER_REQUIRED_DOCS if dt not in uploaded_doc_types]

    total_items = len(DRIVER_REQUIRED_FIELDS) + len(DRIVER_REQUIRED_DOCS)  # 16 items
    completed_items = len(done_fields) + len(done_docs)
    pct = int(round((completed_items / total_items) * 100)) if total_items > 0 else 0

    return {
        "completion_pct": pct,
        "completed_fields_count": len(done_fields),
        "total_fields_count": len(DRIVER_REQUIRED_FIELDS),
        "completed_docs_count": len(done_docs),
        "total_docs_count": len(DRIVER_REQUIRED_DOCS),
        "done_fields": done_fields,
        "missing_fields": missing_fields,
        "done_docs": done_docs,
        "missing_docs": missing_docs,
        "missing_items": missing_fields + missing_docs,
    }


def _driver_gender_clause(gender: str):
    """Drivers-page gender filter; "unknown" finds drivers whose NIC couldn't be read."""
    if gender in ("female", "lady"):
        return User.gender == "female"
    if gender == "unknown":
        return User.gender.is_(None)
    if gender in DRIVER_GENDER_FILTERS:
        return User.gender == gender
    return None


def _driver_id_number_clause(search: str):
    """Match a NIC or license number, ignoring spaces, dashes and letter case.
    None when the search has nothing to compare."""
    wanted = re.sub(r"[\s-]", "", search or "").upper()
    if not wanted:
        return None

    def plain(column):
        return func.replace(func.replace(func.upper(column), " ", ""), "-", "")

    return or_(
        plain(Driver.nic_number).contains(wanted, autoescape=True),
        plain(Driver.license_number).contains(wanted, autoescape=True),
    )


def _driver_search_clause(search: str):
    """The Drivers page search box, shared by the list and its export."""
    term = f"%{search.strip()}%"
    matches = [
        User.full_name.ilike(term),
        User.phone_number.ilike(term),
        User.email.ilike(term),
        Driver.vehicle_number.ilike(term),
        Driver.vehicle_model.ilike(term),
        Driver.area.ilike(term),
    ]
    id_number = _driver_id_number_clause(search)
    if id_number is not None:
        matches.append(id_number)
    return or_(*matches)


async def _driver_clash(db: AsyncSession, label: str, driver: Driver) -> tuple[str, dict]:
    """Say which driver already holds a NIC, license, vehicle or phone number,
    with a link to open them."""
    owner = await db.get(User, driver.user_id) if driver.user_id else None
    who = ", ".join(x for x in ((owner.full_name or "").strip(), owner.phone_number) if x) if owner else ""
    text = f"{label} already in use by {who} (Driver #{driver.id})" if who else f"{label} already in use by Driver #{driver.id}"
    return text, {"url": f"/admin/drivers/{driver.id}/edit", "text": "Open driver"}


@router.get("/drivers", response_class=HTMLResponse)
async def admin_drivers(
    request: Request,
    page: int = 1,
    status: str = "all",
    search: str = "",
    view: str = "drivers",
    gender: str = "all",
    db: AsyncSession = Depends(get_db),
    _: User = Depends(current_admin),
):
    from sqlalchemy import or_, and_
    from app.api.v1.public import DriverApplication

    limit = 50
    offset = (page - 1) * limit
    if gender == "lady":
        gender = "female"
    if gender not in DRIVER_GENDER_FILTERS:
        gender = "all"

    is_submitted_driver = and_(Driver.vehicle_number.isnot(None), Driver.vehicle_number != "")

    # Base counts for stats bar
    total_all = (await db.execute(select(func.count(Driver.id)).where(is_submitted_driver))).scalar() or 0
    online = (
        await db.execute(
            select(func.count(Driver.id)).where(
                Driver.is_online == True, Driver.is_approved == True  # noqa: E712
            )
        )
    ).scalar() or 0
    pending = (
        await db.execute(
            select(func.count(Driver.id)).where(
                waiting_review_clause(),
                is_submitted_driver,
            )
        )
    ).scalar() or 0
    incomplete = (
        await db.execute(
            select(func.count(Driver.id)).where(
                or_(Driver.vehicle_number.is_(None), Driver.vehicle_number == "")
            )
        )
    ).scalar() or 0
    
    # Preregistered public apps count
    total_apps = (await db.execute(select(func.count(DriverApplication.id)))).scalar() or 0
    unread_apps = (
        await db.execute(
            select(func.count(DriverApplication.id)).where(DriverApplication.is_read == False)
        )
    ).scalar() or 0

    avg_rating_q = await db.execute(
        select(func.coalesce(func.avg(User.rating), 0)).where(User.role == UserRole.DRIVER)
    )
    avg_rating = float(avg_rating_q.scalar() or 0)

    is_online_now = and_(Driver.is_online == True, Driver.is_approved == True)  # noqa: E712
    ladies, ladies_online, ladies_fpo = (
        await db.execute(
            select(
                func.count(Driver.id),
                func.count(Driver.id).filter(is_online_now),
                func.count(Driver.id).filter(Driver.female_passengers_only == True),  # noqa: E712
            )
            .join(User, Driver.user_id == User.id)
            .where(is_submitted_driver, User.gender == "female")
        )
    ).one()

    today_start_utc, today_end_utc = colombo_today_utc_bounds()
    joined_today = (
        await db.execute(
            select(func.count(Driver.id))
            .join(Driver.user)
            .where(is_submitted_driver, User.created_at >= today_start_utc, User.created_at < today_end_utc)
        )
    ).scalar() or 0

    stats = {
        "total": total_all,
        "online": online,
        "online_pct": int(round((online / total_all * 100) if total_all else 0)),
        "pending": pending,
        "incomplete": incomplete,
        "joined_today": joined_today,
        "avg_rating": avg_rating,
        "total_apps": total_apps,
        "unread_apps": unread_apps,
        "ladies": ladies or 0,
        "ladies_online": ladies_online or 0,
        "ladies_fpo": ladies_fpo or 0,
    }

    if view == "applications":
        # Search / filter conditions on public applications
        stmt = select(DriverApplication)
        if search:
            search_term = f"%{search.strip()}%"
            stmt = stmt.where(
                or_(
                    DriverApplication.full_name.ilike(search_term),
                    DriverApplication.mobile.ilike(search_term),
                    DriverApplication.city.ilike(search_term),
                    DriverApplication.vehicle_type.ilike(search_term),
                    DriverApplication.nic.ilike(search_term),
                )
            )
            
        count_stmt = select(func.count(DriverApplication.id))
        if search:
            search_term = f"%{search.strip()}%"
            count_stmt = count_stmt.where(
                or_(
                    DriverApplication.full_name.ilike(search_term),
                    DriverApplication.mobile.ilike(search_term),
                    DriverApplication.city.ilike(search_term),
                    DriverApplication.vehicle_type.ilike(search_term),
                    DriverApplication.nic.ilike(search_term),
                )
            )
        total = (await db.execute(count_stmt)).scalar() or 0
        total_pages = (total + limit - 1) // limit

        q = await db.execute(
            stmt.order_by(DriverApplication.id.desc())
            .offset(offset)
            .limit(limit)
        )
        applications = q.scalars().all()
        drivers = []
    else:
        # Build filter conditions on registered drivers
        where_clauses = []
        if status == "approved":
            where_clauses.append(Driver.is_approved == True)
            where_clauses.append(Driver.status != DriverStatus.PENDING)
            where_clauses.append(is_submitted_driver)
        elif status == "online":
            where_clauses.append(Driver.is_online == True)
            where_clauses.append(Driver.is_approved == True)
        elif status == "offline":
            where_clauses.append(Driver.is_online == False)
            where_clauses.append(Driver.is_approved == True)
            where_clauses.append(is_submitted_driver)
        elif status == "pending":
            where_clauses.append(waiting_review_clause())
            where_clauses.append(is_submitted_driver)
        elif status == "suspended":
            where_clauses.append(suspended_clause())
            where_clauses.append(is_submitted_driver)
        elif status == "incomplete":
            where_clauses.append(or_(Driver.vehicle_number.is_(None), Driver.vehicle_number == ""))
        elif status in ("all_with_draft", "all_with_drafts", "all_drivers", "everything"):
            # Show all drivers including drafts
            pass
        elif status == "all":
            # Show completed / submitted registrations by default. An unfinished one
            # still holds its NIC and license, so searching those finds it too.
            id_number = _driver_id_number_clause(search)
            where_clauses.append(
                is_submitted_driver if id_number is None else or_(is_submitted_driver, id_number)
            )

        if search.strip():
            where_clauses.append(_driver_search_clause(search))
        gender_clause = _driver_gender_clause(gender)
        if gender_clause is not None:
            where_clauses.append(gender_clause)

        stmt = select(Driver).join(User, Driver.user_id == User.id)
        if where_clauses:
            stmt = stmt.where(*where_clauses)

        count_stmt = select(func.count(Driver.id)).join(User, Driver.user_id == User.id)
        if where_clauses:
            count_stmt = count_stmt.where(*where_clauses)
        total = (await db.execute(count_stmt)).scalar() or 0
        total_pages = (total + limit - 1) // limit

        q = await db.execute(
            stmt.options(selectinload(Driver.user))
            .order_by(Driver.id.desc())
            .offset(offset)
            .limit(limit)
        )
        drivers = q.scalars().all()

        # Batch load uploaded KYC documents for completion calculation
        driver_ids = [d.id for d in drivers]
        from collections import defaultdict
        docs_by_driver = defaultdict(set)
        if driver_ids:
            from app.models import DriverDocument
            doc_rows = (await db.execute(
                select(DriverDocument.driver_id, DriverDocument.document_type)
                .where(
                    DriverDocument.driver_id.in_(driver_ids),
                    DriverDocument.document_url.isnot(None),
                    DriverDocument.document_url != "",
                )
            )).all()
            for did, dtype in doc_rows:
                if dtype:
                    docs_by_driver[did].add(dtype)

        for drv in drivers:
            comp = calculate_driver_completion(drv, drv.user, docs_by_driver.get(drv.id, set()))
            drv.completion_pct = comp["completion_pct"]
            drv.completed_fields_count = comp["completed_fields_count"]
            drv.total_fields_count = comp["total_fields_count"]
            drv.completed_docs_count = comp["completed_docs_count"]
            drv.total_docs_count = comp["total_docs_count"]
            drv.done_fields = comp["done_fields"]
            drv.missing_fields = comp["missing_fields"]
            drv.done_docs = comp["done_docs"]
            drv.missing_docs = comp["missing_docs"]
            drv.missing_items = comp["missing_items"]
            if status != "incomplete":
                drv.settlement_amount = float(await fin.get_driver_outstanding_commission(db, drv.id))
            else:
                drv.settlement_amount = 0.0
        applications = []

    start_idx = (page - 1) * limit + 1 if total > 0 else 0
    end_idx = min(page * limit, total)
    page_range = list(range(max(1, page - 3), min(total_pages, page + 3) + 1))

    return templates.TemplateResponse(
        request, "drivers.html",
        {
            "request": request,
            "active_page": "drivers",
            "drivers": drivers,
            "applications": applications,
            "stats": stats,
            "page": page,
            "total_pages": total_pages,
            "total_drivers": total,
            "start_idx": start_idx,
            "end_idx": end_idx,
            "page_range": page_range,
            "status": status,
            "search": search,
            "view": view,
            "gender": gender,
        },
    )



async def _driver_trip_counts(db: AsyncSession) -> tuple[dict[int, int], dict[int, int]]:
    """Completed rides and completed food/market deliveries, per driver id.

    Counted from the orders themselves, as Finance > Drivers does. Don't use
    ``User.total_rides`` for a driver: it only goes up for the customer of a trip.
    """
    from app.models import FoodOrder, FoodOrderStatus, MarketOrder, MarketOrderStatus

    async def _count(model, done_status) -> dict[int, int]:
        rows = await db.execute(
            select(model.driver_id, func.count(model.id))
            .where(model.driver_id.isnot(None), model.status == done_status)
            .group_by(model.driver_id)
        )
        return dict(rows.all())

    rides = await _count(Booking, BookingStatus.COMPLETED)
    deliveries = await _count(FoodOrder, FoodOrderStatus.DELIVERED)
    for driver_id, n in (await _count(MarketOrder, MarketOrderStatus.DELIVERED)).items():
        deliveries[driver_id] = deliveries.get(driver_id, 0) + n
    return rides, deliveries


def _driver_status_label(d: Driver) -> str:
    """The status in the driver export, matching the badge in drivers.html."""
    if not d.vehicle_number or not d.nic_number:
        return "Draft / Incomplete Signup"
    if is_waiting_review(d):
        return "Pending Review"
    if is_suspended(d):
        return "Suspended"
    return "Online" if d.is_online else "Offline"


@router.get("/drivers/export")
async def admin_drivers_export(
    status: str = "all",
    search: str = "",
    scope: Optional[str] = None,
    gender: str = "all",
    format: str = "csv",
    db: AsyncSession = Depends(get_db),
    _: User = Depends(current_admin),
):
    """Download the driver list as CSV or Excel. Supports exporting all registered drivers,
    draft / incomplete signups, or all drivers including draft profiles."""
    import csv
    import io
    from fastapi.responses import Response, StreamingResponse
    from sqlalchemy import and_, or_

    is_submitted_driver = and_(Driver.vehicle_number.isnot(None), Driver.vehicle_number != "")
    is_incomplete_driver = or_(Driver.vehicle_number.is_(None), Driver.vehicle_number == "")

    stmt = select(Driver).outerjoin(User, Driver.user_id == User.id)
    where_clauses = []

    # Determine scope / status filter
    export_all = scope == "all" or status in ("all_with_draft", "all_with_drafts", "all_including_drafts", "everything")

    if export_all:
        filename = "ziggo-all-drivers-including-drafts.csv"
        # No status filter - exports both registered and incomplete/drafts
    elif status == "incomplete" or status == "draft":
        where_clauses.append(is_incomplete_driver)
        filename = "ziggo-drivers-drafts.csv"
    elif status == "approved":
        where_clauses.append(Driver.is_approved == True)
        where_clauses.append(Driver.status != DriverStatus.PENDING)
        where_clauses.append(is_submitted_driver)
        filename = "ziggo-drivers-approved.csv"
    elif status == "online":
        where_clauses.append(Driver.is_online == True)
        where_clauses.append(Driver.is_approved == True)
        filename = "ziggo-drivers-online.csv"
    elif status == "offline":
        where_clauses.append(Driver.is_online == False)
        where_clauses.append(Driver.is_approved == True)
        where_clauses.append(is_submitted_driver)
        filename = "ziggo-drivers-offline.csv"
    elif status == "pending":
        where_clauses.append(waiting_review_clause())
        where_clauses.append(is_submitted_driver)
        filename = "ziggo-drivers-pending.csv"
    elif status == "suspended":
        where_clauses.append(suspended_clause())
        where_clauses.append(is_submitted_driver)
        filename = "ziggo-drivers-suspended.csv"
    else:
        # Default: all registered (submitted) drivers, as on the page
        id_number = _driver_id_number_clause(search)
        where_clauses.append(
            is_submitted_driver if id_number is None else or_(is_submitted_driver, id_number)
        )
        filename = "ziggo-drivers-registered.csv"

    if search and search.strip():
        where_clauses.append(_driver_search_clause(search))
    gender_clause = _driver_gender_clause(gender)
    if gender_clause is not None:
        where_clauses.append(gender_clause)

    if where_clauses:
        stmt = stmt.where(*where_clauses)

    stmt = stmt.options(selectinload(Driver.user)).order_by(Driver.id.desc())
    q = await db.execute(stmt)
    drivers = q.scalars().all()

    # Batch load uploaded KYC documents for completion calculation in CSV
    driver_ids = [d.id for d in drivers]
    from collections import defaultdict
    docs_by_driver = defaultdict(set)
    if driver_ids:
        from app.models import DriverDocument
        doc_rows = (await db.execute(
            select(DriverDocument.driver_id, DriverDocument.document_type)
            .where(
                DriverDocument.driver_id.in_(driver_ids),
                DriverDocument.document_url.isnot(None),
                DriverDocument.document_url != "",
            )
        )).all()
        for did, dtype in doc_rows:
            if dtype:
                docs_by_driver[did].add(dtype)

    rides_by_driver, deliveries_by_driver = await _driver_trip_counts(db)

    headers = [
        "ID", "Name", "Phone", "Email", "NIC", "Area", "License", "Vehicle Type", "Vehicle No",
        "Model", "Color", "Year", "Status", "Completion %", "Completed Fields", "Completed Docs",
        "Missing Items", "Online", "Rating", "Total Rides", "Deliveries",
        "Total Earnings (Rs.)", "Joined Date", "Gender", "Female Passengers Only",
    ]

    if format in ("excel", "xlsx"):
        import openpyxl
        from openpyxl.styles import Font, PatternFill, Alignment, Border, Side
        from openpyxl.utils import get_column_letter

        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = "Drivers"

        header_font = Font(name="Calibri", bold=True, color="FFFFFF", size=11)
        header_fill = PatternFill("solid", fgColor="E63946")
        center_align = Alignment(horizontal="center", vertical="center")
        left_align = Alignment(horizontal="left", vertical="center")
        thin = Side(style="thin", color="DDDDDD")
        thin_border = Border(left=thin, right=thin, top=thin, bottom=thin)

        for col_idx, h in enumerate(headers, start=1):
            cell = ws.cell(row=1, column=col_idx, value=h)
            cell.font = header_font
            cell.fill = header_fill
            cell.alignment = center_align
            cell.border = thin_border

        for row_idx, d in enumerate(drivers, start=2):
            u = d.user
            comp = calculate_driver_completion(d, u, docs_by_driver.get(d.id, set()))

            status_label = _driver_status_label(d)

            joined_str = u.created_at.strftime("%Y-%m-%d %H:%M") if (u and u.created_at) else ""

            row_data = [
                d.id,
                u.full_name if u else "",
                u.phone_number if u else "",
                u.email if u else "",
                d.nic_number or "",
                d.area or "",
                d.license_number or "",
                d.vehicle_type or "",
                d.vehicle_number or "",
                d.vehicle_model or "",
                d.vehicle_color or "",
                d.vehicle_year or "",
                status_label,
                f"{comp['completion_pct']}%",
                f"{comp['completed_fields_count']}/{comp['total_fields_count']}",
                f"{comp['completed_docs_count']}/{comp['total_docs_count']}",
                ", ".join(comp["missing_items"]),
                "Yes" if d.is_online else "No",
                float(u.rating or 0) if u else 0,
                rides_by_driver.get(d.id, 0),
                deliveries_by_driver.get(d.id, 0),
                float(d.total_earnings or 0),
                joined_str,
                gender_label(u) if u else "Not set",
                "Yes" if female_passengers_only(d) and u and u.gender == "female" else "No",
            ]
            fill = PatternFill("solid", fgColor="FFFFFF") if row_idx % 2 == 0 else PatternFill("solid", fgColor="F8F9FA")
            for col_idx, val in enumerate(row_data, start=1):
                cell = ws.cell(row=row_idx, column=col_idx, value=val)
                if isinstance(val, str):
                    # Keep text as text: a name starting with "=" must not become a
                    # formula, and phone/NIC/"8/8" must survive editing in Excel.
                    cell.data_type = "s"
                    cell.number_format = "@"
                cell.border = thin_border
                cell.fill = fill
                cell.alignment = left_align

        for col_idx in range(1, len(headers) + 1):
            ws.column_dimensions[get_column_letter(col_idx)].width = 18

        ws.freeze_panes = "A2"
        buf_xlsx = io.BytesIO()
        wb.save(buf_xlsx)
        buf_xlsx.seek(0)
        xlsx_filename = filename.replace(".csv", ".xlsx")
        return StreamingResponse(
            buf_xlsx,
            media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            headers={"Content-Disposition": f'attachment; filename="{xlsx_filename}"'},
        )

    def _csv_cell(val):
        if val is None:
            return ""
        s = str(val).strip()
        # Prevent formula injection in spreadsheet applications (CWE-1236)
        if s.startswith(("=", "+", "-", "@", "\t", "\r")):
            return "'" + s
        return s

    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(headers)
    for d in drivers:
        u = d.user
        comp = calculate_driver_completion(d, u, docs_by_driver.get(d.id, set()))

        status_label = _driver_status_label(d)

        joined_str = ""
        if u and u.created_at:
            joined_str = u.created_at.strftime("%Y-%m-%d %H:%M")

        w.writerow([
            d.id,
            _csv_cell(u.full_name if u else ""),
            _csv_cell(u.phone_number if u else ""),
            _csv_cell(u.email if u else ""),
            _csv_cell(d.nic_number or ""),
            _csv_cell(d.area or ""),
            _csv_cell(d.license_number or ""),
            _csv_cell(d.vehicle_type or ""),
            _csv_cell(d.vehicle_number or ""),
            _csv_cell(d.vehicle_model or ""),
            _csv_cell(d.vehicle_color or ""),
            _csv_cell(d.vehicle_year or ""),
            status_label,
            f"{comp['completion_pct']}%",
            f"{comp['completed_fields_count']}/{comp['total_fields_count']}",
            f"{comp['completed_docs_count']}/{comp['total_docs_count']}",
            _csv_cell(", ".join(comp["missing_items"])),
            "Yes" if d.is_online else "No",
            (u.rating if u and u.rating is not None else 0),
            rides_by_driver.get(d.id, 0),
            deliveries_by_driver.get(d.id, 0),
            float(d.total_earnings or 0),
            joined_str,
            gender_label(u) if u else "Not set",
            "Yes" if female_passengers_only(d) and u and u.gender == "female" else "No",
        ])

    return Response(
        content=buf.getvalue(),
        media_type="text/csv",
        headers={"Content-Disposition": f"attachment; filename={filename}"},
    )


@router.get("/drivers/new", response_class=HTMLResponse)
async def admin_drivers_new_form(
    request: Request,
    db: AsyncSession = Depends(get_db),
    _: User = Depends(current_admin),
):
    from app.models import FareSetting
    cats_q = await db.execute(
        select(FareSetting).where(FareSetting.is_active == True).order_by(FareSetting.display_order, FareSetting.id)
    )
    categories = cats_q.scalars().all()

    docs = []
    for kind, label in [
        ("nic_front", "NIC Front"),
        ("nic_back", "NIC Back"),
        ("license_front", "Driving License Front"),
        ("license_back", "Driving License Back"),
        ("insurance", "Insurance"),
        ("year_license", "Year License"),
        ("vehicle_front", "Vehicle Photo — Front"),
        ("vehicle_back", "Vehicle Photo — Back"),
    ]:
        docs.append({
            "kind": kind,
            "label": label,
            "id": None,
            "document_url": None,
            "is_verified": False,
            "uploaded_at": None,
        })
    return templates.TemplateResponse(
        request, "driver_new.html",
        {"request": request, "active_page": "drivers", "error": None, "form": {}, "documents": docs, "categories": categories},
    )


@router.post("/drivers/new")
async def admin_drivers_new_submit(
    request: Request,
    phone_number: str = Form(...),
    full_name: str = Form(...),
    email: str = Form(""),
    nic_number: str = Form(...),
    license_number: str = Form(...),
    vehicle_type: str = Form(...),
    vehicle_number: str = Form(...),
    vehicle_model: str = Form(...),
    vehicle_color: str = Form(...),
    area: str = Form(""),
    is_approved: str = Form(""),
    relative_name: str = Form(""),
    relative_contact: str = Form(""),
    relative_relationship: str = Form(""),
    driver_type: str = Form("ride"),
    profile_photo: UploadFile | None = File(None),
    doc_nic_front: UploadFile | None = File(None),
    doc_nic_back: UploadFile | None = File(None),
    doc_license_front: UploadFile | None = File(None),
    doc_license_back: UploadFile | None = File(None),
    doc_vehicle_reg: UploadFile | None = File(None),
    doc_insurance: UploadFile | None = File(None),
    doc_year_license: UploadFile | None = File(None),
    doc_eco_test: UploadFile | None = File(None),
    doc_vehicle_front: UploadFile | None = File(None),
    doc_vehicle_back: UploadFile | None = File(None),
    doc_vehicle_side: UploadFile | None = File(None),
    db: AsyncSession = Depends(get_db),
    _: User = Depends(current_admin),
):
    from app.models import UserRole

    form = {
        "phone_number": phone_number,
        "full_name": full_name,
        "email": email,
        "nic_number": nic_number,
        "license_number": license_number,
        "vehicle_type": vehicle_type,
        "vehicle_number": vehicle_number,
        "vehicle_model": vehicle_model,
        "vehicle_color": vehicle_color,
        "area": area,
        "is_approved": is_approved,
        "relative_name": relative_name,
        "relative_contact": relative_contact,
        "relative_relationship": relative_relationship,
        "driver_type": driver_type,
    }

    # Construct docs list in case of error
    docs = []
    for kind, label in [
        ("nic_front", "NIC Front"),
        ("nic_back", "NIC Back"),
        ("license_front", "Driving License Front"),
        ("license_back", "Driving License Back"),
        ("insurance", "Insurance"),
        ("year_license", "Year License"),
        ("vehicle_front", "Vehicle Photo — Front"),
        ("vehicle_back", "Vehicle Photo — Back"),
    ]:
        docs.append({
            "kind": kind,
            "label": label,
            "id": None,
            "document_url": None,
            "is_verified": False,
            "uploaded_at": None,
        })

    from app.models import FareSetting
    cats_q = await db.execute(
        select(FareSetting).where(FareSetting.is_active == True).order_by(FareSetting.display_order, FareSetting.id)
    )
    categories = cats_q.scalars().all()
    valid_types = {c.service_type.lower() for c in categories} | {"bike", "tuk", "car", "van", "truck"}

    if vehicle_type.strip().lower() not in valid_types:
        return templates.TemplateResponse(
            request, "driver_new.html",
            {"request": request, "active_page": "drivers", "error": "Invalid vehicle type", "form": form, "documents": docs, "categories": categories},
            status_code=400,
        )

    existing = (
        await db.execute(select(User).where(User.phone_number == phone_number))
    ).scalars().first()
    if existing:
        error, error_link = "Phone number already registered", None
        holder = (await db.execute(select(Driver).where(Driver.user_id == existing.id))).scalars().first()
        if holder:
            error, error_link = await _driver_clash(db, "Phone number", holder)
        elif existing.role == UserRole.CUSTOMER:
            error = "Phone number already registered to a customer account"
        return templates.TemplateResponse(
            request, "driver_new.html",
            {"request": request, "active_page": "drivers", "error": error, "error_link": error_link, "form": form, "documents": docs, "categories": categories},
            status_code=409,
        )

    for field, value, label in [
        (Driver.nic_number, nic_number, "NIC"),
        (Driver.license_number, license_number, "License"),
        (Driver.vehicle_number, vehicle_number, "Vehicle number"),
    ]:
        clash = (await db.execute(select(Driver).where(field == value))).scalars().first()
        if clash:
            error, error_link = await _driver_clash(db, label, clash)
            return templates.TemplateResponse(
                request, "driver_new.html",
                {"request": request, "active_page": "drivers", "error": error, "error_link": error_link, "form": form, "documents": docs, "categories": categories},
                status_code=409,
            )

    from datetime import datetime, timezone
    from decimal import Decimal

    photo_url = await _save_uploaded_photo(profile_photo)

    user = User(
        phone_number=phone_number,
        role=UserRole.DRIVER,
        full_name=full_name,
        email=email or None,
        profile_photo=photo_url,
        is_active=True,
    )
    apply_nic_gender(user, nic_number)
    db.add(user)
    await db.flush()

    approved = (is_approved == "1" or is_approved == "on")
    driver = Driver(
        user_id=user.id,
        nic_number=nic_number,
        license_number=license_number,
        vehicle_type=vehicle_type,
        driver_type=driver_type,
        vehicle_number=vehicle_number,
        vehicle_model=vehicle_model,
        vehicle_color=vehicle_color,
        area=area.strip() if area and area.strip() else None,
        is_approved=approved,
        is_online=False,
        status=DriverStatus.APPROVED if approved else DriverStatus.PENDING,
        approved_at=datetime.now(timezone.utc) if approved else None,
        acceptance_rate=Decimal("100"),
        total_earnings=Decimal("0"),
        today_earnings=Decimal("0"),
        today_rides=0,
        relative_name=relative_name or None,
        relative_contact=relative_contact or None,
        relative_relationship=relative_relationship or None,
    )
    db.add(driver)
    await db.flush()

    if vehicle_number:
        new_v = DriverVehicle(
            driver_id=driver.id,
            vehicle_type=vehicle_type,
            vehicle_number=vehicle_number,
            vehicle_model=vehicle_model,
            vehicle_color=vehicle_color,
            is_approved=approved,
            is_active=True,
            approved_at=datetime.now(timezone.utc) if approved else None,
        )
        db.add(new_v)

    from app.models import DriverDocument
    for kind in ("nic_front", "nic_back", "license_front", "license_back", "vehicle_reg", "insurance", "year_license", "eco_test", "vehicle_front", "vehicle_back", "vehicle_side"):
        file_input = locals().get(f"doc_{kind}")
        if file_input:
            url = await _save_uploaded_doc(file_input, kind)
            if url:
                doc = DriverDocument(
                    driver_id=driver.id,
                    document_type=kind,
                    document_url=url,
                    is_verified=False,
                )
                db.add(doc)

    await db.commit()

    try:
        from app.services.ws_manager import manager
        await manager.publish("admin_live", "driver_joined", {
            "driver_id": driver.id,
            "driver_name": user.full_name or "New Driver",
            "phone": user.phone_number,
            "vehicle_number": driver.vehicle_number or "",
            "vehicle_type": driver.vehicle_type or "",
            "status": driver.status.value if hasattr(driver.status, "value") else str(driver.status),
        })
    except Exception as e:
        print(f"[ws] admin new driver publish error: {e}")

    return RedirectResponse(url="/admin/drivers", status_code=303)



@router.get("/drivers/{driver_id}")
async def admin_driver_detail_redirect(
    driver_id: int,
    request: Request,
):
    query_str = f"?{request.url.query}" if request.url.query else ""
    return RedirectResponse(url=f"/admin/drivers/{driver_id}/edit{query_str}", status_code=303)


def _normalize_driver_phone(raw: str) -> str:
    """Normalize Sri Lankan mobile input (spaces, +94, 94, 9-digit) to 07XXXXXXXX."""
    cleaned = re.sub(r"[\s\-()]+", "", raw or "")
    if cleaned.startswith("+94"):
        cleaned = "0" + cleaned[3:]
    elif cleaned.startswith("94") and len(cleaned) == 11:
        cleaned = "0" + cleaned[2:]
    elif len(cleaned) == 9 and cleaned.isdigit() and cleaned.startswith("7"):
        cleaned = "0" + cleaned
    return cleaned


def _phone_lookup_variants(raw: str, normalized: str) -> list[str]:
    """Return all common DB representations of a phone number to avoid duplicate misses."""
    variants = []
    for v in (raw.strip(), normalized):
        if v and v not in variants:
            variants.append(v)
    if len(normalized) == 10 and normalized.startswith("0") and normalized.isdigit():
        for v in ("+94" + normalized[1:], "94" + normalized[1:], normalized[1:]):
            if v not in variants:
                variants.append(v)
    return variants


async def _load_driver_edit_extras(db: AsyncSession, d: Driver) -> tuple[list[dict], list]:
    """Load KYC document cards and deduplicated DriverVehicle list for driver_edit.html."""
    from app.models import DriverDocument

    docs_by_kind = {}
    try:
        dq = await db.execute(
            select(DriverDocument).where(DriverDocument.driver_id == d.id)
        )
        docs_by_kind = {row.document_type: row for row in dq.scalars().all()}
    except Exception as ex:
        logger.warning(f"Error loading DriverDocuments: {ex}")

    docs = []
    for kind, label in [
        ("nic_front", "NIC Front"),
        ("nic_back", "NIC Back"),
        ("license_front", "Driving License Front"),
        ("license_back", "Driving License Back"),
        ("insurance", "Insurance"),
        ("year_license", "Year License"),
        ("vehicle_front", "Vehicle Photo — Front"),
        ("vehicle_back", "Vehicle Photo — Back"),
    ]:
        row = docs_by_kind.get(kind)
        up_str = ""
        if row and row.uploaded_at:
            up_str = row.uploaded_at.strftime("%Y-%m-%d") if hasattr(row.uploaded_at, "strftime") else str(row.uploaded_at)[:10]
        docs.append({
            "kind": kind,
            "label": label,
            "id": row.id if row else None,
            "document_url": row.document_url if row else None,
            "is_verified": bool(row.is_verified) if row else False,
            "uploaded_at": up_str,
        })

    driver_vehicles = []
    try:
        vq = await db.execute(
            select(DriverVehicle).where(DriverVehicle.driver_id == d.id).order_by(DriverVehicle.created_at.asc())
        )
        raw_vehicles = list(vq.scalars().all())
        if not raw_vehicles and d.vehicle_number and d.vehicle_type:
            try:
                yr_val = None
                if d.vehicle_year:
                    try:
                        yr_val = int(d.vehicle_year)
                    except (ValueError, TypeError):
                        yr_val = None
                new_v = DriverVehicle(
                    driver_id=d.id,
                    vehicle_type=d.vehicle_type,
                    vehicle_number=(d.vehicle_number or "").strip().upper(),
                    vehicle_model=d.vehicle_model,
                    vehicle_color=d.vehicle_color,
                    vehicle_year=yr_val,
                    vehicle_photo_url=d.vehicle_photo_url,
                    is_approved=bool(d.is_approved),
                    is_active=True,
                    approved_at=d.approved_at,
                )
                db.add(new_v)
                await db.commit()
                await db.refresh(new_v)
                raw_vehicles = [new_v]
            except Exception as ex:
                await db.rollback()
                logger.warning(f"Could not auto-create primary DriverVehicle: {ex}")

        seen_plates = {}
        unique_vehs = []
        for veh in raw_vehicles:
            cp = re.sub(r"[^A-Z0-9]", "", (veh.vehicle_number or "").upper())
            if not cp:
                unique_vehs.append(veh)
                continue
            if cp in seen_plates:
                existing = seen_plates[cp]
                if (not existing.is_approved and veh.is_approved) or (not existing.is_active and veh.is_active) or veh.id > existing.id:
                    unique_vehs[unique_vehs.index(existing)] = veh
                    seen_plates[cp] = veh
            else:
                seen_plates[cp] = veh
                unique_vehs.append(veh)

        has_active = False
        for veh in unique_vehs:
            if veh.is_active:
                if has_active:
                    veh.is_active = False
                else:
                    has_active = True
        driver_vehicles = unique_vehs
    except Exception as ex:
        logger.error(f"Error querying DriverVehicle: {ex}")
        driver_vehicles = []

    return docs, driver_vehicles


async def _classify_phone_clash(db: AsyncSession, clash: User, target_phone: str) -> dict:
    """Classify an existing account holding target_phone into blocked, empty_shell, or has_history."""
    from app.models import (
        DriverDocument,
        ReferralBonus,
        FoodOrder,
        Restaurant,
        MarketOrder,
        MarketVendor,
        EventOrder,
        WalletTransaction,
        WalletTopupRequest,
        Complaint,
        EmergencyAlert,
        Incident,
        DriverPayout,
        DriverWalletGrant,
        DriverWalletCredit,
        CorporateMember,
    )

    clash_driver = (await db.execute(select(Driver).where(Driver.user_id == clash.id))).scalars().first()
    clash_customer = (await db.execute(select(Customer).where(Customer.user_id == clash.id))).scalars().first()

    owns_rest = (await db.execute(select(Restaurant.id).where(Restaurant.owner_id == clash.id).limit(1))).scalar()
    owns_mkt = (await db.execute(select(MarketVendor.id).where(MarketVendor.owner_id == clash.id).limit(1))).scalar()

    if clash.role in (UserRole.ADMIN, UserRole.RESTAURANT_OWNER, UserRole.MARKET_OWNER) or owns_rest or owns_mkt:
        role_label = clash.role.value.replace("_", " ").title()
        return {
            "kind": "blocked",
            "account_label": f"{role_label} #{clash.id}",
            "summary": f"{target_phone} belongs to {role_label} account '{clash.full_name or 'Unnamed'}' (#{clash.id}) and cannot be reassigned.",
        }

    if clash_driver and (
        clash_driver.is_approved
        or bool((clash_driver.vehicle_number or "").strip())
        or bool((clash_driver.nic_number or "").strip())
        or bool((clash_driver.license_number or "").strip())
    ):
        status_lbl = "Approved Driver" if clash_driver.is_approved else "Registered Driver"
        plate = f" • {clash_driver.vehicle_number}" if clash_driver.vehicle_number else ""
        return {
            "kind": "blocked",
            "account_label": f"{status_lbl} #{clash_driver.id}",
            "summary": f"{target_phone} is already used by {status_lbl} #{clash_driver.id} ({clash.full_name or 'Unnamed'}{plate}).",
        }

    # Count activity / non-cascading references on the clashing customer or incomplete driver
    rides = 0
    orders = 0
    wallet_items = 0
    other_refs = 0

    if clash_customer:
        rides += (await db.execute(select(func.count(Booking.id)).where(Booking.customer_id == clash_customer.id))).scalar() or 0
        orders += (await db.execute(select(func.count(FoodOrder.id)).where(FoodOrder.customer_id == clash_customer.id))).scalar() or 0
        orders += (await db.execute(select(func.count(MarketOrder.id)).where(MarketOrder.customer_id == clash_customer.id))).scalar() or 0
        orders += (await db.execute(select(func.count(EventOrder.id)).where(EventOrder.customer_id == clash_customer.id))).scalar() or 0
        if (clash_customer.wallet_balance or 0) > 0:
            wallet_items += 1

    if clash_driver:
        rides += (await db.execute(select(func.count(Booking.id)).where(Booking.driver_id == clash_driver.id))).scalar() or 0
        orders += (await db.execute(select(func.count(FoodOrder.id)).where(FoodOrder.driver_id == clash_driver.id))).scalar() or 0
        orders += (await db.execute(select(func.count(MarketOrder.id)).where(MarketOrder.driver_id == clash_driver.id))).scalar() or 0
        if (clash_driver.total_earnings or 0) > 0:
            wallet_items += 1
        other_refs += (await db.execute(select(func.count(DriverDocument.id)).where(DriverDocument.driver_id == clash_driver.id))).scalar() or 0
        other_refs += (await db.execute(select(func.count(DriverVehicle.id)).where(DriverVehicle.driver_id == clash_driver.id))).scalar() or 0
        other_refs += (await db.execute(select(func.count(DriverWalletCredit.id)).where(DriverWalletCredit.driver_id == clash_driver.id))).scalar() or 0

    wallet_items += (await db.execute(select(func.count(WalletTransaction.id)).where(WalletTransaction.user_id == clash.id))).scalar() or 0
    wallet_items += (await db.execute(select(func.count(WalletTopupRequest.id)).where(or_(WalletTopupRequest.user_id == clash.id, WalletTopupRequest.approved_by_id == clash.id)))).scalar() or 0
    wallet_items += (await db.execute(select(func.count(DriverPayout.id)).where(DriverPayout.user_id == clash.id))).scalar() or 0
    other_refs += (await db.execute(select(func.count(DriverWalletGrant.id)).where(DriverWalletGrant.created_by_id == clash.id))).scalar() or 0
    other_refs += (await db.execute(select(func.count(Complaint.id)).where(or_(Complaint.user_id == clash.id, Complaint.assigned_to == clash.id)))).scalar() or 0
    other_refs += (await db.execute(select(func.count(EmergencyAlert.id)).where(or_(EmergencyAlert.user_id == clash.id, EmergencyAlert.acknowledged_by == clash.id)))).scalar() or 0
    other_refs += (await db.execute(select(func.count(Incident.id)).where(Incident.reported_by_user_id == clash.id))).scalar() or 0
    other_refs += (await db.execute(select(func.count(ReferralBonus.id)).where(or_(ReferralBonus.referrer_user_id == clash.id, ReferralBonus.referred_user_id == clash.id)))).scalar() or 0
    other_refs += (await db.execute(select(func.count(User.id)).where(User.referred_by_user_id == clash.id))).scalar() or 0
    other_refs += (await db.execute(select(func.count(DriverDocument.id)).where(DriverDocument.verified_by == clash.id))).scalar() or 0
    other_refs += (await db.execute(select(func.count(CorporateMember.id)).where(CorporateMember.user_id == clash.id))).scalar() or 0

    if clash_driver:
        acct_label = f"Incomplete Driver #{clash_driver.id}"
    elif clash_customer:
        acct_label = f"Customer #{clash_customer.id}"
    else:
        acct_label = f"User #{clash.id}"

    total_activity = rides + orders + wallet_items + other_refs
    if total_activity == 0:
        return {
            "kind": "empty_shell",
            "account_label": acct_label,
            "summary": f"Unused duplicate signup ({acct_label})",
        }

    parts = []
    if rides:
        parts.append(f"{rides} ride{'s' if rides != 1 else ''}")
    if orders:
        parts.append(f"{orders} order{'s' if orders != 1 else ''}")
    if wallet_items:
        parts.append("wallet activity")
    if not parts:
        parts.append("account records")
    activity_text = ", ".join(parts)
    name_text = f" '{clash.full_name}'" if clash.full_name else ""
    return {
        "kind": "has_history",
        "phone": target_phone,
        "account_label": acct_label,
        "summary": f"{target_phone} is linked to {acct_label}{name_text} ({activity_text}).",
    }


async def _release_phone_from_clash(
    db: AsyncSession, clash: User, clash_kind: str, target_phone: str
) -> str:
    """Free target_phone from a clashing dummy/customer account cleanly without FK errors."""
    import secrets

    if clash_kind == "empty_shell":
        try:
            async with db.begin_nested():
                await db.delete(clash)
                await db.flush()
            return "reclaimed"
        except Exception as ex:
            logger.warning(f"Could not delete empty shell User #{clash.id}; archiving instead: {ex}")

    base = f"x{clash.id}_{target_phone}"
    archived = base[:20]
    taken = (await db.execute(select(User.id).where(User.phone_number == archived, User.id != clash.id))).scalar()
    if taken:
        archived = f"x{clash.id}_{secrets.token_hex(4)}"[:20]

    clash.phone_number = archived
    clash.is_active = False
    clash.notification_token = None
    clash_driver = (await db.execute(select(Driver).where(Driver.user_id == clash.id))).scalars().first()
    if clash_driver:
        clash_driver.is_online = False
        clash_driver.is_approved = False
        clash_driver.status = DriverStatus.SUSPENDED
    await db.flush()
    return "archived"


@router.get("/drivers/{driver_id}/edit", response_class=HTMLResponse)
async def admin_drivers_edit_form(
    driver_id: int,
    request: Request,
    db: AsyncSession = Depends(get_db),
    _: User = Depends(current_admin),
):
    back_url = "/admin/drivers"
    try:
        q = await db.execute(
            select(Driver).options(selectinload(Driver.user)).where(Driver.id == driver_id)
        )
        d = q.scalars().first()
        if not d:
            raise HTTPException(status_code=404, detail="Driver not found")

        # Determine back_url
        return_to = request.query_params.get("return_to", "").strip()
        if return_to and return_to.startswith("/admin/") and not return_to.startswith(f"/admin/drivers/{driver_id}"):
            back_url = return_to
        elif request.query_params.get("from_status"):
            back_url = f"/admin/drivers?status={urllib.parse.quote(request.query_params['from_status'])}"
        elif request.query_params.get("status"):
            back_url = f"/admin/drivers?status={urllib.parse.quote(request.query_params['status'])}"
        else:
            referer = request.headers.get("referer", "")
            if referer:
                try:
                    parsed_ref = urllib.parse.urlparse(referer)
                    if parsed_ref.path.startswith("/admin/") and not parsed_ref.path.startswith(f"/admin/drivers/{driver_id}"):
                        ref_query = f"?{parsed_ref.query}" if parsed_ref.query else ""
                        back_url = f"{parsed_ref.path}{ref_query}"
                except Exception:
                    pass

        if not back_url or back_url == "/admin/drivers":
            is_incomplete = not (d and d.vehicle_number and str(d.vehicle_number).strip())
            if is_incomplete:
                back_url = "/admin/drivers?status=incomplete"

        docs, driver_vehicles = await _load_driver_edit_extras(db, d)

        from app.models import FareSetting
        cats_q = await db.execute(
            select(FareSetting).where(FareSetting.is_active == True).order_by(FareSetting.display_order, FareSetting.id)
        )
        categories = cats_q.scalars().all()

        return templates.TemplateResponse(
            request, "driver_edit.html",
            {
                "request": request,
                "active_page": "drivers",
                "driver": d,
                "user": d.user if d else None,
                "documents": docs,
                "vehicles": driver_vehicles,
                "categories": categories,
                "error": None,
                "toast_title": None,
                "clash_info": None,
                "form_phone": None,
                "back_url": back_url,
            },
        )
    except HTTPException:
        raise
    except Exception as e:
        import traceback
        err_msg = traceback.format_exc()
        logger.error(f"Exception in admin_drivers_edit_form: {err_msg}")
        return HTMLResponse(
            f"<div style='padding:30px;font-family:sans-serif;max-width:800px;margin:auto;'>"
            f"<h2 style='color:#b91c1c;'>Error Loading Driver #{driver_id}</h2>"
            f"<p style='color:#64748b;'>An error occurred while loading this driver details:</p>"
            f"<pre style='background:#f8fafc;border:1px solid #e2e8f0;padding:15px;border-radius:12px;overflow-x:auto;font-size:12px;'>{err_msg}</pre>"
            f"<p><a href='{back_url or '/admin/drivers'}' style='color:#2563eb;text-decoration:none;font-weight:bold;'>← Back to Driver List</a></p>"
            f"</div>",
            status_code=500,
        )


@router.post("/drivers/{driver_id}/edit")
async def admin_drivers_edit_submit(
    driver_id: int,
    request: Request,
    phone_number: str = Form(...),
    full_name: str = Form(...),
    email: str = Form(""),
    nic_number: str = Form(...),
    license_number: str = Form(...),
    vehicle_type: str = Form(...),
    vehicle_number: str = Form(...),
    vehicle_model: str = Form(...),
    vehicle_color: str = Form(...),
    area: str = Form(""),
    is_approved: str = Form(""),
    remove_photo: str = Form(""),
    reassign_phone: str = Form(""),
    gender: str = Form("auto"),
    return_to: str = Form(""),
    profile_photo: UploadFile | None = File(None),
    relative_name: str = Form(""),
    relative_contact: str = Form(""),
    relative_relationship: str = Form(""),
    driver_type: str = Form("ride"),
    doc_nic_front: UploadFile | None = File(None),
    doc_nic_back: UploadFile | None = File(None),
    doc_license_front: UploadFile | None = File(None),
    doc_license_back: UploadFile | None = File(None),
    doc_vehicle_reg: UploadFile | None = File(None),
    doc_insurance: UploadFile | None = File(None),
    doc_year_license: UploadFile | None = File(None),
    doc_eco_test: UploadFile | None = File(None),
    doc_vehicle_front: UploadFile | None = File(None),
    doc_vehicle_back: UploadFile | None = File(None),
    doc_vehicle_side: UploadFile | None = File(None),
    db: AsyncSession = Depends(get_db),
    _: User = Depends(current_admin),
):
    q = await db.execute(
        select(Driver).options(selectinload(Driver.user)).where(Driver.id == driver_id)
    )
    d = q.scalars().first()
    if not d:
        raise HTTPException(status_code=404, detail="Driver not found")
    user = d.user

    ret = (return_to or "").strip()
    if not ret:
        ret = request.query_params.get("return_to", "").strip()

    if ret and ret.startswith("/admin/") and not ret.startswith(f"/admin/drivers/{driver_id}/edit"):
        back_url = ret
    else:
        is_incomplete = not (d and d.vehicle_number and str(d.vehicle_number).strip())
        back_url = "/admin/drivers?status=incomplete" if is_incomplete else "/admin/drivers"

    from app.models import FareSetting
    cats_q = await db.execute(
        select(FareSetting).where(FareSetting.is_active == True).order_by(FareSetting.display_order, FareSetting.id)
    )
    categories = cats_q.scalars().all()
    valid_types = {c.service_type.lower() for c in categories} | {"bike", "tuk", "car", "van", "truck"}

    raw_phone_input = (phone_number or "").strip()
    old_phone_raw = (user.phone_number or "").strip() if user and user.phone_number else ""
    old_phone_norm = _normalize_driver_phone(old_phone_raw)
    new_phone_norm = _normalize_driver_phone(raw_phone_input)

    async def _err(
        msg: str,
        status: int = 400,
        toast_title: str = "Update Failed",
        clash_info: Optional[dict] = None,
        error_link: Optional[dict] = None,
    ):
        docs, driver_vehicles = await _load_driver_edit_extras(db, d)
        return templates.TemplateResponse(
            request, "driver_edit.html",
            {
                "request": request,
                "active_page": "drivers",
                "driver": d,
                "user": user,
                "documents": docs,
                "vehicles": driver_vehicles,
                "categories": categories,
                "error": msg,
                "toast_title": toast_title,
                "clash_info": clash_info,
                "error_link": error_link,
                "form_phone": raw_phone_input,
                "back_url": back_url,
            },
            status_code=status,
        )

    if vehicle_type.strip().lower() not in valid_types:
        return await _err("Invalid vehicle type", toast_title="Invalid Vehicle Type")

    phone_input_changed = (raw_phone_input != old_phone_raw)
    if phone_input_changed and not (len(new_phone_norm) == 10 and new_phone_norm.isdigit() and new_phone_norm.startswith("0")):
        return await _err(
            "Enter a valid 10-digit Sri Lankan mobile number (e.g. 0771234567).",
            status=400,
            toast_title="Invalid Phone Number",
        )

    target_phone = new_phone_norm if (len(new_phone_norm) == 10 and new_phone_norm.isdigit() and new_phone_norm.startswith("0")) else raw_phone_input
    phone_changed = (target_phone != old_phone_raw)
    clash_resolution = None
    reclaimed_label = None

    # Phone-number uniqueness & safe reclaim/transfer (excluding this user)
    if phone_changed:
        variants = _phone_lookup_variants(raw_phone_input, target_phone)
        clash = (
            await db.execute(
                select(User).where(User.phone_number.in_(variants), User.id != user.id)
            )
        ).scalars().first()
        if clash:
            info = await _classify_phone_clash(db, clash, target_phone)
            if info["kind"] == "blocked":
                return await _err(
                    info["summary"],
                    status=409,
                    toast_title="Phone Number Conflict",
                )
            elif info["kind"] == "has_history" and not reassign_phone:
                return await _err(
                    f"{info['summary']} Tick 'Transfer phone number from that account' below and click Save to move {target_phone} to this driver.",
                    status=409,
                    toast_title="Confirm Phone Transfer",
                    clash_info=info,
                )
            else:
                reclaimed_label = info["account_label"]
                clash_resolution = await _release_phone_from_clash(db, clash, info["kind"], target_phone)

    # NIC / License / Vehicle number uniqueness (excluding this driver)
    for field, value, label in [
        (Driver.nic_number, nic_number, "NIC"),
        (Driver.license_number, license_number, "License"),
        (Driver.vehicle_number, vehicle_number, "Vehicle number"),
    ]:
        clash = (
            await db.execute(select(Driver).where(field == value, Driver.id != d.id))
        ).scalars().first()
        if clash:
            error, error_link = await _driver_clash(db, label, clash)
            return await _err(
                error,
                status=409,
                toast_title=f"Duplicate {label}",
                error_link=error_link,
            )

    # Photo handling: new upload wins; otherwise keep or clear based on remove_photo
    new_photo_url = await _save_uploaded_photo(profile_photo)
    if new_photo_url:
        user.profile_photo = new_photo_url
    elif remove_photo:
        user.profile_photo = None

    user.phone_number = target_phone
    if phone_changed:
        user.notification_token = None
        if user.role == UserRole.CUSTOMER:
            user.role = UserRole.DRIVER
    user.full_name = full_name
    user.email = email or None

    d.nic_number = nic_number
    set_admin_gender(user, gender, nic_number)
    d.license_number = license_number
    d.vehicle_type = vehicle_type
    d.vehicle_number = vehicle_number
    d.vehicle_model = vehicle_model
    d.vehicle_color = vehicle_color
    d.area = area.strip() if area and area.strip() else None
    d.relative_name = relative_name or None
    d.relative_contact = relative_contact or None
    d.relative_relationship = relative_relationship or None
    d.driver_type = driver_type

    approved_now = bool(is_approved)
    if approved_now:
        if not vehicle_number or not nic_number or not license_number or not full_name:
            return await _err(
                "Cannot approve driver: Full Name, NIC, License, and Vehicle Number are required before approval.",
                toast_title="Missing Required Details",
            )
        if not d.is_approved:
            d.is_approved = True
            d.status = DriverStatus.APPROVED
            d.approved_at = datetime.now(timezone.utc)
    elif not approved_now and d.is_approved:
        d.is_approved = False
        d.is_online = False
        d.status = DriverStatus.SUSPENDED

    # Synchronize primary/active DriverVehicle record
    norm_v_num = re.sub(r'[^A-Z0-9]', '', (d.vehicle_number or '').upper())
    vq = await db.execute(
        select(DriverVehicle).where(DriverVehicle.driver_id == d.id)
    )
    existing_vehs = list(vq.scalars().all())

    target_v = None
    for v in existing_vehs:
        if re.sub(r'[^A-Z0-9]', '', (v.vehicle_number or '').upper()) == norm_v_num:
            target_v = v
            break
    if not target_v:
        for v in existing_vehs:
            if v.is_active:
                target_v = v
                break
    if not target_v and len(existing_vehs) == 1:
        target_v = existing_vehs[0]

    if target_v:
        target_v.vehicle_number = (d.vehicle_number or "").strip().upper()
        target_v.vehicle_type = d.vehicle_type
        target_v.vehicle_model = d.vehicle_model
        target_v.vehicle_color = d.vehicle_color
        target_v.is_active = True
        if d.is_approved:
            target_v.is_approved = True
            if not target_v.approved_at:
                target_v.approved_at = d.approved_at
        for ov in existing_vehs:
            if ov.id != target_v.id:
                ov.is_active = False
    elif d.vehicle_number and d.vehicle_type:
        new_v = DriverVehicle(
            driver_id=d.id,
            vehicle_type=d.vehicle_type,
            vehicle_number=(d.vehicle_number or "").strip().upper(),
            vehicle_model=d.vehicle_model,
            vehicle_color=d.vehicle_color,
            is_approved=bool(d.is_approved),
            is_active=True,
            approved_at=d.approved_at if d.is_approved else None,
        )
        db.add(new_v)
        for ov in existing_vehs:
            ov.is_active = False

    from app.models import DriverDocument
    for kind in ("nic_front", "nic_back", "license_front", "license_back", "vehicle_reg", "insurance", "year_license", "eco_test", "vehicle_front", "vehicle_back", "vehicle_side"):
        file_input = locals().get(f"doc_{kind}")
        if file_input:
            url = await _save_uploaded_doc(file_input, kind)
            if url:
                exq = await db.execute(
                    select(DriverDocument).where(
                        DriverDocument.driver_id == d.id,
                        DriverDocument.document_type == kind,
                    )
                )
                existing = exq.scalars().first()
                if existing:
                    existing.document_url = url
                    existing.is_verified = False
                    existing.verified_by = None
                    existing.verified_at = None
                    existing.uploaded_at = datetime.now(timezone.utc)
                else:
                    doc = DriverDocument(
                        driver_id=d.id,
                        document_type=kind,
                        document_url=url,
                        is_verified=False,
                    )
                    db.add(doc)

    await db.commit()
    if phone_changed:
        if clash_resolution == "reclaimed":
            success_text = f"Phone updated to {target_phone} (removed empty duplicate {reclaimed_label})."
            t_title = "Phone Updated & Linked"
            t_msg = f"Cleared unused {reclaimed_label} and updated login to {target_phone}."
        elif clash_resolution == "archived":
            success_text = f"Phone transferred to {target_phone} (previous {reclaimed_label} login archived)."
            t_title = "Phone Transferred"
            t_msg = f"Moved {target_phone} from {reclaimed_label} to Driver #{d.id}. Driver can now sign in."
        else:
            success_text = f"Driver updated and login phone changed from {old_phone_raw or 'none'} to {target_phone}."
            t_title = "Phone Number Updated"
            t_msg = f"Changed {old_phone_raw or 'phone'} to {target_phone}. Driver can now sign in with the new number."
    else:
        success_text = "Driver updated successfully"
        t_title = "Driver Updated"
        t_msg = f"Saved changes for {user.full_name or 'Driver'} (#{d.id})."

    params = {
        "success": success_text,
        "toast_title": t_title,
        "toast_msg": t_msg,
    }
    if ret and ret.startswith("/admin/") and not ret.startswith(f"/admin/drivers/{driver_id}/edit"):
        params["return_to"] = ret
    redirect_url = f"/admin/drivers/{driver_id}/edit?{urllib.parse.urlencode(params)}"
    return RedirectResponse(url=redirect_url, status_code=303)


def _driver_list_redirect(request: Request, default_url: str = "/admin/drivers") -> RedirectResponse:
    ref = request.headers.get("referer", "")
    if ref:
        try:
            pref = urllib.parse.urlparse(ref)
            if pref.path == "/admin/drivers":
                ref_params = urllib.parse.parse_qs(pref.query)
                def_parsed = urllib.parse.urlparse(default_url)
                def_params = urllib.parse.parse_qs(def_parsed.query)
                ref_params.update(def_params)
                new_query = urllib.parse.urlencode({k: v[0] if isinstance(v, list) else v for k, v in ref_params.items()})
                return RedirectResponse(url=f"/admin/drivers{('?' + new_query) if new_query else ''}", status_code=303)
        except Exception:
            pass
    return RedirectResponse(url=default_url, status_code=303)


@router.post("/drivers/{driver_id}/approve")
async def approve_driver_form(
    driver_id: int,
    request: Request,
    db: AsyncSession = Depends(get_db),
    _: User = Depends(current_admin),
):
    q = await db.execute(select(Driver).where(Driver.id == driver_id))
    d = q.scalars().first()
    if d:
        if not d.vehicle_number or not d.nic_number or not d.license_number:
            return RedirectResponse(url="/admin/drivers?error=Cannot+approve+driver:+registration+details+are+incomplete", status_code=303)
        d.is_approved = True
        d.status = DriverStatus.APPROVED
        d.approved_at = datetime.now(timezone.utc)
        await db.commit()
        try:
            from app.services.ws_manager import manager
            await manager.publish("admin_live", "driver_status_update", {
                "id": d.id,
                "status": "approved",
                "is_approved": True,
            })
        except Exception:
            pass
    return _driver_list_redirect(request, "/admin/drivers?success=Driver+approved+successfully")


@router.post("/drivers/{driver_id}/suspend")
async def suspend_driver_form(
    driver_id: int,
    request: Request,
    db: AsyncSession = Depends(get_db),
    _: User = Depends(current_admin),
):
    q = await db.execute(select(Driver).where(Driver.id == driver_id))
    d = q.scalars().first()
    if d:
        d.is_approved = False
        d.is_online = False
        d.status = DriverStatus.SUSPENDED
        await db.commit()
        try:
            from app.services.ws_manager import manager
            await manager.publish("admin_live", "driver_status_update", {
                "id": d.id,
                "status": "suspended",
                "is_approved": False,
                "is_online": False,
            })
        except Exception:
            pass
    return _driver_list_redirect(request, "/admin/drivers")


@router.post("/drivers/{driver_id}/deactivate")
async def deactivate_driver_form(
    driver_id: int,
    request: Request,
    db: AsyncSession = Depends(get_db),
    _: User = Depends(current_admin),
):
    q = await db.execute(
        select(Driver)
        .options(selectinload(Driver.user))
        .where(Driver.id == driver_id)
    )
    d = q.scalars().first()
    if d:
        d.is_approved = False
        d.is_online = False
        d.status = DriverStatus.SUSPENDED
        if d.user:
            d.user.is_active = False
        await db.commit()
    return _driver_list_redirect(request, "/admin/drivers")


@router.post("/drivers/{driver_id}/activate")
async def activate_driver_form(
    driver_id: int,
    request: Request,
    db: AsyncSession = Depends(get_db),
    _: User = Depends(current_admin),
):
    q = await db.execute(
        select(Driver)
        .options(selectinload(Driver.user))
        .where(Driver.id == driver_id)
    )
    d = q.scalars().first()
    if d:
        if d.user:
            d.user.is_active = True
        await db.commit()
    return _driver_list_redirect(request, "/admin/drivers")


@router.post("/drivers/applications/{id}/read")
async def read_driver_application(
    id: int,
    db: AsyncSession = Depends(get_db),
    _: User = Depends(current_admin),
):
    from app.api.v1.public import DriverApplication
    q = await db.execute(select(DriverApplication).where(DriverApplication.id == id))
    app = q.scalars().first()
    if not app:
        raise HTTPException(status_code=404, detail="Application not found")
    app.is_read = not bool(app.is_read)
    await db.commit()
    return RedirectResponse(url="/admin/drivers?view=applications", status_code=303)


@router.post("/drivers/applications/{id}/delete")
async def delete_driver_application(
    id: int,
    db: AsyncSession = Depends(get_db),
    _: User = Depends(require_superadmin_or_admin),
):
    from app.api.v1.public import DriverApplication
    q = await db.execute(select(DriverApplication).where(DriverApplication.id == id))
    app = q.scalars().first()
    if not app:
        raise HTTPException(status_code=404, detail="Application not found")
    await db.delete(app)
    await db.commit()
    return RedirectResponse(url="/admin/drivers?view=applications", status_code=303)


async def _cleanup_user_references(db: AsyncSession, user_id: int):
    """Safely unlink or remove foreign key references pointing to users.id before deletion."""
    from sqlalchemy import text
    cleanup_statements = [
        # Emergency alerts (reports & acknowledged)
        "UPDATE emergency_alerts SET acknowledged_by = NULL WHERE acknowledged_by = :uid",
        "DELETE FROM emergency_alerts WHERE user_id = :uid",
        # Support tickets / complaints & messages
        "UPDATE complaints SET assigned_to = NULL WHERE assigned_to = :uid",
        "DELETE FROM complaint_messages WHERE sender_user_id = :uid",
        "DELETE FROM complaints WHERE user_id = :uid",
        # Incidents / Safety reports
        "UPDATE incidents SET reported_by_user_id = NULL WHERE reported_by_user_id = :uid",
        # Vendor / Restaurant ownership
        "UPDATE market_vendors SET owner_id = NULL WHERE owner_id = :uid",
        "UPDATE restaurants SET owner_id = NULL WHERE owner_id = :uid",
        # Referrals
        "DELETE FROM referral_bonuses WHERE referred_user_id = :uid OR referrer_user_id = :uid",
        "UPDATE users SET referred_by_user_id = NULL WHERE referred_by_user_id = :uid",
        # Wallet topup requests and transactions
        "UPDATE wallet_topup_requests SET approved_by_id = NULL WHERE approved_by_id = :uid",
        "DELETE FROM wallet_topup_requests WHERE user_id = :uid",
        "DELETE FROM wallet_transactions WHERE user_id = :uid",
        # Driver document verification
        "UPDATE driver_documents SET verified_by = NULL WHERE verified_by = :uid",
        # Saved addresses, corporate memberships, notifications
        "DELETE FROM saved_addresses WHERE user_id = :uid",
        "DELETE FROM corporate_members WHERE user_id = :uid",
        "DELETE FROM notifications WHERE user_id = :uid",
    ]
    for stmt in cleanup_statements:
        try:
            await db.execute(text(stmt), {"uid": user_id})
        except Exception as e:
            logger.warning(f"Cleanup query failed ({stmt}): {e}")


async def _cleanup_driver_references(db: AsyncSession, driver_id: int):
    """Safely unlink or remove foreign key references pointing to drivers.id before deletion."""
    from sqlalchemy import text
    cleanup_statements = [
        "UPDATE market_orders SET driver_id = NULL WHERE driver_id = :did",
        "UPDATE bookings SET driver_id = NULL WHERE driver_id = :did",
        "UPDATE food_orders SET driver_id = NULL WHERE driver_id = :did",
        "DELETE FROM driver_wallet_credits WHERE driver_id = :did",
        "DELETE FROM driver_online_sessions WHERE driver_id = :did",
        "DELETE FROM driver_documents WHERE driver_id = :did",
        "DELETE FROM driver_payouts WHERE driver_id = :did",
        "DELETE FROM driver_vehicles WHERE driver_id = :did",
    ]
    for stmt in cleanup_statements:
        try:
            await db.execute(text(stmt), {"did": driver_id})
        except Exception as e:
            logger.warning(f"Cleanup query failed ({stmt}): {e}")


async def _cleanup_customer_references(db: AsyncSession, customer_id: int):
    """Safely unlink or remove foreign key references pointing to customers.id before deletion."""
    from sqlalchemy import text
    cleanup_statements = [
        "UPDATE bookings SET customer_id = NULL WHERE customer_id = :cid",
        "UPDATE food_orders SET customer_id = NULL WHERE customer_id = :cid",
        "UPDATE market_orders SET customer_id = NULL WHERE customer_id = :cid",
        "UPDATE event_orders SET customer_id = NULL WHERE customer_id = :cid",
        "UPDATE payments SET customer_id = NULL WHERE customer_id = :cid",
        "DELETE FROM customer_cards WHERE customer_id = :cid",
        "DELETE FROM customer_promo_claims WHERE customer_id = :cid",
        "DELETE FROM favorite_restaurants WHERE customer_id = :cid",
        "DELETE FROM loyalty_transactions WHERE customer_id = :cid",
    ]
    for stmt in cleanup_statements:
        try:
            await db.execute(text(stmt), {"cid": customer_id})
        except Exception as e:
            logger.warning(f"Cleanup query failed ({stmt}): {e}")


@router.post("/drivers/{driver_id}/delete")
@router.get("/drivers/{driver_id}/delete")
async def delete_driver_form(
    driver_id: int,
    request: Request,
    db: AsyncSession = Depends(get_db),
    _: User = Depends(require_superadmin_or_admin),
):
    try:
        q = await db.execute(
            select(Driver).options(selectinload(Driver.user)).where(Driver.id == driver_id)
        )
        d = q.scalars().first()
        if not d:
            return _driver_list_redirect(request, "/admin/drivers?error=Driver+not+found")

        user = d.user
        user_id = user.id if user else None

        # 1. Safely unlink/delete all driver-specific references
        await _cleanup_driver_references(db, driver_id)

        # 2. Check if this user also has a customer profile
        has_customer = False
        if user_id:
            cq = await db.execute(select(Customer).where(Customer.user_id == user_id))
            customer = cq.scalars().first()
            if customer:
                has_customer = True

        # 3. Always delete the Driver record
        await db.delete(d)

        # 4. Handle User account:
        # If user is also a Customer, PRESERVE the user account so their customer
        # profile, wallet, market/food orders, and ride history remain intact.
        if has_customer:
            if user and user.role == UserRole.DRIVER:
                user.role = UserRole.CUSTOMER
        else:
            # User only registered as a Driver and has no customer profile,
            # safe to delete user and its general references.
            if user_id:
                await _cleanup_user_references(db, user_id)
            if user:
                await db.delete(user)

        await db.commit()

        # Publish driver removed to live admin feed
        try:
            from app.services.ws_manager import manager
            await manager.publish("admin_live", "driver_status_update", {
                "id": driver_id,
                "status": "deleted",
                "is_approved": False,
            })
        except Exception:
            pass

        return _driver_list_redirect(request, "/admin/drivers?success=Driver+deleted+successfully")
    except Exception as e:
        logger.error(f"Error deleting driver {driver_id}: {e}", exc_info=True)
        await db.rollback()
        return _driver_list_redirect(request, "/admin/drivers?error=Failed+to+delete+driver")



@router.get("/customers", response_class=HTMLResponse)
async def admin_customers(
    request: Request,
    page: int = 1,
    db: AsyncSession = Depends(get_db),
    _: User = Depends(current_admin),
):
    limit = 50
    offset = (page - 1) * limit

    total = (await db.execute(select(func.count(Customer.id)))).scalar() or 0
    total_pages = (total + limit - 1) // limit

    q = await db.execute(
        select(Customer)
        .options(selectinload(Customer.user))
        .order_by(Customer.id.desc())
        .offset(offset)
        .limit(limit)
    )
    customers = q.scalars().all()

    cust_ids = [c.id for c in customers]
    ride_counts = {}
    if cust_ids:
        rc_q = await db.execute(
            select(Booking.customer_id, func.count(Booking.id))
            .where(Booking.customer_id.in_(cust_ids), Booking.status == BookingStatus.COMPLETED)
            .group_by(Booking.customer_id)
        )
        ride_counts = dict(rc_q.all())

    for c in customers:
        c.completed_rides = ride_counts.get(c.id, c.user.total_rides if (c.user and c.user.total_rides) else 0)

    start_idx = (page - 1) * limit + 1 if total > 0 else 0
    end_idx = min(page * limit, total)
    page_range = list(range(max(1, page - 3), min(total_pages, page + 3) + 1))

    return templates.TemplateResponse(
        request, "customers.html",
        {
            "request": request,
            "active_page": "customers",
            "customers": customers,
            "page": page,
            "total_pages": total_pages,
            "total_customers": total,
            "start_idx": start_idx,
            "end_idx": end_idx,
            "page_range": page_range,
        },
    )


# ─── Riders ──────────────────────────────────────────────────────────────────

@router.get("/riders", response_class=HTMLResponse)
async def admin_riders(
    request: Request,
    page: int = 1,
    status: str = "all",
    search: str = "",
    view: str = "riders",
    db: AsyncSession = Depends(get_db),
    _: User = Depends(current_admin),
):
    from sqlalchemy import or_, and_
    from app.api.v1.public import UserPreregistration

    limit = 50
    offset = (page - 1) * limit

    # Base stat counts (full table, ignore current filters)
    total_riders = (await db.execute(select(func.count(Customer.id)))).scalar() or 0
    active_riders = (
        await db.execute(
            select(func.count(Customer.id)).join(Customer.user).where(User.is_active == True)
        )
    ).scalar() or 0
    inactive_riders = total_riders - active_riders

    today_start_utc, today_end_utc = colombo_today_utc_bounds()
    joined_today = (
        await db.execute(
            select(func.count(Customer.id))
            .join(Customer.user)
            .where(User.created_at >= today_start_utc, User.created_at < today_end_utc)
        )
    ).scalar() or 0
    
    total_preregs = (await db.execute(select(func.count(UserPreregistration.id)))).scalar() or 0
    unread_preregs = (
        await db.execute(
            select(func.count(UserPreregistration.id)).where(UserPreregistration.is_read == False)
        )
    ).scalar() or 0

    stats = {
        "total_riders": total_riders,
        "active_riders": active_riders,
        "inactive_riders": inactive_riders,
        "joined_today": joined_today,
        "total_preregs": total_preregs,
        "unread_preregs": unread_preregs,
    }

    if view == "preregistrations":
        stmt = select(UserPreregistration)
        if search:
            s = f"%{search}%"
            stmt = stmt.where(
                or_(
                    UserPreregistration.full_name.ilike(s),
                    UserPreregistration.email.ilike(s),
                    UserPreregistration.mobile.ilike(s),
                    UserPreregistration.city.ilike(s),
                )
            )
            
        count_stmt = select(func.count(UserPreregistration.id))
        if search:
            s = f"%{search}%"
            count_stmt = count_stmt.where(
                or_(
                    UserPreregistration.full_name.ilike(s),
                    UserPreregistration.email.ilike(s),
                    UserPreregistration.mobile.ilike(s),
                    UserPreregistration.city.ilike(s),
                )
            )
        total = (await db.execute(count_stmt)).scalar() or 0
        total_pages = (total + limit - 1) // limit
        
        preregs_q = await db.execute(
            stmt.order_by(UserPreregistration.id.desc()).offset(offset).limit(limit)
        )
        preregistrations = preregs_q.scalars().all()
        riders = []
    else:
        # Build filter conditions on the User join
        conditions = []
        if status == "active":
            conditions.append(User.is_active == True)
        elif status == "inactive":
            conditions.append(User.is_active == False)
        if search:
            s = f"%{search}%"
            conditions.append(
                or_(
                    User.full_name.ilike(s),
                    User.phone_number.ilike(s),
                    User.email.ilike(s),
                )
            )

        base_stmt = (
            select(Customer)
            .join(Customer.user)
            .options(selectinload(Customer.user))
        )
        if conditions:
            base_stmt = base_stmt.where(and_(*conditions))

        total = (await db.execute(
            select(func.count()).select_from(base_stmt.subquery())
        )).scalar() or 0

        riders_q = await db.execute(
            base_stmt.order_by(Customer.id.desc()).offset(offset).limit(limit)
        )
        riders = riders_q.scalars().all()

        cust_ids = [c.id for c in riders]
        ride_counts = {}
        if cust_ids:
            rc_q = await db.execute(
                select(Booking.customer_id, func.count(Booking.id))
                .where(Booking.customer_id.in_(cust_ids), Booking.status == BookingStatus.COMPLETED)
                .group_by(Booking.customer_id)
            )
            ride_counts = dict(rc_q.all())

        for c in riders:
            c.completed_rides = ride_counts.get(c.id, c.user.total_rides if (c.user and c.user.total_rides) else 0)

        total_pages = (total + limit - 1) // limit
        preregistrations = []

    start_idx = (page - 1) * limit + 1 if total > 0 else 0
    end_idx = min(page * limit, total)
    page_range = list(range(max(1, page - 3), min(total_pages, page + 3) + 1))

    return templates.TemplateResponse(
        request, "riders.html",
        {
            "request": request,
            "active_page": "riders",
            "riders": riders,
            "preregistrations": preregistrations,
            "page": page,
            "total_pages": total_pages,
            "total_riders": total_riders,
            "active_riders": active_riders,
            "inactive_riders": inactive_riders,
            "joined_today": joined_today,
            "start_idx": start_idx,
            "end_idx": end_idx,
            "page_range": page_range,
            "status": status,
            "search": search,
            "view": view,
            "stats": stats,
        },
    )


@router.post("/riders/preregister/{id}/read")
async def read_user_preregister(
    id: int,
    db: AsyncSession = Depends(get_db),
    _: User = Depends(current_admin),
):
    from app.api.v1.public import UserPreregistration
    q = await db.execute(select(UserPreregistration).where(UserPreregistration.id == id))
    app = q.scalars().first()
    if not app:
        raise HTTPException(status_code=404, detail="Preregistration not found")
    app.is_read = not bool(app.is_read)
    await db.commit()
    return RedirectResponse(url="/admin/riders?view=preregistrations", status_code=303)


@router.post("/riders/preregister/{id}/delete")
async def delete_user_preregister(
    id: int,
    db: AsyncSession = Depends(get_db),
    _: User = Depends(require_superadmin_or_admin),
):
    from app.api.v1.public import UserPreregistration
    q = await db.execute(select(UserPreregistration).where(UserPreregistration.id == id))
    app = q.scalars().first()
    if not app:
        raise HTTPException(status_code=404, detail="Preregistration not found")
    await db.delete(app)
    await db.commit()
    return RedirectResponse(url="/admin/riders?view=preregistrations", status_code=303)


@router.get("/riders/export")
async def admin_riders_export(
    db: AsyncSession = Depends(get_db),
    _: User = Depends(current_admin),
):
    import csv
    import io
    from fastapi.responses import StreamingResponse

    q = await db.execute(
        select(Customer).options(selectinload(Customer.user)).order_by(Customer.id.desc())
    )
    riders = q.scalars().all()

    cust_ids = [c.id for c in riders]
    ride_counts = {}
    if cust_ids:
        rc_q = await db.execute(
            select(Booking.customer_id, func.count(Booking.id))
            .where(Booking.customer_id.in_(cust_ids), Booking.status == BookingStatus.COMPLETED)
            .group_by(Booking.customer_id)
        )
        ride_counts = dict(rc_q.all())

    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(["ID", "Name", "Email", "Phone", "Total Rides", "Wallet Balance", "Gold Member", "Status", "Joined"])
    for c in riders:
        u = c.user
        rides_count = ride_counts.get(c.id, u.total_rides if (u and u.total_rides) else 0)
        writer.writerow([
            c.id,
            u.full_name or "",
            u.email or "",
            u.phone_number or "",
            rides_count,
            0.0,
            "Yes" if c.gold_member else "No",
            "Active" if u.is_active else "Inactive",
            u.created_at.strftime("%Y-%m-%d") if u.created_at else "",
        ])

    output.seek(0)
    return StreamingResponse(
        iter([output.getvalue()]),
        media_type="text/csv",
        headers={"Content-Disposition": "attachment; filename=riders.csv"},
    )


@router.post("/riders/{customer_id}/deactivate")
async def admin_rider_deactivate(
    customer_id: int,
    db: AsyncSession = Depends(get_db),
    _: User = Depends(current_admin),
):
    q = await db.execute(
        select(Customer).options(selectinload(Customer.user)).where(Customer.id == customer_id)
    )
    c = q.scalars().first()
    if c and c.user:
        c.user.is_active = False
        await db.commit()
    return RedirectResponse(url="/admin/riders", status_code=303)


@router.post("/riders/{customer_id}/gender")
async def admin_rider_gender(
    request: Request,
    customer_id: int,
    gender: Optional[str] = Form(None),
    back: str = Form("/admin/riders"),
    db: AsyncSession = Depends(get_db),
    _: User = Depends(current_admin),
):
    if not gender:
        try:
            body = await request.json()
            if isinstance(body, dict):
                gender = body.get("gender")
                back = body.get("back", back)
        except Exception:
            pass
    if not gender:
        gender = "none"

    q = await db.execute(
        select(Customer).options(selectinload(Customer.user).selectinload(User.driver_profile))
        .where(Customer.id == customer_id)
    )
    c = q.scalars().first()
    if c and c.user:
        nic = c.user.driver_profile.nic_number if c.user.driver_profile else None
        set_admin_gender(c.user, gender if gender in ("female", "male") else ("auto" if nic else "none"), nic)
        await db.commit()

    accept = request.headers.get("accept", "")
    x_requested_with = request.headers.get("x-requested-with", "")
    if "application/json" in accept or x_requested_with == "XMLHttpRequest":
        if not (c and c.user):
            return JSONResponse({"success": False, "error": "Rider not found"}, status_code=404)
        source = c.user.gender_source
        source_labels = {'self': 'by rider', 'admin': 'by admin', 'nic': 'from NIC'}
        return JSONResponse({
            "success": True,
            "gender": c.user.gender,
            "gender_source": source,
            "gender_source_label": source_labels.get(source, '') if source else ''
        })

    return RedirectResponse(url=back if back.startswith("/admin/riders") else "/admin/riders", status_code=303)


@router.post("/riders/{customer_id}/activate")
async def admin_rider_activate(
    customer_id: int,
    db: AsyncSession = Depends(get_db),
    _: User = Depends(current_admin),
):
    q = await db.execute(
        select(Customer).options(selectinload(Customer.user)).where(Customer.id == customer_id)
    )
    c = q.scalars().first()
    if c and c.user:
        c.user.is_active = True
        await db.commit()
    return RedirectResponse(url="/admin/riders", status_code=303)


@router.post("/riders/{customer_id}/delete")
@router.get("/riders/{customer_id}/delete")
async def admin_rider_delete(
    customer_id: int,
    db: AsyncSession = Depends(get_db),
    _: User = Depends(require_superadmin_or_admin),
):
    try:
        q = await db.execute(
            select(Customer).options(selectinload(Customer.user)).where(Customer.id == customer_id)
        )
        c = q.scalars().first()
        if c:
            user = c.user
            user_id = user.id if user else None

            await _cleanup_customer_references(db, customer_id)
            if user_id:
                await _cleanup_user_references(db, user_id)

            await db.delete(c)
            if user:
                await db.delete(user)
            await db.commit()
    except Exception as e:
        logger.error(f"Error deleting rider {customer_id}: {e}", exc_info=True)
        await db.rollback()
    return RedirectResponse(url="/admin/riders", status_code=303)


def _script_json(data) -> str:
    """JSON for a <script type="application/json"> block. Addresses are typed by customers,
    so "</script>" in one must not end the block."""
    import json

    return (
        json.dumps(data)
        .replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace("&", "\\u0026")
    )


def _admin_booking_stops(b: Booking) -> list[dict]:
    """The stops between pickup and drop, in order. Booking.stops must be loaded."""
    return [
        {
            "order": st.order_index,
            "address": st.address or f"Stop {st.order_index}",
            "lat": float(st.lat) if st.lat is not None else None,
            "lng": float(st.lng) if st.lng is not None else None,
            "departed": st.departed_at is not None,
        }
        for st in (b.stops or [])
    ]


def _admin_stops_fee(b: Booking) -> float:
    fb = b.fare_breakdown if isinstance(b.fare_breakdown, dict) else {}
    try:
        return round(float(fb.get("stops_fee") or 0), 2)
    except (TypeError, ValueError):
        return 0.0


@router.get("/bookings", response_class=HTMLResponse)
async def admin_bookings(
    request: Request,
    page: int = 1,
    start: str = "",
    end: str = "",
    status: str = "all",
    lady: str = "",
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(current_admin),
):
    from sqlalchemy import and_

    show_totals = can_see_business_totals(admin)
    limit = 50
    lady = "1" if lady == "1" else ""
    offset = (page - 1) * limit

    # Build query base. Rides exclude both parcel services (flash + courier),
    # each of which has its own admin page.
    base_where = [Booking.is_flash == False, Booking.is_courier == False]

    # Parse dates with Colombo timezone
    start_dt = None
    end_dt = None
    if start:
        try:
            start_d = datetime.strptime(start.strip(), "%Y-%m-%d")
            start_dt = datetime(start_d.year, start_d.month, start_d.day, 0, 0, 0, tzinfo=COLOMBO_TZ).astimezone(timezone.utc)
            base_where.append(Booking.booked_at >= start_dt)
        except ValueError:
            pass
    if end:
        try:
            end_d = datetime.strptime(end.strip(), "%Y-%m-%d")
            end_dt = datetime(end_d.year, end_d.month, end_d.day, 23, 59, 59, 999999, tzinfo=COLOMBO_TZ).astimezone(timezone.utc)
            base_where.append(Booking.booked_at <= end_dt)
        except ValueError:
            pass
    if lady:
        base_where.append(Booking.lady_driver_requested == True)  # noqa: E712

    # Active bookings (not paginated, needed for live map tracking)
    active_statuses = [
        BookingStatus.SEARCHING,
        BookingStatus.ACCEPTED,
        BookingStatus.ARRIVED,
        BookingStatus.STARTED,
    ]
    active_q = await db.execute(
        select(Booking)
        .options(
            selectinload(Booking.customer).selectinload(Customer.user),
            selectinload(Booking.driver).selectinload(Driver.user),
            selectinload(Booking.stops),
        )
        .where(
            Booking.is_flash == False,
            Booking.is_courier == False,
            Booking.status.in_(active_statuses),
        )
        .order_by(desc(Booking.id))
    )
    active_bookings = active_q.scalars().all()

    # KPI summary stats (calculated based on date filters). Not worked out for
    # data entry staff, who don't see the KPI cards (can_see_business_totals).
    stat_total = stat_completed = stat_cancelled = stat_revenue = stat_rated = stat_avg_rating = stat_lady = 0
    if show_totals:
        stats_q = await db.execute(
            select(
                func.count(Booking.id),
                func.count(Booking.id).filter(Booking.status == BookingStatus.COMPLETED),
                func.count(Booking.id).filter(Booking.status == BookingStatus.CANCELLED),
                func.coalesce(func.sum(Booking.final_amount).filter(Booking.status == BookingStatus.COMPLETED), 0),
                func.count(Booking.id).filter(Booking.customer_rating.is_not(None)),
                func.coalesce(func.avg(Booking.customer_rating).filter(Booking.customer_rating.is_not(None)), 0),
                func.count(Booking.id).filter(Booking.lady_driver_requested == True),  # noqa: E712
            )
            .where(and_(*base_where))
        )
        stat_total, stat_completed, stat_cancelled, stat_revenue, stat_rated, stat_avg_rating, stat_lady = stats_q.one()

    # Table query conditions (base + optional status filter)
    table_where = list(base_where)
    if status == "rated":
        table_where.append(Booking.customer_rating.is_not(None))
    elif status == "unrated":
        table_where.append(and_(Booking.status == BookingStatus.COMPLETED, Booking.customer_rating.is_(None)))
    elif status and status != "all":
        table_where.append(Booking.status == status)

    # Total count of filtered bookings
    total_q = await db.execute(
        select(func.count(Booking.id)).where(and_(*table_where))
    )
    total_bookings = total_q.scalar() or 0
    total_pages = (total_bookings + limit - 1) // limit

    # Paginated bookings for the table
    q = await db.execute(
        select(Booking)
        .options(
            selectinload(Booking.customer).selectinload(Customer.user),
            selectinload(Booking.driver).selectinload(Driver.user),
            selectinload(Booking.stops),
        )
        .where(and_(*table_where))
        .order_by(desc(Booking.id))
        .offset(offset)
        .limit(limit)
    )
    bookings = q.scalars().all()

    start_idx = (page - 1) * limit + 1 if total_bookings > 0 else 0
    end_idx = min(page * limit, total_bookings)
    page_range = list(range(max(1, page - 3), min(total_pages, page + 3) + 1))

    import json

    def _serialize_booking(b):
        return {
            "id": b.id,
            "booking_ref": b.booking_ref,
            "status": b.status.value if hasattr(b.status, "value") else str(b.status),
            "service_type": b.service_type or "car",
            "pickup_lat": float(b.pickup_lat) if b.pickup_lat is not None else None,
            "pickup_lng": float(b.pickup_lng) if b.pickup_lng is not None else None,
            "pickup_address": b.pickup_address or "Pickup Location",
            "drop_lat": float(b.drop_lat) if b.drop_lat is not None else None,
            "drop_lng": float(b.drop_lng) if b.drop_lng is not None else None,
            "drop_address": b.drop_address or "Drop Location",
            "customer_name": (b.customer.user.full_name or b.customer.user.phone_number) if b.customer and b.customer.user else "Customer",
            "customer_phone": b.customer.user.phone_number if b.customer and b.customer.user else "",
            "driver_id": b.driver.id if b.driver else None,
            "driver_name": b.driver.user.full_name if b.driver and b.driver.user else "Driver",
            "driver_phone": b.driver.user.phone_number if b.driver and b.driver.user else "",
            "vehicle_type": (b.driver.vehicle_type if b.driver and b.driver.vehicle_type else b.service_type) or "car",
            "vehicle_number": b.driver.vehicle_number if b.driver else "",
            "driver_lat": float(b.driver.current_lat) if b.driver and b.driver.current_lat is not None else None,
            "driver_lng": float(b.driver.current_lng) if b.driver and b.driver.current_lng is not None else None,
            "driver_heading": float(b.driver.current_heading) if b.driver and b.driver.current_heading is not None else 0.0,
            "driver_location_at": b.driver.last_location_update.isoformat(timespec="seconds") if b.driver and b.driver.last_location_update else None,
            "driver_accepted_lat": float(b.driver_accepted_lat) if b.driver_accepted_lat is not None else None,
            "driver_accepted_lng": float(b.driver_accepted_lng) if b.driver_accepted_lng is not None else None,
            "fare": float(b.final_amount or 0),
            "distance_km": float(b.distance_km or 0),
            "duration_min": int(b.duration_min or 0),
            "lady_driver_requested": bool(b.lady_driver_requested),
            "booked_at": b.booked_at.isoformat() if b.booked_at else "",
            "route_version": route_service.version(b),
            "stops": _admin_booking_stops(b),
            "stops_fee": _admin_stops_fee(b),
        }

    active_bookings_json = _script_json([_serialize_booking(b) for b in active_bookings])
    table_bookings_json = _script_json([_serialize_booking(b) for b in bookings])
    online_drivers_json = "[]"

    return templates.TemplateResponse(
        request, "bookings.html",
        {
            "request": request,
            "active_page": "bookings",
            "bookings": bookings,
            "active_bookings": active_bookings,
            "active_bookings_json": active_bookings_json,
            "table_bookings_json": table_bookings_json,
            "online_drivers_json": online_drivers_json,
            "online_drivers_count": 0,
            "page": page,
            "total_pages": total_pages,
            "total_bookings": total_bookings,
            "start_idx": start_idx,
            "end_idx": end_idx,
            "page_range": page_range,
            "start_date": start,
            "end_date": end,
            "status": status,
            "lady": lady,
            "show_totals": show_totals,
            "stat_lady": stat_lady or 0,
            "stat_total": stat_total,
            "stat_completed": stat_completed,
            "stat_cancelled": stat_cancelled,
            "stat_revenue": stat_revenue,
            "stat_rated": stat_rated,
            "stat_avg_rating": float(stat_avg_rating or 0),
            "google_maps_api_key": (settings.GOOGLE_MAPS_BROWSER_KEY or settings.GOOGLE_MAPS_API_KEY or ""),
        },
    )


@router.get("/bookings/feed")
async def admin_bookings_feed(
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(current_admin),
):
    """Real-time JSON feed for the live tracking and bookings page.
    Enables seamless in-place DOM & map updates without full page reloads.
    `stats` carries the totals only for super admins and admins
    (can_see_business_totals); data entry staff get `active_count` alone.
    """
    active_statuses = [
        BookingStatus.SEARCHING,
        BookingStatus.ACCEPTED,
        BookingStatus.ARRIVED,
        BookingStatus.STARTED,
    ]
    active_q = await db.execute(
        select(Booking)
        .options(
            selectinload(Booking.customer).selectinload(Customer.user),
            selectinload(Booking.driver).selectinload(Driver.user),
            selectinload(Booking.stops),
        )
        .where(
            Booking.is_flash == False,
            Booking.is_courier == False,
            Booking.status.in_(active_statuses),
        )
        .order_by(desc(Booking.id))
    )
    active_bookings = active_q.scalars().all()

    recent_q = await db.execute(
        select(Booking)
        .options(
            selectinload(Booking.customer).selectinload(Customer.user),
            selectinload(Booking.driver).selectinload(Driver.user),
            selectinload(Booking.stops),
        )
        .where(Booking.is_flash == False, Booking.is_courier == False)
        .order_by(desc(Booking.id))
        .limit(50)
    )
    recent_bookings = recent_q.scalars().all()

    stats = {"active_count": len(active_bookings)}
    if can_see_business_totals(admin):
        kpi_q = await db.execute(
            select(
                func.count(Booking.id),
                func.count(Booking.id).filter(Booking.status == BookingStatus.COMPLETED),
                func.count(Booking.id).filter(Booking.status == BookingStatus.CANCELLED),
                func.coalesce(func.sum(Booking.final_amount).filter(Booking.status == BookingStatus.COMPLETED), 0),
            ).where(Booking.is_flash == False, Booking.is_courier == False)
        )
        total, completed, cancelled, revenue = kpi_q.one()
        stats.update({
            "total": total or 0,
            "completed": completed or 0,
            "cancelled": cancelled or 0,
            "revenue": float(revenue or 0),
        })

    def _fmt_booking(b):
        return {
            "id": b.id,
            "booking_ref": b.booking_ref,
            "status": b.status.value if hasattr(b.status, "value") else str(b.status),
            "service_type": b.service_type or "car",
            "pickup_lat": float(b.pickup_lat) if b.pickup_lat is not None else None,
            "pickup_lng": float(b.pickup_lng) if b.pickup_lng is not None else None,
            "pickup_address": b.pickup_address or "Pickup Location",
            "drop_lat": float(b.drop_lat) if b.drop_lat is not None else None,
            "drop_lng": float(b.drop_lng) if b.drop_lng is not None else None,
            "drop_address": b.drop_address or "Drop Location",
            "customer_name": (b.customer.user.full_name or b.customer.user.phone_number) if b.customer and b.customer.user else "Customer",
            "customer_phone": b.customer.user.phone_number if b.customer and b.customer.user else "",
            "driver_id": b.driver.id if b.driver else None,
            "driver_name": b.driver.user.full_name if b.driver and b.driver.user else None,
            "driver_phone": b.driver.user.phone_number if b.driver and b.driver.user else "",
            "vehicle_type": (b.driver.vehicle_type if b.driver and b.driver.vehicle_type else b.service_type) or "car",
            "vehicle_number": b.driver.vehicle_number if b.driver else "",
            "driver_lat": float(b.driver.current_lat) if b.driver and b.driver.current_lat is not None else None,
            "driver_lng": float(b.driver.current_lng) if b.driver and b.driver.current_lng is not None else None,
            "driver_heading": float(b.driver.current_heading) if b.driver and b.driver.current_heading is not None else 0.0,
            "driver_location_at": b.driver.last_location_update.isoformat(timespec="seconds") if b.driver and b.driver.last_location_update else None,
            "driver_accepted_lat": float(b.driver_accepted_lat) if b.driver_accepted_lat is not None else None,
            "driver_accepted_lng": float(b.driver_accepted_lng) if b.driver_accepted_lng is not None else None,
            "fare": float(b.final_amount or 0),
            "distance_km": float(b.distance_km or 0),
            "duration_min": int(b.duration_min or 0),
            "customer_rating": float(b.customer_rating) if b.customer_rating is not None else None,
            "customer_feedback": b.customer_feedback or "",
            "promo_code": b.promo_code or "",
            "lady_driver_requested": bool(b.lady_driver_requested),
            "booked_at": format_colombo_dt(b.booked_at, "%Y-%m-%d %H:%M") if b.booked_at else "",
            "route_version": route_service.version(b),
            "stops": _admin_booking_stops(b),
            "stops_fee": _admin_stops_fee(b),
        }

    return {
        "active_bookings": [_fmt_booking(b) for b in active_bookings],
        "online_drivers": [],
        "online_drivers_count": 0,
        "recent_bookings": [_fmt_booking(b) for b in recent_bookings],
        "stats": stats,
    }


def _route_for_map(route: Optional[dict]) -> Optional[dict]:
    if not route or not route.get("polyline"):
        return None
    return {
        "points": [[lat, lng] for lat, lng in maps_service.decode_polyline(route["polyline"])],
        "distance_m": route.get("distance_m"),
        "duration_s": route.get("duration_s"),
    }


@router.get("/bookings/{booking_id}/route")
async def admin_booking_route(
    booking_id: int,
    db: AsyncSession = Depends(get_db),
    _: User = Depends(current_admin),
):
    """The road route the driver and customer apps already have for this ride, for the
    map on the Bookings page. Never asks Google: when nothing is stored the page works
    the route out itself."""
    b = (await db.execute(select(Booking).where(Booking.id == booking_id))).scalars().first()
    if not b:
        raise HTTPException(status_code=404, detail="Booking not found")
    found = route_service.stored(b)
    return {
        **found,
        "status": b.status.value,
        "route": _route_for_map(found["route"]),
        "trip": _route_for_map(found["trip"]),
    }


@router.post("/bookings/{booking_id}/cancel")
async def admin_cancel_booking(
    booking_id: int,
    request: Request,
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(current_admin),
):
    """Admin cancel active booking with automatic real-time sync to customer & driver."""
    from fastapi.responses import JSONResponse
    from app.models import Booking, Customer, Driver, Notification
    from app.services.ws_manager import manager
    from app.services.matching_service import (
        find_all_nearby_drivers,
        dispatch_vehicles,
        drivers_for_customer,
    )
    from app.services.gender_service import is_passenger_trip
    from app.api.v1.bookings import get_search_radius_for_service, _customer_gender
    from app.services.loyalty_service import refund_redeemed_points
    from app.services import passenger_location_service

    reason = "Cancelled by Ziggo Admin"
    try:
        content_type = request.headers.get("content-type", "")
        if "application/json" in content_type:
            body = await request.json()
            if isinstance(body, dict) and body.get("reason"):
                reason = str(body["reason"]).strip()
        else:
            form = await request.form()
            if form.get("reason"):
                reason = str(form["reason"]).strip()
    except Exception:
        pass

    if len(reason) > 255:
        reason = reason[:252] + "..."

    q = await db.execute(
        select(Booking)
        .options(
            selectinload(Booking.customer).selectinload(Customer.user),
            selectinload(Booking.driver).selectinload(Driver.user),
        )
        .where(Booking.id == booking_id)
    )
    b = q.scalars().first()
    if not b:
        return JSONResponse({"ok": False, "detail": "Booking not found"}, status_code=404)

    active_statuses = (
        BookingStatus.SEARCHING,
        BookingStatus.ACCEPTED,
        BookingStatus.ARRIVED,
        BookingStatus.STARTED,
    )
    if b.status not in active_statuses:
        return JSONResponse(
            {
                "ok": False,
                "detail": f"Cannot cancel booking: current status is {b.status.value.upper()}",
            },
            status_code=400,
        )

    now = datetime.now(timezone.utc)
    b.status = BookingStatus.CANCELLED
    b.cancelled_at = now
    b.cancelled_by = "admin"
    b.cancellation_reason = reason

    # Clear passenger live location sharing if active
    passenger_stopped = passenger_location_service.clear(b)

    # Refund redeemed loyalty points if any were applied
    await refund_redeemed_points(
        db, b,
        source_kind="booking",
        description=f"Refund — {b.booking_ref} cancelled by admin",
    )

    await db.commit()
    await db.refresh(b)

    reason_msg = f" Reason: {reason}" if reason else ""

    # 1. Real-time sync to Customer
    if b.customer and b.customer.user_id:
        customer_payload = {
            "booking_id": b.id,
            "status": "cancelled",
            "booking_ref": b.booking_ref,
            "reason": b.cancellation_reason,
            "cancelled_by": "admin",
        }
        await manager.send(b.customer.user_id, "booking_update", customer_payload)
        db.add(
            Notification(
                user_id=b.customer.user_id,
                title="Ride Cancelled by Admin",
                body=f"Booking {b.booking_ref} was cancelled by Ziggo Admin.{reason_msg}",
                type="ride_update",
            )
        )

    # 2. Real-time sync to Driver (if assigned) or searching drivers
    if b.driver and b.driver.user_id:
        driver_payload = {
            "booking_id": b.id,
            "status": "cancelled",
            "reason": b.cancellation_reason,
            "cancelled_by": "admin",
            "booking_ref": b.booking_ref,
        }
        await manager.send(b.driver.user_id, "booking_update", driver_payload)
        db.add(
            Notification(
                user_id=b.driver.user_id,
                title="Ride Cancelled by Admin",
                body=f"Booking {b.booking_ref} was cancelled by Ziggo Admin.{reason_msg}",
                type="ride_cancelled",
                data=f'{{"booking_id":{b.id},"booking_ref":"{b.booking_ref}"}}',
            )
        )

        try:
            dispatch_vehicle = None if (b.is_flash or b.is_courier) else b.service_type
            max_radius = await get_search_radius_for_service(db, dispatch_vehicle)
            other_drivers = await find_all_nearby_drivers(
                db,
                float(b.pickup_lat),
                float(b.pickup_lng),
                dispatch_vehicles(b),
                max_distance_km=max_radius,
                exclude_driver_id=b.driver_id,
            )
            for od in other_drivers:
                await manager.send(
                    od.user_id,
                    "ride_taken",
                    {"booking_id": b.id, "booking_ref": b.booking_ref},
                )
        except Exception as e:
            logger.error(f"[admin_cancel] error notifying other drivers: {e}")

    elif b.driver_id is None:
        try:
            dispatch_vehicle = None if (b.is_flash or b.is_courier) else b.service_type
            max_radius = await get_search_radius_for_service(db, dispatch_vehicle)
            nearby = await find_all_nearby_drivers(
                db,
                float(b.pickup_lat),
                float(b.pickup_lng),
                dispatch_vehicles(b),
                max_distance_km=max_radius,
                exclude_driver_id=None,
            )
            cust_gender = await _customer_gender(db, b.customer_id)
            nearby = await drivers_for_customer(
                db, nearby, cust_gender, b.lady_driver_requested,
                is_passenger_trip(b.is_flash, b.is_courier),
            )
            for nd in nearby:
                db.add(
                    Notification(
                        user_id=nd.user_id,
                        title="Ride Request Cancelled",
                        body=f"Ride request {b.booking_ref} was cancelled by Ziggo Admin.{reason_msg}",
                        type="ride_cancelled",
                        data=f'{{"booking_id":{b.id},"booking_ref":"{b.booking_ref}"}}',
                    )
                )
                await manager.send(
                    nd.user_id,
                    "booking_cancelled",
                    {
                        "booking_id": b.id,
                        "booking_ref": b.booking_ref,
                        "reason": b.cancellation_reason,
                        "cancelled_by": "admin",
                    },
                )
        except Exception as e:
            logger.error(f"[admin_cancel] error notifying searching drivers: {e}")

    await db.commit()

    # 3. Broadcast to admin live feed
    try:
        await manager.publish("admin_live", "booking_status_update", {
            "booking_id": b.id,
            "booking_ref": b.booking_ref,
            "status": "cancelled",
            "cancelled_by": "admin",
            "reason": b.cancellation_reason,
            "amount": float(b.final_amount or 0),
        })
    except Exception as e:
        logger.error(f"[admin_cancel] admin_live publish error: {e}")

    if passenger_stopped:
        try:
            await manager.publish(passenger_location_service.ADMIN_TOPIC, "customer_location_stopped", {"booking_id": b.id})
        except Exception as e:
            logger.error(f"[admin_cancel] passenger_location_service publish error: {e}")

    return JSONResponse({
        "ok": True,
        "booking_id": b.id,
        "booking_ref": b.booking_ref,
        "status": "cancelled",
        "message": f"Booking {b.booking_ref} has been cancelled successfully.",
    })


@router.get("/bookings/{booking_id}/dispatch-logs")
async def get_booking_dispatch_logs(
    booking_id: int,
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(current_admin),
):
    from fastapi.responses import JSONResponse
    from app.models import Booking, Customer, Driver, BookingDispatchLog, Notification
    from sqlalchemy.orm import selectinload

    q = await db.execute(
        select(Booking)
        .options(
            selectinload(Booking.customer).selectinload(Customer.user),
            selectinload(Booking.driver).selectinload(Driver.user),
        )
        .where(Booking.id == booking_id)
    )
    b = q.scalars().first()
    if not b:
        return JSONResponse({"ok": False, "detail": "Booking not found"}, status_code=404)

    logs_q = await db.execute(
        select(BookingDispatchLog)
        .options(selectinload(BookingDispatchLog.driver).selectinload(Driver.user))
        .where(BookingDispatchLog.booking_id == booking_id)
        .order_by(BookingDispatchLog.id.asc())
    )
    logs = logs_q.scalars().all()

    alerted_drivers = []
    skipped_drivers = []

    if logs:
        for l in logs:
            drv = l.driver
            u = drv.user if drv else None
            drv_name = (u.full_name or u.phone_number) if u else f"Driver #{l.driver_id}"
            drv_phone = u.phone_number if u else "-"
            veh_info = f"{drv.vehicle_type or 'Vehicle'} • {drv.vehicle_number or ''}" if drv else "-"
            
            resp_sec = None
            if l.responded_at and l.created_at:
                resp_sec = max(0, int((l.responded_at - l.created_at).total_seconds()))

            rec = {
                "driver_id": l.driver_id,
                "name": drv_name,
                "phone": drv_phone,
                "vehicle": veh_info,
                "distance_km": float(l.distance_km) if l.distance_km is not None else None,
                "status": l.status,
                "delivery_channel": getattr(l, "delivery_channel", None),
                "disqualification_reason": l.disqualification_reason,
                "offered_at": l.created_at.isoformat() if l.created_at else None,
                "responded_at": l.responded_at.isoformat() if l.responded_at else None,
                "responded_seconds": resp_sec,
            }
            if l.was_alerted:
                alerted_drivers.append(rec)
            else:
                skipped_drivers.append(rec)
    else:
        # Fallback for historical bookings: check Notification table
        notifs_q = await db.execute(
            select(Notification)
            .where(
                Notification.type.in_(("ride_request", "next_ride_request")),
                Notification.data.like(f'%"booking_id":{booking_id}%'),
            )
            .order_by(Notification.id.asc())
        )
        notifs = notifs_q.scalars().all()
        for n in notifs:
            dq = await db.execute(
                select(Driver).options(selectinload(Driver.user)).where(Driver.user_id == n.user_id)
            )
            drv = dq.scalars().first()
            u = drv.user if drv else None
            drv_name = (u.full_name or u.phone_number) if u else f"User #{n.user_id}"
            drv_phone = u.phone_number if u else "-"
            veh_info = f"{drv.vehicle_type or 'Vehicle'} • {drv.vehicle_number or ''}" if drv else "-"
            st = "accepted" if b.driver_id and drv and b.driver_id == drv.id else "offered"
            alerted_drivers.append({
                "driver_id": drv.id if drv else None,
                "name": drv_name,
                "phone": drv_phone,
                "vehicle": veh_info,
                "distance_km": None,
                "status": st,
                "disqualification_reason": None,
                "offered_at": n.created_at.isoformat() if n.created_at else None,
                "responded_at": None,
                "responded_seconds": None,
            })

    applied_radius = float(b.applied_search_radius_km) if getattr(b, "applied_search_radius_km", None) is not None else None
    radius_source = getattr(b, "search_radius_source", None)
    if applied_radius is None:
        from app.api.v1.bookings import get_search_radius_and_source
        try:
            plat = float(b.pickup_lat) if b.pickup_lat else None
            plng = float(b.pickup_lng) if b.pickup_lng else None
            applied_radius, radius_source = await get_search_radius_and_source(db, b.service_type, plat, plng)
            radius_source = f"{radius_source} (Current config)"
        except Exception:
            applied_radius = 15.0
            radius_source = "Standard Default (15 km)"

    total_scanned = len(alerted_drivers) + len(skipped_drivers)
    accepted_count = sum(1 for d in alerted_drivers if d["status"] == "accepted")
    declined_count = sum(1 for d in alerted_drivers if d["status"] == "declined")
    timed_out_count = sum(1 for d in alerted_drivers if d["status"] in ("timed_out", "missed"))

    return JSONResponse({
        "ok": True,
        "booking_id": b.id,
        "booking_ref": b.booking_ref,
        "status": b.status.value,
        "service_type": b.service_type,
        "pickup_address": b.pickup_address,
        "drop_address": b.drop_address,
        "pickup_lat": float(b.pickup_lat) if b.pickup_lat else None,
        "pickup_lng": float(b.pickup_lng) if b.pickup_lng else None,
        "applied_radius_km": applied_radius,
        "radius_source": radius_source,
        "booked_at": b.booked_at.isoformat() if b.booked_at else None,
        "summary": {
            "total_evaluated": total_scanned,
            "alerted_count": len(alerted_drivers),
            "skipped_count": len(skipped_drivers),
            "accepted_count": accepted_count,
            "declined_count": declined_count,
            "timed_out_count": timed_out_count,
        },
        "alerted_drivers": alerted_drivers,
        "skipped_drivers": skipped_drivers,
    })


@router.get("/dispatch-tracker", response_class=HTMLResponse)
async def admin_dispatch_tracker(
    request: Request,
    booking_id: Optional[int] = None,
    q: Optional[str] = None,
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(current_admin),
):
    from app.models import Booking, Customer, Driver
    from sqlalchemy.orm import selectinload
    from sqlalchemy import or_
    import json

    stmt = (
        select(Booking)
        .options(
            selectinload(Booking.customer).selectinload(Customer.user),
            selectinload(Booking.driver).selectinload(Driver.user),
        )
        .order_by(Booking.id.desc())
        .limit(40)
    )
    if q and q.strip():
        search_term = f"%{q.strip()}%"
        stmt = (
            select(Booking)
            .options(
                selectinload(Booking.customer).selectinload(Customer.user),
                selectinload(Booking.driver).selectinload(Driver.user),
            )
            .where(
                or_(
                    Booking.booking_ref.ilike(search_term),
                    Booking.pickup_address.ilike(search_term),
                    Booking.drop_address.ilike(search_term),
                )
            )
            .order_by(Booking.id.desc())
            .limit(40)
        )

    res = await db.execute(stmt)
    recent_bookings = res.scalars().all()

    target_id = booking_id
    if target_id is None and recent_bookings:
        target_id = recent_bookings[0].id

    dispatch_data = None
    selected_b = None
    if target_id:
        for b in recent_bookings:
            if b.id == target_id:
                selected_b = b
                break
        if not selected_b:
            q_single = await db.execute(
                select(Booking)
                .options(
                    selectinload(Booking.customer).selectinload(Customer.user),
                    selectinload(Booking.driver).selectinload(Driver.user),
                )
                .where(Booking.id == target_id)
            )
            selected_b = q_single.scalars().first()

        if selected_b:
            raw_resp = await get_booking_dispatch_logs(booking_id=selected_b.id, db=db, admin=admin)
            if hasattr(raw_resp, "body"):
                dispatch_data = json.loads(raw_resp.body.decode())

    return templates.TemplateResponse(
        "dispatch_tracker.html",
        {
            "request": request,
            "active_page": "dispatch-tracker",
            "recent_bookings": recent_bookings,
            "selected_booking": selected_b,
            "dispatch_data": dispatch_data,
            "search_q": q or "",
        },
    )



@router.get("/notifications", response_class=HTMLResponse)
async def admin_notifications(
    request: Request,
    page: int = 1,
    notification_type: str = "",
    period: str = "",
    db: AsyncSession = Depends(get_db),
    _: User = Depends(current_admin),
):
    from app.models import Notification
    limit = 50
    offset = (page - 1) * limit

    # "today" = the current Sri Lanka calendar day; it also narrows the stat cards.
    if period != "today":
        period = ""
    date_filters = []
    if period == "today":
        day_start, day_end = colombo_today_utc_bounds()
        date_filters = [Notification.created_at >= day_start, Notification.created_at < day_end]

    # Build query
    stmt = select(Notification).where(*date_filters)
    count_stmt = select(func.count(Notification.id)).where(*date_filters)

    if notification_type:
        if notification_type == "other":
            stmt = stmt.where(Notification.type == None)
            count_stmt = count_stmt.where(Notification.type == None)
        else:
            stmt = stmt.where(Notification.type == notification_type)
            count_stmt = count_stmt.where(Notification.type == notification_type)

    # Total count of notifications
    total_q = await db.execute(count_stmt)
    total_notifications = total_q.scalar() or 0
    total_pages = (total_notifications + limit - 1) // limit

    # Paginated notifications
    q = await db.execute(
        stmt
        .options(selectinload(Notification.user))
        .order_by(desc(Notification.created_at))
        .offset(offset)
        .limit(limit)
    )
    notifications = q.scalars().all()

    # Unread count (all types)
    unread_q = await db.execute(
        select(func.count(Notification.id)).where(Notification.is_read == False, *date_filters)  # noqa: E712
    )
    unread_count = unread_q.scalar() or 0

    # Group counts by type
    type_q = await db.execute(
        select(Notification.type, func.count(Notification.id)).where(*date_filters).group_by(Notification.type)
    )
    by_type = {row[0] or "other": row[1] for row in type_q.all()}

    start_idx = (page - 1) * limit + 1 if total_notifications > 0 else 0
    end_idx = min(page * limit, total_notifications)
    page_range = list(range(max(1, page - 3), min(total_pages, page + 3) + 1))

    return templates.TemplateResponse(
        request, "notifications.html",
        {
            "request": request,
            "active_page": "notifications",
            "notifications": notifications,
            "unread_count": unread_count,
            "by_type": by_type,
            "page": page,
            "total_pages": total_pages,
            "total_notifications": total_notifications,
            "start_idx": start_idx,
            "end_idx": end_idx,
            "page_range": page_range,
            "selected_type": notification_type,
            "period": period,
        },
    )




@router.get("/payments", response_class=HTMLResponse)
async def admin_payments(
    request: Request,
    page: int = 1,
    db: AsyncSession = Depends(get_db),
    _: User = Depends(current_admin),
):
    from app.models import Payment, Booking, Customer
    from decimal import Decimal

    limit = 50
    offset = (page - 1) * limit

    total = (await db.execute(select(func.count(Payment.id)))).scalar() or 0
    total_pages = (total + limit - 1) // limit

    q = await db.execute(
        select(Payment)
        .options(
            selectinload(Payment.booking)
            .selectinload(Booking.customer)
            .selectinload(Customer.user)
        )
        .order_by(Payment.created_at.desc())
        .offset(offset)
        .limit(limit)
    )
    payments = q.scalars().all()

    total_q = await db.execute(
        select(func.coalesce(func.sum(Payment.amount), 0)).where(Payment.status == "completed")
    )
    total_val = total_q.scalar() or Decimal("0")

    cash_q = await db.execute(
        select(func.coalesce(func.sum(Payment.amount), 0)).where(Payment.status == "completed", Payment.payment_method == "cash")
    )
    cash_val = cash_q.scalar() or Decimal("0")

    card_q = await db.execute(
        select(func.coalesce(func.sum(Payment.amount), 0)).where(Payment.status == "completed", Payment.payment_method == "card")
    )
    card_val = card_q.scalar() or Decimal("0")

    wallet_q = await db.execute(
        select(func.coalesce(func.sum(Payment.amount), 0)).where(Payment.status == "completed", Payment.payment_method == "wallet")
    )
    wallet_val = wallet_q.scalar() or Decimal("0")

    totals = {
        "total": float(total_val),
        "cash": float(cash_val),
        "card": float(card_val),
        "wallet": float(wallet_val),
    }

    start_idx = (page - 1) * limit + 1 if total > 0 else 0
    end_idx = min(page * limit, total)
    page_range = list(range(max(1, page - 3), min(total_pages, page + 3) + 1))

    return templates.TemplateResponse(
        request, "payments.html",
        {
            "request": request,
            "active_page": "payments",
            "payments": payments,
            "totals": totals,
            "page": page,
            "total_pages": total_pages,
            "total_payments": total,
            "start_idx": start_idx,
            "end_idx": end_idx,
            "page_range": page_range,
        },
    )



@router.get("/topups", response_class=HTMLResponse)
async def admin_topups(
    request: Request,
    page: int = 1,
    db: AsyncSession = Depends(get_db),
    _: User = Depends(current_admin),
):
    from app.models import WalletTransaction, WalletTopupRequest
    from decimal import Decimal

    limit = 50
    offset = (page - 1) * limit

    total = (await db.execute(select(func.count(WalletTransaction.id)).where(WalletTransaction.type == "credit"))).scalar() or 0
    total_pages = (total + limit - 1) // limit

    q = await db.execute(
        select(WalletTransaction)
        .options(selectinload(WalletTransaction.user))
        .where(WalletTransaction.type == "credit")
        .order_by(WalletTransaction.created_at.desc())
        .offset(offset)
        .limit(limit)
    )
    topups = q.scalars().all()

    total_q = await db.execute(
        select(func.coalesce(func.sum(WalletTransaction.amount), 0)).where(WalletTransaction.type == "credit")
    )
    total_val = total_q.scalar() or Decimal("0")

    start_idx = (page - 1) * limit + 1 if total > 0 else 0
    end_idx = min(page * limit, total)
    page_range = list(range(max(1, page - 3), min(total_pages, page + 3) + 1))

    req_q = await db.execute(
        select(WalletTopupRequest)
        .options(selectinload(WalletTopupRequest.user))
        .where(WalletTopupRequest.status == "pending")
        .order_by(WalletTopupRequest.created_at.asc())
    )
    pending_requests = req_q.scalars().all()

    items = []
    for r in pending_requests:
        items.append({
            "type": "request",
            "date": r.created_at,
            "user": r.user,
            "amount": float(r.amount),
            "status": r.status,
            "note": r.note,
            "id": r.id
        })
    for t in topups:
        items.append({
            "type": "transaction",
            "date": t.created_at,
            "user": t.user,
            "amount": float(t.amount),
            "balance_after": float(t.balance_after) if t.balance_after else None,
            "reference": t.reference_id,
            "note": t.description,
        })
    
    # Sort them descending by date
    items.sort(key=lambda x: x["date"].timestamp() if x["date"] else 0, reverse=True)

    return templates.TemplateResponse(
        request, "topups.html",
        {
            "request": request,
            "active_page": "topups",
            "items": items,
            "total": float(total_val),
            "count": total,
            "page": page,
            "total_pages": total_pages,
            "start_idx": start_idx,
            "end_idx": end_idx,
            "page_range": page_range,
        },
    )



@router.post("/topups/manual")
async def admin_topups_manual(
    user_phone: str = Form(...),
    amount: float = Form(...),
    note: str = Form(""),
    db: AsyncSession = Depends(get_db),
    _: User = Depends(current_admin),
):
    from app.models import User, WalletTransaction, Customer
    from decimal import Decimal

    user_q = await db.execute(select(User).where(User.phone_number == user_phone))
    u = user_q.scalars().first()
    if not u:
        raise HTTPException(status_code=404, detail="User not found")

    cust_q = await db.execute(select(Customer).where(Customer.user_id == u.id))
    c = cust_q.scalars().first()
    new_balance = Decimal("0")
    if c:
        c.wallet_balance = (c.wallet_balance or Decimal("0")) + Decimal(str(amount))
        new_balance = c.wallet_balance

    db.add(
        WalletTransaction(
            user_id=u.id,
            amount=Decimal(str(amount)),
            type="credit",
            description=note or "Manual top-up",
            reference_id="MANUAL",
            balance_after=new_balance,
        )
    )
    await db.commit()
    return RedirectResponse(url="/admin/topups", status_code=303)


@router.post("/topups/requests/{id}/approve")
async def admin_topups_approve(
    id: int,
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(current_admin),
):
    from app.models import WalletTopupRequest, Customer, WalletTransaction, Notification
    from decimal import Decimal

    q = await db.execute(select(WalletTopupRequest).options(selectinload(WalletTopupRequest.user)).where(WalletTopupRequest.id == id))
    req = q.scalars().first()
    if not req or req.status != "pending":
        raise HTTPException(status_code=404, detail="Request not found or not pending")

    req.status = "approved"
    req.approved_by_id = admin.id

    cust_q = await db.execute(select(Customer).where(Customer.user_id == req.user_id))
    c = cust_q.scalars().first()
    new_balance = Decimal("0")
    if c:
        c.wallet_balance = (c.wallet_balance or Decimal("0")) + req.amount
        new_balance = c.wallet_balance

    db.add(
        WalletTransaction(
            user_id=req.user_id,
            amount=req.amount,
            type="credit",
            description=req.note or "Wallet top-up (Approved)",
            reference_id="TOPUP_REQ",
            balance_after=new_balance,
        )
    )

    db.add(
        Notification(
            user_id=req.user_id,
            title="Top-up Approved",
            body=f"Your top-up request for Rs.{req.amount:,.2f} has been approved.",
            type="payment",
        )
    )
    await db.commit()
    return RedirectResponse(url="/admin/topups", status_code=303)


@router.post("/topups/requests/{id}/reject")
async def admin_topups_reject(
    id: int,
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(current_admin),
):
    from app.models import WalletTopupRequest, Notification

    q = await db.execute(select(WalletTopupRequest).where(WalletTopupRequest.id == id))
    req = q.scalars().first()
    if not req or req.status != "pending":
        raise HTTPException(status_code=404, detail="Request not found or not pending")

    req.status = "rejected"
    req.approved_by_id = admin.id

    db.add(
        Notification(
            user_id=req.user_id,
            title="Top-up Rejected",
            body=f"Your top-up request for Rs.{req.amount:,.2f} has been rejected.",
            type="payment",
        )
    )
    await db.commit()
    return RedirectResponse(url="/admin/topups", status_code=303)


@router.get("/flash", response_class=HTMLResponse)
async def admin_flash(
    request: Request,
    page: int = 1,
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(current_admin),
):
    from datetime import timedelta  # noqa: F401 (kept for parity with dashboard)

    limit = 50
    offset = (page - 1) * limit

    total = (
        await db.execute(select(func.count(Booking.id)).where(Booking.is_flash == True))  # noqa: E712
    ).scalar() or 0
    total_pages = (total + limit - 1) // limit

    q = await db.execute(
        select(Booking)
        .options(
            selectinload(Booking.customer).selectinload(Customer.user),
            selectinload(Booking.driver).selectinload(Driver.user),
        )
        .where(Booking.is_flash == True)  # noqa: E712
        .order_by(desc(Booking.id))
        .offset(offset)
        .limit(limit)
    )
    orders = q.scalars().all()

    today = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
    
    # Active orders (not paginated, needed for live dashboard stats)
    active_q = await db.execute(
        select(func.count(Booking.id)).where(
            Booking.is_flash == True,  # noqa: E712
            Booking.status.in_([
                BookingStatus.SEARCHING,
                BookingStatus.ACCEPTED,
                BookingStatus.ARRIVED,
                BookingStatus.STARTED,
            ])
        )
    )
    active_count = active_q.scalar() or 0

    delivered_today = (
        await db.execute(
            select(func.count(Booking.id)).where(
                Booking.is_flash == True,  # noqa: E712
                Booking.status == BookingStatus.COMPLETED,
                Booking.completed_at >= today,
            )
        )
    ).scalar() or 0
    show_totals = can_see_business_totals(admin)
    revenue = 0
    if show_totals:
        revenue = (
            await db.execute(
                select(func.coalesce(func.sum(Booking.final_amount), 0)).where(
                    Booking.is_flash == True,  # noqa: E712
                    Booking.status == BookingStatus.COMPLETED,
                )
            )
        ).scalar() or 0

    stats = {
        "total": int(total),
        "active": active_count,
        "delivered_today": int(delivered_today),
        "revenue": float(revenue),
    }

    start_idx = (page - 1) * limit + 1 if total > 0 else 0
    end_idx = min(page * limit, total)
    page_range = list(range(max(1, page - 3), min(total_pages, page + 3) + 1))

    return templates.TemplateResponse(
        request, "flash.html",
        {
            "request": request,
            "active_page": "flash",
            "orders": orders,
            "stats": stats,
            "show_totals": show_totals,
            "page": page,
            "total_pages": total_pages,
            "start_idx": start_idx,
            "end_idx": end_idx,
            "page_range": page_range,
        },
    )


@router.get("/courier", response_class=HTMLResponse)
async def admin_courier(
    request: Request,
    page: int = 1,
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(current_admin),
):
    """Island-wide courier (2-3 day, weight-priced) parcel deliveries.

    Mirrors /admin/flash but filters on is_courier instead of is_flash.
    """
    limit = 50
    offset = (page - 1) * limit

    total = (
        await db.execute(select(func.count(Booking.id)).where(Booking.is_courier == True))  # noqa: E712
    ).scalar() or 0
    total_pages = (total + limit - 1) // limit

    q = await db.execute(
        select(Booking)
        .options(
            selectinload(Booking.customer).selectinload(Customer.user),
            selectinload(Booking.driver).selectinload(Driver.user),
        )
        .where(Booking.is_courier == True)  # noqa: E712
        .order_by(desc(Booking.id))
        .offset(offset)
        .limit(limit)
    )
    orders = q.scalars().all()

    today = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)

    active_count = (
        await db.execute(
            select(func.count(Booking.id)).where(
                Booking.is_courier == True,  # noqa: E712
                Booking.status.in_([
                    BookingStatus.SEARCHING,
                    BookingStatus.ACCEPTED,
                    BookingStatus.ARRIVED,
                    BookingStatus.STARTED,
                ]),
            )
        )
    ).scalar() or 0

    delivered_today = (
        await db.execute(
            select(func.count(Booking.id)).where(
                Booking.is_courier == True,  # noqa: E712
                Booking.status == BookingStatus.COMPLETED,
                Booking.completed_at >= today,
            )
        )
    ).scalar() or 0
    show_totals = can_see_business_totals(admin)
    revenue = 0
    if show_totals:
        revenue = (
            await db.execute(
                select(func.coalesce(func.sum(Booking.final_amount), 0)).where(
                    Booking.is_courier == True,  # noqa: E712
                    Booking.status == BookingStatus.COMPLETED,
                )
            )
        ).scalar() or 0

    stats = {
        "total": int(total),
        "active": active_count,
        "delivered_today": int(delivered_today),
        "revenue": float(revenue),
    }

    start_idx = (page - 1) * limit + 1 if total > 0 else 0
    end_idx = min(page * limit, total)
    page_range = list(range(max(1, page - 3), min(total_pages, page + 3) + 1))

    from app.models import FareSetting
    setting_q = await db.execute(select(FareSetting).where(FareSetting.service_type == "courier"))
    setting = setting_q.scalars().first()
    courier_base = float(setting.base_fare) if setting and setting.base_fare is not None else 250.0
    courier_per_km = float(setting.per_km_rate) if setting and setting.per_km_rate is not None else 6.0
    courier_commission = float(setting.platform_fee_percent) if setting and setting.platform_fee_percent is not None else 15.0

    return templates.TemplateResponse(
        request, "courier.html",
        {
            "request": request,
            "active_page": "courier",
            "orders": orders,
            "stats": stats,
            "show_totals": show_totals,
            "page": page,
            "total_pages": total_pages,
            "start_idx": start_idx,
            "end_idx": end_idx,
            "page_range": page_range,
            "courier_base": courier_base,
            "courier_per_km": courier_per_km,
            "courier_commission": courier_commission,
        },
    )

@router.post("/courier/settings")
async def admin_courier_settings_update(
    request: Request,
    db: AsyncSession = Depends(get_db),
    _: User = Depends(current_admin),
):
    from app.models import FareSetting
    form = await request.form()
    base_fare = float(form.get("base_fare", 250.0))
    per_km_rate = float(form.get("per_km_rate", 6.0))
    platform_fee_percent = float(form.get("platform_fee_percent", 15.0))

    setting_q = await db.execute(select(FareSetting).where(FareSetting.service_type == "courier"))
    setting = setting_q.scalars().first()
    
    if not setting:
        setting = FareSetting(
            service_type="courier",
            display_name="Courier",
            is_active=True,
            base_fare=base_fare,
            per_km_rate=per_km_rate,
            platform_fee_percent=platform_fee_percent,
        )
        db.add(setting)
    else:
        setting.base_fare = base_fare
        setting.per_km_rate = per_km_rate
        setting.platform_fee_percent = platform_fee_percent
        
    await db.commit()
    return RedirectResponse(url="/admin/courier", status_code=303)


@router.get("/fare-settings", response_class=HTMLResponse)
async def admin_fare_settings(
    request: Request,
    db: AsyncSession = Depends(get_db),
    _: User = Depends(require_superadmin),
):
    from app.models import FareSetting

    q = await db.execute(select(FareSetting).order_by(FareSetting.display_order, FareSetting.id))
    ss = await _get_or_create_settings(db)
    return templates.TemplateResponse(
        request, "settings.html",
        {"request": request, "active_page": "fare-settings", "fares": q.scalars().all(),
         "road_distance": bool(ss.road_distance_enabled)},
    )


@router.post("/fare-settings/road-distance")
async def admin_road_distance_switch(
    enabled: str = Form(...),
    back: str = Form("/admin/fare-settings"),
    db: AsyncSession = Depends(get_db),
    _: User = Depends(require_superadmin),
):
    ss = await _get_or_create_settings(db)
    ss.road_distance_enabled = enabled == "on"
    await db.commit()
    return RedirectResponse(url=back if back in ("/admin/fare-settings", "/admin/services") else "/admin/fare-settings",
                            status_code=303)


@router.post("/fare-settings/update")
async def admin_fare_settings_update(
    id: int = Form(...),
    base_fare: float = Form(...),
    per_km_rate: float = Form(...),
    per_minute_rate: float = Form(...),
    min_fare: float = Form(...),
    platform_fee_percent: float = Form(...),
    surge_multiplier: float = Form(...),
    pickup_fee_rs: float | None = Form(None),
    boost: float = Form(0),
    passenger_deductible: float = Form(0),
    db: AsyncSession = Depends(get_db),
    _: User = Depends(require_superadmin),
):
    from app.models import FareSetting
    from decimal import Decimal

    q = await db.execute(select(FareSetting).where(FareSetting.id == id))
    f = q.scalars().first()
    if f:
        f.base_fare = Decimal(str(base_fare))
        f.per_km_rate = Decimal(str(per_km_rate))
        f.per_minute_rate = Decimal(str(per_minute_rate))
        f.min_fare = Decimal(str(min_fare))
        f.platform_fee_percent = Decimal(str(platform_fee_percent))
        f.surge_multiplier = Decimal(str(surge_multiplier))
        if pickup_fee_rs is not None:
            f.pickup_fee_rs = Decimal(str(pickup_fee_rs))
        f.boost = Decimal(str(boost))
        f.passenger_deductible = Decimal(str(passenger_deductible))
        await db.commit()
    return RedirectResponse(url="/admin/fare-settings", status_code=303)



# ---------- District base fares (Phase 2, feature 04) ----------
def _district_fare_status(f, today):
    """upcoming | active | ended | off, as for launch locations; a missing date is no limit."""
    if not f.is_active:
        return "off"
    if f.start_date and today < f.start_date:
        return "upcoming"
    if f.end_date and today > f.end_date:
        return "ended"
    return "active"


async def _district_fare_clash(db: AsyncSession, f) -> Optional[str]:
    """Another switched-on period of the same district and vehicle that overlaps f, described."""
    from datetime import date as _date
    from app.models import DistrictFare

    if not f.is_active:
        return None
    lo, hi = f.start_date or _date.min, f.end_date or _date.max
    q = await db.execute(select(DistrictFare).where(
        DistrictFare.district == f.district, DistrictFare.service_type == f.service_type,
        DistrictFare.is_active == True, DistrictFare.id != (f.id or 0)))  # noqa: E712
    for o in q.scalars().all():
        if (o.start_date or _date.min) <= hi and (o.end_date or _date.max) >= lo:
            rates = []
            if o.per_km_rate is not None:
                rates.append(f"Rs.{o.per_km_rate:,.2f}/km")
            if o.base_fare is not None:
                rates.append(f"base Rs.{o.base_fare:,.2f}")
            rate_desc = " & ".join(rates) or "custom fare"
            return (f"{o.district} already has an active rate ({rate_desc}) for this vehicle from "
                    f"{o.start_date or 'the start'} to {o.end_date or 'no end date'}. Switched-on periods can't overlap: "
                    f"change the dates or switch that one off first.")
    return None


@router.get("/fare-settings/districts", response_class=HTMLResponse)
async def admin_district_fares(
    request: Request,
    edit: int = 0,
    error: str = "",
    db: AsyncSession = Depends(get_db),
    _: User = Depends(require_superadmin),
):
    from app.models import DistrictFare, FareSetting
    from app.services.district_service import DISTRICTS
    from app.services.launch_service import today_lk

    # Courier is weight-priced island-wide, so it has no district base fare.
    fq = await db.execute(
        select(FareSetting).where(FareSetting.service_type != "courier")
        .order_by(FareSetting.display_order, FareSetting.id)
    )
    services = fq.scalars().all()
    national_base = {f.service_type: float(f.base_fare or 0) for f in services}
    national_per_km = {f.service_type: float(f.per_km_rate or 0) for f in services}
    names = {f.service_type: f.display_name or f.service_type for f in services}
    fares = (await db.execute(select(DistrictFare).order_by(
        DistrictFare.display_order.asc(), desc(DistrictFare.id)))).scalars().all()
    today = today_lk()
    rows = [{"fare": f, "status": _district_fare_status(f, today),
             "days_left": (f.end_date - today).days + 1 if f.end_date else None,
             "starts_in": (f.start_date - today).days if f.start_date else None,
             "national": national_base.get(f.service_type),
             "national_base": national_base.get(f.service_type),
             "national_per_km": national_per_km.get(f.service_type),
             "vehicle": names.get(f.service_type, f.service_type)}
            for f in fares]
    current = next((f for f in fares if f.id == edit), None)
    return templates.TemplateResponse(
        request, "district_fares.html",
        {"request": request, "active_page": "services", "services": services,
         "national": national_base, "national_base": national_base, "national_per_km": national_per_km,
         "districts": DISTRICTS, "rows": rows, "current": current, "today": today.isoformat(), "error": error},
    )


@router.post("/fare-settings/districts/save")
async def admin_district_fares_save(
    request: Request,
    db: AsyncSession = Depends(get_db),
    _: User = Depends(require_superadmin),
):
    from datetime import date
    from decimal import Decimal, InvalidOperation
    from app.models import DistrictFare, FareSetting
    from app.services.district_service import DISTRICTS

    form = await request.form()
    fare_id = int(form.get("id") or 0)
    back = f"/admin/fare-settings/districts?edit={fare_id or -1}"

    def fail(msg):
        return RedirectResponse(url=back + "&error=" + urllib.parse.quote(msg), status_code=303)

    district = str(form.get("district") or "")
    service_type = str(form.get("service_type") or "")
    if district not in DISTRICTS:
        return fail("Please choose a district.")
    known = (await db.execute(select(FareSetting.service_type).where(
        FareSetting.service_type == service_type, FareSetting.service_type != "courier"))).scalar()
    if not known:
        return fail("Please choose a vehicle type.")

    base_raw = str(form.get("base_fare") or "").strip()
    per_km_raw = str(form.get("per_km_rate") or "").strip()

    if not base_raw and not per_km_raw:
        return fail("Please enter at least a Per-KM Rate or Base Fare.")

    base = None
    if base_raw:
        try:
            base = Decimal(base_raw)
        except InvalidOperation:
            return fail("Please give the base fare as a number.")
        if base < 0:
            return fail("The base fare can't be negative.")

    per_km = None
    if per_km_raw:
        try:
            per_km = Decimal(per_km_raw)
        except InvalidOperation:
            return fail("Please give the Per-KM rate as a number.")
        if per_km < 0:
            return fail("The Per-KM rate can't be negative.")

    try:
        start = date.fromisoformat(str(form.get("start_date")))
        end = date.fromisoformat(str(form.get("end_date")))
    except ValueError:
        return fail("Please give a start and end date.")
    if end < start:
        return fail("The end date can't be before the start date.")

    f = None
    if fare_id:
        f = (await db.execute(select(DistrictFare).where(DistrictFare.id == fare_id))).scalars().first()
    if f is None:
        f = DistrictFare()
    f.district, f.service_type, f.base_fare, f.per_km_rate = district, service_type, base, per_km
    f.start_date, f.end_date, f.is_active = start, end, form.get("is_active") == "on"
    clash = await _district_fare_clash(db, f)
    if clash:
        return fail(clash)
    if f.id is None:
        max_order_q = await db.execute(select(func.max(DistrictFare.display_order)))
        max_order = max_order_q.scalar()
        f.display_order = (max_order + 1) if max_order is not None else 0
        db.add(f)
    await db.commit()
    return RedirectResponse(url="/admin/fare-settings/districts", status_code=303)


@router.post("/fare-settings/districts/{fare_id}/switch")
async def admin_district_fare_switch(
    fare_id: int,
    enabled: str = Form(...),
    db: AsyncSession = Depends(get_db),
    _: User = Depends(require_superadmin),
):
    from app.models import DistrictFare

    f = (await db.execute(select(DistrictFare).where(DistrictFare.id == fare_id))).scalars().first()
    if f is not None:
        f.is_active = enabled == "on"
        clash = await _district_fare_clash(db, f)
        if clash:
            await db.rollback()
            return RedirectResponse(url="/admin/fare-settings/districts?error=" + urllib.parse.quote(clash),
                                    status_code=303)
        await db.commit()
    return RedirectResponse(url="/admin/fare-settings/districts", status_code=303)


@router.post("/fare-settings/districts/{fare_id}/delete")
async def admin_district_fare_delete(
    fare_id: int,
    db: AsyncSession = Depends(get_db),
    _: User = Depends(require_superadmin),
):
    from app.models import DistrictFare

    f = (await db.execute(select(DistrictFare).where(DistrictFare.id == fare_id))).scalars().first()
    if f is not None:
        await db.delete(f)
        await db.commit()
    return RedirectResponse(url="/admin/fare-settings/districts", status_code=303)


class ReorderDistrictFaresRequest(BaseModel):
    order: list[int]


@router.post("/fare-settings/districts/reorder")
async def admin_district_fares_reorder(
    payload: ReorderDistrictFaresRequest,
    db: AsyncSession = Depends(get_db),
    _: User = Depends(require_superadmin),
):
    from app.models import DistrictFare

    for index, fare_id in enumerate(payload.order):
        q = await db.execute(select(DistrictFare).where(DistrictFare.id == fare_id))
        f = q.scalars().first()
        if f:
            f.display_order = index
    await db.commit()
    return {"status": "success"}


# ---------- System settings (admin → Settings) ----------
async def _get_or_create_settings(db: AsyncSession):
    from app.models import SystemSettings

    q = await db.execute(select(SystemSettings).where(SystemSettings.id == 1))
    s = q.scalars().first()
    if not s:
        s = SystemSettings(id=1)
        db.add(s)
        await db.commit()
        await db.refresh(s)
    return s


@router.get("/branding-assets")
async def admin_branding_assets(db: AsyncSession = Depends(get_db)):
    s = await _get_or_create_settings(db)
    return {
        "logo_url": s.logo_url or "/static/img/logo.jpeg",
        "favicon_url": s.favicon_url or "/static/img/logo.jpeg",
        "site_name": s.site_name or "Ziggo",
        "admin_email": s.admin_email or "admin@ziggo.com",
    }


@router.get("/settings", response_class=HTMLResponse)
async def admin_settings_get(
    request: Request,
    db: AsyncSession = Depends(get_db),
    _: User = Depends(require_superadmin),
):
    from app.models import DriverIncentive, PeakHourSetting, FareSetting
    s = await _get_or_create_settings(db)
    q = await db.execute(select(DriverIncentive).order_by(DriverIncentive.trips_required))
    incentives = q.scalars().all()
    peaks_q = await db.execute(select(PeakHourSetting).order_by(PeakHourSetting.display_order.asc(), PeakHourSetting.id.desc()))
    peaks = peaks_q.scalars().all()
    cat_q = await db.execute(select(FareSetting).order_by(FareSetting.display_order, FareSetting.id))
    categories = cat_q.scalars().all()
    return templates.TemplateResponse(
        request,
        "admin_settings.html",
        {
            "request": request,
            "active_page": "settings",
            "s": s,
            "incentives": incentives,
            "peaks": peaks,
            "categories": categories,
            "saved": request.query_params.get("saved") == "1",
            "error": request.query_params.get("error"),
        },
    )



@router.post("/settings")
async def admin_settings_save(
    request: Request,
    active_tab: str = Form("pricing"),
    # General
    site_name: str = Form(""),
    admin_email: str = Form(""),
    contact_phone: str = Form(""),
    contact_email: str = Form(""),
    address: str = Form(""),
    # Pricing
    commission_rate: float = Form(15),
    max_settle_amount: float = Form(1000.0),
    driver_search_radius_km: int = Form(15),
    surge_start_hour: int = Form(17),
    surge_end_hour: int = Form(20),
    surge_multiplier: float = Form(1.5),
    cancellation_fee: float = Form(0),
    cancellation_grace_period_minutes: int = Form(3),
    rider_penalty: float = Form(0),
    # Security
    min_password_length: int = Form(6),
    session_timeout_minutes: int = Form(30),
    max_login_attempts: int = Form(5),
    password_reset_option: str = Form("email"),
    # Notifications (HTML checkboxes only submit when checked)
    email_notifications_enabled: str = Form(""),
    sms_notifications_enabled: str = Form(""),
    push_notifications_enabled: str = Form(""),
    # Driver incentives
    min_rides_daily_bonus: int = Form(15),
    daily_bonus_amount: float = Form(1000),
    commission_cycle_rides: int = Form(5),
    commission_per_cycle: float = Form(500),
    # Loyalty + membership (BRD: AD-13)
    loyalty_earn_rupees_per_point: float = Form(10),
    loyalty_value_per_point: float = Form(0.50),
    loyalty_min_redeem_points: int = Form(100),
    loyalty_max_redeem_order_pct: float = Form(20),
    gold_delivery_discount_pct: float = Form(50),
    self_pickup_app_usage_charge: float = Form(5.0),
    loyalty_is_active: str = Form(""),
    # Multi-stop trips (BRD: CD-19 / BE-16 / BR-9)
    multi_stop_max_count: int = Form(2),
    multi_stop_free_minutes: int = Form(3),
    multi_stop_excess_per_minute: float = Form(5),
    multi_stop_fee_per_stop: float = Form(50),
    # Peak Hours
    peak_start_hour_1: str = Form("07:00"),
    peak_end_hour_1: str = Form("09:00"),
    peak_extra_amount_1: float = Form(50.00),
    peak_start_hour_2: str = Form("09:00"),
    peak_end_hour_2: str = Form("11:00"),
    peak_extra_amount_2: float = Form(50.00),
    peak_start_hour_3: str = Form("12:00"),
    peak_end_hour_3: str = Form("14:00"),
    peak_extra_amount_3: float = Form(50.00),
    peak_start_hour_4: str = Form("16:00"),
    peak_end_hour_4: str = Form("18:00"),
    peak_extra_amount_4: float = Form(50.00),
    peak_start_hour_5: str = Form("18:00"),
    peak_end_hour_5: str = Form("20:00"),
    peak_extra_amount_5: float = Form(50.00),
    peak_start_hour_6: str = Form("21:00"),
    peak_end_hour_6: str = Form("23:00"),
    peak_extra_amount_6: float = Form(50.00),
    # App Version Management
    app_min_version_android: str = Form(""),
    app_latest_version_android: str = Form(""),
    app_min_version_ios: str = Form(""),
    app_latest_version_ios: str = Form(""),
    app_update_title: str = Form("Update Available"),
    app_update_message: str = Form("A new version of Ziggo is ready with improvements and bug fixes."),
    app_force_update_message: str = Form("This version of Ziggo is no longer supported. Please update to continue using Ziggo."),
    app_play_store_url: str = Form("https://play.google.com/store/apps/details?id=lk.ziggo.app"),
    app_app_store_url: str = Form("https://apps.apple.com/app/ziggo-app/id6778739956"),
    # Branding
    logo: UploadFile | None = File(None),
    favicon: UploadFile | None = File(None),
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(require_superadmin),
):
    from decimal import Decimal
    from app.services.app_version_service import (
        parse_admin_version_input,
        validate_store_url,
    )

    safe_tab = re.sub(r"[^a-zA-Z0-9_-]", "", active_tab or "") or "pricing"
    form_data = await request.form()

    def _submitted_str(field_name: str, fallback: str) -> tuple[bool, str]:
        if field_name in form_data:
            raw_val = form_data.get(field_name)
            return True, raw_val if isinstance(raw_val, str) else ""
        return False, fallback

    version_specs = (
        ("app_min_version_android", app_min_version_android, "Android Minimum Supported Version"),
        ("app_latest_version_android", app_latest_version_android, "Android Latest Released Version"),
        ("app_min_version_ios", app_min_version_ios, "iOS Minimum Supported Version"),
        ("app_latest_version_ios", app_latest_version_ios, "iOS Latest Released Version"),
    )
    parsed_versions: dict[str, str] = {}
    try:
        for field_name, param_val, label in version_specs:
            present, raw_val = _submitted_str(field_name, param_val)
            if present:
                parsed_versions[field_name] = parse_admin_version_input(raw_val, label)

        play_present, raw_play_url = _submitted_str("app_play_store_url", app_play_store_url)
        clean_play_url = (
            validate_store_url(
                raw_play_url,
                "https://play.google.com/store/apps/details?id=lk.ziggo.app",
                "Google Play Store URL",
            )
            if play_present
            else None
        )
        app_present, raw_app_url = _submitted_str("app_app_store_url", app_app_store_url)
        clean_app_url = (
            validate_store_url(
                raw_app_url,
                "https://apps.apple.com/app/ziggo-app/id6778739956",
                "Apple App Store URL",
            )
            if app_present
            else None
        )
    except ValueError as exc:
        return RedirectResponse(
            url=f"/admin/settings?tab={safe_tab}&error={urllib.parse.quote(str(exc))}",
            status_code=303,
        )

    s = await _get_or_create_settings(db)
    s.site_name = site_name.strip() or "Ziggo"
    s.admin_email = admin_email.strip()
    
    cleaned_phone = contact_phone.strip()
    if cleaned_phone:
        if not re.match(r"^\d{10}$", cleaned_phone):
            err_msg = "Contact phone must be a 10-digit login phone number (e.g. 0773095788)"
            return RedirectResponse(url=f"/admin/settings?tab={safe_tab}&error={urllib.parse.quote(err_msg)}", status_code=303)
        
        # Check if another user already has this phone number
        q_dup = await db.execute(select(User).where(User.phone_number == cleaned_phone, User.id != admin.id))
        dup_user = q_dup.scalars().first()
        if dup_user:
            err_msg = f"Phone number {cleaned_phone} is already registered under another account (role: {dup_user.role.value}). Please use a different phone number."
            return RedirectResponse(url=f"/admin/settings?tab={safe_tab}&error={urllib.parse.quote(err_msg)}", status_code=303)
        
        # Update admin's login phone number
        admin.phone_number = cleaned_phone
    s.contact_phone = cleaned_phone
    s.contact_email = contact_email.strip()
    s.address = address.strip()
    s.commission_rate = Decimal(str(commission_rate))
    s.max_settle_amount = Decimal(str(max_settle_amount))
    s.driver_search_radius_km = max(1, int(driver_search_radius_km))
    s.surge_start_hour = max(0, min(23, int(surge_start_hour)))
    s.surge_end_hour = max(0, min(24, int(surge_end_hour)))
    s.surge_multiplier = Decimal(str(surge_multiplier))
    s.cancellation_fee = Decimal(str(cancellation_fee))
    s.cancellation_grace_period_minutes = max(0, int(cancellation_grace_period_minutes))
    s.rider_penalty = Decimal(str(rider_penalty))
    s.min_password_length = max(1, int(min_password_length))
    s.session_timeout_minutes = max(1, int(session_timeout_minutes))
    s.max_login_attempts = max(1, int(max_login_attempts))
    s.password_reset_option = password_reset_option
    s.email_notifications_enabled = email_notifications_enabled == "on"
    s.sms_notifications_enabled = sms_notifications_enabled == "on"
    s.push_notifications_enabled = push_notifications_enabled == "on"
    s.min_rides_daily_bonus = max(0, int(min_rides_daily_bonus))
    s.daily_bonus_amount = Decimal(str(daily_bonus_amount))
    s.commission_cycle_rides = max(0, int(commission_cycle_rides))
    s.commission_per_cycle = Decimal(str(commission_per_cycle))
    # BRD: AD-13 — loyalty + Gold settings
    s.loyalty_earn_rupees_per_point = Decimal(str(loyalty_earn_rupees_per_point))
    s.loyalty_value_per_point = Decimal(str(loyalty_value_per_point))
    s.loyalty_min_redeem_points = max(1, int(loyalty_min_redeem_points))
    s.loyalty_max_redeem_order_pct = Decimal(str(loyalty_max_redeem_order_pct))
    s.gold_delivery_discount_pct = Decimal(str(gold_delivery_discount_pct))
    s.self_pickup_app_usage_charge = Decimal(str(self_pickup_app_usage_charge))
    s.loyalty_is_active = loyalty_is_active == "on"
    # BRD: CD-19 — multi-stop policy
    s.multi_stop_max_count = max(0, min(5, int(multi_stop_max_count)))
    s.multi_stop_free_minutes = max(0, int(multi_stop_free_minutes))
    s.multi_stop_excess_per_minute = Decimal(str(multi_stop_excess_per_minute))
    s.multi_stop_fee_per_stop = Decimal(str(multi_stop_fee_per_stop))

    # Mobile App Version & Force Update (empty or 0 disables that prompt)
    for field_name, parsed_val in parsed_versions.items():
        setattr(s, field_name, parsed_val)
    s.app_update_title = app_update_title.strip() or "Update Available"
    s.app_update_message = app_update_message.strip() or "A new version of Ziggo is ready with improvements and bug fixes."
    s.app_force_update_message = app_force_update_message.strip() or "This version of Ziggo is no longer supported. Please update to continue using Ziggo."
    if clean_play_url is not None:
        s.app_play_store_url = clean_play_url
    if clean_app_url is not None:
        s.app_app_store_url = clean_app_url

    # Peak Hours saving
    from app.models import PeakHourSetting
    peaks_q = await db.execute(select(PeakHourSetting).order_by(PeakHourSetting.display_order.asc(), PeakHourSetting.id.desc()))
    peaks = peaks_q.scalars().all()
    
    peak_changed = False
    for pk in peaks:
        sh = form_data.get(f"peak_start_hour_{pk.id}")
        eh = form_data.get(f"peak_end_hour_{pk.id}")
        amt = form_data.get(f"peak_extra_amount_{pk.id}")
        vcat = form_data.get(f"peak_vehicle_category_{pk.id}")
        
        if sh is None and eh is None and amt is None:
            continue
            
        time_pat = re.compile(r"^\d{2}:\d{2}$")
        
        clean_sh = sh.strip() if isinstance(sh, str) else ""
        clean_eh = eh.strip() if isinstance(eh, str) else ""

        new_sh = None
        new_eh = None

        if clean_sh:
            if not time_pat.match(clean_sh):
                try:
                    clean_sh = f"{int(clean_sh):02d}:00"
                except Exception:
                    clean_sh = ""
            if time_pat.match(clean_sh):
                try:
                    new_sh = int(clean_sh.split(":")[0])
                except Exception:
                    new_sh = None
            else:
                clean_sh = None
        else:
            clean_sh = None

        if clean_eh:
            if not time_pat.match(clean_eh):
                try:
                    clean_eh = f"{int(clean_eh):02d}:00"
                except Exception:
                    clean_eh = ""
            if time_pat.match(clean_eh):
                try:
                    new_eh = int(clean_eh.split(":")[0])
                except Exception:
                    new_eh = None
            else:
                clean_eh = None
        else:
            clean_eh = None

        try:
            new_amt = Decimal(str(amt).strip() or "0")
        except Exception:
            new_amt = Decimal("0.00")
            
        clean_vcat = vcat.strip() if (vcat and isinstance(vcat, str)) else None
        if not clean_vcat:
            clean_vcat = None
            
        if (pk.start_time != clean_sh or 
            pk.end_time != clean_eh or 
            pk.extra_amount != new_amt or
            pk.vehicle_category != clean_vcat):
            peak_changed = True
        
        pk.start_time = clean_sh
        pk.end_time = clean_eh
        pk.start_hour = new_sh
        pk.end_hour = new_eh
        pk.extra_amount = new_amt
        pk.vehicle_category = clean_vcat

    peak_active = any(p.is_active for p in peaks)
    s.peak_is_active = peak_active
    if len(peaks) > 0:
        s.peak_start_hour = peaks[0].start_hour
        s.peak_end_hour = peaks[0].end_hour
        s.peak_extra_amount = peaks[0].extra_amount
    else:
        s.peak_start_hour = None
        s.peak_end_hour = None
        s.peak_extra_amount = Decimal("0.00")

    # # Notify drivers if peak hours are active and configuration changed
    # if peak_active and peak_changed:
    #     from app.models import Driver
    #     drivers_q = await db.execute(select(Driver.user_id))
    #     driver_user_ids = [row[0] for row in drivers_q.all()]
    #     title = "Peak Hours Surcharge Active!"
    #     body = f"Get ready! Peak hours settings have been updated. Extra surcharges will apply during peak hours."
    #     
    #     # Save system notifications
    #     from app.models import Notification
    #     for uid in driver_user_ids:
    #         db.add(Notification(
    #             user_id=uid,
    #             title=title,
    #             body=body,
    #             type="system",
    #             data="{}"
    #         ))
    #     
    #     # Push notifications in background
    #     from app.services import fcm_service
    #     async def send_pushes():
    #         from app.database import AsyncSessionLocal
    #         async with AsyncSessionLocal() as push_db:
    #             await fcm_service.send_to_users(push_db, driver_user_ids, title, body, {"event": "peak_hours_active"})
    #     import asyncio
    #     asyncio.create_task(send_pushes())


    new_logo = await _save_branding_asset(logo, "Logo")
    if new_logo:
        s.logo_url = new_logo
    new_favicon = await _save_branding_asset(favicon, "Favicon")
    if new_favicon:
        s.favicon_url = new_favicon

    await db.commit()
    return RedirectResponse(url=f"/admin/settings?tab={safe_tab}&saved=1", status_code=303)


@router.post("/settings/peak-hours/{id}/toggle")
async def admin_peak_hours_toggle(
    id: int,
    request: Request,
    db: AsyncSession = Depends(get_db),
    _: User = Depends(require_superadmin),
):
    from decimal import Decimal
    from app.models import PeakHourSetting
    q = await db.execute(select(PeakHourSetting).where(PeakHourSetting.id == id))
    p = q.scalars().first()
    if not p:
        raise HTTPException(status_code=404, detail="Peak hour setting not found")

    content_type = request.headers.get("content-type", "")
    accept = request.headers.get("accept", "")
    is_json = "application/json" in content_type or "application/json" in accept

    if is_json:
        try:
            body = await request.json()
            if isinstance(body, dict):
                import re
                time_pat = re.compile(r"^\d{2}:\d{2}$")

                if "start_time" in body:
                    st = str(body["start_time"]).strip() if body["start_time"] else ""
                    if st and time_pat.match(st):
                        p.start_time = st
                        p.start_hour = int(st.split(":")[0])
                    elif not st:
                        p.start_time = None
                        p.start_hour = None

                if "end_time" in body:
                    et = str(body["end_time"]).strip() if body["end_time"] else ""
                    if et and time_pat.match(et):
                        p.end_time = et
                        p.end_hour = int(et.split(":")[0])
                    elif not et:
                        p.end_time = None
                        p.end_hour = None

                if "extra_amount" in body:
                    try:
                        p.extra_amount = Decimal(str(body["extra_amount"]).strip() or "0")
                    except Exception:
                        pass

                if "vehicle_category" in body:
                    vc = str(body["vehicle_category"]).strip() if body["vehicle_category"] else None
                    p.vehicle_category = vc if vc else None
        except Exception:
            pass

    p.is_active = not bool(p.is_active)

    # Sync system_settings.peak_is_active
    all_peaks_q = await db.execute(select(PeakHourSetting))
    all_peaks = all_peaks_q.scalars().all()
    s = await _get_or_create_settings(db)
    s.peak_is_active = any(pk.is_active for pk in all_peaks)

    await db.commit()

    if is_json:
        return {
            "status": "success",
            "id": p.id,
            "is_active": p.is_active,
            "start_time": p.start_time or "",
            "end_time": p.end_time or "",
            "extra_amount": float(p.extra_amount or 0.0),
            "vehicle_category": p.vehicle_category or "",
        }
    return RedirectResponse(url="/admin/settings?tab=peakhours&saved=1", status_code=303)


@router.post("/settings/peak-hours/{id}/update")
async def admin_peak_hours_update(
    id: int,
    request: Request,
    db: AsyncSession = Depends(get_db),
    _: User = Depends(require_superadmin),
):
    from decimal import Decimal
    from app.models import PeakHourSetting
    q = await db.execute(select(PeakHourSetting).where(PeakHourSetting.id == id))
    p = q.scalars().first()
    if not p:
        raise HTTPException(status_code=404, detail="Peak hour setting not found")

    body = await request.json()
    import re
    time_pat = re.compile(r"^\d{2}:\d{2}$")

    if "start_time" in body:
        st = str(body["start_time"]).strip() if body["start_time"] else ""
        if st and time_pat.match(st):
            p.start_time = st
            p.start_hour = int(st.split(":")[0])
        elif not st:
            p.start_time = None
            p.start_hour = None

    if "end_time" in body:
        et = str(body["end_time"]).strip() if body["end_time"] else ""
        if et and time_pat.match(et):
            p.end_time = et
            p.end_hour = int(et.split(":")[0])
        elif not et:
            p.end_time = None
            p.end_hour = None

    if "extra_amount" in body:
        try:
            p.extra_amount = Decimal(str(body["extra_amount"]).strip() or "0")
        except Exception:
            p.extra_amount = Decimal("0.00")

    if "vehicle_category" in body:
        vc = str(body["vehicle_category"]).strip() if body["vehicle_category"] else None
        p.vehicle_category = vc if vc else None

    await db.commit()
    return {"status": "success", "id": p.id}


@router.post("/settings/peak-hours/new")
async def admin_peak_hours_new(
    request: Request,
    db: AsyncSession = Depends(get_db),
    _: User = Depends(require_superadmin),
):
    from decimal import Decimal
    from sqlalchemy import update
    from app.models import PeakHourSetting

    # Shift all existing display_orders up by 1 so new slot takes index 0 (appears FIRST)
    await db.execute(
        update(PeakHourSetting).values(display_order=PeakHourSetting.display_order + 1)
    )

    p = PeakHourSetting(
        start_hour=None,
        end_hour=None,
        start_time=None,
        end_time=None,
        extra_amount=Decimal("0.00"),
        is_active=True,
        display_order=0,
    )
    db.add(p)
    await db.commit()
    await db.refresh(p)

    content_type = request.headers.get("content-type", "")
    accept = request.headers.get("accept", "")
    if "application/json" in content_type or "application/json" in accept:
        return {
            "status": "success",
            "id": p.id,
            "display_order": p.display_order,
            "is_active": p.is_active,
            "start_time": "",
            "end_time": "",
            "extra_amount": "",
            "vehicle_category": "",
        }

    return RedirectResponse(url="/admin/settings?tab=peakhours&saved=1", status_code=303)


class ReorderPeakHoursRequest(BaseModel):
    order: list[int]


@router.post("/settings/peak-hours/reorder")
async def admin_peak_hours_reorder(
    payload: ReorderPeakHoursRequest,
    db: AsyncSession = Depends(get_db),
    _: User = Depends(require_superadmin),
):
    from app.models import PeakHourSetting
    for index, peak_id in enumerate(payload.order):
        q = await db.execute(select(PeakHourSetting).where(PeakHourSetting.id == peak_id))
        p = q.scalars().first()
        if p:
            p.display_order = index
    await db.commit()
    return {"status": "success"}


@router.post("/settings/peak-hours/{id}/delete")
async def admin_peak_hours_delete(
    id: int,
    request: Request,
    db: AsyncSession = Depends(get_db),
    _: User = Depends(require_superadmin),
):
    from app.models import PeakHourSetting
    q = await db.execute(select(PeakHourSetting).where(PeakHourSetting.id == id))
    p = q.scalars().first()
    if not p:
        raise HTTPException(status_code=404, detail="Peak hour setting not found")
    await db.delete(p)

    # Sync system_settings.peak_is_active
    all_peaks_q = await db.execute(select(PeakHourSetting))
    all_peaks = all_peaks_q.scalars().all()
    s = await _get_or_create_settings(db)
    s.peak_is_active = any(pk.is_active for pk in all_peaks if pk.id != id)

    await db.commit()

    content_type = request.headers.get("content-type", "")
    accept = request.headers.get("accept", "")
    if "application/json" in content_type or "application/json" in accept:
        return {"status": "success", "id": id}

    return RedirectResponse(url="/admin/settings?tab=peakhours&saved=1", status_code=303)



# ---------- Vehicle categories ----------
@router.get("/categories", response_class=HTMLResponse)
async def admin_categories(
    request: Request,
    db: AsyncSession = Depends(get_db),
    _: User = Depends(current_admin),
):
    from app.models import FareSetting, Driver

    q = await db.execute(select(FareSetting).order_by(FareSetting.display_order, FareSetting.id))
    categories = q.scalars().all()
    # Per-category driver count, so admin sees impact before deleting
    counts_q = await db.execute(
        select(Driver.vehicle_type, func.count(Driver.id)).group_by(Driver.vehicle_type)
    )
    driver_counts = {vt: n for vt, n in counts_q.all()}
    return templates.TemplateResponse(
        request,
        "categories.html",
        {
            "request": request,
            "active_page": "categories",
            "categories": categories,
            "driver_counts": driver_counts,
        },
    )


def _safe_admin_next(next_url: str, default: str) -> str:
    """Only honor next= when it points back inside /admin/ — avoids open-redirects."""
    if not next_url:
        return default
    try:
        parsed = urllib.parse.urlparse(next_url)
        path_with_query = parsed.path
        if parsed.query:
            path_with_query += f"?{parsed.query}"
        if path_with_query.startswith("/admin/"):
            return path_with_query
    except Exception:
        pass
    if next_url.startswith("/admin/"):
        return next_url
    return default



@router.post("/categories/new")
async def admin_categories_new(
    service_type: str = Form(...),
    display_name: str = Form(...),
    capacity: int = Form(0),
    description: str = Form(""),
    base_fare: float = Form(0),
    per_km_rate: float = Form(0),
    per_minute_rate: float = Form(0),
    min_fare: float = Form(0),
    platform_fee_percent: float = Form(15),
    surge_multiplier: float = Form(1.0),
    pickup_fee_rs: float = Form(0),
    boost: float = Form(0),
    passenger_deductible: float = Form(0),
    promo_message: str = Form(""),
    discount_percentage: float = Form(0),
    search_radius_km: int | None = Form(None),
    is_active: str = Form("on"),
    is_truck: str = Form("off"),
    is_delivery: str = Form("off"),
    rental_hourly_rate: float | None = Form(None),
    image: UploadFile | None = File(None),
    preset_icon: str | None = Form(None),
    next: str = Form(""),
    db: AsyncSession = Depends(get_db),
    _: User = Depends(current_admin),
):
    from app.models import FareSetting
    from decimal import Decimal

    key = service_type.strip().lower()
    if not key:
        raise HTTPException(status_code=400, detail="Service type is required")
    dup = await db.execute(select(FareSetting).where(FareSetting.service_type == key))
    if dup.scalars().first():
        raise HTTPException(status_code=400, detail=f"Category '{key}' already exists")

    if preset_icon:
        image_url = preset_icon
    else:
        image_url = await _save_category_image(image)

    max_order_q = await db.execute(select(func.max(FareSetting.display_order)))
    max_order = max_order_q.scalar() or 0

    db.add(
        FareSetting(
            service_type=key,
            display_name=display_name.strip() or key.title(),
            image_url=image_url,
            capacity=int(capacity or 0),
            description=description.strip() or None,
            promo_message=promo_message.strip() or None,
            discount_percentage=Decimal(str(discount_percentage)),
            is_active=(is_active == "on"),
            is_truck=(is_truck == "on"),
            is_delivery=(is_delivery == "on"),
            base_fare=Decimal(str(base_fare)),
            per_km_rate=Decimal(str(per_km_rate)),
            per_minute_rate=Decimal(str(per_minute_rate)),
            min_fare=Decimal(str(min_fare)),
            platform_fee_percent=Decimal(str(platform_fee_percent)),
            surge_multiplier=Decimal(str(surge_multiplier)),
            pickup_fee_rs=Decimal(str(pickup_fee_rs)),
            boost=Decimal(str(boost)),
            passenger_deductible=Decimal(str(passenger_deductible)),
            search_radius_km=search_radius_km,
            rental_hourly_rate=Decimal(str(rental_hourly_rate)) if rental_hourly_rate is not None else None,
            display_order=max_order + 1,
        )
    )
    await db.commit()
    return RedirectResponse(url=_safe_admin_next(next, "/admin/categories"), status_code=303)


@router.post("/categories/{id}/edit")
async def admin_categories_edit(
    id: int,
    display_name: str = Form(...),
    capacity: int = Form(0),
    description: str = Form(""),
    base_fare: float = Form(0),
    per_km_rate: float = Form(0),
    per_minute_rate: float = Form(0),
    min_fare: float = Form(0),
    platform_fee_percent: float = Form(15),
    surge_multiplier: float = Form(1.0),
    pickup_fee_rs: float | None = Form(None),
    boost: float = Form(0),
    passenger_deductible: float = Form(0),
    promo_message: str = Form(""),
    discount_percentage: float = Form(0),
    search_radius_km: int | None = Form(None),
    is_active: str = Form(""),
    is_truck: str = Form("off"),
    is_delivery: str = Form("off"),
    rental_hourly_rate: float | None = Form(None),
    image: UploadFile | None = File(None),
    preset_icon: str | None = Form(None),
    next: str = Form(""),
    form: str = Form(""),
    db: AsyncSession = Depends(get_db),
    _: User = Depends(current_admin),
):
    from app.models import FareSetting
    from decimal import Decimal

    q = await db.execute(select(FareSetting).where(FareSetting.id == id))
    f = q.scalars().first()
    if not f:
        raise HTTPException(status_code=404, detail="Category not found")
    f.display_name = display_name.strip() or f.service_type.title()
    f.capacity = int(capacity or 0)
    f.description = description.strip() or None
    f.is_active = (is_active == "on")
    f.base_fare = Decimal(str(base_fare))
    f.per_km_rate = Decimal(str(per_km_rate))
    f.per_minute_rate = Decimal(str(per_minute_rate))
    f.min_fare = Decimal(str(min_fare))
    f.platform_fee_percent = Decimal(str(platform_fee_percent))
    f.surge_multiplier = Decimal(str(surge_multiplier))
    # The Services form has only some of the fields; what it doesn't show must stay as it is.
    if form != "services":
        f.promo_message = promo_message.strip() or None
        f.discount_percentage = Decimal(str(discount_percentage))
        f.is_truck = (is_truck == "on")
        f.is_delivery = (is_delivery == "on")
        if pickup_fee_rs is not None:
            f.pickup_fee_rs = Decimal(str(pickup_fee_rs))
        f.boost = Decimal(str(boost))
        f.passenger_deductible = Decimal(str(passenger_deductible))
        f.search_radius_km = search_radius_km
        f.rental_hourly_rate = Decimal(str(rental_hourly_rate)) if rental_hourly_rate is not None else None

    if preset_icon:
        f.image_url = preset_icon
    else:
        new_image = await _save_category_image(image)
        if new_image:
            f.image_url = new_image

    await db.commit()
    return RedirectResponse(url=_safe_admin_next(next, "/admin/categories"), status_code=303)


@router.post("/categories/{id}/delete")
async def admin_categories_delete(
    id: int,
    next: str = Form(""),
    db: AsyncSession = Depends(get_db),
    _: User = Depends(require_superadmin_or_admin),
):
    from app.models import FareSetting, Driver, Booking

    q = await db.execute(select(FareSetting).where(FareSetting.id == id))
    f = q.scalars().first()
    if not f:
        raise HTTPException(status_code=404, detail="Category not found")

    # Guard: refuse delete if drivers or bookings reference this vehicle_type.
    # The admin can deactivate instead.
    drv_count = await db.execute(
        select(func.count(Driver.id)).where(Driver.vehicle_type == f.service_type)
    )
    if drv_count.scalar_one() > 0:
        raise HTTPException(
            status_code=400,
            detail=f"Cannot delete '{f.display_name or f.service_type}': drivers are assigned to this category. Deactivate it instead.",
        )
    bk_count = await db.execute(
        select(func.count(Booking.id)).where(Booking.service_type == f.service_type)
    )
    if bk_count.scalar_one() > 0:
        raise HTTPException(
            status_code=400,
            detail=f"Cannot delete '{f.display_name or f.service_type}': bookings reference this category. Deactivate it instead.",
        )

    await db.delete(f)
    await db.commit()
    return RedirectResponse(url=_safe_admin_next(next, "/admin/categories"), status_code=303)


from pydantic import BaseModel


class ReorderCategoriesRequest(BaseModel):
    order: list[int]


@router.post("/categories/reorder")
async def admin_categories_reorder(
    payload: ReorderCategoriesRequest,
    db: AsyncSession = Depends(get_db),
    _: User = Depends(current_admin),
):
    from app.models import FareSetting
    for index, category_id in enumerate(payload.order):
        q = await db.execute(select(FareSetting).where(FareSetting.id == category_id))
        f = q.scalars().first()
        if f:
            f.display_order = index
    await db.commit()
    return {"status": "success"}


# ---------- Services (table view of vehicle categories) ----------
@router.get("/services", response_class=HTMLResponse)
async def admin_services(
    request: Request,
    db: AsyncSession = Depends(get_db),
    _: User = Depends(current_admin),
):
    from app.models import FareSetting

    q = await db.execute(select(FareSetting).order_by(FareSetting.display_order, FareSetting.id))
    categories = q.scalars().all()
    counts_q = await db.execute(
        select(Driver.vehicle_type, func.count(Driver.id)).group_by(Driver.vehicle_type)
    )
    driver_counts = {vt: n for vt, n in counts_q.all()}
    ss = await _get_or_create_settings(db)
    return templates.TemplateResponse(
        request,
        "services.html",
        {
            "request": request,
            "active_page": "services",
            "categories": categories,
            "road_distance": bool(ss.road_distance_enabled),
            "driver_counts": driver_counts,
        },
    )


@router.post("/services/{id}/toggle")
async def admin_services_toggle(
    id: int,
    db: AsyncSession = Depends(get_db),
    _: User = Depends(current_admin),
):
    from app.models import FareSetting

    q = await db.execute(select(FareSetting).where(FareSetting.id == id))
    f = q.scalars().first()
    if not f:
        raise HTTPException(status_code=404, detail="Service not found")
    f.is_active = not bool(f.is_active)
    await db.commit()
    return RedirectResponse(url="/admin/services", status_code=303)


# ---------- Vehicles ----------
def _vehicles_filter_conditions(status: str = "", category: str = "", search: str = "") -> list:
    """Build SQLAlchemy WHERE conditions shared by the vehicles list and export routes."""
    from sqlalchemy import or_, and_

    conditions = []
    if status:
        st = status.strip().lower()
        if st in ("approved", "verified"):
            conditions.append(DriverVehicle.is_approved == True)
        elif st == "pending":
            conditions.append(
                and_(
                    DriverVehicle.is_approved == False,
                    or_(DriverVehicle.rejection_reason.is_(None), DriverVehicle.rejection_reason == ""),
                )
            )
        elif st == "rejected":
            conditions.append(
                and_(
                    DriverVehicle.rejection_reason.isnot(None),
                    DriverVehicle.rejection_reason != "",
                    DriverVehicle.is_approved == False,
                )
            )
        elif st == "suspended":
            conditions.append(suspended_clause())

    if category and category.strip():
        conditions.append(DriverVehicle.vehicle_type == category.strip().lower())

    if search and search.strip():
        s = f"%{search.strip()}%"
        conditions.append(
            or_(
                DriverVehicle.vehicle_number.ilike(s),
                DriverVehicle.vehicle_model.ilike(s),
                DriverVehicle.vehicle_color.ilike(s),
                DriverVehicle.vehicle_type.ilike(s),
                User.full_name.ilike(s),
                User.phone_number.ilike(s),
                User.email.ilike(s),
            )
        )

    return conditions


def _vehicle_status_label(v: DriverVehicle, drv: Optional[Driver]) -> str:
    """Return the display verification status label matching vehicles.html."""
    if v.is_approved:
        return "Verified"
    if v.rejection_reason:
        return "Rejected"
    if drv and is_suspended(drv):
        return "Suspended"
    return "Pending"


def _safe_spreadsheet_cell(val, allow_leading_plus: bool = False) -> str:
    """Neutralize formula-injection prefixes before writing text to CSV/Excel."""
    if val is None:
        return ""
    s = str(val).strip()
    if not s:
        return ""
    prefixes = ("=", "-", "@", "\t", "\r") if allow_leading_plus else ("=", "+", "-", "@", "\t", "\r")
    if s.lstrip().startswith(prefixes):
        return "'" + s
    return s


@router.get("/vehicles", response_class=HTMLResponse)
async def admin_vehicles(
    request: Request,
    page: int = 1,
    status: str = "",
    category: str = "",
    search: str = "",
    db: AsyncSession = Depends(get_db),
    _: User = Depends(current_admin),
):
    from sqlalchemy import or_, and_
    from app.models import FareSetting

    # Auto-sync any legacy drivers with vehicle_number missing in DriverVehicle
    try:
        missing_legacy = await db.execute(
            select(Driver).outerjoin(DriverVehicle, Driver.id == DriverVehicle.driver_id)
            .where(DriverVehicle.id.is_(None), Driver.vehicle_number.isnot(None), Driver.vehicle_number != "")
        )
        for ld in missing_legacy.scalars().all():
            yr_val = None
            if ld.vehicle_year:
                try:
                    yr_val = int(ld.vehicle_year)
                except (ValueError, TypeError):
                    yr_val = None
            db.add(DriverVehicle(
                driver_id=ld.id,
                vehicle_type=ld.vehicle_type or "bike",
                vehicle_number=ld.vehicle_number,
                vehicle_model=ld.vehicle_model,
                vehicle_color=ld.vehicle_color,
                vehicle_year=yr_val,
                vehicle_photo_url=ld.vehicle_photo_url,
                is_approved=bool(ld.is_approved),
                is_active=True,
                approved_at=ld.approved_at,
            ))
        # Auto-sync missing vehicle photos from Driver.vehicle_photo_url
        missing_photos = await db.execute(
            select(DriverVehicle, Driver)
            .join(Driver, DriverVehicle.driver_id == Driver.id)
            .where(
                or_(DriverVehicle.vehicle_photo_url.is_(None), DriverVehicle.vehicle_photo_url == ""),
                Driver.vehicle_photo_url.isnot(None),
                Driver.vehicle_photo_url != "",
            )
        )
        for dv, d in missing_photos.all():
            if dv.vehicle_number == d.vehicle_number or dv.is_active or not dv.vehicle_photo_url:
                dv.vehicle_photo_url = d.vehicle_photo_url
        await db.commit()
    except Exception as ex:
        await db.rollback()
        logger.warning(f"Error checking legacy driver vehicles: {ex}")

    limit = 50
    offset = (page - 1) * limit

    q = (
        select(DriverVehicle)
        .join(Driver, DriverVehicle.driver_id == Driver.id)
        .outerjoin(User, Driver.user_id == User.id)
        .options(selectinload(DriverVehicle.driver).selectinload(Driver.user))
        .order_by(DriverVehicle.id.desc())
    )
    count_q = (
        select(func.count(DriverVehicle.id))
        .join(Driver, DriverVehicle.driver_id == Driver.id)
        .outerjoin(User, Driver.user_id == User.id)
    )

    conditions = _vehicles_filter_conditions(status=status, category=category, search=search)
    if conditions:
        q = q.where(and_(*conditions))
        count_q = count_q.where(and_(*conditions))

    total_filtered = (await db.execute(count_q)).scalar() or 0
    total_pages = (total_filtered + limit - 1) // limit

    q = q.offset(offset).limit(limit)
    result = await db.execute(q)
    vehicles = result.scalars().all()

    # Totals are unfiltered for the stat cards
    total_vehicles = (await db.execute(select(func.count(DriverVehicle.id)))).scalar() or 0
    pending = (
        await db.execute(
            select(func.count(DriverVehicle.id)).where(
                DriverVehicle.is_approved == False,
                or_(DriverVehicle.rejection_reason.is_(None), DriverVehicle.rejection_reason == ""),
            )
        )
    ).scalar() or 0
    verified = (
        await db.execute(
            select(func.count(DriverVehicle.id)).where(DriverVehicle.is_approved == True)
        )
    ).scalar() or 0

    cats_q = await db.execute(
        select(FareSetting).where(FareSetting.is_active == True).order_by(FareSetting.display_order, FareSetting.id)  # noqa: E712
    )
    categories = cats_q.scalars().all()

    start_idx = (page - 1) * limit + 1 if total_filtered > 0 else 0
    end_idx = min(page * limit, total_filtered)
    page_range = list(range(max(1, page - 3), min(total_pages, page + 3) + 1))

    return templates.TemplateResponse(
        request,
        "vehicles.html",
        {
            "request": request,
            "active_page": "vehicles",
            "vehicles": vehicles,
            "categories": categories,
            "total_vehicles": total_vehicles,
            "pending_count": pending,
            "verified_count": verified,
            "category_count": len(categories),
            "filter_status": status,
            "filter_category": category,
            "filter_search": search,
            "search": search,
            "statuses": ["approved", "pending", "rejected", "suspended"],
            "page": page,
            "total_pages": total_pages,
            "total_filtered": total_filtered,
            "start_idx": start_idx,
            "end_idx": end_idx,
            "page_range": page_range,
        },
    )


@router.get("/vehicles/export")
async def admin_vehicles_export(
    format: str = "xlsx",
    status: str = "",
    category: str = "",
    search: str = "",
    db: AsyncSession = Depends(get_db),
    _: User = Depends(current_admin),
):
    """Export the vehicle management list (respecting active filters) as Excel (.xlsx) or CSV."""
    import csv
    import io
    import re
    from fastapi.responses import StreamingResponse
    from sqlalchemy import and_
    from app.models import FareSetting

    fmt = (format or "xlsx").strip().lower()
    q = (
        select(DriverVehicle)
        .join(Driver, DriverVehicle.driver_id == Driver.id)
        .outerjoin(User, Driver.user_id == User.id)
        .options(selectinload(DriverVehicle.driver).selectinload(Driver.user))
        .order_by(DriverVehicle.id.desc())
    )
    conditions = _vehicles_filter_conditions(status=status, category=category, search=search)
    if conditions:
        q = q.where(and_(*conditions))

    vehicles = (await db.execute(q)).scalars().all()

    cat_rows = (await db.execute(select(FareSetting.service_type, FareSetting.display_name))).all()
    cat_names = {
        stype: (dname or stype.title())
        for stype, dname in cat_rows
        if stype
    }

    now_colombo = datetime.now(COLOMBO_TZ)
    safe_status = re.sub(r"[^a-z0-9_-]", "", (status or "").strip().lower())
    safe_cat = re.sub(r"[^a-z0-9_-]", "", (category or "").strip().lower())
    name_parts = ["ziggo-vehicles"]
    if safe_status:
        name_parts.append(safe_status)
    if safe_cat:
        name_parts.append(safe_cat)
    name_parts.append(now_colombo.strftime("%Y%m%d_%H%M"))
    filename_base = "-".join(name_parts)

    headers = [
        "Vehicle ID",
        "Vehicle Model",
        "Category",
        "Reg No.",
        "Year",
        "Color",
        "Active Vehicle",
        "Verification Status",
        "Rejection Reason",
        "Owner Name",
        "Phone",
        "Email",
        "Driver ID",
        "Area",
        "CR Doc",
        "Insurance Doc",
        "Revenue License",
        "Approved At",
        "Added At",
    ]

    def _category_label(vtype: Optional[str]) -> str:
        if not vtype:
            return "—"
        return cat_names.get(vtype) or cat_names.get(vtype.lower()) or vtype.replace("_", " ").title()

    def _row_values(v: DriverVehicle) -> list:
        drv = v.driver
        usr = drv.user if drv else None
        owner_name = (usr.full_name if usr and usr.full_name else (f"Driver #{drv.id}" if drv else "—"))
        return [
            v.id,
            v.vehicle_model or "—",
            _category_label(v.vehicle_type),
            v.vehicle_number or "—",
            v.vehicle_year if v.vehicle_year is not None else "—",
            v.vehicle_color.title() if v.vehicle_color else "—",
            "Yes" if v.is_active else "No",
            _vehicle_status_label(v, drv),
            v.rejection_reason or "",
            owner_name,
            usr.phone_number if (usr and usr.phone_number) else "—",
            usr.email if (usr and usr.email) else "",
            drv.id if drv else "",
            drv.area if (drv and drv.area) else "",
            "Uploaded" if v.registration_doc_url else "Missing",
            "Uploaded" if v.insurance_doc_url else "Missing",
            "Uploaded" if v.revenue_license_doc_url else "Missing",
            format_colombo_dt(v.approved_at) if v.approved_at else "",
            format_colombo_dt(v.created_at) if v.created_at else "",
        ]

    if fmt == "csv":
        buf = io.StringIO()
        buf.write("\ufeff")
        writer = csv.writer(buf)
        writer.writerow(headers)
        for v in vehicles:
            row = _row_values(v)
            writer.writerow([
                val if isinstance(val, int) else _safe_spreadsheet_cell(val)
                for val in row
            ])
        buf.seek(0)
        return StreamingResponse(
            iter([buf.getvalue().encode("utf-8")]),
            media_type="text/csv; charset=utf-8",
            headers={
                "Content-Disposition": f'attachment; filename="{filename_base}.csv"',
                "X-Content-Type-Options": "nosniff",
                "Cache-Control": "no-store",
            },
        )

    import openpyxl
    from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
    from openpyxl.utils import get_column_letter

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Vehicles Report"

    header_font = Font(name="Calibri", bold=True, color="FFFFFF", size=11)
    header_fill = PatternFill("solid", fgColor="1E3A8A")
    center_align = Alignment(horizontal="center", vertical="center")
    left_align = Alignment(horizontal="left", vertical="center")
    thin = Side(style="thin", color="CBD5E1")
    thin_border = Border(left=thin, right=thin, top=thin, bottom=thin)

    last_col_letter = get_column_letter(len(headers))
    ws.merge_cells(f"A1:{last_col_letter}1")
    title_cell = ws["A1"]
    title_cell.value = "Ziggo Vehicle Management Report"
    title_cell.font = Font(name="Calibri", bold=True, size=14, color="1E3A8A")
    title_cell.alignment = center_align
    ws.row_dimensions[1].height = 28

    filter_parts = [
        f"Generated: {now_colombo.strftime('%d %b %Y %I:%M %p')}",
        f"Total Vehicles: {len(vehicles)}",
    ]
    if status and status.strip():
        filter_parts.append(f"Status: {status.strip().title()}")
    if category and category.strip():
        filter_parts.append(f"Category: {_category_label(category.strip())}")
    if search and search.strip():
        filter_parts.append(f"Search: {_safe_spreadsheet_cell(search.strip())}")

    ws.merge_cells(f"A2:{last_col_letter}2")
    subtitle_cell = ws["A2"]
    subtitle_cell.value = "  |  ".join(filter_parts)
    subtitle_cell.font = Font(name="Calibri", italic=True, size=10, color="64748B")
    subtitle_cell.alignment = center_align
    ws.row_dimensions[2].height = 18

    for col_idx, header in enumerate(headers, start=1):
        cell = ws.cell(row=3, column=col_idx, value=header)
        cell.font = header_font
        cell.fill = header_fill
        cell.alignment = center_align
        cell.border = thin_border
    ws.row_dimensions[3].height = 24

    status_fonts = {
        "Verified": Font(name="Calibri", bold=True, size=10, color="059669"),
        "Pending": Font(name="Calibri", bold=True, size=10, color="D97706"),
        "Rejected": Font(name="Calibri", bold=True, size=10, color="DC2626"),
        "Suspended": Font(name="Calibri", bold=True, size=10, color="DC2626"),
    }
    even_fill = PatternFill("solid", fgColor="FFFFFF")
    odd_fill = PatternFill("solid", fgColor="F8FAFC")
    centered_cols = {1, 5, 7, 8, 13, 15, 16, 17}
    text_code_cols = {4, 11}  # Reg No. and Phone (preserve leading zeros)

    for row_idx, v in enumerate(vehicles, start=4):
        row_data = _row_values(v)
        fill = even_fill if row_idx % 2 == 0 else odd_fill
        for col_idx, val in enumerate(row_data, start=1):
            is_phone_plus = col_idx == 11 and isinstance(val, str) and bool(re.fullmatch(r"\+\d[\d\s-]*", val.strip()))
            if isinstance(val, int):
                cell = ws.cell(row=row_idx, column=col_idx, value=val)
            else:
                safe_val = _safe_spreadsheet_cell(val, allow_leading_plus=is_phone_plus)
                cell = ws.cell(row=row_idx, column=col_idx, value=safe_val)
                cell.data_type = "s"
            cell.border = thin_border
            cell.fill = fill
            cell.font = status_fonts.get(val, Font(name="Calibri", size=10)) if col_idx == 8 else Font(name="Calibri", size=10)
            cell.alignment = center_align if col_idx in centered_cols else left_align
            if col_idx in text_code_cols:
                cell.number_format = "@"
        ws.row_dimensions[row_idx].height = 20

    for col_idx in range(1, len(headers) + 1):
        col_letter = get_column_letter(col_idx)
        max_len = len(headers[col_idx - 1])
        for row_idx in range(4, len(vehicles) + 4):
            cell_val = ws.cell(row=row_idx, column=col_idx).value
            if cell_val is not None:
                max_len = max(max_len, len(str(cell_val)))
        ws.column_dimensions[col_letter].width = min(max(max_len + 4, 11), 40)

    ws.freeze_panes = "A4"
    last_data_row = max(3, len(vehicles) + 3)
    ws.auto_filter.ref = f"A3:{last_col_letter}{last_data_row}"

    buf_xlsx = io.BytesIO()
    wb.save(buf_xlsx)
    buf_xlsx.seek(0)
    return StreamingResponse(
        buf_xlsx,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={
            "Content-Disposition": f'attachment; filename="{filename_base}.xlsx"',
            "X-Content-Type-Options": "nosniff",
            "Cache-Control": "no-store",
        },
    )


@router.get("/vehicles/export/excel")
async def admin_vehicles_export_excel(
    status: str = "",
    category: str = "",
    search: str = "",
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(current_admin),
):
    """Alias for exporting the vehicle list as Excel (.xlsx)."""
    return await admin_vehicles_export(
        format="xlsx",
        status=status,
        category=category,
        search=search,
        db=db,
        _=admin,
    )


@router.post("/vehicles/{vehicle_id}/edit")
async def admin_vehicles_edit(
    vehicle_id: int,
    request: Request,
    vehicle_type: str = Form(...),
    vehicle_number: str = Form(""),
    vehicle_model: str = Form(""),
    vehicle_color: str = Form(""),
    vehicle_year: str = Form(""),
    next: str = Form(""),
    photo: UploadFile | None = File(None),
    db: AsyncSession = Depends(get_db),
    _: User = Depends(current_admin),
):
    q = await db.execute(
        select(DriverVehicle)
        .options(selectinload(DriverVehicle.driver))
        .where(DriverVehicle.id == vehicle_id)
    )
    v = q.scalars().first()
    if not v:
        raise HTTPException(status_code=404, detail="Vehicle not found")

    # Plate uniqueness if changed
    plate = (vehicle_number or "").strip().upper()
    if plate and plate != (v.vehicle_number or "").upper():
        dup = await db.execute(
            select(DriverVehicle).where(
                DriverVehicle.vehicle_number == plate,
                DriverVehicle.id != vehicle_id,
            )
        )
        if dup.scalars().first():
            raise HTTPException(status_code=400, detail=f"Reg. number '{plate}' is already in use")

    v.vehicle_type = vehicle_type.strip().lower() or v.vehicle_type
    v.vehicle_number = plate or v.vehicle_number
    v.vehicle_model = vehicle_model.strip() or None
    v.vehicle_color = vehicle_color.strip() or None
    v.vehicle_year = int(vehicle_year) if vehicle_year.strip().isdigit() else None
    new_photo = await _save_vehicle_photo(photo)
    if new_photo:
        v.vehicle_photo_url = new_photo

    # If this is the driver's active vehicle, sync changes back to Driver record
    if v.driver and (v.is_active or v.driver.vehicle_number == v.vehicle_number or not v.driver.vehicle_number):
        v.driver.vehicle_type = v.vehicle_type
        v.driver.vehicle_number = v.vehicle_number
        v.driver.vehicle_model = v.vehicle_model
        v.driver.vehicle_color = v.vehicle_color
        v.driver.vehicle_year = v.vehicle_year
        if new_photo:
            v.driver.vehicle_photo_url = new_photo

    await db.commit()
    next_url = next or request.headers.get("referer") or "/admin/vehicles"
    return RedirectResponse(url=_safe_admin_next(next_url, "/admin/vehicles"), status_code=303)


@router.post("/vehicles/{vehicle_id}/verify")
async def admin_vehicles_verify(
    vehicle_id: int,
    request: Request,
    next: str = Form(""),
    db: AsyncSession = Depends(get_db),
    _: User = Depends(current_admin),
):
    q = await db.execute(
        select(DriverVehicle)
        .options(selectinload(DriverVehicle.driver))
        .where(DriverVehicle.id == vehicle_id)
    )
    v = q.scalars().first()
    if v:
        v.is_approved = True
        v.rejection_reason = None
        v.approved_at = datetime.now(timezone.utc)
        if v.driver:
            if not v.driver.vehicle_number or v.is_active:
                v.is_active = True
                v.driver.vehicle_type = v.vehicle_type
                v.driver.vehicle_number = v.vehicle_number
                v.driver.vehicle_model = v.vehicle_model
                v.driver.vehicle_color = v.vehicle_color
                v.driver.vehicle_year = v.vehicle_year
                if v.vehicle_photo_url:
                    v.driver.vehicle_photo_url = v.vehicle_photo_url

            # If driver was pending and this is approved, approve the driver too
            if v.driver.status == DriverStatus.PENDING and not v.driver.is_approved:
                v.driver.is_approved = True
                v.driver.status = DriverStatus.APPROVED
                v.driver.approved_at = datetime.now(timezone.utc)

        await db.commit()
    next_url = next or request.headers.get("referer") or "/admin/vehicles"
    return RedirectResponse(url=_safe_admin_next(next_url, "/admin/vehicles"), status_code=303)


@router.post("/vehicles/{vehicle_id}/reject")
async def admin_vehicles_reject(
    vehicle_id: int,
    request: Request,
    reason: str = Form(""),
    next: str = Form(""),
    db: AsyncSession = Depends(get_db),
    _: User = Depends(current_admin),
):
    q = await db.execute(
        select(DriverVehicle)
        .options(selectinload(DriverVehicle.driver))
        .where(DriverVehicle.id == vehicle_id)
    )
    v = q.scalars().first()
    if v:
        v.is_approved = False
        v.is_active = False
        v.rejection_reason = reason.strip() if reason else "Rejected by admin"
        v.approved_at = None
        await db.commit()
    next_url = next or request.headers.get("referer") or "/admin/vehicles"
    return RedirectResponse(url=_safe_admin_next(next_url, "/admin/vehicles"), status_code=303)


@router.post("/vehicles/{vehicle_id}/revoke")
async def admin_vehicles_revoke(
    vehicle_id: int,
    request: Request,
    next: str = Form(""),
    db: AsyncSession = Depends(get_db),
    _: User = Depends(current_admin),
):
    q = await db.execute(
        select(DriverVehicle)
        .options(selectinload(DriverVehicle.driver))
        .where(DriverVehicle.id == vehicle_id)
    )
    v = q.scalars().first()
    if v:
        v.is_approved = False
        v.is_active = False
        v.approved_at = None
        if v.driver and v.driver.vehicle_number == v.vehicle_number:
            # Check if driver has another approved vehicle to switch to
            other_q = await db.execute(
                select(DriverVehicle).where(
                    DriverVehicle.driver_id == v.driver_id,
                    DriverVehicle.id != v.id,
                    DriverVehicle.is_approved == True,
                )
            )
            other_v = other_q.scalars().first()
            if other_v:
                other_v.is_active = True
                v.driver.vehicle_type = other_v.vehicle_type
                v.driver.vehicle_number = other_v.vehicle_number
                v.driver.vehicle_model = other_v.vehicle_model
                v.driver.vehicle_color = other_v.vehicle_color
                v.driver.vehicle_year = other_v.vehicle_year
                v.driver.vehicle_photo_url = other_v.vehicle_photo_url
            else:
                v.driver.is_online = False
                v.driver.is_approved = False
                v.driver.status = DriverStatus.SUSPENDED

        await db.commit()
    next_url = next or request.headers.get("referer") or "/admin/vehicles"
    return RedirectResponse(url=_safe_admin_next(next_url, "/admin/vehicles"), status_code=303)


# ---------- Flash pricing ----------
@router.get("/flash-pricing", response_class=HTMLResponse)
async def admin_flash_pricing(
    request: Request,
    db: AsyncSession = Depends(get_db),
    _: User = Depends(current_admin),
):
    from app.models import FlashWeightTier

    q = await db.execute(
        select(FlashWeightTier).order_by(FlashWeightTier.display_order, FlashWeightTier.id)
    )
    return templates.TemplateResponse(
        request, "flash_pricing.html",
        {
            "request": request,
            "active_page": "flash-pricing",
            "tiers": q.scalars().all(),
        },
    )


@router.post("/flash-pricing/new")
async def admin_flash_pricing_new(
    label: str = Form(...),
    min_weight_kg: float = Form(...),
    max_weight_kg: str = Form(""),
    representative_weight_kg: float = Form(...),
    surcharge: float = Form(...),
    icon: str = Form("inventory_2"),
    display_order: int = Form(0),
    db: AsyncSession = Depends(get_db),
    _: User = Depends(current_admin),
):
    from decimal import Decimal
    from app.models import FlashWeightTier

    max_val = None
    if max_weight_kg.strip():
        try:
            max_val = Decimal(max_weight_kg.strip())
        except (ValueError, TypeError):
            max_val = None

    db.add(
        FlashWeightTier(
            label=label.strip(),
            min_weight_kg=Decimal(str(min_weight_kg)),
            max_weight_kg=max_val,
            representative_weight_kg=Decimal(str(representative_weight_kg)),
            surcharge=Decimal(str(surcharge)),
            icon=icon.strip() or "inventory_2",
            display_order=display_order,
            is_active=True,
        )
    )
    await db.commit()
    return RedirectResponse(url="/admin/flash-pricing", status_code=303)


@router.post("/flash-pricing/update")
async def admin_flash_pricing_update(
    id: int = Form(...),
    label: str = Form(...),
    min_weight_kg: float = Form(...),
    max_weight_kg: str = Form(""),
    representative_weight_kg: float = Form(...),
    surcharge: float = Form(...),
    icon: str = Form("inventory_2"),
    display_order: int = Form(0),
    db: AsyncSession = Depends(get_db),
    _: User = Depends(current_admin),
):
    from decimal import Decimal
    from app.models import FlashWeightTier

    q = await db.execute(select(FlashWeightTier).where(FlashWeightTier.id == id))
    t = q.scalars().first()
    if not t:
        raise HTTPException(status_code=404, detail="Tier not found")

    max_val = None
    if max_weight_kg.strip():
        try:
            max_val = Decimal(max_weight_kg.strip())
        except (ValueError, TypeError):
            max_val = None

    t.label = label.strip()
    t.min_weight_kg = Decimal(str(min_weight_kg))
    t.max_weight_kg = max_val
    t.representative_weight_kg = Decimal(str(representative_weight_kg))
    t.surcharge = Decimal(str(surcharge))
    t.icon = icon.strip() or "inventory_2"
    t.display_order = display_order
    await db.commit()
    return RedirectResponse(url="/admin/flash-pricing", status_code=303)


@router.post("/flash-pricing/{tier_id}/toggle")
async def admin_flash_pricing_toggle(
    tier_id: int,
    db: AsyncSession = Depends(get_db),
    _: User = Depends(current_admin),
):
    from app.models import FlashWeightTier

    q = await db.execute(select(FlashWeightTier).where(FlashWeightTier.id == tier_id))
    t = q.scalars().first()
    if t:
        t.is_active = not bool(t.is_active)
        await db.commit()
    return RedirectResponse(url="/admin/flash-pricing", status_code=303)


@router.post("/flash-pricing/{tier_id}/delete")
async def admin_flash_pricing_delete(
    tier_id: int,
    db: AsyncSession = Depends(get_db),
    _: User = Depends(require_superadmin_or_admin),
):
    from app.models import FlashWeightTier

    q = await db.execute(select(FlashWeightTier).where(FlashWeightTier.id == tier_id))
    t = q.scalars().first()
    if t:
        await db.delete(t)
        await db.commit()
    return RedirectResponse(url="/admin/flash-pricing", status_code=303)


@router.get("/restaurants", response_class=HTMLResponse)
async def admin_restaurants(
    request: Request,
    page: int = 1,
    search: str = "",
    status: str = "all",
    db: AsyncSession = Depends(get_db),
    _: User = Depends(current_admin),
):
    from app.models import Restaurant, FoodOrder, FoodOrderStatus
    from decimal import Decimal

    limit = 50
    offset = (page - 1) * limit

    count_q = select(func.count(Restaurant.id))
    q = select(Restaurant)

    if search:
        count_q = count_q.where(Restaurant.name.ilike(f"%{search}%"))
        q = q.where(Restaurant.name.ilike(f"%{search}%"))
        
    if status == "active":
        count_q = count_q.where(Restaurant.is_active == True)
        q = q.where(Restaurant.is_active == True)
    elif status == "pending":
        count_q = count_q.where(Restaurant.is_active == False)
        q = q.where(Restaurant.is_active == False)

    total = (await db.execute(count_q)).scalar() or 0
    total_pages = (total + limit - 1) // limit

    # Order pending (is_active=False) first so owner self-registrations rise
    # to the top of the admin's attention. Within each group, newest first.
    q = q.order_by(Restaurant.is_active.asc(), Restaurant.id.desc()).offset(offset).limit(limit)
    result = await db.execute(q)
    restaurants = result.scalars().all()

    # Join the owner's phone and name so the admin can identify who registered each one.
    owner_ids = [r.owner_id for r in restaurants if r.owner_id]
    owner_info_by_id: dict[int, dict] = {}
    if owner_ids:
        u_q = await db.execute(select(User).where(User.id.in_(owner_ids)))
        owner_info_by_id = {u.id: {"phone": u.phone_number, "name": u.full_name} for u in u_q.scalars().all()}

    rows = [
        {
            "id": r.id,
            "name": r.name,
            "description": r.description,
            "cuisine": r.cuisine,
            "address": r.address,
            "phone_number": r.phone_number,
            "rating": r.rating,
            "delivery_fee": r.delivery_fee,
            "opening_time": r.opening_time,
            "closing_time": r.closing_time,
            "eta_minutes": r.eta_minutes,
            "pickup_fee": r.pickup_fee,
            "per_km_rate": r.per_km_rate,
            "boost": r.boost,
            "commission_percentage": r.commission_percentage,
            "max_settle_amount": r.max_settle_amount,
            "is_active": r.is_active,
            "owner_id": r.owner_id,
            "owner_phone": owner_info_by_id.get(r.owner_id or 0, {}).get("phone"),
            "owner_full_name": owner_info_by_id.get(r.owner_id or 0, {}).get("name"),
            "lat": r.lat,
            "lng": r.lng,
            "image_url": r.image_url,
        }
        for r in restaurants
    ]

    start_idx = (page - 1) * limit + 1 if total > 0 else 0
    end_idx = min(page * limit, total)
    page_range = list(range(max(1, page - 3), min(total_pages, page + 3) + 1))

    # Calculate Total Commission and Payout
    stats_q = await db.execute(
        select(FoodOrder.final_amount, FoodOrder.delivery_fee, Restaurant.commission_percentage)
        .join(Restaurant, FoodOrder.restaurant_id == Restaurant.id)
        .where(FoodOrder.status == FoodOrderStatus.DELIVERED)
    )
    total_commission = Decimal("0")
    total_payout = Decimal("0")
    for final_amt, dev_fee, comm_pct in stats_q.all():
        base_amt = (final_amt or Decimal("0")) - (dev_fee or Decimal("0"))
        comm = (base_amt * (comm_pct or Decimal("10.0"))) / Decimal("100")
        total_commission += comm
        total_payout += (base_amt - comm)

    return templates.TemplateResponse(
        request, "restaurants.html",
        {
            "request": request,
            "active_page": "restaurants",
            "restaurants": rows,
            "page": page,
            "total_pages": total_pages,
            "total_restaurants": total,
            "start_idx": start_idx,
            "end_idx": end_idx,
            "page_range": page_range,
            "search": search,
            "status": status,
            "total_commission": total_commission,
            "total_payout": total_payout,
        },
    )



@router.post("/restaurants/{restaurant_id}/edit")
async def admin_restaurant_edit(
    restaurant_id: int,
    owner_phone: str = Form(None),
    owner_full_name: str = Form(""),
    name: str = Form(...),
    description: str = Form(""),
    cuisine: str = Form(""),
    address: str = Form(""),
    lat: float = Form(6.9271),
    lng: float = Form(79.8612),
    phone_number: str = Form(""),
    image: UploadFile | None = File(None),
    opening_time: str = Form(""),
    closing_time: str = Form(""),
    delivery_fee: float = Form(150),
    eta_minutes: int = Form(30),
    pickup_fee: float = Form(70.00),
    per_km_rate: float = Form(40.00),
    boost: float = Form(0.00),
    commission_percentage: float = Form(20.00),
    max_settle_amount: float = Form(1000.00),
    db: AsyncSession = Depends(get_db),
    _: User = Depends(current_admin),
):
    from decimal import Decimal
    from app.models import Restaurant, UserRole, User

    q = await db.execute(select(Restaurant).where(Restaurant.id == restaurant_id))
    r = q.scalars().first()
    if not r:
        raise HTTPException(status_code=404, detail="Restaurant not found")

    # Save uploaded image if provided
    uploaded_url = await _save_restaurant_image(image)

    if owner_phone:
        phone = owner_phone.strip()
        if len(phone) != 10 or not phone.isdigit():
            raise HTTPException(status_code=400, detail="Owner phone must be exactly 10 digits.")
        
        # Locate or create the owner user.
        uq = await db.execute(select(User).where(User.phone_number == phone))
        owner = uq.scalars().first()
        if owner is None:
            owner = User(
                phone_number=phone,
                role=UserRole.RESTAURANT_OWNER,
                full_name=owner_full_name.strip() or None,
                is_active=True,
            )
            db.add(owner)
            await db.flush()
        else:
            if owner_full_name.strip():
                owner.full_name = owner_full_name.strip()
                
            existing = await db.execute(
                select(Restaurant).where(Restaurant.owner_id == owner.id, Restaurant.id != restaurant_id)
            )
            if existing.scalars().first() is not None:
                raise HTTPException(status_code=400, detail=f"User {phone} already owns a different restaurant.")
            
            if owner.role in (UserRole.CUSTOMER, UserRole.DRIVER, UserRole.MARKET_OWNER):
                owner.role = UserRole.RESTAURANT_OWNER

        r.owner_id = owner.id

    r.name = name.strip() or r.name
    r.description = description.strip() or None
    r.cuisine = cuisine.strip() or None
    r.address = address.strip() or None
    r.lat = Decimal(str(lat))
    r.lng = Decimal(str(lng))
    r.phone_number = phone_number.strip() or r.phone_number
    if uploaded_url:
        r.image_url = uploaded_url
    r.opening_time = opening_time.strip() or r.opening_time
    r.closing_time = closing_time.strip() or r.closing_time
    r.delivery_fee = Decimal(str(delivery_fee))
    r.eta_minutes = eta_minutes
    r.pickup_fee = Decimal(str(pickup_fee))
    r.per_km_rate = Decimal(str(per_km_rate))
    r.boost = Decimal(str(boost))
    r.commission_percentage = Decimal(str(commission_percentage))
    r.max_settle_amount = Decimal(str(max_settle_amount))
    await db.commit()
    return RedirectResponse(url="/admin/restaurants", status_code=303)


@router.post("/restaurants/{restaurant_id}/approve")
async def admin_restaurant_approve(
    restaurant_id: int,
    db: AsyncSession = Depends(get_db),
    _: User = Depends(current_admin),
):
    from app.models import Notification, Restaurant
    from app.services.ws_manager import manager

    q = await db.execute(select(Restaurant).where(Restaurant.id == restaurant_id))
    r = q.scalars().first()
    if r:
        was_pending = not bool(r.is_active)
        r.is_active = True
        await db.commit()
        # Push to the owner's app so they don't have to refresh.
        if was_pending and r.owner_id:
            await manager.send(
                r.owner_id,
                "restaurant_approved",
                {"restaurant_id": r.id, "name": r.name},
            )
            db.add(
                Notification(
                    user_id=r.owner_id,
                    title="Restaurant approved",
                    body=f"{r.name} is now live on Ziggo. You can start accepting orders.",
                    type="restaurant_approved",
                )
            )
            await db.commit()
    return RedirectResponse(url="/admin/restaurants", status_code=303)


@router.post("/restaurants/{restaurant_id}/suspend")
async def admin_restaurant_suspend(
    restaurant_id: int,
    db: AsyncSession = Depends(get_db),
    _: User = Depends(current_admin),
):
    from app.models import Notification, Restaurant
    from app.services.ws_manager import manager

    q = await db.execute(select(Restaurant).where(Restaurant.id == restaurant_id))
    r = q.scalars().first()
    if r:
        r.is_active = False
        # Force-close so any in-flight orders don't get accepted while suspended.
        if r.is_open is not None:
            r.is_open = False
        await db.commit()
        if r.owner_id:
            await manager.send(
                r.owner_id,
                "restaurant_suspended",
                {"restaurant_id": r.id, "name": r.name},
            )
            db.add(
                Notification(
                    user_id=r.owner_id,
                    title="Restaurant suspended",
                    body=f"{r.name} has been suspended by admin. Contact support for details.",
                    type="restaurant_suspended",
                )
            )
            await db.commit()
    return RedirectResponse(url="/admin/restaurants", status_code=303)


@router.post("/restaurants/{restaurant_id}/delete")
@router.get("/restaurants/{restaurant_id}/delete")
async def admin_restaurant_delete(
    restaurant_id: int,
    db: AsyncSession = Depends(get_db),
    _: User = Depends(require_superadmin_or_admin),
):
    from app.models import Restaurant
    try:
        q = await db.execute(select(Restaurant).where(Restaurant.id == restaurant_id))
        r = q.scalars().first()
        if r:
            await db.delete(r)
            await db.commit()
    except Exception:
        await db.rollback()
        # Fallback: deactivate if hard delete encountered unexpected lock
        q = await db.execute(select(Restaurant).where(Restaurant.id == restaurant_id))
        r = q.scalars().first()
        if r:
            r.is_active = False
            r.is_open = False
            await db.commit()
    return RedirectResponse(url="/admin/restaurants", status_code=303)



@router.get("/restaurants/new", response_class=HTMLResponse)
async def admin_restaurant_new_form(
    request: Request,
    _: User = Depends(current_admin),
):
    return templates.TemplateResponse(
        request, "restaurant_new.html",
        {"request": request, "active_page": "restaurants", "error": None, "form": {}},
    )


@router.post("/restaurants/new")
async def admin_restaurant_new_submit(
    request: Request,
    owner_phone: str = Form(...),
    owner_full_name: str = Form(""),
    name: str = Form(...),
    description: str = Form(""),
    cuisine: str = Form(""),
    address: str = Form(""),
    lat: float = Form(6.9271),
    lng: float = Form(79.8612),
    phone_number: str = Form(""),
    image: UploadFile | None = File(None),
    opening_time: str = Form("09:00"),
    closing_time: str = Form("22:00"),
    delivery_fee: float = Form(150),
    eta_minutes: int = Form(30),
    pickup_fee: float = Form(70.00),
    per_km_rate: float = Form(40.00),
    boost: float = Form(0.00),
    commission_percentage: float = Form(20.00),
    max_settle_amount: float = Form(1000.00),
    db: AsyncSession = Depends(get_db),
    _: User = Depends(current_admin),
):
    """Admin pre-creates a restaurant. If the phone already belongs to a
    user, we reuse them (and bump customers up to restaurant_owner).
    Otherwise we create a fresh user with role=restaurant_owner."""
    from decimal import Decimal
    from app.models import Restaurant, UserRole

    # Save uploaded image first
    saved_image_url = await _save_restaurant_image(image)

    form_echo = {
        "owner_phone": owner_phone,
        "owner_full_name": owner_full_name,
        "name": name,
        "description": description,
        "cuisine": cuisine,
        "address": address,
        "lat": lat,
        "lng": lng,
        "phone_number": phone_number,
        "image_url": saved_image_url or "",
        "opening_time": opening_time,
        "closing_time": closing_time,
        "delivery_fee": delivery_fee,
        "eta_minutes": eta_minutes,
        "pickup_fee": pickup_fee,
        "per_km_rate": per_km_rate,
        "boost": boost,
        "commission_percentage": commission_percentage,
        "max_settle_amount": max_settle_amount,
    }

    phone = owner_phone.strip()
    if len(phone) != 10 or not phone.isdigit():
        return templates.TemplateResponse(
            request, "restaurant_new.html",
            {
                "request": request,
                "active_page": "restaurants",
                "error": "Owner phone must be exactly 10 digits.",
                "form": form_echo,
            },
        )

    # Locate or create the owner user.
    uq = await db.execute(select(User).where(User.phone_number == phone))
    owner = uq.scalars().first()
    if owner is None:
        owner = User(
            phone_number=phone,
            role=UserRole.RESTAURANT_OWNER,
            full_name=owner_full_name.strip() or None,
            is_active=True,
        )
        db.add(owner)
        await db.flush()
    else:
        existing = await db.execute(
            select(Restaurant).where(Restaurant.owner_id == owner.id)
        )
        if existing.scalars().first() is not None:
            return templates.TemplateResponse(
                request, "restaurant_new.html",
                {
                    "request": request,
                    "active_page": "restaurants",
                    "error": f"User {phone} already owns a restaurant.",
                    "form": form_echo,
                },
            )
        if owner.role in (UserRole.CUSTOMER, UserRole.DRIVER, UserRole.MARKET_OWNER):
            owner.role = UserRole.RESTAURANT_OWNER
            if owner_full_name.strip() and not owner.full_name:
                owner.full_name = owner_full_name.strip()

    r = Restaurant(
        owner_id=owner.id,
        name=name.strip(),
        description=description.strip() or None,
        cuisine=cuisine.strip() or None,
        address=address.strip() or None,
        lat=Decimal(str(lat)),
        lng=Decimal(str(lng)),
        phone_number=phone_number.strip() or phone,
        image_url=saved_image_url,
        opening_time=opening_time.strip() or None,
        closing_time=closing_time.strip() or None,
        delivery_fee=Decimal(str(delivery_fee)),
        eta_minutes=eta_minutes,
        pickup_fee=Decimal(str(pickup_fee)),
        per_km_rate=Decimal(str(per_km_rate)),
        boost=Decimal(str(boost)),
        commission_percentage=Decimal(str(commission_percentage)),
        max_settle_amount=Decimal(str(max_settle_amount)),
        rating=Decimal("4.5"),
        is_active=True,  # admin pre-creates as already-approved
        is_open=True,
    )
    db.add(r)
    await db.commit()
    await db.refresh(r)
    return RedirectResponse(url=f"/admin/restaurants/{r.id}", status_code=303)


@router.post("/restaurants/{restaurant_id}/pay-settlement")
async def admin_restaurant_pay_settlement(
    restaurant_id: int,
    request: Request,
    db: AsyncSession = Depends(get_db),
    _: User = Depends(current_admin),
):
    from app.models import Restaurant, FoodOrder, FoodOrderStatus, WalletTransaction, Customer
    import secrets
    
    q = await db.execute(select(Restaurant).where(Restaurant.id == restaurant_id))
    r = q.scalars().first()
    if not r:
        return RedirectResponse("/admin/restaurants", status_code=303)
        
    oq = await db.execute(
        select(FoodOrder).where(
            FoodOrder.restaurant_id == r.id,
            FoodOrder.status == FoodOrderStatus.DELIVERED
        )
    )
    orders = oq.scalars().all()
    
    cod_orders = [o for o in orders if o.payment_method == "cash"]
    online_orders = [o for o in orders if o.payment_method != "cash"]
    
    cod_sales = sum((o.final_amount or Decimal(0)) - (o.delivery_fee or Decimal(0)) for o in cod_orders)
    online_sales = sum((o.final_amount or Decimal(0)) - (o.delivery_fee or Decimal(0)) for o in online_orders)
    
    comm_pct = Decimal(str(r.commission_percentage)) if r.commission_percentage is not None else Decimal("20.0")
    commission_owed_to_admin = (cod_sales * comm_pct) / Decimal("100.0")
    settlement_owed_to_vendor = online_sales * (Decimal("100.0") - comm_pct) / Decimal("100.0")
    
    tq = await db.execute(
        select(WalletTransaction).where(
            WalletTransaction.user_id == r.owner_id,
            WalletTransaction.type == "commission_payment"
        )
    )
    txs = tq.scalars().all()
    total_paid_to_admin = sum(tx.amount for tx in txs if tx.amount)
    
    stq = await db.execute(
        select(WalletTransaction).where(
            WalletTransaction.user_id == r.owner_id,
            WalletTransaction.type == "settlement_payment"
        )
    )
    settlement_txs = stq.scalars().all()
    total_paid_to_vendor = sum(tx.amount for tx in settlement_txs if tx.amount)
    
    net_owed_to_admin = (commission_owed_to_admin - total_paid_to_admin) - (settlement_owed_to_vendor - total_paid_to_vendor)
    
    if net_owed_to_admin >= Decimal("0"):
        return RedirectResponse(f"/admin/restaurants/{restaurant_id}", status_code=303)
        
    admin_owes_vendor = -net_owed_to_admin
    
    ref = "SETTLE" + secrets.token_hex(4).upper()
    
    cq = await db.execute(select(Customer).where(Customer.user_id == r.owner_id))
    c = cq.scalars().first()
    if c:
        c.wallet_balance = (c.wallet_balance or Decimal("0")) + admin_owes_vendor
        
    tx = WalletTransaction(
        user_id=r.owner_id,
        amount=admin_owes_vendor,
        type="settlement_payment",
        description="Admin Settlement Payment",
        reference_id=ref,
        balance_after=(c.wallet_balance if c else admin_owes_vendor)
    )
    db.add(tx)
    await db.commit()
    
    return RedirectResponse(f"/admin/restaurants/{restaurant_id}", status_code=303)

@router.get("/restaurants/{restaurant_id}", response_class=HTMLResponse)
async def admin_restaurant_detail(
    restaurant_id: int,
    request: Request,
    db: AsyncSession = Depends(get_db),
    _: User = Depends(current_admin),
):
    from app.models import Restaurant, MenuCategory, MenuItem, FoodCategory

    rq = await db.execute(
        select(Restaurant)
        .options(
            selectinload(Restaurant.categories),
            selectinload(Restaurant.items),
            selectinload(Restaurant.food_categories),
        )
        .where(Restaurant.id == restaurant_id)
    )
    restaurant = rq.scalars().first()
    if not restaurant:
        raise HTTPException(status_code=404, detail="Restaurant not found")

    all_food_categories = (
        await db.execute(
            select(FoodCategory)
            .where(FoodCategory.is_active == True)  # noqa: E712
            .order_by(FoodCategory.display_order, FoodCategory.id)
        )
    ).scalars().all()
    selected_food_category_ids = {c.id for c in restaurant.food_categories}

    # Calculate Commission Outstanding
    from app.models import FoodOrder, FoodOrderStatus, WalletTransaction
    oq = await db.execute(
        select(FoodOrder).where(
            FoodOrder.restaurant_id == restaurant.id,
            FoodOrder.status == FoodOrderStatus.DELIVERED
        )
    )
    orders = oq.scalars().all()
    
    cod_orders = [o for o in orders if o.payment_method == "cash"]
    online_orders = [o for o in orders if o.payment_method != "cash"]
    
    cod_sales = sum((o.final_amount or Decimal(0)) - (o.delivery_fee or Decimal(0)) for o in cod_orders)
    online_sales = sum((o.final_amount or Decimal(0)) - (o.delivery_fee or Decimal(0)) for o in online_orders)
    
    comm_pct = Decimal(str(restaurant.commission_percentage)) if restaurant.commission_percentage is not None else Decimal("20.0")
    commission_owed_to_admin = (cod_sales * comm_pct) / Decimal("100.0")
    settlement_owed_to_vendor = online_sales * (Decimal("100.0") - comm_pct) / Decimal("100.0")
    
    tq = await db.execute(
        select(WalletTransaction).where(
            WalletTransaction.user_id == restaurant.owner_id,
            WalletTransaction.type == "commission_payment"
        )
    )
    txs = tq.scalars().all()
    total_paid_to_admin = sum(tx.amount for tx in txs if tx.amount)
    
    stq = await db.execute(
        select(WalletTransaction).where(
            WalletTransaction.user_id == restaurant.owner_id,
            WalletTransaction.type == "settlement_payment"
        )
    )
    settlement_txs = stq.scalars().all()
    total_paid_to_vendor = sum(tx.amount for tx in settlement_txs if tx.amount)
    
    net_owed_to_admin = (commission_owed_to_admin - total_paid_to_admin) - (settlement_owed_to_vendor - total_paid_to_vendor)
    
    admin_owes_vendor = Decimal("0")
    vendor_owes_admin = Decimal("0")
    if net_owed_to_admin > 0:
        vendor_owes_admin = net_owed_to_admin
    else:
        admin_owes_vendor = -net_owed_to_admin

    cat_ids = {c.id for c in restaurant.categories}
    uncategorized_items = sorted(
        [it for it in restaurant.items if it.category_id is None or it.category_id not in cat_ids],
        key=lambda x: x.id,
    )

    return templates.TemplateResponse(
        request, "restaurant_detail.html",
        {
            "request": request,
            "active_page": "restaurants",
            "restaurant": restaurant,
            "categories": sorted(restaurant.categories, key=lambda c: c.display_order or 0),
            "items": sorted(restaurant.items, key=lambda x: x.id),
            "uncategorized_items": uncategorized_items,
            "all_food_categories": all_food_categories,
            "selected_food_category_ids": selected_food_category_ids,
            "admin_owes_vendor": float(admin_owes_vendor),
            "vendor_owes_admin": float(vendor_owes_admin),
            "error": None,
        },
    )


@router.post("/restaurants/{restaurant_id}/categories/new")
async def admin_restaurant_add_category(
    restaurant_id: int,
    name: str = Form(...),
    display_order: int = Form(0),
    db: AsyncSession = Depends(get_db),
    _: User = Depends(current_admin),
):
    from app.models import MenuCategory

    db.add(
        MenuCategory(
            restaurant_id=restaurant_id,
            name=name.strip(),
            display_order=display_order,
            is_active=True,
        )
    )
    await db.commit()
    return RedirectResponse(url=f"/admin/restaurants/{restaurant_id}", status_code=303)


@router.post("/restaurants/{restaurant_id}/items/new")
async def admin_restaurant_add_item(
    restaurant_id: int,
    name: str = Form(...),
    description: str = Form(""),
    price: float = Form(...),
    category_id: str = Form(""),
    image: UploadFile | None = File(None),
    image_url: str = Form(""),
    is_veg: str = Form(""),
    prep_time_min: int = Form(15),
    has_portions: str = Form(""),
    price_half: Optional[float] = Form(None),
    packing_charge: float = Form(0.0),
    db: AsyncSession = Depends(get_db),
    _: User = Depends(current_admin),
):
    from decimal import Decimal
    from app.models import MenuItem

    parsed_cat_id = int(category_id.strip()) if category_id and category_id.strip().isdigit() else None
    saved_image = await _save_menu_item_image(image)
    final_image_url = saved_image or image_url.strip() or None

    db.add(
        MenuItem(
            restaurant_id=restaurant_id,
            category_id=parsed_cat_id,
            name=name.strip(),
            description=description.strip() or None,
            price=Decimal(str(price)),
            image_url=final_image_url,
            is_available=True,
            is_veg=bool(is_veg),
            prep_time_min=prep_time_min,
            has_portions=bool(has_portions),
            price_half=Decimal(str(price_half)) if price_half is not None else None,
            packing_charge=Decimal(str(packing_charge)),
        )
    )
    await db.commit()
    return RedirectResponse(url=f"/admin/restaurants/{restaurant_id}", status_code=303)


@router.post("/restaurants/{restaurant_id}/categories/{category_id}/edit")
async def admin_restaurant_edit_category(
    restaurant_id: int,
    category_id: int,
    name: str = Form(...),
    display_order: int = Form(0),
    db: AsyncSession = Depends(get_db),
    _: User = Depends(current_admin),
):
    from app.models import MenuCategory
    cat = (await db.execute(select(MenuCategory).where(MenuCategory.id == category_id, MenuCategory.restaurant_id == restaurant_id))).scalars().first()
    if cat:
        cat.name = name.strip()
        cat.display_order = display_order
        await db.commit()
    return RedirectResponse(url=f"/admin/restaurants/{restaurant_id}", status_code=303)


@router.post("/restaurants/{restaurant_id}/categories/{category_id}/delete")
async def admin_restaurant_delete_category(
    restaurant_id: int,
    category_id: int,
    db: AsyncSession = Depends(get_db),
    _: User = Depends(require_superadmin_or_admin),
):
    from app.models import MenuCategory
    cat = (await db.execute(select(MenuCategory).where(MenuCategory.id == category_id, MenuCategory.restaurant_id == restaurant_id))).scalars().first()
    if cat:
        await db.delete(cat)
        await db.commit()
    return RedirectResponse(url=f"/admin/restaurants/{restaurant_id}", status_code=303)


@router.post("/restaurants/{restaurant_id}/items/{item_id}/edit")
async def admin_restaurant_edit_item(
    restaurant_id: int,
    item_id: int,
    name: str = Form(...),
    description: str = Form(""),
    price: float = Form(...),
    category_id: str = Form(""),
    image: UploadFile | None = File(None),
    image_url: str = Form(""),
    clear_image: str = Form(""),
    is_veg: str = Form(""),
    is_available: str = Form(""),
    prep_time_min: int = Form(15),
    has_portions: str = Form(""),
    price_half: Optional[float] = Form(None),
    packing_charge: float = Form(0.0),
    db: AsyncSession = Depends(get_db),
    _: User = Depends(current_admin),
):
    from decimal import Decimal
    from app.models import MenuItem
    item = (await db.execute(select(MenuItem).where(MenuItem.id == item_id, MenuItem.restaurant_id == restaurant_id))).scalars().first()
    if item:
        parsed_cat_id = int(category_id.strip()) if category_id and category_id.strip().isdigit() else None
        saved_image = await _save_menu_item_image(image)
        item.name = name.strip()
        item.description = description.strip() or None
        item.price = Decimal(str(price))
        item.category_id = parsed_cat_id
        if bool(clear_image):
            item.image_url = None
        elif saved_image:
            item.image_url = saved_image
        elif image_url.strip():
            item.image_url = image_url.strip()
        item.is_veg = bool(is_veg)
        item.is_available = bool(is_available)
        item.prep_time_min = prep_time_min
        item.has_portions = bool(has_portions)
        if item.has_portions:
            item.price_half = Decimal(str(price_half)) if price_half is not None else None
        else:
            item.price_half = None
        item.packing_charge = Decimal(str(packing_charge))
        await db.commit()
    return RedirectResponse(url=f"/admin/restaurants/{restaurant_id}", status_code=303)


@router.post("/restaurants/{restaurant_id}/items/{item_id}/delete")
async def admin_restaurant_delete_item(
    restaurant_id: int,
    item_id: int,
    db: AsyncSession = Depends(get_db),
    _: User = Depends(require_superadmin_or_admin),
):
    from app.models import MenuItem, FoodOrderItem
    from sqlalchemy import update
    item = (await db.execute(select(MenuItem).where(MenuItem.id == item_id, MenuItem.restaurant_id == restaurant_id))).scalars().first()
    if item:
        await db.execute(
            update(FoodOrderItem)
            .where(FoodOrderItem.menu_item_id == item_id)
            .values(menu_item_id=None)
        )
        await db.delete(item)
        await db.commit()
    return RedirectResponse(url=f"/admin/restaurants/{restaurant_id}", status_code=303)


# ---------- Market vendors ----------
@router.get("/market", response_class=HTMLResponse)
async def admin_market(
    request: Request,
    page: int = 1,
    search: str = "",
    status: str = "all",
    db: AsyncSession = Depends(get_db),
    _: User = Depends(current_admin),
):
    from app.models import MarketVendor, MarketOrder, MarketOrderStatus
    from decimal import Decimal

    limit = 50
    offset = (page - 1) * limit

    count_q = select(func.count(MarketVendor.id))
    q = select(MarketVendor)

    if search:
        count_q = count_q.where(MarketVendor.name.ilike(f"%{search}%"))
        q = q.where(MarketVendor.name.ilike(f"%{search}%"))
        
    if status == "active":
        count_q = count_q.where(MarketVendor.is_active == True)
        q = q.where(MarketVendor.is_active == True)
    elif status == "suspended":
        count_q = count_q.where(MarketVendor.is_active == False)
        q = q.where(MarketVendor.is_active == False)

    total = (await db.execute(count_q)).scalar() or 0
    total_pages = (total + limit - 1) // limit

    q = q.order_by(MarketVendor.id.desc()).offset(offset).limit(limit)
    result = await db.execute(q)
    vendors = result.scalars().all()

    start_idx = (page - 1) * limit + 1 if total > 0 else 0
    end_idx = min(page * limit, total)
    page_range = list(range(max(1, page - 3), min(total_pages, page + 3) + 1))

    # Calculate Total Commission and Payout
    stats_q = await db.execute(
        select(MarketOrder.final_amount, MarketOrder.delivery_fee, MarketVendor.commission_percentage)
        .join(MarketVendor, MarketOrder.vendor_id == MarketVendor.id)
        .where(MarketOrder.status == MarketOrderStatus.DELIVERED)
    )
    total_commission = Decimal("0")
    total_payout = Decimal("0")
    for final_amt, dev_fee, comm_pct in stats_q.all():
        base_amt = (final_amt or Decimal("0")) - (dev_fee or Decimal("0"))
        comm = (base_amt * (comm_pct or Decimal("10.0"))) / Decimal("100")
        total_commission += comm
        total_payout += (base_amt - comm)

    return templates.TemplateResponse(
        request, "market.html",
        {
            "request": request,
            "active_page": "market",
            "vendors": vendors,
            "page": page,
            "total_pages": total_pages,
            "total_vendors": total,
            "start_idx": start_idx,
            "end_idx": end_idx,
            "page_range": page_range,
            "search": search,
            "status": status,
            "google_maps_api_key": (settings.GOOGLE_MAPS_BROWSER_KEY or settings.GOOGLE_MAPS_API_KEY or ""),
            "total_commission": total_commission,
            "total_payout": total_payout,
        },
    )



@router.get("/market/new", response_class=HTMLResponse)
async def admin_market_new_form(
    request: Request,
    _: User = Depends(current_admin),
):
    return templates.TemplateResponse(
        request, "market_new.html",
        {
            "request": request,
            "active_page": "market",
            "error": None,
            "form": {},
            "google_maps_api_key": (settings.GOOGLE_MAPS_BROWSER_KEY or settings.GOOGLE_MAPS_API_KEY or ""),
        },
    )


@router.post("/market/new")
async def admin_market_new_submit(
    request: Request,
    owner_phone: str = Form(...),
    owner_full_name: str = Form(""),
    owner_email: str = Form(...),
    name: str = Form(...),
    category: str = Form(""),
    description: str = Form(""),
    address: str = Form(""),
    lat: float = Form(6.9271),
    lng: float = Form(79.8612),
    phone_number: str = Form(""),
    image_url: str = Form(""),
    opening_time: str = Form("08:00"),
    closing_time: str = Form("22:00"),
    delivery_fee: float = Form(0.0),
    eta_minutes: int = Form(40),
    business_registration_number: str = Form(""),
    tax_vat_number: str = Form(""),
    self_delivery: str = Form("no"),
    marketplace_delivery: str = Form("yes"),
    delivery_radius_km: float = Form(None),
    average_prep_time_minutes: int = Form(30),
    bank_name: str = Form(""),
    account_holder_name: str = Form(""),
    account_number: str = Form(""),
    branch_name: str = Form(""),
    commission_percentage: float = Form(10.00),
    priority_level: str = Form("standard"),
    is_featured: str = Form("no"),
    vendor_status: str = Form("active"),
    pickup_fee: float = Form(70.00),
    per_km_rate: float = Form(40.00),
    boost: float = Form(0.00),
    nic_passport_copy: UploadFile = File(None),
    business_reg_cert: UploadFile = File(None),
    tax_cert: UploadFile = File(None),
    food_license: UploadFile = File(None),
    additional_documents: UploadFile = File(None),
    vendor_image: UploadFile = File(None),
    max_settle_amount: float = Form(1000.00),
    db: AsyncSession = Depends(get_db),
    _: User = Depends(current_admin),
):
    """Admin pre-creates a market vendor with comprehensive details."""
    from decimal import Decimal
    from app.models import MarketVendor, Restaurant, UserRole

    form_echo = {
        "owner_phone": owner_phone,
        "owner_full_name": owner_full_name,
        "owner_email": owner_email,
        "name": name,
        "category": category,
        "description": description,
        "address": address,
        "lat": lat,
        "lng": lng,
        "phone_number": phone_number,
        "image_url": image_url,
        "opening_time": opening_time,
        "closing_time": closing_time,
        "delivery_fee": delivery_fee,
        "eta_minutes": eta_minutes,
        "business_registration_number": business_registration_number,
        "tax_vat_number": tax_vat_number,
        "self_delivery": self_delivery,
        "marketplace_delivery": marketplace_delivery,
        "delivery_radius_km": delivery_radius_km,
        "average_prep_time_minutes": average_prep_time_minutes,
        "bank_name": bank_name,
        "account_holder_name": account_holder_name,
        "account_number": account_number,
        "branch_name": branch_name,
        "commission_percentage": commission_percentage,
        "priority_level": priority_level,
        "is_featured": is_featured,
        "vendor_status": vendor_status,
        "pickup_fee": pickup_fee,
        "per_km_rate": per_km_rate,
        "boost": boost,
    }

    phone = owner_phone.strip()
    if len(phone) != 10 or not phone.isdigit():
        return templates.TemplateResponse(
            request, "market_new.html",
            {
                "request": request,
                "active_page": "market",
                "error": "Owner phone must be exactly 10 digits.",
                "form": form_echo,
                "google_maps_api_key": (settings.GOOGLE_MAPS_BROWSER_KEY or settings.GOOGLE_MAPS_API_KEY or ""),
            },
        )

    # Locate or create the owner user.
    uq = await db.execute(select(User).where(User.phone_number == phone))
    owner = uq.scalars().first()
    if owner is None:
        owner = User(
            phone_number=phone,
            role=UserRole.MARKET_OWNER,
            full_name=owner_full_name.strip() or None,
            email=owner_email.strip() or None,
            is_active=True,
        )
        db.add(owner)
        await db.flush()
    else:
        # Check if they already own a vendor.
        from app.models import MarketVendor as _MV
        existing = await db.execute(select(_MV).where(_MV.owner_id == owner.id))
        if existing.scalars().first() is not None:
            return templates.TemplateResponse(
                request, "market_new.html",
                {
                    "request": request,
                    "active_page": "market",
                    "error": f"User {phone} already owns a market vendor.",
                    "form": form_echo,
                    "google_maps_api_key": (settings.GOOGLE_MAPS_BROWSER_KEY or settings.GOOGLE_MAPS_API_KEY or ""),
                },
            )
            
        if owner.role in (UserRole.CUSTOMER, UserRole.DRIVER, UserRole.RESTAURANT_OWNER):
            owner.role = UserRole.MARKET_OWNER
            if owner_full_name.strip() and not owner.full_name:
                owner.full_name = owner_full_name.strip()
            if owner_email.strip() and not owner.email:
                owner.email = owner_email.strip()

    # Save uploaded documents
    nic_url = await _save_vendor_doc(nic_passport_copy, "nic")
    biz_cert_url = await _save_vendor_doc(business_reg_cert, "biz_cert")
    tax_cert_url = await _save_vendor_doc(tax_cert, "tax_cert")
    food_lic_url = await _save_vendor_doc(food_license, "food_lic")
    add_docs_url = await _save_vendor_doc(additional_documents, "add_docs")
    vendor_img_url = await _save_vendor_doc(vendor_image, "vendor_image")

    is_active_val = (vendor_status == "active")
    is_open_val = is_active_val

    v = MarketVendor(
        owner_id=owner.id,
        name=name.strip(),
        category=category.strip() or None,
        description=description.strip() or None,
        address=address.strip() or None,
        lat=Decimal(str(lat)),
        lng=Decimal(str(lng)),
        phone_number=phone_number.strip() or phone,
        image_url=vendor_img_url or image_url.strip() or None,
        logo_url=vendor_img_url or None,
        opening_time=opening_time.strip() or None,
        closing_time=closing_time.strip() or None,
        delivery_fee=Decimal(str(delivery_fee)),
        eta_minutes=eta_minutes,
        rating=Decimal("4.3"),
        is_active=is_active_val,
        is_open=is_open_val,
        
        business_registration_number=business_registration_number.strip() or None,
        tax_vat_number=tax_vat_number.strip() or None,
        self_delivery=(self_delivery == "yes"),
        marketplace_delivery=(marketplace_delivery == "yes"),
        delivery_radius_km=Decimal(str(delivery_radius_km)) if delivery_radius_km is not None else None,
        average_prep_time_minutes=average_prep_time_minutes,
        bank_name=bank_name.strip() if bank_name else None,
        account_holder_name=account_holder_name.strip() if account_holder_name else None,
        account_number=account_number.strip() if account_number else None,
        branch_name=branch_name.strip() if branch_name else None,
        nic_passport_copy_url=nic_url,
        business_reg_cert_url=biz_cert_url,
        tax_cert_url=tax_cert_url,
        food_license_url=food_lic_url,
        additional_docs_url=add_docs_url,
        commission_percentage=Decimal(str(commission_percentage)),
        max_settle_amount=Decimal(str(max_settle_amount)),
        priority_level=priority_level.strip(),
        is_featured=(is_featured == "yes"),
        pickup_fee=Decimal(str(pickup_fee)),
        per_km_rate=Decimal(str(per_km_rate)),
        boost=Decimal(str(boost)),
    )
    db.add(v)
    await db.commit()
    await db.refresh(v)

    return RedirectResponse(url="/admin/market", status_code=303)


@router.post("/market/{vendor_id}/pay-settlement")
async def admin_market_pay_settlement(
    vendor_id: int,
    request: Request,
    db: AsyncSession = Depends(get_db),
    _: User = Depends(current_admin),
):
    from app.models import MarketVendor, MarketOrder, MarketOrderStatus, WalletTransaction, Customer
    import secrets
    
    q = await db.execute(select(MarketVendor).where(MarketVendor.id == vendor_id))
    v = q.scalars().first()
    if not v:
        return RedirectResponse("/admin/market", status_code=303)
        
    oq = await db.execute(
        select(MarketOrder).where(
            MarketOrder.vendor_id == v.id,
            MarketOrder.status == MarketOrderStatus.DELIVERED
        )
    )
    orders = oq.scalars().all()
    
    cod_orders = [o for o in orders if o.payment_method == "cash"]
    online_orders = [o for o in orders if o.payment_method != "cash"]
    
    cod_sales = sum((o.final_amount or Decimal(0)) - (o.delivery_fee or Decimal(0)) for o in cod_orders)
    online_sales = sum((o.final_amount or Decimal(0)) - (o.delivery_fee or Decimal(0)) for o in online_orders)
    
    comm_pct = Decimal(str(v.commission_percentage)) if v.commission_percentage is not None else Decimal("10.0")
    commission_owed_to_admin = (cod_sales * comm_pct) / Decimal("100.0")
    settlement_owed_to_vendor = online_sales * (Decimal("100.0") - comm_pct) / Decimal("100.0")
    
    tq = await db.execute(
        select(WalletTransaction).where(
            WalletTransaction.user_id == v.owner_id,
            WalletTransaction.type == "commission_payment"
        )
    )
    txs = tq.scalars().all()
    total_paid_to_admin = sum(tx.amount for tx in txs if tx.amount)
    
    stq = await db.execute(
        select(WalletTransaction).where(
            WalletTransaction.user_id == v.owner_id,
            WalletTransaction.type == "settlement_payment"
        )
    )
    settlement_txs = stq.scalars().all()
    total_paid_to_vendor = sum(tx.amount for tx in settlement_txs if tx.amount)
    
    net_owed_to_admin = (commission_owed_to_admin - total_paid_to_admin) - (settlement_owed_to_vendor - total_paid_to_vendor)
    
    if net_owed_to_admin >= Decimal("0"):
        return RedirectResponse(f"/admin/market/{vendor_id}", status_code=303)
        
    admin_owes_vendor = -net_owed_to_admin
    
    ref = "SETTLE" + secrets.token_hex(4).upper()
    
    cq = await db.execute(select(Customer).where(Customer.user_id == v.owner_id))
    c = cq.scalars().first()
    if c:
        c.wallet_balance = (c.wallet_balance or Decimal("0")) + admin_owes_vendor
        
    tx = WalletTransaction(
        user_id=v.owner_id,
        amount=admin_owes_vendor,
        type="settlement_payment",
        description="Admin Settlement Payment",
        reference_id=ref,
        balance_after=(c.wallet_balance if c else admin_owes_vendor)
    )
    db.add(tx)
    await db.commit()
    
    return RedirectResponse(f"/admin/market/{vendor_id}", status_code=303)

@router.get("/market/{vendor_id}", response_class=HTMLResponse)
async def admin_market_detail(
    vendor_id: int,
    request: Request,
    db: AsyncSession = Depends(get_db),
    _: User = Depends(current_admin),
):
    from app.models import MarketVendor, Product

    vq = await db.execute(
        select(MarketVendor)
        .options(selectinload(MarketVendor.products))
        .where(MarketVendor.id == vendor_id)
    )
    vendor = vq.scalars().first()
    if not vendor:
        raise HTTPException(status_code=404, detail="Vendor not found")

    owner = None
    if vendor.owner_id:
        owner = (
            await db.execute(select(User).where(User.id == vendor.owner_id))
        ).scalars().first()

    # Calculate Commission Outstanding
    from app.models import MarketOrder, MarketOrderStatus, WalletTransaction
    oq = await db.execute(
        select(MarketOrder).where(
            MarketOrder.vendor_id == vendor.id,
            MarketOrder.status == MarketOrderStatus.DELIVERED
        )
    )
    orders = oq.scalars().all()
    
    cod_orders = [o for o in orders if o.payment_method == "cash"]
    online_orders = [o for o in orders if o.payment_method != "cash"]
    
    cod_sales = sum((o.final_amount or Decimal(0)) - (o.delivery_fee or Decimal(0)) for o in cod_orders)
    online_sales = sum((o.final_amount or Decimal(0)) - (o.delivery_fee or Decimal(0)) for o in online_orders)
    
    comm_pct = Decimal(str(vendor.commission_percentage)) if vendor.commission_percentage is not None else Decimal("10.0")
    commission_owed_to_admin = (cod_sales * comm_pct) / Decimal("100.0")
    settlement_owed_to_vendor = online_sales * (Decimal("100.0") - comm_pct) / Decimal("100.0")
    
    tq = await db.execute(
        select(WalletTransaction).where(
            WalletTransaction.user_id == vendor.owner_id,
            WalletTransaction.type == "commission_payment"
        )
    )
    txs = tq.scalars().all()
    total_paid_to_admin = sum(tx.amount for tx in txs if tx.amount)
    
    stq = await db.execute(
        select(WalletTransaction).where(
            WalletTransaction.user_id == vendor.owner_id,
            WalletTransaction.type == "settlement_payment"
        )
    )
    settlement_txs = stq.scalars().all()
    total_paid_to_vendor = sum(tx.amount for tx in settlement_txs if tx.amount)
    
    net_owed_to_admin = (commission_owed_to_admin - total_paid_to_admin) - (settlement_owed_to_vendor - total_paid_to_vendor)
    
    admin_owes_vendor = Decimal("0")
    vendor_owes_admin = Decimal("0")
    if net_owed_to_admin > 0:
        vendor_owes_admin = net_owed_to_admin
    else:
        admin_owes_vendor = -net_owed_to_admin

    products_q = await db.execute(
        select(Product)
        .where(Product.vendor_id == vendor_id)
        .order_by(Product.id.asc())
    )
    products = products_q.scalars().all()

    return templates.TemplateResponse(
        request, "market_detail.html",
        {
            "request": request,
            "active_page": "market",
            "vendor": vendor,
            "owner": owner,
            "products": products,
            "admin_owes_vendor": float(admin_owes_vendor),
            "vendor_owes_admin": float(vendor_owes_admin),
        },
    )


@router.post("/market/{vendor_id}/products/new")
async def admin_market_add_product(
    vendor_id: int,
    name: str = Form(...),
    description: str = Form(""),
    price: float = Form(...),
    unit: str = Form(""),
    stock_quantity: int = Form(0),
    weight_kg: str = Form(""),
    category: str = Form(""),
    image: UploadFile | None = File(None),
    db: AsyncSession = Depends(get_db),
    _: User = Depends(current_admin),
):
    from decimal import Decimal
    from app.models import Product

    # Save uploaded product image
    saved_image_url = await _save_product_image(image)

    db.add(
        Product(
            vendor_id=vendor_id,
            name=name.strip(),
            description=description.strip() or None,
            price=Decimal(str(price)),
            unit=unit.strip() or None,
            stock_quantity=stock_quantity,
            weight_kg=Decimal(weight_kg.strip()) if weight_kg.strip() else None,
            category=category.strip() or None,
            image_url=saved_image_url,
            is_available=True,
        )
    )
    await db.commit()
    return RedirectResponse(url=f"/admin/market/{vendor_id}", status_code=303)


@router.post("/market/{vendor_id}/products/{product_id}/edit")
async def admin_market_edit_product(
    vendor_id: int,
    product_id: int,
    name: str = Form(...),
    description: str = Form(""),
    price: float = Form(...),
    original_price: Optional[float] = Form(None),
    unit: str = Form(""),
    stock_quantity: int = Form(0),
    weight_kg: str = Form(""),
    category: str = Form(""),
    is_available: str = Form(""),
    is_popular: str = Form(""),
    clear_image: str = Form(""),
    image: UploadFile | None = File(None),
    db: AsyncSession = Depends(get_db),
    _: User = Depends(current_admin),
):
    from decimal import Decimal
    from app.models import Product

    pq = await db.execute(
        select(Product).where(Product.id == product_id, Product.vendor_id == vendor_id)
    )
    product = pq.scalars().first()
    if not product:
        raise HTTPException(status_code=404, detail="Product not found")

    product.name = name.strip()
    product.description = description.strip() or None
    product.price = Decimal(str(price))
    product.original_price = (
        Decimal(str(original_price))
        if original_price is not None and original_price > 0
        else None
    )
    if product.original_price and product.original_price < product.price:
        product.price, product.original_price = product.original_price, product.price
    product.unit = unit.strip() or None
    product.stock_quantity = max(0, stock_quantity)
    product.weight_kg = Decimal(weight_kg.strip()) if weight_kg.strip() else None
    product.category = category.strip() or None
    product.is_available = bool(is_available)
    product.is_popular = bool(is_popular)

    if bool(clear_image):
        product.image_url = None
    elif image and image.filename:
        saved_image_url = await _save_product_image(image)
        if saved_image_url:
            product.image_url = saved_image_url

    await db.commit()
    return RedirectResponse(url=f"/admin/market/{vendor_id}", status_code=303)


@router.post("/market/{vendor_id}/products/{product_id}/delete")
async def admin_market_delete_product(
    vendor_id: int,
    product_id: int,
    db: AsyncSession = Depends(get_db),
    _: User = Depends(require_superadmin_or_admin),
):
    from app.models import Product, MarketOrderItem
    from sqlalchemy import update

    pq = await db.execute(
        select(Product).where(Product.id == product_id, Product.vendor_id == vendor_id)
    )
    product = pq.scalars().first()
    if product:
        await db.execute(
            update(MarketOrderItem)
            .where(MarketOrderItem.product_id == product_id)
            .values(product_id=None)
        )
        await db.delete(product)
        await db.commit()
    return RedirectResponse(url=f"/admin/market/{vendor_id}", status_code=303)


@router.post("/market/{vendor_id}/edit")
async def admin_market_vendor_edit(
    vendor_id: int,
    name: str = Form(...),
    category: str = Form(""),
    description: str = Form(""),
    address: str = Form(""),
    lat: float = Form(None),
    lng: float = Form(None),
    phone_number: str = Form(""),
    opening_time: str = Form(""),
    closing_time: str = Form(""),
    delivery_fee: float = Form(0.0),
    eta_minutes: int = Form(40),
    commission_percentage: float = Form(10.00),
    priority_level: str = Form("standard"),
    is_featured: str = Form("no"),
    bank_name: str = Form(""),
    account_holder_name: str = Form(""),
    account_number: str = Form(""),
    branch_name: str = Form(""),
    pickup_fee: float = Form(70.00),
    per_km_rate: float = Form(40.00),
    boost: float = Form(0.00),
    max_settle_amount: float = Form(1000.00),
    vendor_image: UploadFile = File(None),
    db: AsyncSession = Depends(get_db),
    _: User = Depends(current_admin),
):
    from decimal import Decimal
    from app.models import MarketVendor

    q = await db.execute(select(MarketVendor).where(MarketVendor.id == vendor_id))
    v = q.scalars().first()
    if not v:
        raise HTTPException(status_code=404, detail="Vendor not found")

    v.name = name.strip() or v.name
    v.category = category.strip() or v.category
    v.description = description.strip() or None
    v.address = address.strip() or v.address
    if lat is not None:
        v.lat = Decimal(str(lat))
    if lng is not None:
        v.lng = Decimal(str(lng))
    
    vendor_img_url = await _save_vendor_doc(vendor_image, "vendor_image")
    if vendor_img_url:
        v.image_url = vendor_img_url
        v.logo_url = vendor_img_url
        
    if phone_number.strip():
        new_phone = phone_number.strip()
        v.phone_number = new_phone
        from app.models import User, UserRole
        uq = await db.execute(select(User).where(User.phone_number == new_phone))
        new_owner = uq.scalars().first()
        if new_owner is None:
            new_owner = User(
                phone_number=new_phone,
                role=UserRole.MARKET_OWNER,
                is_active=True,
            )
            db.add(new_owner)
            await db.flush()
        else:
            if new_owner.role in (UserRole.CUSTOMER, UserRole.DRIVER, UserRole.RESTAURANT_OWNER):
                new_owner.role = UserRole.MARKET_OWNER
        v.owner_id = new_owner.id
    v.opening_time = opening_time.strip() or v.opening_time
    v.closing_time = closing_time.strip() or v.closing_time
    v.delivery_fee = Decimal(str(delivery_fee))
    v.eta_minutes = eta_minutes
    v.commission_percentage = Decimal(str(commission_percentage))
    v.priority_level = priority_level.strip() or v.priority_level
    v.is_featured = is_featured == "yes"
    v.pickup_fee = Decimal(str(pickup_fee))
    v.per_km_rate = Decimal(str(per_km_rate))
    v.boost = Decimal(str(boost))
    v.max_settle_amount = Decimal(str(max_settle_amount))
    if bank_name.strip():
        v.bank_name = bank_name.strip()
    if account_holder_name.strip():
        v.account_holder_name = account_holder_name.strip()
    if account_number.strip():
        v.account_number = account_number.strip()
    if branch_name.strip():
        v.branch_name = branch_name.strip()
    await db.commit()
    return RedirectResponse(url="/admin/market", status_code=303)


@router.post("/market/{vendor_id}/suspend")
async def admin_market_suspend(
    vendor_id: int,
    db: AsyncSession = Depends(get_db),
    _: User = Depends(current_admin),
):
    """Suspend a market vendor — sets is_active=False and forces is_open=False
    so customers stop seeing them immediately. Owner is notified by WS."""
    from app.models import MarketVendor, Notification
    from app.services.ws_manager import manager

    q = await db.execute(select(MarketVendor).where(MarketVendor.id == vendor_id))
    v = q.scalars().first()
    if v:
        v.is_active = False
        if v.is_open is not None:
            v.is_open = False
        await db.commit()
        if v.owner_id:
            await manager.send(
                v.owner_id,
                "vendor_suspended",
                {"vendor_id": v.id, "name": v.name},
            )
            db.add(
                Notification(
                    user_id=v.owner_id,
                    title="Stall suspended",
                    body=f"{v.name} has been suspended by admin. Contact support for details.",
                    type="vendor_suspended",
                )
            )
            await db.commit()
    return RedirectResponse(url=f"/admin/market/{vendor_id}", status_code=303)


@router.post("/market/{vendor_id}/activate")
async def admin_market_activate(
    vendor_id: int,
    db: AsyncSession = Depends(get_db),
    _: User = Depends(current_admin),
):
    """Un-suspend a market vendor — sets is_active=True and notifies the owner."""
    from app.models import MarketVendor, Notification
    from app.services.ws_manager import manager

    q = await db.execute(select(MarketVendor).where(MarketVendor.id == vendor_id))
    v = q.scalars().first()
    if v:
        was_suspended = not bool(v.is_active)
        v.is_active = True
        await db.commit()
        if was_suspended and v.owner_id:
            await manager.send(
                v.owner_id,
                "vendor_approved",
                {"vendor_id": v.id, "name": v.name},
            )
            db.add(
                Notification(
                    user_id=v.owner_id,
                    title="Stall reactivated",
                    body=f"{v.name} is live again on Ziggo Mart. You can accept orders now.",
                    type="vendor_approved",
                )
            )
            await db.commit()
    return RedirectResponse(url=f"/admin/market/{vendor_id}", status_code=303)


@router.post("/market/{vendor_id}/delete")
async def admin_market_delete(
    vendor_id: int,
    db: AsyncSession = Depends(get_db),
    _: User = Depends(require_superadmin_or_admin),
):
    """Permanently delete a market vendor, associated products, and orders."""
    from sqlalchemy import delete
    from app.models import MarketVendor, Product, MarketOrder, MarketOrderItem

    q = await db.execute(select(MarketVendor).where(MarketVendor.id == vendor_id))
    v = q.scalars().first()
    if v:
        # Delete order items first
        order_ids_q = await db.execute(select(MarketOrder.id).where(MarketOrder.vendor_id == vendor_id))
        order_ids = order_ids_q.scalars().all()
        if order_ids:
            await db.execute(delete(MarketOrderItem).where(MarketOrderItem.order_id.in_(order_ids)))
            await db.execute(delete(MarketOrder).where(MarketOrder.id.in_(order_ids)))
        
        # Products are cascade deleted via relationship cascade
        await db.delete(v)
        await db.commit()
    return RedirectResponse(url="/admin/market", status_code=303)


# ===========================================================================
# Market Home layout — ads / deals
# (drives the customer Market home screen via GET /api/v1/market/ads & deals)
# ===========================================================================
MARKET_HOME_UPLOAD_DIR = os.path.join(current_dir, "static", "uploads", "market_home")
try:
    os.makedirs(MARKET_HOME_UPLOAD_DIR, exist_ok=True)
except OSError:
    pass


async def _save_market_home_image(photo: UploadFile | None) -> str | None:
    if photo is None or not photo.filename:
        return None
    ext = os.path.splitext(photo.filename)[1].lower()
    if ext not in ALLOWED_PHOTO_EXTS:
        raise HTTPException(status_code=400, detail="Image must be JPG, PNG, WEBP, or AVIF")
    data = await photo.read()
    if len(data) == 0:
        return None
    if len(data) > MAX_PHOTO_BYTES:
        raise HTTPException(status_code=400, detail="Image must be under 5 MB")
    from app.utils.image import process_image_upload
    data = process_image_upload(data, is_profile=False)
    import secrets
    fname = f"{secrets.token_hex(8)}{ext}"
    fpath = os.path.join(MARKET_HOME_UPLOAD_DIR, fname)
    with open(fpath, "wb") as f:
        f.write(data)
    return f"/static/uploads/market_home/{fname}"


@router.get("/market-home", response_class=HTMLResponse)
async def admin_market_home(
    request: Request,
    db: AsyncSession = Depends(get_db),
    _: User = Depends(current_admin),
):
    from app.models import MarketAd, MarketDeal, MarketVendor, PromoCode, MarketCategory
    from sqlalchemy.orm import selectinload

    ads = (
        await db.execute(
            select(MarketAd)
            .options(selectinload(MarketAd.vendor))
            .outerjoin(MarketVendor, MarketAd.vendor_id == MarketVendor.id)
            .where(MarketAd.restaurant_id == None)
            .order_by(MarketAd.display_order, MarketAd.id.desc())
        )
    ).scalars().all()

    deals = (
        await db.execute(
            select(MarketDeal)
            .options(selectinload(MarketDeal.promo_code))
            .order_by(MarketDeal.display_order, MarketDeal.id)
        )
    ).scalars().all()

    vendors = (
        await db.execute(
            select(MarketVendor).where(MarketVendor.is_active == True).order_by(MarketVendor.name)  # noqa: E712
        )
    ).scalars().all()

    promos = (
        await db.execute(
            select(PromoCode)
            .where(PromoCode.is_active == True, PromoCode.category.in_(["all", "market"]))  # noqa: E712
            .order_by(PromoCode.code)
        )
    ).scalars().all()

    categories = (
        await db.execute(
            select(MarketCategory)
            .order_by(MarketCategory.display_order, MarketCategory.id)
        )
    ).scalars().all()

    return templates.TemplateResponse(
        request,
        "market_home.html",
        {
            "request": request,
            "active_page": "market-home",
            "ads": ads,
            "deals": deals,
            "vendors": vendors,
            "promos": promos,
            "categories": categories,
        },
    )


# ---------- Categories ----------
@router.post("/market-home/categories/new")
async def admin_market_category_new(
    name: str = Form(...),
    color: str = Form("primary"),
    image_url: str = Form(""),
    display_order: int = Form(0),
    is_active: str = Form("off"),
    image: UploadFile | None = File(None),
    db: AsyncSession = Depends(get_db),
    _: User = Depends(current_admin),
):
    from app.models import MarketCategory

    if not name.strip():
        raise HTTPException(status_code=400, detail="Category name is required")
    url = await _save_market_home_image(image) or (image_url.strip() or None)
    db.add(
        MarketCategory(
            name=name.strip(),
            color=color.strip() or "primary",
            image_url=url,
            display_order=int(display_order or 0),
            is_active=(is_active == "on"),
        )
    )
    await db.commit()
    return RedirectResponse(url="/admin/market-home", status_code=303)


@router.post("/market-home/categories/{id}/edit")
async def admin_market_category_edit(
    id: int,
    name: str = Form(...),
    color: str = Form("primary"),
    image_url: str = Form(""),
    display_order: int = Form(0),
    image: UploadFile | None = File(None),
    db: AsyncSession = Depends(get_db),
    _: User = Depends(current_admin),
):
    from app.models import MarketCategory

    c = (await db.execute(select(MarketCategory).where(MarketCategory.id == id))).scalars().first()
    if not c:
        raise HTTPException(status_code=404, detail="Category not found")
    c.name = name.strip() or c.name
    c.color = color.strip() or "primary"
    c.display_order = int(display_order or 0)
    new_url = await _save_market_home_image(image)
    if new_url:
        c.image_url = new_url
    elif image_url.strip():
        c.image_url = image_url.strip()
    await db.commit()
    return RedirectResponse(url="/admin/market-home", status_code=303)


@router.post("/market-home/categories/{id}/toggle")
async def admin_market_category_toggle(
    id: int,
    db: AsyncSession = Depends(get_db),
    _: User = Depends(current_admin),
):
    from app.models import MarketCategory

    c = (await db.execute(select(MarketCategory).where(MarketCategory.id == id))).scalars().first()
    if c:
        c.is_active = not c.is_active
        await db.commit()
    return RedirectResponse(url="/admin/market-home", status_code=303)


@router.post("/market-home/categories/{id}/delete")
async def admin_market_category_delete(
    id: int,
    db: AsyncSession = Depends(get_db),
    _: User = Depends(require_superadmin_or_admin),
):
    from app.models import MarketCategory

    c = (await db.execute(select(MarketCategory).where(MarketCategory.id == id))).scalars().first()
    if c:
        await db.delete(c)
        await db.commit()
    return RedirectResponse(url="/admin/market-home", status_code=303)


# ---------- Ads ----------
@router.post("/market-home/ads/new")
async def admin_market_ad_new(
    vendor_id: int | None = Form(None),
    radius_km: float = Form(5.0),
    image_url: str = Form(""),
    display_order: int = Form(0),
    is_active: str = Form("off"),
    link_type: str = Form("none"),
    link_value: str = Form(""),
    image: UploadFile | None = File(None),
    db: AsyncSession = Depends(get_db),
    _: User = Depends(current_admin),
):
    from app.models import MarketAd

    url = await _save_market_home_image(image) or (image_url.strip() or None)
    if not url:
        raise HTTPException(status_code=400, detail="An ad image (upload or URL) is required")
    db.add(
        MarketAd(
            vendor_id=vendor_id if vendor_id and vendor_id > 0 else None,
            image_url=url,
            radius_km=Decimal(str(radius_km)),
            display_order=int(display_order or 0),
            is_active=(is_active == "on"),
            link_type=link_type,
            link_value=link_value.strip() or None,
        )
    )
    await db.commit()
    return RedirectResponse(url="/admin/market-home", status_code=303)


@router.post("/market-home/ads/{id}/edit")
async def admin_market_ad_edit(
    request: Request,
    id: int,
    vendor_id: int | None = Form(None),
    radius_km: float = Form(5.0),
    image_url: str = Form(""),
    display_order: int = Form(0),
    link_type: str = Form("none"),
    link_value: str = Form(""),
    image: UploadFile | None = File(None),
    db: AsyncSession = Depends(get_db),
    _: User = Depends(current_admin),
):
    from app.models import MarketAd

    ad = (await db.execute(select(MarketAd).where(MarketAd.id == id))).scalars().first()
    if not ad:
      raise HTTPException(status_code=404, detail="Ad not found")
    
    # Check if a restaurant_id is posted
    form_data = await request.form()
    if "restaurant_id" in form_data:
        rid = form_data.get("restaurant_id")
        ad.restaurant_id = int(rid) if rid and int(rid) > 0 else None
        ad.vendor_id = None
    else:
        ad.vendor_id = vendor_id if vendor_id and vendor_id > 0 else None
        ad.restaurant_id = None

    ad.radius_km = Decimal(str(radius_km))
    ad.display_order = int(display_order or 0)
    ad.link_type = link_type
    ad.link_value = link_value.strip() or None
    new_url = await _save_market_home_image(image)
    if new_url:
        ad.image_url = new_url
    elif image_url.strip():
        ad.image_url = image_url.strip()
    await db.commit()
    redirect_url = "/admin/food-home" if ad.restaurant_id else "/admin/market-home"
    return RedirectResponse(url=redirect_url, status_code=303)


@router.post("/market-home/ads/{id}/toggle")
async def admin_market_ad_toggle(
    id: int,
    db: AsyncSession = Depends(get_db),
    _: User = Depends(current_admin),
):
    from app.models import MarketAd

    ad = (await db.execute(select(MarketAd).where(MarketAd.id == id))).scalars().first()
    redirect_url = "/admin/market-home"
    if ad:
        ad.is_active = not ad.is_active
        await db.commit()
        if ad.restaurant_id:
            redirect_url = "/admin/food-home"
    return RedirectResponse(url=redirect_url, status_code=303)


@router.post("/market-home/ads/{id}/delete")
async def admin_market_ad_delete(
    id: int,
    db: AsyncSession = Depends(get_db),
    _: User = Depends(require_superadmin_or_admin),
):
    from app.models import MarketAd

    ad = (await db.execute(select(MarketAd).where(MarketAd.id == id))).scalars().first()
    redirect_url = "/admin/market-home"
    if ad:
        if ad.restaurant_id:
            redirect_url = "/admin/food-home"
        await db.delete(ad)
        await db.commit()
    return RedirectResponse(url=redirect_url, status_code=303)


# ---------- Deals ----------
@router.post("/market-home/deals/new")
async def admin_market_deal_new(
    title: str = Form(...),
    subtitle: str = Form(""),
    color: str = Form("primary"),
    promo_code_id: str = Form(""),
    image_url: str = Form(""),
    display_order: int = Form(0),
    is_active: str = Form("off"),
    link_type: str = Form("none"),
    link_value: str = Form(""),
    graphic_style: str = Form("custom"),
    image: UploadFile | None = File(None),
    db: AsyncSession = Depends(get_db),
    _: User = Depends(current_admin),
):
    from app.models import MarketDeal

    if not title.strip():
        raise HTTPException(status_code=400, detail="Deal title is required")

    if graphic_style != "custom":
        url = graphic_style
    else:
        url = await _save_market_home_image(image) or (image_url.strip() or None)

    db.add(
        MarketDeal(
            title=title.strip(),
            subtitle=subtitle.strip() or None,
            color=color.strip() or "primary",
            promo_code_id=int(promo_code_id) if promo_code_id.strip() else None,
            image_url=url,
            display_order=int(display_order or 0),
            is_active=(is_active == "on"),
            link_type=link_type,
            link_value=link_value.strip() or None,
        )
    )
    await db.commit()
    return RedirectResponse(url="/admin/market-home", status_code=303)


@router.post("/market-home/deals/{id}/edit")
async def admin_market_deal_edit(
    id: int,
    title: str = Form(...),
    subtitle: str = Form(""),
    color: str = Form("primary"),
    promo_code_id: str = Form(""),
    image_url: str = Form(""),
    display_order: int = Form(0),
    link_type: str = Form("none"),
    link_value: str = Form(""),
    graphic_style: str = Form("custom"),
    image: UploadFile | None = File(None),
    db: AsyncSession = Depends(get_db),
    _: User = Depends(current_admin),
):
    from app.models import MarketDeal

    d = (await db.execute(select(MarketDeal).where(MarketDeal.id == id))).scalars().first()
    if not d:
        raise HTTPException(status_code=404, detail="Deal not found")
    d.title = title.strip() or d.title
    d.subtitle = subtitle.strip() or None
    d.color = color.strip() or "primary"
    d.promo_code_id = int(promo_code_id) if promo_code_id.strip() else None
    d.display_order = int(display_order or 0)
    d.link_type = link_type
    d.link_value = link_value.strip() or None

    if graphic_style != "custom":
        d.image_url = graphic_style
    else:
        new_url = await _save_market_home_image(image)
        if new_url:
            d.image_url = new_url
        elif image_url.strip():
            d.image_url = image_url.strip()

    await db.commit()
    return RedirectResponse(url="/admin/market-home", status_code=303)


@router.post("/market-home/deals/{id}/toggle")
async def admin_market_deal_toggle(
    id: int,
    db: AsyncSession = Depends(get_db),
    _: User = Depends(current_admin),
):
    from app.models import MarketDeal

    d = (await db.execute(select(MarketDeal).where(MarketDeal.id == id))).scalars().first()
    if d:
        d.is_active = not d.is_active
        await db.commit()
    return RedirectResponse(url="/admin/market-home", status_code=303)


@router.post("/market-home/deals/{id}/delete")
async def admin_market_deal_delete(
    id: int,
    db: AsyncSession = Depends(get_db),
    _: User = Depends(require_superadmin_or_admin),
):
    from app.models import MarketDeal

    d = (await db.execute(select(MarketDeal).where(MarketDeal.id == id))).scalars().first()
    if d:
        await db.delete(d)
        await db.commit()
    return RedirectResponse(url="/admin/market-home", status_code=303)


# ---------- Reports / Insight & Analytics ----------
def _parse_iso_date_or(default_dt, raw: str):
    if not raw:
        return default_dt
    try:
        return datetime.strptime(raw.strip(), "%Y-%m-%d").replace(tzinfo=timezone.utc)
    except ValueError:
        return default_dt


async def _reports_aggregate(db: AsyncSession, start_dt: datetime, end_dt_exclusive: datetime, type: str = "summary") -> dict:
    """Aggregate bookings between [start_dt, end_dt_exclusive) bucketed by day."""
    from decimal import Decimal as D
    from sqlalchemy import cast, Date, distinct

    bucket = cast(Booking.booked_at, Date).label("day")

    if type == "earnings":
        # Per-day earnings rollup for COMPLETED bookings
        q = await db.execute(
            select(
                bucket,
                func.count(Booking.id),
                func.coalesce(func.sum(Booking.final_amount), 0),
                func.coalesce(func.sum(Booking.platform_fee), 0),
                func.coalesce(func.sum(Booking.driver_earnings), 0),
                func.coalesce(func.sum(Booking.waiting_charge), 0),
                func.coalesce(func.sum(Booking.discount_amount), 0),
                func.coalesce(func.sum(Booking.redeem_discount), 0),
            )
            .where(
                Booking.booked_at >= start_dt,
                Booking.booked_at < end_dt_exclusive,
                Booking.status == BookingStatus.COMPLETED
            )
            .group_by(bucket)
            .order_by(bucket)
        )
        
        rows_by_day = {}
        cur = start_dt.date()
        end_d = (end_dt_exclusive - timedelta(seconds=1)).date()
        while cur <= end_d:
            rows_by_day[cur.isoformat()] = {
                "date": cur.isoformat(),
                "gross": 0.0,
                "driver_earnings": 0.0,
                "commission": 0.0,
                "waiting_charge": 0.0,
                "discount": 0.0,
            }
            cur = cur + timedelta(days=1)

        overall = {
            "gross": 0.0,
            "driver_earnings": 0.0,
            "commission": 0.0,
            "waiting_charge": 0.0,
            "promo_discount": 0.0,
            "redeem_discount": 0.0,
        }
        for day, count, gross, commission, driver_earn, wait_chg, promo, redeem in q.all():
            key = day.isoformat()
            r = rows_by_day.setdefault(key, {
                "date": key, "gross": 0.0, "driver_earnings": 0.0, "commission": 0.0, "waiting_charge": 0.0, "discount": 0.0
            })
            r["gross"] = float(gross)
            r["driver_earnings"] = float(driver_earn)
            r["commission"] = float(commission)
            r["waiting_charge"] = float(wait_chg)
            r["discount"] = float(promo + redeem)
            
            overall["gross"] += float(gross)
            overall["driver_earnings"] += float(driver_earn)
            overall["commission"] += float(commission)
            overall["waiting_charge"] += float(wait_chg)
            overall["promo_discount"] += float(promo)
            overall["redeem_discount"] += float(redeem)

        rows_sorted = sorted(rows_by_day.values(), key=lambda r: r["date"], reverse=True)
        trend = [
            {"date": r["date"], "gross": r["gross"], "commission": r["commission"]}
            for r in rows_sorted
        ]
        trend.reverse()

        return {
            "totals": {
                "admin_net": overall["commission"],
                "gross_bookings": overall["gross"],
                "driver_earnings": overall["driver_earnings"],
                "waiting_charge": overall["waiting_charge"],
                "promo_discount": overall["promo_discount"],
                "redeem_discount": overall["redeem_discount"],
                "total_discount": overall["promo_discount"] + overall["redeem_discount"],
            },
            "trend": trend,
            "rows": rows_sorted,
        }

    elif type == "revenue":
        # Full revenue breakdown across every stream: Rides, Flash delivery,
        # Food, Marketplace and Gold subscriptions.
        from app.models import (
            FoodOrder, FoodOrderStatus, MarketOrder, MarketOrderStatus,
            MarketVendor, WalletTransaction, SystemSettings,
        )

        # Platform commission rate for food (no per-order field) — use the
        # configured global rate, falling back to 15%.
        food_rate = (await db.execute(select(SystemSettings.commission_rate).limit(1))).scalar()
        food_rate = float(food_rate) / 100.0 if food_rate is not None else 0.15

        rows_by_day = {}
        days_list = []
        cur = start_dt.date()
        end_d = (end_dt_exclusive - timedelta(seconds=1)).date()
        while cur <= end_d:
            k = cur.isoformat()
            rows_by_day[k] = {
                "date": k, "rides": 0.0, "delivery": 0.0, "food": 0.0,
                "market": 0.0, "gold": 0.0, "commission": 0.0,
            }
            days_list.append(k)
            cur = cur + timedelta(days=1)

        svc = {s: {"gmv": 0.0, "orders": 0, "commission": 0.0}
               for s in ("rides", "delivery", "food", "market", "gold")}

        def _add(day_key, stream, gross, comm, orders):
            r = rows_by_day.get(day_key)
            if r is None:
                return
            r[stream] += float(gross)
            r["commission"] += float(comm)
            svc[stream]["gmv"] += float(gross)
            svc[stream]["commission"] += float(comm)
            svc[stream]["orders"] += int(orders)

        # Rides + Flash deliveries (bookings)
        bday = cast(Booking.booked_at, Date)
        qb = await db.execute(
            select(bday, Booking.is_flash, func.count(Booking.id),
                   func.coalesce(func.sum(Booking.final_amount), 0),
                   func.coalesce(func.sum(Booking.platform_fee), 0))
            .where(Booking.booked_at >= start_dt, Booking.booked_at < end_dt_exclusive,
                   Booking.status == BookingStatus.COMPLETED)
            .group_by(bday, Booking.is_flash)
        )
        for day, is_flash, cnt, gross, comm in qb.all():
            _add(day.isoformat(), "delivery" if is_flash else "rides", gross, comm, cnt)

        # Food orders (delivered)
        fday = cast(FoodOrder.created_at, Date)
        qf = await db.execute(
            select(fday, func.count(FoodOrder.id),
                   func.coalesce(func.sum(FoodOrder.final_amount), 0))
            .where(FoodOrder.created_at >= start_dt, FoodOrder.created_at < end_dt_exclusive,
                   FoodOrder.status == FoodOrderStatus.DELIVERED)
            .group_by(fday)
        )
        for day, cnt, gross in qf.all():
            _add(day.isoformat(), "food", gross, float(gross) * food_rate, cnt)

        # Market orders (delivered) — commission from each vendor's rate
        mday = cast(MarketOrder.created_at, Date)
        qm = await db.execute(
            select(mday, func.count(MarketOrder.id),
                   func.coalesce(func.sum(MarketOrder.final_amount), 0),
                   func.coalesce(func.sum(MarketOrder.total_amount * MarketVendor.commission_percentage / 100), 0))
            .join(MarketVendor, MarketVendor.id == MarketOrder.vendor_id)
            .where(MarketOrder.created_at >= start_dt, MarketOrder.created_at < end_dt_exclusive,
                   MarketOrder.status == MarketOrderStatus.DELIVERED)
            .group_by(mday)
        )
        for day, cnt, gross, comm in qm.all():
            _add(day.isoformat(), "market", gross, comm, cnt)

        # Gold subscriptions (wallet payments tagged GOLD) — 100% platform income
        gday = cast(WalletTransaction.created_at, Date)
        qg = await db.execute(
            select(gday, func.count(WalletTransaction.id),
                   func.coalesce(func.sum(WalletTransaction.amount), 0))
            .where(WalletTransaction.created_at >= start_dt, WalletTransaction.created_at < end_dt_exclusive,
                   WalletTransaction.reference_id == "GOLD")
            .group_by(gday)
        )
        for day, cnt, gross in qg.all():
            _add(day.isoformat(), "gold", gross, gross, cnt)

        trend = []
        for k in days_list:
            r = rows_by_day[k]
            total = r["rides"] + r["delivery"] + r["food"] + r["market"] + r["gold"]
            trend.append({
                "date": k, "rides": r["rides"], "delivery": r["delivery"],
                "food": r["food"], "market": r["market"], "total": total,
                "commission": r["commission"],
            })
        rows_sorted = list(reversed(trend))

        names = {"rides": "Rides", "delivery": "Flash Delivery", "food": "Food",
                 "market": "Marketplace", "gold": "Gold Subscriptions"}
        services = [
            {"key": s, "name": names[s], "gmv": svc[s]["gmv"],
             "orders": svc[s]["orders"], "commission": svc[s]["commission"]}
            for s in ("rides", "delivery", "food", "market", "gold")
        ]
        gross_total = sum(s["gmv"] for s in services)
        commission_total = sum(s["commission"] for s in services)

        return {
            "totals": {
                "gross_total": round(gross_total, 2),
                "commission_total": round(commission_total, 2),
                "ride_revenue": round(svc["rides"]["gmv"], 2),
                "delivery_revenue": round(svc["delivery"]["gmv"], 2),
                "food_revenue": round(svc["food"]["gmv"], 2),
                "market_revenue": round(svc["market"]["gmv"], 2),
                "gold_revenue": round(svc["gold"]["gmv"], 2),
                "total_orders": sum(svc[s]["orders"] for s in ("rides", "delivery", "food", "market", "gold")),
            },
            "services": services,
            "trend": trend,
            "rows": rows_sorted,
        }

    elif type == "drivers":
        # Per-day driver performance rollup
        rows_by_day = {}
        cur = start_dt.date()
        end_d = (end_dt_exclusive - timedelta(seconds=1)).date()
        while cur <= end_d:
            rows_by_day[cur.isoformat()] = {
                "date": cur.isoformat(),
                "active_drivers": set(),
                "rides": 0,
                "completed": 0,
                "cancelled": 0,
                "rating_sum": 0.0,
                "rating_count": 0,
            }
            cur = cur + timedelta(days=1)

        overall = {
            "rides": 0,
            "completed": 0,
            "cancelled": 0,
            "active_drivers": set(),
            "rating_sum": 0.0,
            "rating_count": 0,
        }

        qb = await db.execute(
            select(
                bucket,
                Booking.status,
                Booking.driver_id,
                Booking.driver_rating
            )
            .where(Booking.booked_at >= start_dt, Booking.booked_at < end_dt_exclusive)
        )
        for day, status, driver_id, driver_rating in qb.all():
            key = day.isoformat()
            if key not in rows_by_day:
                continue
            r = rows_by_day[key]
            r["rides"] += 1
            overall["rides"] += 1
            
            if status == BookingStatus.COMPLETED:
                r["completed"] += 1
                overall["completed"] += 1
                if driver_rating is not None:
                    r["rating_sum"] += float(driver_rating)
                    r["rating_count"] += 1
                    overall["rating_sum"] += float(driver_rating)
                    overall["rating_count"] += 1
            elif status == BookingStatus.CANCELLED:
                r["cancelled"] += 1
                overall["cancelled"] += 1
                
            if driver_id is not None:
                r["active_drivers"].add(driver_id)
                if status == BookingStatus.COMPLETED:
                    overall["active_drivers"].add(driver_id)

        serialized_rows = []
        for r in sorted(rows_by_day.values(), key=lambda x: x["date"], reverse=True):
            total_rides = r["rides"]
            comp_rate = (r["completed"] / total_rides * 100) if total_rides > 0 else 0.0
            avg_r = (r["rating_sum"] / r["rating_count"]) if r["rating_count"] > 0 else 0.0
            serialized_rows.append({
                "date": r["date"],
                "active_drivers": len(r["active_drivers"]),
                "rides": total_rides,
                "completed": r["completed"],
                "cancelled": r["cancelled"],
                "completion_rate": round(comp_rate, 1),
                "avg_rating": round(avg_r, 2),
            })

        trend = [
            {"date": r["date"], "active_drivers": r["active_drivers"], "completion_rate": r["completion_rate"]}
            for r in serialized_rows
        ]
        trend.reverse()

        overall_comp_rate = (overall["completed"] / overall["rides"] * 100) if overall["rides"] > 0 else 0.0
        overall_avg_rating = (overall["rating_sum"] / overall["rating_count"]) if overall["rating_count"] > 0 else 0.0

        return {
            "totals": {
                "active_drivers": len(overall["active_drivers"]),
                "total_rides": overall["rides"],
                "completed": overall["completed"],
                "cancelled": overall["cancelled"],
                "completion_rate": round(overall_comp_rate, 1),
                "avg_rating": round(overall_avg_rating, 2),
            },
            "trend": trend,
            "rows": serialized_rows,
        }

    elif type == "riders":
        # Per-day rider analytics rollup
        new_users_q = await db.execute(
            select(
                cast(User.created_at, Date).label("day"),
                func.count(User.id)
            )
            .where(
                User.role == UserRole.CUSTOMER,
                User.created_at >= start_dt,
                User.created_at < end_dt_exclusive
            )
            .group_by(cast(User.created_at, Date))
        )
        new_riders_by_day = {day.isoformat(): count for day, count in new_users_q.all()}

        rows_by_day = {}
        cur = start_dt.date()
        end_d = (end_dt_exclusive - timedelta(seconds=1)).date()
        while cur <= end_d:
            day_str = cur.isoformat()
            rows_by_day[day_str] = {
                "date": day_str,
                "active_riders": set(),
                "rides": 0,
                "completed": 0,
                "fare_sum": 0.0,
                "new_riders": new_riders_by_day.get(day_str, 0),
            }
            cur = cur + timedelta(days=1)

        overall = {
            "active_riders": set(),
            "rides": 0,
            "completed": 0,
            "fare_sum": 0.0,
            "new_riders": sum(new_riders_by_day.values()),
        }

        qb = await db.execute(
            select(
                bucket,
                Booking.status,
                Booking.customer_id,
                Booking.final_amount
            )
            .where(Booking.booked_at >= start_dt, Booking.booked_at < end_dt_exclusive)
        )
        for day, status, customer_id, final_amount in qb.all():
            key = day.isoformat()
            if key not in rows_by_day:
                continue
            r = rows_by_day[key]
            r["rides"] += 1
            overall["rides"] += 1
            
            if customer_id is not None:
                r["active_riders"].add(customer_id)
                overall["active_riders"].add(customer_id)
                
            if status == BookingStatus.COMPLETED:
                r["completed"] += 1
                overall["completed"] += 1
                val = float(final_amount or 0.0)
                r["fare_sum"] += val
                overall["fare_sum"] += val

        serialized_rows = []
        for r in sorted(rows_by_day.values(), key=lambda x: x["date"], reverse=True):
            avg_f = (r["fare_sum"] / r["completed"]) if r["completed"] > 0 else 0.0
            serialized_rows.append({
                "date": r["date"],
                "active_riders": len(r["active_riders"]),
                "rides": r["rides"],
                "completed": r["completed"],
                "avg_fare": round(avg_f, 2),
                "new_riders": r["new_riders"],
            })

        trend = [
            {"date": r["date"], "active_riders": r["active_riders"], "new_riders": r["new_riders"]}
            for r in serialized_rows
        ]
        trend.reverse()

        overall_avg_fare = (overall["fare_sum"] / overall["completed"]) if overall["completed"] > 0 else 0.0

        return {
            "totals": {
                "active_riders": len(overall["active_riders"]),
                "total_rides": overall["rides"],
                "completed": overall["completed"],
                "avg_fare": round(overall_avg_fare, 2),
                "new_riders": overall["new_riders"],
            },
            "trend": trend,
            "rows": serialized_rows,
        }

    elif type in ("revenue_rides", "revenue_delivery", "revenue_food", "revenue_market"):
        # ── Single-service revenue detail ──────────────────────────────────
        from decimal import Decimal as D
        from app.models import (
            FoodOrder, FoodOrderStatus, MarketOrder, MarketOrderStatus,
        )
        PLATFORM_CUT = D("0.20")

        rows_by_day = {}
        days_list = []
        cur = start_dt.date()
        end_d = (end_dt_exclusive - timedelta(seconds=1)).date()
        while cur <= end_d:
            k = cur.isoformat()
            rows_by_day[k] = {"date": k, "gmv": 0.0, "commission": 0.0, "orders": 0}
            days_list.append(k)
            cur = cur + timedelta(days=1)

        if type == "revenue_rides":
            bday = cast(Booking.booked_at, Date)
            bq = await db.execute(
                select(bday, Booking.final_amount, Booking.fare_amount, Booking.platform_fee)
                .where(
                    Booking.booked_at >= start_dt,
                    Booking.booked_at < end_dt_exclusive,
                    Booking.status == BookingStatus.COMPLETED,
                    Booking.is_flash == False,  # noqa: E712
                )
            )
            for day, final_amount, fare_amount, platform_fee in bq.all():
                r = rows_by_day.get(day.isoformat())
                if r is None:
                    continue
                amt = float(final_amount if final_amount is not None else (fare_amount or 0))
                fee = float(platform_fee or 0)
                r["gmv"] += amt
                r["commission"] += fee
                r["orders"] += 1

        elif type == "revenue_delivery":
            bday = cast(Booking.booked_at, Date)
            bq = await db.execute(
                select(bday, Booking.final_amount, Booking.fare_amount, Booking.platform_fee)
                .where(
                    Booking.booked_at >= start_dt,
                    Booking.booked_at < end_dt_exclusive,
                    Booking.status == BookingStatus.COMPLETED,
                    Booking.is_flash == True,  # noqa: E712
                )
            )
            for day, final_amount, fare_amount, platform_fee in bq.all():
                r = rows_by_day.get(day.isoformat())
                if r is None:
                    continue
                amt = float(final_amount if final_amount is not None else (fare_amount or 0))
                fee = float(platform_fee or 0)
                r["gmv"] += amt
                r["commission"] += fee
                r["orders"] += 1

        elif type == "revenue_food":
            food_bucket = cast(FoodOrder.created_at, Date).label("day")
            fq = await db.execute(
                select(food_bucket, FoodOrder.final_amount, FoodOrder.delivery_fee)
                .where(
                    FoodOrder.created_at >= start_dt,
                    FoodOrder.created_at < end_dt_exclusive,
                    FoodOrder.status == FoodOrderStatus.DELIVERED,
                )
            )
            for day, final_amount, delivery_fee in fq.all():
                r = rows_by_day.get(day.isoformat())
                if r is None:
                    continue
                amt = float(final_amount or 0)
                comm = float((D(str(delivery_fee or 0)) * PLATFORM_CUT).quantize(D("0.01")))
                r["gmv"] += amt
                r["commission"] += comm
                r["orders"] += 1

        elif type == "revenue_market":
            market_bucket = cast(MarketOrder.created_at, Date).label("day")
            mq = await db.execute(
                select(market_bucket, MarketOrder.final_amount, MarketOrder.delivery_fee)
                .where(
                    MarketOrder.created_at >= start_dt,
                    MarketOrder.created_at < end_dt_exclusive,
                    MarketOrder.status == MarketOrderStatus.DELIVERED,
                )
            )
            for day, final_amount, delivery_fee in mq.all():
                r = rows_by_day.get(day.isoformat())
                if r is None:
                    continue
                amt = float(final_amount or 0)
                comm = float((D(str(delivery_fee or 0)) * PLATFORM_CUT).quantize(D("0.01")))
                r["gmv"] += amt
                r["commission"] += comm
                r["orders"] += 1

        # Build trend (chronological) and rows (newest-first)
        trend = []
        for k in days_list:
            r = rows_by_day[k]
            trend.append({
                "date": r["date"],
                "gmv": round(r["gmv"], 2),
                "commission": round(r["commission"], 2),
                "orders": r["orders"],
            })
        rows_sorted = list(reversed(trend))

        total_gmv = sum(r["gmv"] for r in trend)
        total_comm = sum(r["commission"] for r in trend)
        total_orders = sum(rows_by_day[k]["orders"] for k in days_list)

        return {
            "totals": {
                "gross_total": round(total_gmv, 2),
                "commission_total": round(total_comm, 2),
                "total_orders": total_orders,
            },
            "trend": trend,
            "rows": rows_sorted,
        }

    else:
        # Per-day per-status rollup
        q = await db.execute(
            select(
                bucket,
                Booking.status,
                func.count(Booking.id),
                func.coalesce(func.sum(Booking.final_amount), 0),
                func.coalesce(func.sum(Booking.platform_fee), 0),
                func.count(distinct(Booking.customer_id)),
                func.count(distinct(Booking.driver_id)),
            )
            .where(Booking.booked_at >= start_dt, Booking.booked_at < end_dt_exclusive)
            .group_by(bucket, Booking.status)
            .order_by(bucket)
        )
        rows_by_day: dict[str, dict] = {}
        overall = {"rides": 0, "completed": 0, "cancelled": 0, "revenue": D("0"), "platform": D("0")}
        drivers_set: set[int] = set()

        # Walk every day in range so the chart and table have zero-filled rows.
        cur = start_dt.date()
        end_d = (end_dt_exclusive - timedelta(seconds=1)).date()
        while cur <= end_d:
            rows_by_day[cur.isoformat()] = {
                "date": cur.isoformat(),
                "rides": 0,
                "completed": 0,
                "cancelled": 0,
                "revenue": D("0"),
                "drivers": set(),
                "riders": set(),
            }
            cur = cur + timedelta(days=1)

        for day, status, n, revenue, platform, customers, drivers in q.all():
            key = day.isoformat()
            r = rows_by_day.setdefault(key, {
                "date": key, "rides": 0, "completed": 0, "cancelled": 0,
                "revenue": D("0"), "drivers": set(), "riders": set(),
            })
            r["rides"] += n
            overall["rides"] += n
            if status == BookingStatus.COMPLETED:
                r["completed"] += n
                r["revenue"] += revenue
                overall["completed"] += n
                overall["revenue"] += revenue
                overall["platform"] += platform
            elif status == BookingStatus.CANCELLED:
                r["cancelled"] += n
                overall["cancelled"] += n

        # Distinct riders/drivers per day need a second pass (the group_by-status
        # query above can't aggregate distinct customer_id correctly because the
        # status dimension splits the same customer's bookings across rows).
        # The per-day "drivers" column counts everyone who took a trip that day
        # (any status). The top-level "Active drivers" KPI only counts drivers
        # who actually completed a ride — that's the meaningful business metric.
        qd = await db.execute(
            select(bucket, Booking.status, Booking.customer_id, Booking.driver_id)
            .where(Booking.booked_at >= start_dt, Booking.booked_at < end_dt_exclusive)
        )
        for day, status, cid, did in qd.all():
            key = day.isoformat()
            if key not in rows_by_day:
                continue
            if cid is not None:
                rows_by_day[key]["riders"].add(cid)
            if did is not None:
                rows_by_day[key]["drivers"].add(did)
                if status == BookingStatus.COMPLETED:
                    drivers_set.add(did)

        rows_sorted = sorted(rows_by_day.values(), key=lambda r: r["date"], reverse=True)
        serialized_rows = [
            {
                "date": r["date"],
                "rides": r["rides"],
                "completed": r["completed"],
                "cancelled": r["cancelled"],
                "revenue": float(r["revenue"]),
                "drivers": len(r["drivers"]),
                "riders": len(r["riders"]),
            }
            for r in rows_sorted
        ]
        trend = [
            {"date": r["date"], "rides": r["completed"], "revenue": r["revenue"]}
            for r in serialized_rows
        ]
        trend.reverse()  # chart wants oldest → newest

        return {
            "totals": {
                "admin_net": float(overall["platform"]),
                "total_rides": overall["rides"],
                "active_drivers": len(drivers_set),
                "gross_bookings": float(overall["revenue"]),
                "completed": overall["completed"],
                "cancelled": overall["cancelled"],
            },
            "trend": trend,
            "rows": serialized_rows,
        }


def _default_reports_range() -> tuple[datetime, datetime]:
    end_dt = datetime.now(timezone.utc).replace(hour=23, minute=59, second=59, microsecond=0)
    start_dt = (end_dt - timedelta(days=29)).replace(hour=0, minute=0, second=0, microsecond=0)
    return start_dt, end_dt


def _district_report_params(start: str, end: str, service: str):
    from datetime import date
    today = datetime.now(timezone(timedelta(hours=5, minutes=30))).date()

    def day(raw, default):
        try:
            return date.fromisoformat(raw.strip()) if raw else default
        except ValueError:
            return default

    s_day, e_day = day(start, today - timedelta(days=29)), day(end, today)
    if e_day < s_day:
        s_day, e_day = e_day, s_day
    return s_day, e_day, (service if service in fin.REPORT_SERVICES else "all")


@router.get("/reports/districts", response_class=HTMLResponse)
async def admin_district_report(
    request: Request,
    start: str = "",
    end: str = "",
    service: str = "all",
    vehicle: str = "",
    db: AsyncSession = Depends(get_db),
    _: User = Depends(current_admin),
):
    from app.models import FareSetting

    s_day, e_day, service = _district_report_params(start, end, service)
    data = await fin.district_report(db, s_day, e_day, service, vehicle)
    vq = await db.execute(select(FareSetting.service_type).order_by(FareSetting.display_order, FareSetting.id))
    return templates.TemplateResponse(
        request, "district_report.html",
        {"request": request, "active_page": "district-report", "data": data, "start": s_day.isoformat(),
         "end": e_day.isoformat(), "service": service, "vehicle": vehicle,
         "vehicles": [v for v in vq.scalars().all() if v != "courier"], "services": fin.REPORT_SERVICES},
    )


@router.get("/reports/districts.csv")
async def admin_district_report_csv(
    start: str = "",
    end: str = "",
    service: str = "all",
    vehicle: str = "",
    db: AsyncSession = Depends(get_db),
    _: User = Depends(current_admin),
):
    import csv
    import io
    from fastapi.responses import StreamingResponse

    s_day, e_day, service = _district_report_params(start, end, service)
    data = await fin.district_report(db, s_day, e_day, service, vehicle)
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow([f"Ziggo district report {s_day} to {e_day}", f"service: {service}", f"vehicle: {vehicle or 'all'}"])
    cols = ["district", "completed", "cancelled", "income", "discounts", "commission", "driver_earnings", "cash", "card_wallet"]
    w.writerow(["District", "Completed", "Cancelled", "Customers paid (Rs)", "Discounts (Rs)", "Ziggo commission (Rs)",
                "Driver earnings (Rs)", "Paid in cash (Rs)", "Paid by card/wallet (Rs)"])
    for r in data["rows"] + [data["totals"]]:
        w.writerow([r[c] if c in ("district", "completed", "cancelled") else f"{r[c]:.2f}" for c in cols])
    w.writerow([])
    w.writerow(["District boundaries (c) OpenStreetMap contributors, ODbL"])
    name = f"ziggo-districts-{s_day}-to-{e_day}-{service}{'-' + vehicle if vehicle else ''}.csv".replace(" ", "-")
    return StreamingResponse(iter([buf.getvalue()]), media_type="text/csv",
                             headers={"Content-Disposition": f'attachment; filename="{name}"'})


@router.get("/reports", response_class=HTMLResponse)
async def admin_reports(
    request: Request,
    start: str = "",
    end: str = "",
    type: str = "summary",
    db: AsyncSession = Depends(get_db),
    _: User = Depends(current_admin),
):
    default_start, default_end = _default_reports_range()
    start_dt = _parse_iso_date_or(default_start, start).replace(hour=0, minute=0, second=0, microsecond=0)
    end_dt = _parse_iso_date_or(default_end, end).replace(hour=23, minute=59, second=59, microsecond=0)
    if end_dt < start_dt:
        start_dt, end_dt = end_dt, start_dt
    data = await _reports_aggregate(db, start_dt, end_dt + timedelta(seconds=1), type)

    return templates.TemplateResponse(
        request,
        "reports.html",
        {
            "request": request,
            "active_page": "reports",
            "report_type": type,
            "start_date": start_dt.strftime("%Y-%m-%d"),
            "end_date": end_dt.strftime("%Y-%m-%d"),
            "data": data,
        },
    )


@router.get("/reports/data")
async def admin_reports_data(
    start: str = "",
    end: str = "",
    type: str = "summary",
    db: AsyncSession = Depends(get_db),
    _: User = Depends(current_admin),
):
    default_start, default_end = _default_reports_range()
    start_dt = _parse_iso_date_or(default_start, start).replace(hour=0, minute=0, second=0, microsecond=0)
    end_dt = _parse_iso_date_or(default_end, end).replace(hour=23, minute=59, second=59, microsecond=0)
    if end_dt < start_dt:
        start_dt, end_dt = end_dt, start_dt
    data = await _reports_aggregate(db, start_dt, end_dt + timedelta(seconds=1), type)
    return {
        **data,
        "start_date": start_dt.strftime("%Y-%m-%d"),
        "end_date": end_dt.strftime("%Y-%m-%d"),
    }


@router.get("/promotions", response_class=HTMLResponse)
async def admin_promotions(
    request: Request,
    page: int = 1,
    db: AsyncSession = Depends(get_db),
    _: User = Depends(current_admin),
):
    from app.models import PromoCode

    limit = 50
    offset = (page - 1) * limit

    total = (await db.execute(select(func.count(PromoCode.id)))).scalar() or 0
    total_pages = (total + limit - 1) // limit

    q = await db.execute(
        select(PromoCode)
        .order_by(PromoCode.id.desc())
        .offset(offset)
        .limit(limit)
    )
    promos = q.scalars().all()
    from app.models import FareSetting
    from app.services.promo_service import counted_uses, promo_vehicles

    uses = {p.id: await counted_uses(db, p) for p in promos}
    vq = await db.execute(select(FareSetting).order_by(FareSetting.display_order, FareSetting.id))
    vehicle_options = [(f.service_type, f.display_name or f.service_type) for f in vq.scalars().all()]
    vehicle_names = dict(vehicle_options)

    start_idx = (page - 1) * limit + 1 if total > 0 else 0
    end_idx = min(page * limit, total)
    page_range = list(range(max(1, page - 3), min(total_pages, page + 3) + 1))

    return templates.TemplateResponse(
        request, "promotions.html",
        {
            "request": request,
            "active_page": "promotions",
            "promos": promos,
            "uses": uses,
            "vehicle_options": vehicle_options,
            "promo_vehicle_names": {p.id: [vehicle_names.get(v, v) for v in promo_vehicles(p)] for p in promos},
            "page": page,
            "total_pages": total_pages,
            "total_promos": total,
            "start_idx": start_idx,
            "end_idx": end_idx,
            "page_range": page_range,
        },
    )



def _parse_admin_date(s: str, end_of_day: bool = False):
    """A YYYY-MM-DD from a date input, as the start (or end) of that day in Sri Lanka, in UTC."""
    s = (s or "").strip()
    if not s:
        return None
    try:
        d = datetime.strptime(s, "%Y-%m-%d").replace(tzinfo=COLOMBO_TZ)
    except ValueError:
        raise HTTPException(status_code=400, detail=f"Invalid date '{s}', expected YYYY-MM-DD")
    if end_of_day:
        d = d.replace(hour=23, minute=59, second=59, microsecond=999999)
    return d.astimezone(timezone.utc)


def _promo_limits(per_customer_limit: str, new_customers_only: str, vehicle_types: list[str],
                  return_use_on_cancel: str) -> dict:
    """The per-customer / vehicle / cancellation controls from the promo form."""
    per_customer = per_customer_limit.strip()
    return {
        "per_customer_limit": int(per_customer) if per_customer.isdigit() else None,
        "new_customers_only": new_customers_only == "on",
        "vehicle_types": ",".join(v.strip() for v in vehicle_types if v.strip()) or None,
        "return_use_on_cancel": return_use_on_cancel == "on",
    }


@router.post("/promotions/new")
async def admin_promotions_new(
    code: str = Form(...),
    description: str = Form(""),
    category: str = Form("all"),
    discount_type: str = Form("percentage"),
    discount_value: float = Form(...),
    min_order_amount: float = Form(0),
    max_discount: str = Form(""),
    usage_limit: str = Form(""),
    valid_from: str = Form(""),
    valid_to: str = Form(""),
    is_active: str = Form("on"),
    per_customer_limit: str = Form(""),
    new_customers_only: str = Form(""),
    vehicle_types: list[str] = Form([]),
    return_use_on_cancel: str = Form(""),
    db: AsyncSession = Depends(get_db),
    _: User = Depends(current_admin),
):
    from app.models import PromoCode
    from decimal import Decimal

    norm_code = code.strip().upper()
    if not norm_code:
        raise HTTPException(status_code=400, detail="Code is required")
    if discount_type not in ("percentage", "fixed"):
        raise HTTPException(status_code=400, detail="discount_type must be 'percentage' or 'fixed'")

    dup = await db.execute(select(PromoCode).where(PromoCode.code == norm_code))
    if dup.scalars().first():
        raise HTTPException(status_code=400, detail=f"Promo code '{norm_code}' already exists")

    norm_cat = (category or "all").strip().lower()
    if norm_cat not in ("all", "rides", "food", "market"):
        raise HTTPException(status_code=400, detail="category must be all/rides/food/market")

    db.add(PromoCode(
        code=norm_code,
        description=description.strip() or None,
        category=norm_cat,
        discount_type=discount_type,
        discount_value=Decimal(str(discount_value)),
        min_order_amount=Decimal(str(min_order_amount or 0)),
        max_discount=Decimal(str(max_discount)) if max_discount.strip() else None,
        usage_limit=int(usage_limit) if usage_limit.strip().isdigit() else None,
        used_count=0,
        valid_from=_parse_admin_date(valid_from),
        valid_to=_parse_admin_date(valid_to, end_of_day=True),
        is_active=(is_active == "on"),
        **_promo_limits(per_customer_limit, new_customers_only, vehicle_types, return_use_on_cancel),
    ))
    await db.commit()
    return RedirectResponse(url="/admin/promotions", status_code=303)


@router.post("/promotions/{promo_id}/edit")
async def admin_promotions_edit(
    promo_id: int,
    description: str = Form(""),
    category: str = Form("all"),
    discount_type: str = Form("percentage"),
    discount_value: float = Form(...),
    min_order_amount: float = Form(0),
    max_discount: str = Form(""),
    usage_limit: str = Form(""),
    valid_from: str = Form(""),
    valid_to: str = Form(""),
    is_active: str = Form(""),
    per_customer_limit: str = Form(""),
    new_customers_only: str = Form(""),
    vehicle_types: list[str] = Form([]),
    return_use_on_cancel: str = Form(""),
    db: AsyncSession = Depends(get_db),
    _: User = Depends(current_admin),
):
    from app.models import PromoCode
    from decimal import Decimal

    if discount_type not in ("percentage", "fixed"):
        raise HTTPException(status_code=400, detail="discount_type must be 'percentage' or 'fixed'")
    norm_cat = (category or "all").strip().lower()
    if norm_cat not in ("all", "rides", "food", "market"):
        raise HTTPException(status_code=400, detail="category must be all/rides/food/market")

    q = await db.execute(select(PromoCode).where(PromoCode.id == promo_id))
    p = q.scalars().first()
    if not p:
        raise HTTPException(status_code=404, detail="Promo not found")

    p.description = description.strip() or None
    p.category = norm_cat
    p.discount_type = discount_type
    p.discount_value = Decimal(str(discount_value))
    p.min_order_amount = Decimal(str(min_order_amount or 0))
    p.max_discount = Decimal(str(max_discount)) if max_discount.strip() else None
    p.usage_limit = int(usage_limit) if usage_limit.strip().isdigit() else None
    p.valid_from = _parse_admin_date(valid_from)
    p.valid_to = _parse_admin_date(valid_to, end_of_day=True)
    p.is_active = (is_active == "on")
    for field, value in _promo_limits(per_customer_limit, new_customers_only, vehicle_types,
                                      return_use_on_cancel).items():
        setattr(p, field, value)
    await db.commit()
    return RedirectResponse(url="/admin/promotions", status_code=303)


@router.post("/promotions/{promo_id}/toggle")
async def admin_promotions_toggle(
    promo_id: int,
    db: AsyncSession = Depends(get_db),
    _: User = Depends(current_admin),
):
    from app.models import PromoCode

    q = await db.execute(select(PromoCode).where(PromoCode.id == promo_id))
    p = q.scalars().first()
    if not p:
        raise HTTPException(status_code=404, detail="Promo not found")
    p.is_active = not bool(p.is_active)
    await db.commit()
    return RedirectResponse(url="/admin/promotions", status_code=303)


@router.post("/promotions/{promo_id}/delete")
async def admin_promotions_delete(
    promo_id: int,
    db: AsyncSession = Depends(get_db),
    _: User = Depends(require_superadmin_or_admin),
):
    from app.models import PromoCode

    q = await db.execute(select(PromoCode).where(PromoCode.id == promo_id))
    p = q.scalars().first()
    if not p:
        raise HTTPException(status_code=404, detail="Promo not found")
    # `used_count` may already be > 0; we still allow deletion because
    # bookings reference the code by string, not FK. The audit trail
    # lives on Booking.promo_code.
    await db.delete(p)
    await db.commit()
    return RedirectResponse(url="/admin/promotions", status_code=303)


@router.get("/complaints", response_class=HTMLResponse)
async def admin_complaints(
    request: Request,
    page: int = 1,
    db: AsyncSession = Depends(get_db),
    _: User = Depends(current_admin),
):
    from app.models import Complaint

    limit = 50
    offset = (page - 1) * limit

    total = (await db.execute(select(func.count(Complaint.id)))).scalar() or 0
    total_pages = (total + limit - 1) // limit

    q = await db.execute(
        select(Complaint)
        .options(selectinload(Complaint.user))
        .order_by(Complaint.id.desc())
        .offset(offset)
        .limit(limit)
    )
    complaints = q.scalars().all()

    start_idx = (page - 1) * limit + 1 if total > 0 else 0
    end_idx = min(page * limit, total)
    page_range = list(range(max(1, page - 3), min(total_pages, page + 3) + 1))

    return templates.TemplateResponse(
        request, "complaints.html",
        {
            "request": request,
            "active_page": "complaints",
            "complaints": complaints,
            "page": page,
            "total_pages": total_pages,
            "total_complaints": total,
            "start_idx": start_idx,
            "end_idx": end_idx,
            "page_range": page_range,
        },
    )



# ---------- Live Tracking ----------
async def _live_tracking_driver_totals(db: AsyncSession) -> tuple[int, int]:
    """Return (total, online) counts for approved drivers."""
    totals_q = await db.execute(
        select(
            func.count(Driver.id),
            func.count(Driver.id).filter(Driver.is_online == True),  # noqa: E712
        ).where(Driver.status == DriverStatus.APPROVED)
    )
    total, online = totals_q.one()
    return (total or 0), (online or 0)


@router.get("/live-tracking", response_class=HTMLResponse)
async def admin_live_tracking(
    request: Request,
    db: AsyncSession = Depends(get_db),
    _: User = Depends(current_admin),
):
    total, online = await _live_tracking_driver_totals(db)
    return templates.TemplateResponse(
        request,
        "live_tracking.html",
        {
            "request": request,
            "active_page": "live-tracking",
            "total_drivers": total,
            "online_drivers": online,
            "offline_drivers": total - online,
            "google_maps_api_key": (settings.GOOGLE_MAPS_BROWSER_KEY or settings.GOOGLE_MAPS_API_KEY or ""),
        },
    )


@router.get("/live-tracking/feed")
async def admin_live_tracking_feed(
    db: AsyncSession = Depends(get_db),
    _: User = Depends(current_admin),
):
    """JSON feed for the live-tracking page.

    Returns ALL approved drivers (lat/lng may be null) so the page can list and
    search every driver, with `connected` telling a parked driver from one whose
    phone is out of reach, and `jobs`: every job on the road (live_jobs.py).
    """

    q = await db.execute(
        select(Driver)
        .options(selectinload(Driver.user))
        .where(Driver.status == DriverStatus.APPROVED)
        .order_by(Driver.id)
    )
    drivers = q.scalars().all()

    total = len(drivers)
    online = sum(1 for d in drivers if d.is_online)

    active_q = await db.execute(
        select(func.count(Booking.id)).where(
            Booking.status.in_([
                BookingStatus.ACCEPTED, BookingStatus.ARRIVED, BookingStatus.STARTED,
            ])
        )
    )
    active_bookings_count = active_q.scalar_one()

    from app.services.ws_manager import manager
    from .food_tracking import driver_jobs, food_live_counts
    from .live_jobs import job_totals, live_jobs

    now = datetime.now(timezone.utc)
    connected = await manager.connected_user_ids()
    jobs = await driver_jobs(db)
    food = await food_live_counts(db)
    on_the_road = await live_jobs(db, now, connected)

    return {
        "jobs": on_the_road,
        "drivers": [
            {
                "id": d.id,
                "name": (d.user.full_name if d.user else "Driver") or "Driver",
                "phone": (d.user.phone_number if d.user else "") or "",
                "vehicle_type": d.vehicle_type or "car",
                "vehicle_number": d.vehicle_number or "",
                "lat": float(d.current_lat) if d.current_lat is not None else None,
                "lng": float(d.current_lng) if d.current_lng is not None else None,
                "heading": float(d.current_heading) if d.current_heading is not None else 0.0,
                "is_online": bool(d.is_online),
                "connected": d.user_id in connected,
                "last_seen": d.last_location_update.isoformat() if d.last_location_update else None,
                "driver_type": d.driver_type or "",
                "job": jobs.get(d.id),
            }
            for d in drivers
        ],
        "totals": {
            "online": online,
            "offline": total - online,
            "total": total,
            "active_bookings": active_bookings_count or 0,
            "food_deliveries": food["food_deliveries"],
            "food_waiting_rider": food["food_waiting_rider"],
            **job_totals(on_the_road),
        },
        "server_time": now.isoformat(),
    }


@router.get("/live-tracking/jobs/{kind}/{job_id}/route")
async def admin_live_job_route(
    kind: str,
    job_id: int,
    db: AsyncSession = Depends(get_db),
    _: User = Depends(current_admin),
):
    """The roads to draw for one job on the live-tracking map. Unlike the Bookings page's
    route, one that nobody has worked out yet is asked from Google, once, and kept."""
    from .live_jobs import road_route

    found = await road_route(db, kind, job_id, datetime.now(timezone.utc))
    if found is None:
        raise HTTPException(status_code=404, detail="Job not found")
    return {
        "version": found["version"],
        "leg": found["leg"],
        "route": _route_for_map(found["route"]),
        "trip": _route_for_map(found["trip"]),
    }


# ---------- Customer Map (Phase 2, feature 01) ----------
# Superadmin and admin only: it shows customers' names and where they are, and
# lets them reveal a phone (each reveal is logged). Data entry can't open it.
@router.get("/customer-map", response_class=HTMLResponse)
async def admin_customer_map(
    request: Request,
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(require_superadmin_or_admin),
):
    is_superadmin = (admin.admin_role or "admin") == "superadmin"
    return templates.TemplateResponse(
        request,
        "customer_map.html",
        {
            "request": request,
            "active_page": "customer-map",
            "google_maps_api_key": (settings.GOOGLE_MAPS_BROWSER_KEY or settings.GOOGLE_MAPS_API_KEY or ""),
            "score_days": customer_map_service.SCORE_DAYS,
            "is_superadmin": is_superadmin,
            "reveals": await customer_map_service.recent_reveals(db) if is_superadmin else [],
        },
    )


@router.get("/customer-map/feed")
async def admin_customer_map_feed(
    part: str = "all",
    db: AsyncSession = Depends(get_db),
    _: User = Depends(require_superadmin_or_admin),
):
    """Active trips, and with part=all every other customer who has booked. No phones."""
    now = datetime.now(timezone.utc)
    active = await customer_map_service.active_trips(db, now)
    out = {"active": active, "server_time": now.isoformat()}
    if part != "active":
        out.update(await customer_map_service.customer_dots(db, now))
    return out


@router.post("/customer-map/customers/{customer_id}/phone")
async def admin_customer_map_phone(
    customer_id: int,
    booking_id: Optional[int] = None,
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(require_superadmin_or_admin),
):
    revealed = await customer_map_service.reveal_phone(db, admin, customer_id, booking_id)
    if revealed is None:
        raise HTTPException(status_code=404, detail="Customer not found")
    return revealed


# ---------- Help & Support Center ----------
SUPPORT_STATUSES = ["open", "in_progress", "resolved", "closed"]


def _normalize_status(raw: str | None) -> str:
    """Treat legacy 'pending' rows as 'open' for display."""
    if not raw or raw == "pending":
        return "open"
    return raw


# ---------- BRD: Incident reports (driver-side) ----------
@router.get("/incidents", response_class=HTMLResponse)
async def admin_incidents(
    request: Request,
    page: int = 1,
    db: AsyncSession = Depends(get_db),
    _: User = Depends(current_admin),
):
    from app.models import Incident

    limit = 50
    offset = (page - 1) * limit

    total = (await db.execute(select(func.count(Incident.id)))).scalar() or 0
    total_pages = (total + limit - 1) // limit

    q = await db.execute(
        select(Incident)
        .options(selectinload(Incident.reporter))
        .order_by(Incident.id.desc())
        .offset(offset)
        .limit(limit)
    )
    incidents = q.scalars().all()

    counts_q = await db.execute(
        select(Incident.kind, func.count(Incident.id))
        .where(Incident.status == "active")
        .group_by(Incident.kind)
    )
    counts = {k: n for k, n in counts_q.all()}

    start_idx = (page - 1) * limit + 1 if total > 0 else 0
    end_idx = min(page * limit, total)
    page_range = list(range(max(1, page - 3), min(total_pages, page + 3) + 1))

    return templates.TemplateResponse(
        request,
        "incidents.html",
        {
            "request": request,
            "active_page": "incidents",
            "incidents": incidents,
            "counts": counts,
            "page": page,
            "total_pages": total_pages,
            "total_incidents": total,
            "start_idx": start_idx,
            "end_idx": end_idx,
            "page_range": page_range,
        },
    )



@router.post("/incidents/{incident_id}/dismiss")
async def admin_incidents_dismiss(
    incident_id: int,
    db: AsyncSession = Depends(get_db),
    _: User = Depends(current_admin),
):
    from app.models import Incident
    q = await db.execute(select(Incident).where(Incident.id == incident_id))
    inc = q.scalars().first()
    if not inc:
        raise HTTPException(status_code=404, detail="Incident not found")
    inc.status = "dismissed"
    await db.commit()
    return RedirectResponse(url="/admin/incidents", status_code=303)


# ---------- Website contact-form inbox ----------
@router.get("/inbox", response_class=HTMLResponse)
async def admin_inbox(
    request: Request,
    db: AsyncSession = Depends(get_db),
    _: User = Depends(current_admin),
):
    from app.api.v1.public import ContactMessage

    rows = (
        await db.execute(
            select(ContactMessage).order_by(ContactMessage.id.desc()).limit(500)
        )
    ).scalars().all()
    total = (await db.execute(select(func.count(ContactMessage.id)))).scalar() or 0
    unread = (
        await db.execute(
            select(func.count(ContactMessage.id)).where(
                ContactMessage.is_read == False  # noqa: E712
            )
        )
    ).scalar() or 0
    return templates.TemplateResponse(
        request,
        "inbox.html",
        {
            "request": request,
            "active_page": "inbox",
            "messages": rows,
            "total": total,
            "unread": unread,
            "read": total - unread,
        },
    )


@router.post("/inbox/{msg_id}/read")
async def admin_inbox_toggle_read(
    msg_id: int,
    db: AsyncSession = Depends(get_db),
    _: User = Depends(current_admin),
):
    from app.api.v1.public import ContactMessage

    m = (
        await db.execute(select(ContactMessage).where(ContactMessage.id == msg_id))
    ).scalars().first()
    if not m:
        raise HTTPException(status_code=404, detail="Message not found")
    m.is_read = not bool(m.is_read)
    await db.commit()
    return RedirectResponse(url="/admin/inbox", status_code=303)


@router.post("/inbox/{msg_id}/delete")
async def admin_inbox_delete(
    msg_id: int,
    db: AsyncSession = Depends(get_db),
    _: User = Depends(require_superadmin_or_admin),
):
    from app.api.v1.public import ContactMessage

    m = (
        await db.execute(select(ContactMessage).where(ContactMessage.id == msg_id))
    ).scalars().first()
    if not m:
        raise HTTPException(status_code=404, detail="Message not found")
    await db.delete(m)
    await db.commit()
    return RedirectResponse(url="/admin/inbox", status_code=303)


# ---------- Corporate demo requests ----------
@router.get("/demo-requests", response_class=HTMLResponse)
async def admin_demo_requests(
    request: Request,
    db: AsyncSession = Depends(get_db),
    _: User = Depends(current_admin),
):
    from app.api.v1.public import DemoRequest

    rows = (
        await db.execute(
            select(DemoRequest).order_by(DemoRequest.id.desc()).limit(500)
        )
    ).scalars().all()
    total = (await db.execute(select(func.count(DemoRequest.id)))).scalar() or 0
    unread = (
        await db.execute(
            select(func.count(DemoRequest.id)).where(
                DemoRequest.is_read == False
            )
        )
    ).scalar() or 0
    return templates.TemplateResponse(
        request,
        "demo_requests.html",
        {
            "request": request,
            "active_page": "demo_requests",
            "requests": rows,
            "total": total,
            "unread": unread,
            "read": total - unread,
        },
    )


@router.post("/demo-requests/{req_id}/read")
async def admin_demo_request_toggle_read(
    req_id: int,
    db: AsyncSession = Depends(get_db),
    _: User = Depends(current_admin),
):
    from app.api.v1.public import DemoRequest

    r = (
        await db.execute(select(DemoRequest).where(DemoRequest.id == req_id))
    ).scalars().first()
    if not r:
        raise HTTPException(status_code=404, detail="Request not found")
    r.is_read = not bool(r.is_read)
    await db.commit()
    return RedirectResponse(url="/admin/demo-requests", status_code=303)


@router.post("/demo-requests/{req_id}/delete")
async def admin_demo_request_delete(
    req_id: int,
    db: AsyncSession = Depends(get_db),
    _: User = Depends(require_superadmin_or_admin),
):
    from app.api.v1.public import DemoRequest

    r = (
        await db.execute(select(DemoRequest).where(DemoRequest.id == req_id))
    ).scalars().first()
    if not r:
        raise HTTPException(status_code=404, detail="Request not found")
    await db.delete(r)
    await db.commit()
    return RedirectResponse(url="/admin/demo-requests", status_code=303)


# ---------- Partner applications ----------
@router.get("/partner-applications", response_class=HTMLResponse)
async def admin_partner_applications(
    request: Request,
    db: AsyncSession = Depends(get_db),
    _: User = Depends(current_admin),
):
    from app.api.v1.public import PartnerApplication

    rows = (
        await db.execute(
            select(PartnerApplication).order_by(PartnerApplication.id.desc()).limit(500)
        )
    ).scalars().all()
    total = (await db.execute(select(func.count(PartnerApplication.id)))).scalar() or 0
    unread = (
        await db.execute(
            select(func.count(PartnerApplication.id)).where(
                PartnerApplication.is_read == False
            )
        )
    ).scalar() or 0
    return templates.TemplateResponse(
        request,
        "partner_applications.html",
        {
            "request": request,
            "active_page": "partner_applications",
            "requests": rows,
            "total": total,
            "unread": unread,
            "read": total - unread,
        },
    )


@router.post("/partner-applications/{req_id}/read")
async def admin_partner_application_toggle_read(
    req_id: int,
    db: AsyncSession = Depends(get_db),
    _: User = Depends(current_admin),
):
    from app.api.v1.public import PartnerApplication

    r = (
        await db.execute(select(PartnerApplication).where(PartnerApplication.id == req_id))
    ).scalars().first()
    if not r:
        raise HTTPException(status_code=404, detail="Application not found")
    r.is_read = not bool(r.is_read)
    await db.commit()
    return RedirectResponse(url="/admin/partner-applications", status_code=303)


@router.post("/partner-applications/{req_id}/delete")
async def admin_partner_application_delete(
    req_id: int,
    db: AsyncSession = Depends(get_db),
    _: User = Depends(require_superadmin_or_admin),
):
    from app.api.v1.public import PartnerApplication

    r = (
        await db.execute(select(PartnerApplication).where(PartnerApplication.id == req_id))
    ).scalars().first()
    if not r:
        raise HTTPException(status_code=404, detail="Application not found")
    await db.delete(r)
    await db.commit()
    return RedirectResponse(url="/admin/partner-applications", status_code=303)


# ---------- Live notification feed for the top-bar bell ----------
@router.get("/notif-feed")
async def admin_notif_feed(
    db: AsyncSession = Depends(get_db),
    _: User = Depends(current_admin),
):
    """Real-time admin alerts for the bell popup. Read-only aggregate over
    existing tables — adds nothing to and changes nothing in the rest of the app."""
    from app.api.v1.public import ContactMessage, DemoRequest, PartnerApplication
    from app.models import Complaint

    def plural(n, word):
        return f"{n} {word}" + ("s" if n != 1 else "")

    items = []

    unread_msgs = (
        await db.execute(
            select(func.count(ContactMessage.id)).where(
                ContactMessage.is_read == False  # noqa: E712
            )
        )
    ).scalar() or 0
    if unread_msgs:
        items.append({
            "title": plural(unread_msgs, "new website message"),
            "subtitle": "From the contact form",
            "icon": "fa-inbox", "url": "/admin/inbox", "count": unread_msgs,
        })

    unread_demos = (
        await db.execute(
            select(func.count(DemoRequest.id)).where(
                DemoRequest.is_read == False
            )
        )
    ).scalar() or 0
    if unread_demos:
        items.append({
            "title": plural(unread_demos, "corporate demo request"),
            "subtitle": "From business page",
            "icon": "fa-laptop-code", "url": "/admin/demo-requests", "count": unread_demos,
        })

    unread_partners = (
        await db.execute(
            select(func.count(PartnerApplication.id)).where(
                PartnerApplication.is_read == False
            )
        )
    ).scalar() or 0
    if unread_partners:
        items.append({
            "title": plural(unread_partners, "partner application"),
            "subtitle": "From partner page",
            "icon": "fa-handshake", "url": "/admin/partner-applications", "count": unread_partners,
        })


    pending_drivers = (
        await db.execute(
            select(func.count(Driver.id)).where(Driver.status == DriverStatus.PENDING)
        )
    ).scalar() or 0
    if pending_drivers:
        items.append({
            "title": plural(pending_drivers, "driver approval") + " pending",
            "subtitle": "Review & approve drivers",
            "icon": "fa-user-clock", "url": "/admin/drivers", "count": pending_drivers,
        })

    open_tickets = (
        await db.execute(
            select(func.count(Complaint.id)).where(Complaint.status == "open")
        )
    ).scalar() or 0
    if open_tickets:
        items.append({
            "title": plural(open_tickets, "open support ticket"),
            "subtitle": "Needs a response",
            "icon": "fa-life-ring", "url": "/admin/support", "count": open_tickets,
        })

    items.sort(key=lambda x: x["count"], reverse=True)
    return {"total": sum(i["count"] for i in items), "items": items}


# ---------- BRD: Driver document verification ----------
@router.post("/drivers/{driver_id}/documents/{doc_id}/verify")
async def admin_driver_doc_verify(
    driver_id: int,
    doc_id: int,
    request: Request,
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(current_admin),
):
    from app.models import DriverDocument
    q = await db.execute(
        select(DriverDocument).where(
            DriverDocument.id == doc_id, DriverDocument.driver_id == driver_id
        )
    )
    doc = q.scalars().first()
    if not doc:
        raise HTTPException(status_code=404, detail="Document not found")
    doc.is_verified = True
    doc.verified_by = admin.id
    doc.verified_at = datetime.now(timezone.utc)
    await db.commit()
    ret = request.query_params.get("return_to", "").strip()
    redirect_url = f"/admin/drivers/{driver_id}/edit"
    if ret and ret.startswith("/admin/") and not ret.startswith(f"/admin/drivers/{driver_id}/edit"):
        redirect_url += f"?return_to={urllib.parse.quote(ret)}"
    return RedirectResponse(url=redirect_url, status_code=303)


@router.post("/drivers/{driver_id}/documents/{doc_id}/reject")
async def admin_driver_doc_reject(
    driver_id: int,
    doc_id: int,
    request: Request,
    db: AsyncSession = Depends(get_db),
    _: User = Depends(current_admin),
):
    from app.models import DriverDocument
    q = await db.execute(
        select(DriverDocument).where(
            DriverDocument.id == doc_id, DriverDocument.driver_id == driver_id
        )
    )
    doc = q.scalars().first()
    if not doc:
        raise HTTPException(status_code=404, detail="Document not found")
    doc.is_verified = False
    doc.verified_by = None
    doc.verified_at = None
    await db.commit()
    ret = request.query_params.get("return_to", "").strip()
    redirect_url = f"/admin/drivers/{driver_id}/edit"
    if ret and ret.startswith("/admin/") and not ret.startswith(f"/admin/drivers/{driver_id}/edit"):
        redirect_url += f"?return_to={urllib.parse.quote(ret)}"
    return RedirectResponse(url=redirect_url, status_code=303)


# ---------- Driver Multi-Vehicle verification ----------
@router.post("/drivers/{driver_id}/vehicles/{vehicle_id}/approve")
async def admin_driver_vehicle_approve(
    driver_id: int,
    vehicle_id: int,
    request: Request,
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(current_admin),
):
    q = await db.execute(
        select(DriverVehicle).where(
            DriverVehicle.id == vehicle_id, DriverVehicle.driver_id == driver_id
        )
    )
    v = q.scalars().first()
    if not v:
        raise HTTPException(status_code=404, detail="Vehicle not found")
    v.is_approved = True
    v.rejection_reason = None
    v.approved_at = datetime.now(timezone.utc)

    dq = await db.execute(select(Driver).where(Driver.id == driver_id))
    d = dq.scalars().first()
    if d and not d.vehicle_number:
        v.is_active = True
        d.vehicle_type = v.vehicle_type
        d.vehicle_number = v.vehicle_number
        d.vehicle_model = v.vehicle_model
        d.vehicle_color = v.vehicle_color

    await db.commit()
    ret = request.query_params.get("return_to", "").strip()
    redirect_url = f"/admin/drivers/{driver_id}/edit"
    if ret and ret.startswith("/admin/") and not ret.startswith(f"/admin/drivers/{driver_id}/edit"):
        redirect_url += f"?return_to={urllib.parse.quote(ret)}"
    return RedirectResponse(url=redirect_url, status_code=303)


@router.post("/drivers/{driver_id}/vehicles/new")
async def admin_driver_vehicle_add(
    driver_id: int,
    request: Request,
    vehicle_type: str = Form(...),
    vehicle_number: str = Form(...),
    vehicle_model: str = Form(""),
    vehicle_color: str = Form(""),
    vehicle_year: str = Form(""),
    auto_approve: bool = Form(True),
    db: AsyncSession = Depends(get_db),
    _: User = Depends(current_admin),
):
    v_num = vehicle_number.strip().upper()
    vt = vehicle_type.strip().lower()

    dq = await db.execute(select(Driver).where(Driver.id == driver_id))
    d = dq.scalars().first()
    if not d:
        raise HTTPException(status_code=404, detail="Driver not found")

    ret = request.query_params.get("return_to", "").strip()
    ret_param = f"&return_to={urllib.parse.quote(ret)}" if (ret and ret.startswith("/admin/") and not ret.startswith(f"/admin/drivers/{driver_id}/edit")) else ""

    import re
    norm_v_num = re.sub(r'[^A-Z0-9]', '', v_num)

    all_veh = list((await db.execute(select(DriverVehicle).where(DriverVehicle.driver_id == driver_id))).scalars().all())

    # Check if driver already has this plate (case/space-insensitive)
    if any(re.sub(r'[^A-Z0-9]', '', (v.vehicle_number or '').upper()) == norm_v_num for v in all_veh):
        return RedirectResponse(
            url=f"/admin/drivers/{driver_id}/edit?error=This+vehicle+plate+is+already+registered+for+this+driver{ret_param}",
            status_code=303,
        )

    # Plate collision check across other drivers
    other_vehs = (await db.execute(
        select(DriverVehicle).where(DriverVehicle.driver_id != driver_id)
    )).scalars().all()
    if any(re.sub(r'[^A-Z0-9]', '', (ov.vehicle_number or '').upper()) == norm_v_num for ov in other_vehs):
        return RedirectResponse(
            url=f"/admin/drivers/{driver_id}/edit?error=Vehicle+plate+already+registered+to+another+driver{ret_param}",
            status_code=303,
        )

    yr = int(vehicle_year.strip()) if (vehicle_year and vehicle_year.strip().isdigit()) else None

    # Check if this is the first vehicle
    is_first = len(all_veh) == 0

    new_veh = DriverVehicle(
        driver_id=driver_id,
        vehicle_type=vt,
        vehicle_number=v_num,
        vehicle_model=vehicle_model.strip() if vehicle_model else None,
        vehicle_color=vehicle_color.strip() if vehicle_color else None,
        vehicle_year=yr,
        is_approved=auto_approve,
        is_active=is_first,
        approved_at=datetime.now(timezone.utc) if auto_approve else None,
    )
    db.add(new_veh)

    if is_first or not d.vehicle_number:
        d.vehicle_type = vt
        d.vehicle_number = v_num
        d.vehicle_model = vehicle_model.strip() if vehicle_model else None
        d.vehicle_color = vehicle_color.strip() if vehicle_color else None
        d.vehicle_year = yr

    await db.commit()
    redirect_url = f"/admin/drivers/{driver_id}/edit"
    if ret and ret.startswith("/admin/") and not ret.startswith(f"/admin/drivers/{driver_id}/edit"):
        redirect_url += f"?return_to={urllib.parse.quote(ret)}"
    return RedirectResponse(url=redirect_url, status_code=303)


@router.post("/drivers/{driver_id}/vehicles/{vehicle_id}/reject")
async def admin_driver_vehicle_reject(
    driver_id: int,
    vehicle_id: int,
    request: Request,
    reason: str = Form(""),
    db: AsyncSession = Depends(get_db),
    _: User = Depends(current_admin),
):
    q = await db.execute(
        select(DriverVehicle).where(
            DriverVehicle.id == vehicle_id, DriverVehicle.driver_id == driver_id
        )
    )
    v = q.scalars().first()
    if not v:
        raise HTTPException(status_code=404, detail="Vehicle not found")
    v.is_approved = False
    v.is_active = False
    v.rejection_reason = reason.strip() if reason else "Rejected by admin"
    v.approved_at = None
    await db.commit()
    ret = request.query_params.get("return_to", "").strip()
    redirect_url = f"/admin/drivers/{driver_id}/edit"
    if ret and ret.startswith("/admin/") and not ret.startswith(f"/admin/drivers/{driver_id}/edit"):
        redirect_url += f"?return_to={urllib.parse.quote(ret)}"
    return RedirectResponse(url=redirect_url, status_code=303)


# ---------- BRD: CD-17 — Emergency alerts ----------
@router.get("/emergencies", response_class=HTMLResponse)
async def admin_emergencies(
    request: Request,
    page: int = 1,
    db: AsyncSession = Depends(get_db),
    _: User = Depends(current_admin),
):
    from app.models import EmergencyAlert

    limit = 50
    offset = (page - 1) * limit

    total = (await db.execute(select(func.count(EmergencyAlert.id)))).scalar() or 0
    total_pages = (total + limit - 1) // limit

    q = await db.execute(
        select(EmergencyAlert)
        .options(selectinload(EmergencyAlert.user))
        .order_by(EmergencyAlert.id.desc())
        .offset(offset)
        .limit(limit)
    )
    alerts = q.scalars().all()

    # Tallies for the header cards
    counts_q = await db.execute(
        select(EmergencyAlert.status, func.count(EmergencyAlert.id))
        .group_by(EmergencyAlert.status)
    )
    counts = {s: n for s, n in counts_q.all()}

    start_idx = (page - 1) * limit + 1 if total > 0 else 0
    end_idx = min(page * limit, total)
    page_range = list(range(max(1, page - 3), min(total_pages, page + 3) + 1))

    return templates.TemplateResponse(
        request,
        "emergencies.html",
        {
            "request": request,
            "active_page": "emergencies",
            "alerts": alerts,
            "counts": counts,
            "page": page,
            "total_pages": total_pages,
            "total_emergencies": total,
            "start_idx": start_idx,
            "end_idx": end_idx,
            "page_range": page_range,
            "open_count": counts.get("open", 0),
            "acknowledged_count": counts.get("acknowledged", 0),
            "resolved_count": counts.get("resolved", 0) + counts.get("dismissed", 0),
            "total_count": total,
        },
    )


@router.post("/emergencies/{alert_id}/{action}")
async def admin_emergencies_action(
    alert_id: int,
    action: str,
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(current_admin),
):
    from app.models import EmergencyAlert
    if action not in ("acknowledge", "resolve", "dismiss"):
        raise HTTPException(status_code=400, detail="Unknown action")
    q = await db.execute(select(EmergencyAlert).where(EmergencyAlert.id == alert_id))
    a = q.scalars().first()
    if not a:
        raise HTTPException(status_code=404, detail="Alert not found")
    now = datetime.now(timezone.utc)
    if action == "acknowledge":
        a.status = "acknowledged"
        a.acknowledged_by = admin.id
        a.acknowledged_at = now
    elif action == "resolve":
        a.status = "resolved"
        a.resolved_at = now
    else:
        a.status = "dismissed"
        a.resolved_at = now
    await db.commit()
    return RedirectResponse(url="/admin/emergencies", status_code=303)


@router.get("/support", response_class=HTMLResponse)
async def admin_support(
    request: Request,
    q: str = "",
    status: str = "",
    db: AsyncSession = Depends(get_db),
    _: User = Depends(current_admin),
):
    from app.models import Complaint, ComplaintMessage

    base = (
        select(Complaint)
        .options(
            selectinload(Complaint.user),
            selectinload(Complaint.messages).selectinload(ComplaintMessage.sender),
        )
    )
    if status in SUPPORT_STATUSES:
        if status == "open":
            base = base.where(Complaint.status.in_(["open", "pending", None]))
        else:
            base = base.where(Complaint.status == status)
    if q:
        like = f"%{q}%"
        base = base.where(
            (Complaint.subject.ilike(like))
            | (User.full_name.ilike(like))
            | (User.phone_number.ilike(like))
        ).join(User, User.id == Complaint.user_id)

    base = base.order_by(Complaint.id.desc()).limit(200)
    result = await db.execute(base)
    tickets = result.scalars().all()

    # Pre-serialize for the template — Jinja can't do list comps inside dict literals.
    tickets_payload = []
    for t in tickets:
        tickets_payload.append({
            "id": t.id,
            "booking_id": t.booking_id,
            "attachment_url": t.attachment_url or "",
            "subject": t.subject or "",
            "category": t.category or "",
            "description": t.description or "",
            "status": _normalize_status(t.status),
            "user_name": (t.user.full_name if t.user else "") or "",
            "user_phone": (t.user.phone_number if t.user else "") or "",
            "created_at": format_colombo_dt(t.created_at) if t.created_at else "",
            "messages": [
                {
                    "id": m.id,
                    "sender_role": m.sender_role,
                    "sender_name": (m.sender.full_name if m.sender else "") or "",
                    "body": m.body,
                    "created_at": format_colombo_dt(m.created_at) if m.created_at else "",
                }
                for m in (t.messages or [])
            ],
        })

    # Unfiltered counts for the stat cards
    counts_q = await db.execute(
        select(Complaint.status, func.count(Complaint.id)).group_by(Complaint.status)
    )
    raw_counts: dict[str, int] = {}
    for raw, n in counts_q.all():
        raw_counts[_normalize_status(raw)] = raw_counts.get(_normalize_status(raw), 0) + n
    total = sum(raw_counts.values())

    return templates.TemplateResponse(
        request,
        "support.html",
        {
            "request": request,
            "active_page": "support",
            "tickets": tickets,
            "tickets_payload": tickets_payload,
            "normalize_status": _normalize_status,
            "total": total,
            "open_count": raw_counts.get("open", 0),
            "in_progress_count": raw_counts.get("in_progress", 0),
            "resolved_count": raw_counts.get("resolved", 0),
            "closed_count": raw_counts.get("closed", 0),
            "filter_q": q,
            "filter_status": status,
            "statuses": SUPPORT_STATUSES,
        },
    )


@router.get("/support/{ticket_id}/messages")
async def admin_support_messages(
    ticket_id: int,
    db: AsyncSession = Depends(get_db),
    _: User = Depends(current_admin),
):
    """Read-only JSON feed of a ticket's messages, for live polling in the UI."""
    from app.models import Complaint, ComplaintMessage

    res = await db.execute(
        select(Complaint)
        .options(selectinload(Complaint.messages).selectinload(ComplaintMessage.sender))
        .where(Complaint.id == ticket_id)
    )
    t = res.scalars().first()
    if not t:
        raise HTTPException(status_code=404, detail="Ticket not found")
    return {
        "status": _normalize_status(t.status),
        "messages": [
            {
                "id": m.id,
                "sender_role": m.sender_role,
                "sender_name": (m.sender.full_name if m.sender else "") or "",
                "body": m.body,
                "created_at": format_colombo_dt(m.created_at) if m.created_at else "",
            }
            for m in (t.messages or [])
        ],
    }


@router.post("/support/{ticket_id}/status")
async def admin_support_set_status(
    ticket_id: int,
    status: str = Form(...),
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(current_admin),
):
    from app.models import Complaint
    from app.services.ws_manager import manager

    if status not in SUPPORT_STATUSES:
        raise HTTPException(status_code=400, detail="Invalid status")
    res = await db.execute(select(Complaint).where(Complaint.id == ticket_id))
    t = res.scalars().first()
    if not t:
        raise HTTPException(status_code=404, detail="Ticket not found")
    t.status = status
    if status == "resolved" and not t.resolved_at:
        t.resolved_at = datetime.now(timezone.utc)
    if status != "resolved":
        # Re-opening clears the resolved timestamp so the metric stays honest
        t.resolved_at = None
    await db.commit()
    # Push to the ticket owner so their app can refresh the badge
    if t.user_id:
        await manager.send(t.user_id, "support_ticket_update", {
            "ticket_id": t.id,
            "status": t.status,
        })
    return RedirectResponse(url="/admin/support", status_code=303)


@router.post("/support/{ticket_id}/reply")
async def admin_support_reply(
    ticket_id: int,
    request: Request,
    body: str = Form(...),
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(current_admin),
):
    from app.models import Complaint, ComplaintMessage
    from app.services.ws_manager import manager

    text = body.strip()
    if not text:
        raise HTTPException(status_code=400, detail="Reply body is required")
    res = await db.execute(select(Complaint).where(Complaint.id == ticket_id))
    t = res.scalars().first()
    if not t:
        raise HTTPException(status_code=404, detail="Ticket not found")

    msg = ComplaintMessage(
        complaint_id=t.id,
        sender_user_id=admin.id,
        sender_role="admin",
        body=text,
    )
    db.add(msg)
    # Admin replying nudges the ticket out of "open" if it was sitting idle
    if t.status in (None, "", "pending", "open"):
        t.status = "in_progress"
    await db.commit()
    await db.refresh(msg)

    payload = {
        "ticket_id": t.id,
        "message_id": msg.id,
        "sender_role": "admin",
        "body": msg.body,
        "created_at": msg.created_at.isoformat() if msg.created_at else None,
    }
    if t.user_id:
        await manager.send(t.user_id, "support_message", payload)
    # Broadcast to any admin viewing the support panel (instant multi-admin sync).
    try:
        await manager.publish("admin_live", "support_message", payload)
    except Exception:
        pass

    # Return JSON when the request came from the modal's fetch() so we avoid
    # an unnecessary redirect → full-page HTML roundtrip.
    accept = request.headers.get("accept", "")
    if "application/json" in accept:
        from fastapi.responses import JSONResponse
        return JSONResponse({"ok": True, "message_id": msg.id, "created_at": payload["created_at"]})
    return RedirectResponse(url="/admin/support", status_code=303)


# ---------------------------------------------------------------------------
# Finance pages — admin-only deep dive into platform revenue + entity payouts.
# Aggregation logic lives in services/finance_service.py; routes here are
# thin shims that fetch and template-render.
# ---------------------------------------------------------------------------

from app.services import finance_service as fin  # noqa: E402


@router.get("/finance", response_class=HTMLResponse)
async def admin_finance(
    request: Request,
    db: AsyncSession = Depends(get_db),
    _: User = Depends(current_admin),
):
    data = await fin.overview(db)
    return templates.TemplateResponse(
        request, "finance.html",
        {"request": request, "active_page": "finance", "fin": data},
    )


@router.get("/withdrawals", response_class=HTMLResponse)
async def admin_withdrawals(
    request: Request,
    page: int = 1,
    search: Optional[str] = None,
    q: Optional[str] = None,
    filter: Optional[str] = "all",
    db: AsyncSession = Depends(get_db),
    _: User = Depends(current_admin),
):
    search_term = (search or q or "").strip()
    filter_type = (filter or "all").strip().lower()
    data = await fin.get_withdrawals_data(db, page=page, page_size=20, search=search_term, filter_type=filter_type)
    page_range = data.get("page_range") or []
    if len(page_range) > 7:
        tot_p = data.get("total_pages", 1)
        cur_p = data.get("page", 1)
        sp = max(1, cur_p - 2)
        ep = min(tot_p, cur_p + 2)
        if cur_p <= 2:
            ep = min(tot_p, 5)
        if cur_p >= tot_p - 1:
            sp = max(1, tot_p - 4)
        page_range = list(range(sp, ep + 1))
    return templates.TemplateResponse(
        request, "withdrawals.html",
        {
            "request": request,
            "active_page": "withdrawals",
            "total_pending": data["total_pending"],
            "rows": data["rows"],
            "history": data["history"],
            "payouts_history": data.get("payouts_history", data["history"]),
            "driver_paid_history": data.get("driver_paid_history", []),
            "total_pages": data["total_pages"],
            "start_idx": data["start_idx"],
            "end_idx": data["end_idx"],
            "total_drivers": data["total_drivers"],
            "page": data["page"],
            "page_range": page_range,
            "search": search_term,
            "current_filter": filter_type,
            "filter_counts": data.get("filter_counts", {"all": 0, "pending": 0, "settlement": 0}),
        },
    )


@router.post("/withdrawals/{driver_id}/pay")
async def admin_withdrawals_pay(
    driver_id: int,
    amount: float = Form(...),
    payment_method: str = Form("Direct Bank Transfer"),
    reference_id: str = Form(""),
    note: str = Form(""),
    db: AsyncSession = Depends(get_db),
    _: User = Depends(current_admin),
):
    from decimal import Decimal
    await fin.execute_driver_payout(
        db,
        driver_id,
        Decimal(str(amount)),
        payment_method=payment_method,
        reference_id=reference_id,
        note=note,
    )
    return RedirectResponse(url="/admin/withdrawals", status_code=303)


@router.get("/withdrawals/export")
async def admin_withdrawals_export(
    format: str = "xlsx",
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
    search: Optional[str] = None,
    driver_id: Optional[int] = None,
    kind: Optional[str] = None,
    db: AsyncSession = Depends(get_db),
    _: User = Depends(current_admin),
):
    import io
    import csv
    from decimal import Decimal
    from datetime import datetime, time, timezone
    from fastapi.responses import Response
    from sqlalchemy import and_, or_
    from sqlalchemy.orm import selectinload
    from app.models import DriverPayout, Driver, User

    is_driver_paid = (kind or "").strip().lower() in ("driver_paid", "commission", "commission_payment")

    if is_driver_paid:
        where_clauses = [
            DriverPayout.kind.in_([fin.COMMISSION_PAYMENT, fin.WALLET_PAYMENT])
        ]
    else:
        where_clauses = [
            or_(
                DriverPayout.kind.is_(None),
                and_(
                    DriverPayout.kind != fin.WALLET_PAYMENT,
                    DriverPayout.kind != fin.COMMISSION_PAYMENT,
                ),
            )
        ]

    if driver_id:
        where_clauses.append(DriverPayout.driver_id == driver_id)

    if start_date and start_date.strip():
        try:
            s_date = datetime.strptime(start_date.strip(), "%Y-%m-%d").date()
            s_dt = datetime.combine(s_date, time.min, tzinfo=COLOMBO_TZ).astimezone(timezone.utc)
            where_clauses.append(DriverPayout.created_at >= s_dt)
        except ValueError:
            pass

    if end_date and end_date.strip():
        try:
            e_date = datetime.strptime(end_date.strip(), "%Y-%m-%d").date()
            e_dt = datetime.combine(e_date, time.max, tzinfo=COLOMBO_TZ).astimezone(timezone.utc)
            where_clauses.append(DriverPayout.created_at <= e_dt)
        except ValueError:
            pass

    if search and search.strip():
        term = f"%{search.strip()}%"
        where_clauses.append(
            or_(
                User.full_name.ilike(term),
                User.phone_number.ilike(term),
                DriverPayout.description.ilike(term),
                Driver.vehicle_number.ilike(term),
            )
        )

    stmt = (
        select(DriverPayout)
        .outerjoin(User, DriverPayout.user_id == User.id)
        .outerjoin(Driver, DriverPayout.driver_id == Driver.id)
        .options(selectinload(DriverPayout.user), selectinload(DriverPayout.driver))
        .where(*where_clauses)
        .order_by(DriverPayout.created_at.desc(), DriverPayout.id.desc())
    )

    q = await db.execute(stmt)
    payouts = q.scalars().all()

    now_colombo = datetime.now(COLOMBO_TZ)
    if is_driver_paid:
        filename_base = f"ziggo-driver-payments-to-ziggo-{now_colombo.strftime('%Y%m%d')}"
    else:
        filename_base = f"ziggo-driver-payouts-{now_colombo.strftime('%Y%m%d')}"

    headers = [
        "Payment ID" if is_driver_paid else "Payout ID",
        "Date & Time",
        "Driver ID",
        "Driver Name",
        "Phone Number",
        "Vehicle Type",
        "Vehicle Plate",
        "Bank Name",
        "Branch",
        "Account Number",
        "Account Holder",
        "Amount (Rs.)",
        "Payment Type" if is_driver_paid else "Payout Type",
        "Method / Reference / Notes",
        "Status",
    ]

    def _csv_cell(val):
        if val is None:
            return ""
        s = str(val).strip()
        if s.startswith(("=", "+", "-", "@", "\t", "\r")):
            return "'" + s
        return s

    if format.lower() == "csv":
        buf = io.StringIO()
        buf.write("\ufeff")
        writer = csv.writer(buf)
        writer.writerow(headers)

        total_amount = Decimal("0")
        for p in payouts:
            driver = p.driver
            user = p.user
            amt = p.amount or Decimal("0")
            total_amount += amt

            if is_driver_paid:
                if p.kind == fin.COMMISSION_PAYMENT:
                    payout_type = "Commission Payment"
                elif p.kind == fin.WALLET_PAYMENT:
                    payout_type = "Bonus Wallet Payment"
                else:
                    payout_type = "Commission Settlement"
            else:
                kind_val = p.kind or "payout"
                if kind_val == "payout":
                    payout_type = "Direct Payout"
                elif kind_val in ("bonus", "incentive_paid"):
                    payout_type = "Incentive / Bonus"
                else:
                    payout_type = kind_val.replace("_", " ").title()

            date_str = format_colombo_dt(p.created_at, "%Y-%m-%d %H:%M:%S")

            writer.writerow([
                p.id,
                date_str,
                p.driver_id,
                _csv_cell((user.full_name if user else "") or f"Driver #{p.driver_id}"),
                _csv_cell(user.phone_number if user else ""),
                _csv_cell(driver.vehicle_type.capitalize() if driver and driver.vehicle_type else ""),
                _csv_cell(driver.vehicle_number if driver and driver.vehicle_number else ""),
                _csv_cell(driver.bank_name if driver and driver.bank_name else ""),
                _csv_cell(driver.branch_name if driver and driver.branch_name else ""),
                _csv_cell(driver.account_number if driver and driver.account_number else ""),
                _csv_cell(driver.account_holder_name if driver and driver.account_holder_name else ""),
                f"{float(amt):.2f}",
                payout_type,
                _csv_cell(p.description or "Direct Settlement"),
                "Settled",
            ])

        writer.writerow(["", "", "", "", "", "", "", "", "", "", "Total Amount:", f"{float(total_amount):.2f}", "", "", ""])

        return Response(
            content=buf.getvalue().encode("utf-8"),
            media_type="text/csv; charset=utf-8",
            headers={"Content-Disposition": f'attachment; filename="{filename_base}.csv"'},
        )

    # XLSX format (default)
    import openpyxl
    from openpyxl.styles import Font, PatternFill, Alignment, Border, Side
    from openpyxl.utils import get_column_letter

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Driver Payments to Ziggo" if is_driver_paid else "Driver Payouts"
    ws.append(headers)

    header_fill = PatternFill(start_color="1E40AF", end_color="1E40AF", fill_type="solid")
    header_font = Font(name="Calibri", size=11, bold=True, color="FFFFFF")
    thin_border = Border(
        left=Side(style="thin", color="CBD5E1"),
        right=Side(style="thin", color="CBD5E1"),
        top=Side(style="thin", color="CBD5E1"),
        bottom=Side(style="thin", color="CBD5E1"),
    )

    for col_idx, cell in enumerate(ws[1], 1):
        cell.fill = header_fill
        cell.font = header_font
        cell.border = thin_border
        cell.alignment = Alignment(horizontal="center" if col_idx in (1, 3, 15) else "right" if col_idx == 12 else "left", vertical="center")
    ws.row_dimensions[1].height = 28

    total_amount = Decimal("0")
    row_idx = 2
    for p in payouts:
        driver = p.driver
        user = p.user
        amount_val = float(p.amount or 0)
        total_amount += (p.amount or Decimal("0"))

        if is_driver_paid:
            if p.kind == fin.COMMISSION_PAYMENT:
                payout_type = "Commission Payment"
            elif p.kind == fin.WALLET_PAYMENT:
                payout_type = "Bonus Wallet Payment"
            else:
                payout_type = "Commission Settlement"
        else:
            kind_val = p.kind or "payout"
            if kind_val == "payout":
                payout_type = "Direct Payout"
            elif kind_val in ("bonus", "incentive_paid"):
                payout_type = "Incentive / Bonus"
            else:
                payout_type = kind_val.replace("_", " ").title()

        date_str = format_colombo_dt(p.created_at, "%Y-%m-%d %H:%M:%S")

        row_data = [
            p.id,
            date_str,
            p.driver_id,
            str((user.full_name if user else "") or f"Driver #{p.driver_id}"),
            str(user.phone_number if user else ""),
            str(driver.vehicle_type.capitalize() if driver and driver.vehicle_type else ""),
            str(driver.vehicle_number if driver and driver.vehicle_number else ""),
            str(driver.bank_name if driver and driver.bank_name else ""),
            str(driver.branch_name if driver and driver.branch_name else ""),
            str(driver.account_number if driver and driver.account_number else ""),
            str(driver.account_holder_name if driver and driver.account_holder_name else ""),
            amount_val,
            payout_type,
            str(p.description or "Direct Settlement"),
            "Settled",
        ]
        ws.append(row_data)

        row_fill = PatternFill(start_color="F8FAFC", end_color="F8FAFC", fill_type="solid") if row_idx % 2 == 0 else PatternFill(fill_type=None)
        for col_idx, cell in enumerate(ws[row_idx], 1):
            if row_idx % 2 == 0:
                cell.fill = row_fill
            cell.font = Font(name="Calibri", size=10)
            cell.border = thin_border
            if col_idx in (1, 3, 15):
                cell.alignment = Alignment(horizontal="center", vertical="center")
            elif col_idx == 12:
                cell.alignment = Alignment(horizontal="right", vertical="center")
                cell.number_format = "#,##0.00"
                cell.font = Font(name="Calibri", size=10, bold=True, color="047857")
            elif col_idx in (5, 7, 10):
                cell.alignment = Alignment(horizontal="left", vertical="center")
                cell.number_format = "@"
            else:
                cell.alignment = Alignment(horizontal="left", vertical="center")
        ws.row_dimensions[row_idx].height = 22
        row_idx += 1

    total_row = [""] * len(headers)
    total_row[10] = "Total Amount:"
    total_row[11] = float(total_amount)
    ws.append(total_row)

    total_fill = PatternFill(start_color="EFF6FF", end_color="EFF6FF", fill_type="solid")
    double_bottom_border = Border(
        top=Side(style="thin", color="1E40AF"),
        bottom=Side(style="double", color="1E40AF"),
        left=Side(style="thin", color="CBD5E1"),
        right=Side(style="thin", color="CBD5E1"),
    )
    for col_idx, cell in enumerate(ws[row_idx], 1):
        cell.fill = total_fill
        cell.font = Font(name="Calibri", size=11, bold=True)
        cell.border = double_bottom_border
        if col_idx == 11:
            cell.alignment = Alignment(horizontal="right", vertical="center")
        elif col_idx == 12:
            cell.alignment = Alignment(horizontal="right", vertical="center")
            cell.number_format = "#,##0.00"
            cell.font = Font(name="Calibri", size=11, bold=True, color="1E40AF")
    ws.row_dimensions[row_idx].height = 26
    ws.freeze_panes = "A2"

    for col in ws.columns:
        max_len = 0
        col_letter = get_column_letter(col[0].column)
        for cell in col:
            if cell.value is not None:
                val_str = str(cell.value)
                if cell.column == 12:
                    val_str = f"Rs. {val_str}"
                max_len = max(max_len, len(val_str))
        ws.column_dimensions[col_letter].width = max(max_len + 3, 12)

    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)

    return Response(
        content=buf.getvalue(),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="{filename_base}.xlsx"'},
    )


@router.get("/withdrawals/pending/export")
async def admin_withdrawals_pending_export(
    format: str = "xlsx",
    search: Optional[str] = None,
    q: Optional[str] = None,
    filter: Optional[str] = "all",
    db: AsyncSession = Depends(get_db),
    _: User = Depends(current_admin),
):
    import io
    import csv
    from decimal import Decimal
    from datetime import datetime
    from fastapi.responses import Response

    search_term = (search or q or "").strip()
    filter_type = (filter or "all").strip().lower()
    data = await fin.get_withdrawals_data(db, page=1, page_size=100000, search=search_term, filter_type=filter_type)
    rows = data.get("rows", [])
    now_colombo = datetime.now(COLOMBO_TZ)
    if filter_type == "settlement":
        filename_base = f"ziggo-settlement-owed-drivers-{now_colombo.strftime('%Y%m%d')}"
    elif filter_type == "pending":
        filename_base = f"ziggo-pending-driver-withdrawals-{now_colombo.strftime('%Y%m%d')}"
    else:
        filename_base = f"ziggo-all-drivers-withdrawals-{now_colombo.strftime('%Y%m%d')}"

    headers = [
        "Driver ID", "Name", "Phone Number", "Vehicle Number", "Vehicle Type",
        "Total Earned (Rs.)", "Total Paid (Rs.)", "Settlement Owed (Rs.)", "Pending Balance (Rs.)",
        "Bank Name", "Branch", "Account Number", "Account Holder"
    ]

    def _csv_cell(val):
        if val is None:
            return ""
        s = str(val).strip()
        if s.startswith(("=", "+", "-", "@", "\t", "\r")):
            return "'" + s
        return s

    if format.lower() == "csv":
        buf = io.StringIO()
        buf.write("\ufeff")
        writer = csv.writer(buf)
        writer.writerow(headers)
        total_pending = Decimal("0")
        for r in rows:
            pending = Decimal(str(r.get("pending", 0)))
            total_pending += pending
            writer.writerow([
                r["driver_id"],
                _csv_cell(r["name"]),
                _csv_cell(r["phone"]),
                _csv_cell(r.get("vehicle_number", "")),
                _csv_cell(r["vehicle_type"].capitalize() if r.get("vehicle_type") else ""),
                f"{float(r.get('earned', 0)):.2f}",
                f"{float(r.get('paid', 0)):.2f}",
                f"{float(r.get('settlement_amount', 0)):.2f}",
                f"{float(pending):.2f}",
                _csv_cell(r.get("bank_name", "")),
                _csv_cell(r.get("branch_name", "")),
                _csv_cell(r.get("account_number", "")),
                _csv_cell(r.get("account_holder_name", "")),
            ])
        writer.writerow(["", "", "", "", "Total Pending:", "", "", "", f"{float(total_pending):.2f}", "", "", "", ""])
        return Response(
            content=buf.getvalue().encode("utf-8"),
            media_type="text/csv; charset=utf-8",
            headers={"Content-Disposition": f'attachment; filename="{filename_base}.csv"'},
        )

    import openpyxl
    from openpyxl.styles import Font, PatternFill, Alignment, Border, Side
    from openpyxl.utils import get_column_letter

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Pending Withdrawals"
    ws.append(headers)

    header_fill = PatternFill(start_color="1E40AF", end_color="1E40AF", fill_type="solid")
    header_font = Font(name="Calibri", size=11, bold=True, color="FFFFFF")
    thin_border = Border(
        left=Side(style="thin", color="CBD5E1"),
        right=Side(style="thin", color="CBD5E1"),
        top=Side(style="thin", color="CBD5E1"),
        bottom=Side(style="thin", color="CBD5E1"),
    )

    for col_idx, cell in enumerate(ws[1], 1):
        cell.fill = header_fill
        cell.font = header_font
        cell.border = thin_border
        cell.alignment = Alignment(horizontal="center" if col_idx == 1 else "right" if col_idx in (6, 7, 8, 9) else "left", vertical="center")
    ws.row_dimensions[1].height = 28

    total_pending = Decimal("0")
    row_idx = 2
    for r in rows:
        pending = Decimal(str(r.get("pending", 0)))
        total_pending += pending

        ws.append([
            r["driver_id"],
            str(r["name"]),
            str(r["phone"]),
            str(r.get("vehicle_number", "")),
            str(r["vehicle_type"].capitalize() if r.get("vehicle_type") else ""),
            float(r.get("earned", 0)),
            float(r.get("paid", 0)),
            float(r.get("settlement_amount", 0)),
            float(pending),
            str(r.get("bank_name", "")),
            str(r.get("branch_name", "")),
            str(r.get("account_number", "")),
            str(r.get("account_holder_name", "")),
        ])

        row_fill = PatternFill(start_color="F8FAFC", end_color="F8FAFC", fill_type="solid") if row_idx % 2 == 0 else PatternFill(fill_type=None)
        for col_idx, cell in enumerate(ws[row_idx], 1):
            if row_idx % 2 == 0:
                cell.fill = row_fill
            cell.font = Font(name="Calibri", size=10)
            cell.border = thin_border
            if col_idx == 1:
                cell.alignment = Alignment(horizontal="center", vertical="center")
            elif col_idx in (6, 7, 8, 9):
                cell.alignment = Alignment(horizontal="right", vertical="center")
                cell.number_format = "#,##0.00"
                if col_idx == 9 and pending > 0:
                    cell.font = Font(name="Calibri", size=10, bold=True, color="D97706")
            elif col_idx in (3, 4, 12):
                cell.alignment = Alignment(horizontal="left", vertical="center")
                cell.number_format = "@"
            else:
                cell.alignment = Alignment(horizontal="left", vertical="center")
        ws.row_dimensions[row_idx].height = 22
        row_idx += 1

    total_row = [""] * len(headers)
    total_row[6] = "Total Pending:"
    total_row[7] = float(total_pending)
    ws.append(total_row)

    total_fill = PatternFill(start_color="FEF3C7", end_color="FEF3C7", fill_type="solid")
    double_bottom_border = Border(
        top=Side(style="thin", color="D97706"),
        bottom=Side(style="double", color="D97706"),
        left=Side(style="thin", color="CBD5E1"),
        right=Side(style="thin", color="CBD5E1"),
    )
    for col_idx, cell in enumerate(ws[row_idx], 1):
        cell.fill = total_fill
        cell.font = Font(name="Calibri", size=11, bold=True)
        cell.border = double_bottom_border
        if col_idx == 7:
            cell.alignment = Alignment(horizontal="right", vertical="center")
        elif col_idx == 8:
            cell.alignment = Alignment(horizontal="right", vertical="center")
            cell.number_format = "#,##0.00"
            cell.font = Font(name="Calibri", size=11, bold=True, color="B45309")
    ws.row_dimensions[row_idx].height = 26
    ws.freeze_panes = "A2"

    for col in ws.columns:
        max_len = 0
        col_letter = get_column_letter(col[0].column)
        for cell in col:
            if cell.value is not None:
                val_str = str(cell.value)
                if cell.column in (5, 6, 7, 8):
                    val_str = f"Rs. {val_str}"
                max_len = max(max_len, len(val_str))
        ws.column_dimensions[col_letter].width = max(max_len + 3, 12)

    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)

    return Response(
        content=buf.getvalue(),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="{filename_base}.xlsx"'},
    )


@router.get("/finance/drivers", response_class=HTMLResponse)
async def admin_finance_drivers(
    request: Request,
    page: int = 1,
    sort: str = "latest_ride",
    q: str = "",
    db: AsyncSession = Depends(get_db),
    _: User = Depends(current_admin),
):
    if sort not in ("latest_ride", "earnings", "total_earnings"):
        sort = "latest_ride"
    rows = await fin.driver_finance_table(db, sort_by=sort)

    # Search filter: name, driver_id, or phone
    search = q.strip().lower()
    if search:
        filtered = []
        for r in rows:
            name_match = search in (r.get("name") or "").lower()
            id_match = search in str(r.get("driver_id") or "")
            phone_match = search in (r.get("phone") or "").lower().replace(" ", "")
            if name_match or id_match or phone_match:
                filtered.append(r)
        rows = filtered

    total = len(rows)

    summary = {
        "total_earnings": sum(float(r.get("total_earnings") or 0) for r in rows),
        "settlement_amount": sum(float(r.get("settlement_amount") or 0) for r in rows),
        "this_month": sum(float(r.get("this_month") or 0) for r in rows),
        "this_week": sum(float(r.get("this_week") or 0) for r in rows),
        "today": sum(float(r.get("today") or 0) for r in rows),
        "total_rides": sum(int(r.get("rides") or 0) for r in rows),
        "total_food": sum(int(r.get("food_deliveries") or 0) for r in rows),
        "total_market": sum(int(r.get("market_deliveries") or 0) for r in rows),
        "online_drivers_count": sum(1 for r in rows if r.get("is_online")),
        "owing_drivers_count": sum(1 for r in rows if (r.get("settlement_amount") or 0) > 0),
        "total_drivers": total,
    }

    limit = 50
    offset = (page - 1) * limit
    total_pages = (total + limit - 1) // limit
    paginated_rows = rows[offset:offset+limit]

    start_idx = (page - 1) * limit + 1 if total > 0 else 0
    end_idx = min(page * limit, total)
    page_range = list(range(max(1, page - 3), min(total_pages, page + 3) + 1))

    return templates.TemplateResponse(
        request, "finance_drivers.html",
        {
            "request": request,
            "active_page": "driver-earnings",
            "rows": paginated_rows,
            "page": page,
            "sort": sort,
            "q": q,
            "summary": summary,
            "total_pages": total_pages,
            "total_drivers": total,
            "start_idx": start_idx,
            "end_idx": end_idx,
            "page_range": page_range,
        },
    )


@router.get("/finance/drivers/export/excel")
async def admin_finance_drivers_export_excel(
    request: Request,
    sort: str = "latest_ride",
    q: str = "",
    db: AsyncSession = Depends(get_db),
    _: User = Depends(current_admin),
):
    """Export driver earnings table as an Excel (.xlsx) file."""
    import io
    import openpyxl
    from openpyxl.styles import Font, PatternFill, Alignment, Border, Side
    from openpyxl.utils import get_column_letter

    if sort not in ("latest_ride", "earnings", "total_earnings"):
        sort = "latest_ride"
    rows = await fin.driver_finance_table(db, sort_by=sort)

    # Apply same search filter
    search = q.strip().lower()
    if search:
        filtered = []
        for r in rows:
            name_match = search in (r.get("name") or "").lower()
            id_match = search in str(r.get("driver_id") or "")
            phone_match = search in (r.get("phone") or "").lower().replace(" ", "")
            if name_match or id_match or phone_match:
                filtered.append(r)
        rows = filtered

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Driver Earnings"

    # Styles
    header_font = Font(name="Calibri", bold=True, color="FFFFFF", size=11)
    header_fill = PatternFill("solid", fgColor="E63946")  # Ziggo brand red
    sub_header_fill = PatternFill("solid", fgColor="F1FAEE")
    center_align = Alignment(horizontal="center", vertical="center", wrap_text=True)
    right_align = Alignment(horizontal="right", vertical="center")
    left_align = Alignment(horizontal="left", vertical="center")
    thin = Side(style="thin", color="DDDDDD")
    thin_border = Border(left=thin, right=thin, top=thin, bottom=thin)

    # Title row
    ws.merge_cells("A1:K1")
    title_cell = ws["A1"]
    title_cell.value = "Driver Earnings & Payouts Report"
    title_cell.font = Font(name="Calibri", bold=True, size=14, color="E63946")
    title_cell.alignment = center_align
    ws.row_dimensions[1].height = 28

    # Subtitle
    ws.merge_cells("A2:K2")
    subtitle = ws["A2"]
    subtitle.value = (
        f"Generated: {datetime.now().strftime('%d %b %Y %I:%M %p')}  |  "
        f"Total Drivers: {len(rows)}"
        + (f"  |  Search: '{q}'" if q else "")
    )
    subtitle.font = Font(name="Calibri", italic=True, size=10, color="888888")
    subtitle.alignment = center_align
    ws.row_dimensions[2].height = 18

    # Header row
    headers = [
        "Driver ID", "Driver Name", "Mobile Number", "Vehicle Type",
        "Status", "Total Earnings (Rs.)", "Settlement Owed (Rs.)",
        "This Month (Rs.)", "This Week (Rs.)", "Today (Rs.)",
        "Rides", "Food Deliveries", "Market Deliveries",
    ]
    for col_idx, header in enumerate(headers, start=1):
        cell = ws.cell(row=3, column=col_idx, value=header)
        cell.font = header_font
        cell.fill = header_fill
        cell.alignment = center_align
        cell.border = thin_border
    ws.row_dimensions[3].height = 22

    # Data rows
    for row_idx, r in enumerate(rows, start=4):
        status_str = "ONLINE" if r.get("is_online") else (r.get("status") or "—").upper()
        row_data = [
            r.get("driver_id"),
            r.get("name") or "—",
            r.get("phone") or "—",
            (r.get("vehicle_type") or "—").capitalize(),
            status_str,
            round(r.get("total_earnings") or 0, 2),
            round(r.get("settlement_amount") or 0, 2),
            round(r.get("this_month") or 0, 2),
            round(r.get("this_week") or 0, 2),
            round(r.get("today") or 0, 2),
            r.get("rides") or 0,
            r.get("food_deliveries") or 0,
            r.get("market_deliveries") or 0,
        ]
        fill = PatternFill("solid", fgColor="FFFFFF") if row_idx % 2 == 0 else PatternFill("solid", fgColor="F8F9FA")
        for col_idx, value in enumerate(row_data, start=1):
            cell = ws.cell(row=row_idx, column=col_idx, value=value)
            cell.border = thin_border
            cell.fill = fill
            if col_idx in (1, 11, 12, 13):
                cell.alignment = center_align
            elif col_idx in (6, 7, 8, 9, 10):
                cell.alignment = right_align
                cell.number_format = '#,##0.00'
            else:
                cell.alignment = left_align
        ws.row_dimensions[row_idx].height = 16

    # Column widths
    col_widths = [10, 24, 18, 14, 10, 20, 20, 16, 16, 14, 8, 16, 16]
    for i, width in enumerate(col_widths, start=1):
        ws.column_dimensions[get_column_letter(i)].width = width

    # Freeze header rows
    ws.freeze_panes = "A4"

    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)

    from datetime import datetime as dt
    fname = f"driver_earnings_{dt.now().strftime('%Y%m%d_%H%M')}.xlsx"
    return StreamingResponse(
        buf,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="{fname}"'},
    )


@router.get("/finance/drivers/{driver_id}", response_class=HTMLResponse)
async def admin_finance_driver_detail(
    driver_id: int,
    request: Request,
    db: AsyncSession = Depends(get_db),
    _: User = Depends(current_admin),
):
    from app.services import driver_wallet_service as wallet

    data = await fin.driver_finance_detail(db, driver_id)
    if data is None:
        raise HTTPException(status_code=404, detail="Driver not found")
    return templates.TemplateResponse(
        request, "finance_driver_detail.html",
        {"request": request, "active_page": "finance", "data": data,
         "wallet": await wallet.driver_wallet(db, driver_id),
         "today": wallet.today_lk().isoformat(), "msg": request.query_params.get("msg", "")},
    )


@router.post("/finance/drivers/{driver_id}/pay_incentive")
async def admin_finance_driver_pay_incentive(
    driver_id: int,
    amount: float = Form(...),
    note: str = Form("Incentive Payment"),
    db: AsyncSession = Depends(get_db),
    _: User = Depends(current_admin),
):
    from decimal import Decimal
    await fin.execute_driver_payout(db, driver_id, Decimal(str(amount)), note, kind=fin.INCENTIVE_PAID)
    return RedirectResponse(url=f"/admin/finance/drivers/{driver_id}", status_code=303)


@router.post("/finance/drivers/{driver_id}/commission_payment")
async def admin_finance_driver_commission_payment(
    driver_id: int,
    amount: float = Form(...),
    payment_method: str = Form("Cash at office"),
    reference_id: str = Form(""),
    note: str = Form(""),
    db: AsyncSession = Depends(get_db),
    _: User = Depends(current_admin),
):
    """The driver paid their commission (e.g. cash at the office)."""
    from decimal import Decimal
    if amount <= 0:
        raise HTTPException(status_code=400, detail="Amount must be greater than zero")
    await fin.record_driver_commission_payment(
        db, driver_id, Decimal(str(amount)),
        payment_method=payment_method, reference_id=reference_id, note=note,
    )
    return RedirectResponse(url=f"/admin/finance/drivers/{driver_id}", status_code=303)


# ---------- Driver bonus wallet ----------
# Bonus money that only pays a driver's commission, automatically, until it
# expires (see app/services/driver_wallet_service.py).

_WALLET_MAX_PER_DRIVER = Decimal("100000")


def _wallet_redirect(back: str, msg: str) -> RedirectResponse:
    if not back.startswith("/admin/"):
        back = "/admin/driver-wallet"
    sep = "&" if "?" in back else "?"
    return RedirectResponse(url=f"{back}{sep}msg={urllib.parse.quote(msg)}", status_code=303)


def _wallet_date(value: str):
    from datetime import date, datetime
    raw = (value or "").strip()
    if not raw:
        return None
    try:
        return date.fromisoformat(raw)
    except ValueError:
        pass
    for fmt in ("%Y-%m-%d", "%d/%m/%Y", "%m/%d/%Y", "%d-%m-%Y", "%m-%d-%Y", "%Y/%m/%d"):
        try:
            return datetime.strptime(raw, fmt).date()
        except ValueError:
            continue
    return None


def _wallet_filter(params):
    """The admin's driver filter from the query string or form. Returns (filter, error)."""
    from app.services.driver_wallet_service import JOB_TYPES, DriverFilter

    errors: list[str] = []

    def number(key: str, label: str):
        raw = (params.get(key) or "").strip()
        if not raw:
            return None
        if not raw.isdigit():
            errors.append(f"{label} must be a whole number.")
            return None
        return int(raw)

    def day(key: str, label: str):
        raw = (params.get(key) or "").strip()
        if not raw:
            return None
        d = _wallet_date(raw)
        if d is None:
            errors.append(f"{label} is not a valid date.")
        return d

    def float_num(key: str, label: str):
        raw = (params.get(key) or "").strip()
        if not raw:
            return None
        try:
            val = float(raw)
            if val < 0:
                errors.append(f"{label} cannot be negative.")
                return None
            return val
        except ValueError:
            errors.append(f"{label} must be a number.")
            return None

    submitted = bool(params.get("f"))
    min_j = number("min_jobs", "At least")
    max_j = number("max_jobs", "At most")
    j_from = day("jobs_from", "Jobs from")
    j_to = day("jobs_to", "Jobs to")
    # If the admin entered a completed jobs date range but left "at least" blank, default to >= 1 job
    if min_j is None and max_j is None and submitted and (j_from or j_to):
        if (params.get("min_jobs") or "").strip() == "":
            min_j = 1

    min_online = float_num("min_online_hours", "Min online hours")
    max_online = float_num("max_online_hours", "Max online hours")
    on_from = day("online_from", "Online date from")
    on_to = day("online_to", "Online date to")

    if hasattr(params, "getlist"):
        types_submitted = params.getlist("job_types")
    else:
        v = params.get("job_types")
        types_submitted = [v] if isinstance(v, str) else (list(v) if v else [])

    f = DriverFilter(
        vehicle_type=(params.get("vehicle_type") or "").strip(),
        search=(params.get("search") or "").strip(),
        new_days=number("new_days", "Days"),
        new_by="joined" if params.get("new_by") == "joined" else "approved",
        driver_from=day("driver_from", "Driver date from"),
        driver_to=day("driver_to", "Driver date to"),
        min_jobs=min_j,
        max_jobs=max_j,
        job_types=tuple(t for t in JOB_TYPES if t in types_submitted) if (submitted and types_submitted) else JOB_TYPES,
        jobs_from=j_from,
        jobs_to=j_to,
        min_online_hours=min_online,
        max_online_hours=max_online,
        online_from=on_from,
        online_to=on_to,
    )
    if f.new_days == 0:
        errors.append("New drivers: enter at least 1 day.")
    if f.driver_from and f.driver_to and f.driver_from > f.driver_to:
        errors.append("Driver date range ends before it starts.")
    if f.min_jobs is not None and f.max_jobs is not None and f.min_jobs > f.max_jobs:
        errors.append("'At least' can't be more than 'at most'.")
    if f.jobs_from and f.jobs_to and f.jobs_from > f.jobs_to:
        errors.append("The job period ends before it starts.")
    if not f.job_types and (f.min_jobs is not None or f.max_jobs is not None):
        errors.append("Tick at least one kind of job to count.")
    if f.online_from and f.online_to and f.online_from > f.online_to:
        errors.append("Online date range ends before it starts.")
    if f.min_online_hours is not None and f.max_online_hours is not None and f.min_online_hours > f.max_online_hours:
        errors.append("Min online hours cannot be more than max online hours.")
    return f, " ".join(errors)


def _wallet_filter_pairs(f) -> list[tuple[str, str]]:
    pairs = [("f", "1")]
    if f.search:
        pairs.append(("search", f.search))
    if f.vehicle_type:
        pairs.append(("vehicle_type", f.vehicle_type))
    if f.new_days is not None:
        pairs.append(("new_days", str(f.new_days)))
    if f.driver_from:
        pairs.append(("driver_from", f.driver_from.isoformat()))
    if f.driver_to:
        pairs.append(("driver_to", f.driver_to.isoformat()))
    if f.new_days is not None or f.driver_from or f.driver_to:
        pairs.append(("new_by", f.new_by))
    if f.min_jobs is not None:
        pairs.append(("min_jobs", str(f.min_jobs)))
    if f.max_jobs is not None:
        pairs.append(("max_jobs", str(f.max_jobs)))
    pairs += [("job_types", t) for t in f.job_types]
    if f.jobs_from:
        pairs.append(("jobs_from", f.jobs_from.isoformat()))
    if f.jobs_to:
        pairs.append(("jobs_to", f.jobs_to.isoformat()))
    if f.min_online_hours is not None:
        pairs.append(("min_online_hours", str(f.min_online_hours)))
    if f.max_online_hours is not None:
        pairs.append(("max_online_hours", str(f.max_online_hours)))
    if f.online_from:
        pairs.append(("online_from", f.online_from.isoformat()))
    if f.online_to:
        pairs.append(("online_to", f.online_to.isoformat()))
    return pairs


@router.get("/driver-wallet", response_class=HTMLResponse)
async def admin_driver_wallet(
    request: Request,
    db: AsyncSession = Depends(get_db),
    _: User = Depends(require_superadmin_or_admin),
):
    from app.services import driver_wallet_service as wallet

    f, error = _wallet_filter(request.query_params)
    overview = await wallet.grants_overview(db)
    for r in overview["rows"]:
        r["audience"] = await wallet.describe_audience(db, r["grant"])
    by_vehicle: dict[str, int] = {}
    for d in await wallet.eligible_drivers(db):
        if d.vehicle_type:
            by_vehicle[d.vehicle_type] = by_vehicle.get(d.vehicle_type, 0) + 1
    matches = [] if error else await wallet.find_drivers(db, f)
    return templates.TemplateResponse(
        request, "driver_wallet.html",
        {"request": request, "active_page": "driver_wallet", "overview": overview,
         "by_vehicle": sorted(by_vehicle.items()), "filter": f, "filter_error": error,
         "filter_pairs": _wallet_filter_pairs(f), "matches": matches,
         "job_types": wallet.JOB_TYPES, "job_names": wallet.JOB_NAMES,
         "today": overview["today"].isoformat(), "msg": request.query_params.get("msg", "")},
    )


@router.get("/driver-wallet/export")
async def admin_driver_wallet_export(
    format: str = "xlsx",
    grant_id: Optional[int] = None,
    db: AsyncSession = Depends(get_db),
    _: User = Depends(require_superadmin_or_admin),
):
    import io
    import csv
    from decimal import Decimal
    from datetime import datetime
    from fastapi.responses import Response
    from sqlalchemy import select
    from sqlalchemy.orm import selectinload
    from app.models import DriverWalletGrant, DriverWalletCredit, Driver, User
    from app.services import driver_wallet_service as wallet

    overview = await wallet.grants_overview(db)
    for r in overview["rows"]:
        r["audience"] = await wallet.describe_audience(db, r["grant"])

    rows = overview["rows"]
    if grant_id:
        rows = [r for r in rows if r["grant"].id == grant_id]

    # Detailed credits
    q_credits = (
        select(DriverWalletCredit)
        .options(
            selectinload(DriverWalletCredit.grant),
            selectinload(DriverWalletCredit.driver).selectinload(Driver.user),
        )
        .order_by(DriverWalletCredit.created_at.desc(), DriverWalletCredit.id.desc())
    )
    if grant_id:
        q_credits = q_credits.where(DriverWalletCredit.grant_id == grant_id)
    credits_res = (await db.execute(q_credits)).scalars().all()

    now_colombo = datetime.now(COLOMBO_TZ)
    filename_base = f"ziggo-bonuses-given-{now_colombo.strftime('%Y%m%d')}"

    def _csv_cell(val):
        if val is None:
            return ""
        s = str(val).strip()
        if s.startswith(("=", "+", "-", "@", "\t", "\r")):
            return "'" + s
        return s

    if format.lower() == "csv":
        buf = io.StringIO()
        buf.write("\ufeff")
        writer = csv.writer(buf)
        headers = [
            "Grant ID",
            "Given Date & Time",
            "Given By",
            "Note",
            "Target Audience",
            "Drivers Count",
            "Active Drivers",
            "Per Driver (Rs.)",
            "Total Bonus Given (Rs.)",
            "Paid Commission (Rs.)",
            "Still in Wallets (Rs.)",
            "Expired / Removed (Rs.)",
            "Expires On",
            "Expiry Details",
            "Status",
        ]
        writer.writerow(headers)

        tot_drivers = 0
        tot_active_drivers = 0
        tot_given = Decimal("0")
        tot_used = Decimal("0")
        tot_available = Decimal("0")
        tot_lost = Decimal("0")

        for r in rows:
            g = r["grant"]
            m = r["totals"]
            date_str = format_colombo_dt(g.created_at, "%Y-%m-%d %H:%M:%S")
            status_str = "Removed" if r["cancelled"] else ("Expired" if r["expired"] else "Active")
            expiry_detail = "Removed" if r["cancelled"] else ("Expired" if r["expired"] else f"{r['days_left'] + 1} day(s) left")

            tot_drivers += (g.drivers_count or 0)
            tot_active_drivers += r.get("active_drivers", 0)
            tot_given += Decimal(str(m["given"]))
            tot_used += Decimal(str(m["used"]))
            tot_available += Decimal(str(m["available"]))
            tot_lost += Decimal(str(m["lost"]))

            writer.writerow([
                g.id,
                date_str,
                _csv_cell(r.get("by") or "Ziggo Admin"),
                _csv_cell(g.note),
                _csv_cell(r.get("audience") or ""),
                g.drivers_count,
                r.get("active_drivers", 0),
                f"{float(g.amount):.2f}",
                f"{float(m['given']):.2f}",
                f"{float(m['used']):.2f}",
                f"{float(m['available']):.2f}",
                f"{float(m['lost']):.2f}",
                g.expires_on.isoformat() if g.expires_on else "",
                expiry_detail,
                status_str,
            ])

        writer.writerow([
            "", "", "", "TOTALS", "",
            tot_drivers, tot_active_drivers, "",
            f"{float(tot_given):.2f}",
            f"{float(tot_used):.2f}",
            f"{float(tot_available):.2f}",
            f"{float(tot_lost):.2f}",
            "", "", ""
        ])

        return Response(
            content=buf.getvalue().encode("utf-8"),
            media_type="text/csv; charset=utf-8",
            headers={"Content-Disposition": f'attachment; filename="{filename_base}.csv"'},
        )

    # XLSX format
    import openpyxl
    from openpyxl.styles import Font, PatternFill, Alignment, Border, Side
    from openpyxl.utils import get_column_letter

    wb = openpyxl.Workbook()

    # Sheet 1: Bonuses Summary
    ws_sum = wb.active
    ws_sum.title = "Bonuses Summary"

    headers_sum = [
        "Grant ID",
        "Given Date & Time",
        "Given By",
        "Note",
        "Target Audience",
        "Drivers Count",
        "Active Drivers",
        "Per Driver (Rs.)",
        "Total Bonus Given (Rs.)",
        "Paid Commission (Rs.)",
        "Still in Wallets (Rs.)",
        "Expired / Removed (Rs.)",
        "Expires On",
        "Expiry Details",
        "Status",
    ]
    ws_sum.append(headers_sum)

    header_fill_purple = PatternFill(start_color="6D28D9", end_color="6D28D9", fill_type="solid")
    header_font = Font(name="Calibri", size=11, bold=True, color="FFFFFF")
    thin_border = Border(
        left=Side(style="thin", color="CBD5E1"),
        right=Side(style="thin", color="CBD5E1"),
        top=Side(style="thin", color="CBD5E1"),
        bottom=Side(style="thin", color="CBD5E1"),
    )

    for col_idx, cell in enumerate(ws_sum[1], 1):
        cell.fill = header_fill_purple
        cell.font = header_font
        cell.border = thin_border
        if col_idx in (1, 2, 13, 14, 15):
            cell.alignment = Alignment(horizontal="center", vertical="center")
        elif col_idx in (6, 7, 8, 9, 10, 11, 12):
            cell.alignment = Alignment(horizontal="right", vertical="center")
        else:
            cell.alignment = Alignment(horizontal="left", vertical="center")
    ws_sum.row_dimensions[1].height = 28

    tot_drivers = 0
    tot_active_drivers = 0
    tot_given = Decimal("0")
    tot_used = Decimal("0")
    tot_available = Decimal("0")
    tot_lost = Decimal("0")

    row_idx = 2
    for r in rows:
        g = r["grant"]
        m = r["totals"]
        date_str = format_colombo_dt(g.created_at, "%Y-%m-%d %H:%M:%S")
        status_str = "Removed" if r["cancelled"] else ("Expired" if r["expired"] else "Active")
        expiry_detail = "Removed" if r["cancelled"] else ("Expired" if r["expired"] else f"{r['days_left'] + 1} day(s) left")

        tot_drivers += (g.drivers_count or 0)
        tot_active_drivers += r.get("active_drivers", 0)
        tot_given += Decimal(str(m["given"]))
        tot_used += Decimal(str(m["used"]))
        tot_available += Decimal(str(m["available"]))
        tot_lost += Decimal(str(m["lost"]))

        ws_sum.append([
            g.id,
            date_str,
            str(r.get("by") or "Ziggo Admin"),
            str(g.note or ""),
            str(r.get("audience") or ""),
            int(g.drivers_count or 0),
            int(r.get("active_drivers", 0)),
            float(g.amount or 0),
            float(m["given"]),
            float(m["used"]),
            float(m["available"]),
            float(m["lost"]),
            g.expires_on.isoformat() if g.expires_on else "",
            expiry_detail,
            status_str,
        ])

        row_fill = PatternFill(start_color="F5F3FF", end_color="F5F3FF", fill_type="solid") if row_idx % 2 == 0 else PatternFill(fill_type=None)
        for col_idx, cell in enumerate(ws_sum[row_idx], 1):
            if row_idx % 2 == 0:
                cell.fill = row_fill
            cell.font = Font(name="Calibri", size=10)
            cell.border = thin_border

            if col_idx in (1, 2, 13, 14):
                cell.alignment = Alignment(horizontal="center", vertical="center")
            elif col_idx in (6, 7):
                cell.alignment = Alignment(horizontal="right", vertical="center")
                cell.number_format = "#,##0"
            elif col_idx in (8, 9, 10, 11, 12):
                cell.alignment = Alignment(horizontal="right", vertical="center")
                cell.number_format = "#,##0.00"
                if col_idx == 10 and float(m["used"]) > 0:
                    cell.font = Font(name="Calibri", size=10, bold=True, color="D97706")
                elif col_idx == 11 and float(m["available"]) > 0:
                    cell.font = Font(name="Calibri", size=10, bold=True, color="6D28D9")
                elif col_idx == 12 and float(m["lost"]) > 0:
                    cell.font = Font(name="Calibri", size=10, color="9CA3AF")
            elif col_idx == 15:
                cell.alignment = Alignment(horizontal="center", vertical="center")
                if status_str == "Active":
                    cell.font = Font(name="Calibri", size=10, bold=True, color="059669")
                elif status_str == "Removed":
                    cell.font = Font(name="Calibri", size=10, bold=True, color="DC2626")
                else:
                    cell.font = Font(name="Calibri", size=10, color="6B7280")
            elif col_idx == 4:
                cell.font = Font(name="Calibri", size=10, bold=True)
                cell.alignment = Alignment(horizontal="left", vertical="center")
            else:
                cell.alignment = Alignment(horizontal="left", vertical="center")
        ws_sum.row_dimensions[row_idx].height = 22
        row_idx += 1

    # Totals row for Summary
    total_row = [""] * len(headers_sum)
    total_row[3] = "TOTALS"
    total_row[5] = int(tot_drivers)
    total_row[6] = int(tot_active_drivers)
    total_row[8] = float(tot_given)
    total_row[9] = float(tot_used)
    total_row[10] = float(tot_available)
    total_row[11] = float(tot_lost)
    ws_sum.append(total_row)

    total_fill = PatternFill(start_color="EDE9FE", end_color="EDE9FE", fill_type="solid")
    double_bottom_border = Border(
        top=Side(style="thin", color="6D28D9"),
        bottom=Side(style="double", color="6D28D9"),
        left=Side(style="thin", color="CBD5E1"),
        right=Side(style="thin", color="CBD5E1"),
    )
    for col_idx, cell in enumerate(ws_sum[row_idx], 1):
        cell.fill = total_fill
        cell.font = Font(name="Calibri", size=11, bold=True)
        cell.border = double_bottom_border
        if col_idx in (6, 7):
            cell.alignment = Alignment(horizontal="right", vertical="center")
            cell.number_format = "#,##0"
        elif col_idx in (8, 9, 10, 11):
            cell.alignment = Alignment(horizontal="right", vertical="center")
            cell.number_format = "#,##0.00"
            if col_idx == 10:
                cell.font = Font(name="Calibri", size=11, bold=True, color="6D28D9")
            elif col_idx == 9:
                cell.font = Font(name="Calibri", size=11, bold=True, color="D97706")
        elif col_idx == 4:
            cell.alignment = Alignment(horizontal="left", vertical="center")
    ws_sum.row_dimensions[row_idx].height = 26
    ws_sum.freeze_panes = "A2"

    for col in ws_sum.columns:
        max_len = 0
        col_letter = get_column_letter(col[0].column)
        for cell in col:
            if cell.value is not None:
                val_str = str(cell.value)
                if cell.column in (8, 9, 10, 11, 12):
                    val_str = f"Rs. {val_str}"
                max_len = max(max_len, len(val_str))
        ws_sum.column_dimensions[col_letter].width = max(max_len + 3, 12)

    # Sheet 2: Driver Credits Detail
    ws_det = wb.create_sheet(title="Driver Credits Detail")
    headers_det = [
        "Credit ID",
        "Grant ID",
        "Bonus Note",
        "Given Date & Time",
        "Driver ID",
        "Driver Name",
        "Phone Number",
        "Vehicle Type",
        "Vehicle Plate",
        "Credit Amount (Rs.)",
        "Commission Paid (Rs.)",
        "Balance Remaining (Rs.)",
        "Expires On",
        "Status",
        "Cancelled Date",
    ]
    ws_det.append(headers_det)

    header_fill_blue = PatternFill(start_color="1E40AF", end_color="1E40AF", fill_type="solid")
    for col_idx, cell in enumerate(ws_det[1], 1):
        cell.fill = header_fill_blue
        cell.font = header_font
        cell.border = thin_border
        if col_idx in (1, 2, 4, 5, 13, 14, 15):
            cell.alignment = Alignment(horizontal="center", vertical="center")
        elif col_idx in (10, 11, 12):
            cell.alignment = Alignment(horizontal="right", vertical="center")
        else:
            cell.alignment = Alignment(horizontal="left", vertical="center")
    ws_det.row_dimensions[1].height = 28

    tot_credit_amt = Decimal("0")
    tot_credit_used = Decimal("0")
    tot_credit_rem = Decimal("0")

    det_row_idx = 2
    for c in credits_res:
        driver = c.driver
        user = driver.user if driver else None
        rem = float(wallet.remaining(c))
        st = wallet.status_of(c, overview["today"])
        created_dt = format_colombo_dt(c.created_at, "%Y-%m-%d %H:%M:%S")
        cancelled_dt = format_colombo_dt(c.cancelled_at, "%Y-%m-%d %H:%M:%S") if c.cancelled_at else "-"

        tot_credit_amt += Decimal(str(c.amount or 0))
        tot_credit_used += Decimal(str(c.used_amount or 0))
        tot_credit_rem += Decimal(str(rem))

        ws_det.append([
            c.id,
            c.grant_id,
            str(c.grant.note if c.grant else ""),
            created_dt,
            c.driver_id,
            str(user.full_name if user else f"Driver #{c.driver_id}"),
            str(user.phone_number if user else ""),
            str(driver.vehicle_type.capitalize() if driver and driver.vehicle_type else ""),
            str(driver.vehicle_number if driver and driver.vehicle_number else ""),
            float(c.amount or 0),
            float(c.used_amount or 0),
            float(rem),
            c.expires_on.isoformat() if c.expires_on else "",
            st.capitalize(),
            cancelled_dt,
        ])

        row_fill = PatternFill(start_color="F8FAFC", end_color="F8FAFC", fill_type="solid") if det_row_idx % 2 == 0 else PatternFill(fill_type=None)
        for col_idx, cell in enumerate(ws_det[det_row_idx], 1):
            if det_row_idx % 2 == 0:
                cell.fill = row_fill
            cell.font = Font(name="Calibri", size=10)
            cell.border = thin_border
            if col_idx in (1, 2, 4, 5, 13, 15):
                cell.alignment = Alignment(horizontal="center", vertical="center")
            elif col_idx in (10, 11, 12):
                cell.alignment = Alignment(horizontal="right", vertical="center")
                cell.number_format = "#,##0.00"
                if col_idx == 11 and float(c.used_amount or 0) > 0:
                    cell.font = Font(name="Calibri", size=10, bold=True, color="D97706")
                elif col_idx == 12 and rem > 0:
                    cell.font = Font(name="Calibri", size=10, bold=True, color="1E40AF")
            elif col_idx == 14:
                cell.alignment = Alignment(horizontal="center", vertical="center")
                if st == "active":
                    cell.font = Font(name="Calibri", size=10, bold=True, color="059669")
                elif st == "cancelled":
                    cell.font = Font(name="Calibri", size=10, bold=True, color="DC2626")
                elif st == "used":
                    cell.font = Font(name="Calibri", size=10, bold=True, color="D97706")
                else:
                    cell.font = Font(name="Calibri", size=10, color="6B7280")
            elif col_idx == 7:
                cell.alignment = Alignment(horizontal="left", vertical="center")
                cell.number_format = "@"
            else:
                cell.alignment = Alignment(horizontal="left", vertical="center")
        ws_det.row_dimensions[det_row_idx].height = 22
        det_row_idx += 1

    # Totals row for Detail
    det_total_row = [""] * len(headers_det)
    det_total_row[2] = f"TOTALS ({len(credits_res)} credits)"
    det_total_row[9] = float(tot_credit_amt)
    det_total_row[10] = float(tot_credit_used)
    det_total_row[11] = float(tot_credit_rem)
    ws_det.append(det_total_row)

    det_total_fill = PatternFill(start_color="DBEAFE", end_color="DBEAFE", fill_type="solid")
    det_double_bottom_border = Border(
        top=Side(style="thin", color="1E40AF"),
        bottom=Side(style="double", color="1E40AF"),
        left=Side(style="thin", color="CBD5E1"),
        right=Side(style="thin", color="CBD5E1"),
    )
    for col_idx, cell in enumerate(ws_det[det_row_idx], 1):
        cell.fill = det_total_fill
        cell.font = Font(name="Calibri", size=11, bold=True)
        cell.border = det_double_bottom_border
        if col_idx in (9, 10, 11):
            cell.alignment = Alignment(horizontal="right", vertical="center")
            cell.number_format = "#,##0.00"
            if col_idx == 11:
                cell.font = Font(name="Calibri", size=11, bold=True, color="1E40AF")
            elif col_idx == 10:
                cell.font = Font(name="Calibri", size=11, bold=True, color="D97706")
        elif col_idx == 3:
            cell.alignment = Alignment(horizontal="left", vertical="center")
    ws_det.row_dimensions[det_row_idx].height = 26
    ws_det.freeze_panes = "A2"

    for col in ws_det.columns:
        max_len = 0
        col_letter = get_column_letter(col[0].column)
        for cell in col:
            if cell.value is not None:
                val_str = str(cell.value)
                if cell.column in (10, 11, 12):
                    val_str = f"Rs. {val_str}"
                max_len = max(max_len, len(val_str))
        ws_det.column_dimensions[col_letter].width = max(max_len + 3, 12)

    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)

    return Response(
        content=buf.getvalue(),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="{filename_base}.xlsx"'},
    )


@router.post("/driver-wallet/give")
async def admin_driver_wallet_give(
    request: Request,
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(require_superadmin_or_admin),
):
    from decimal import InvalidOperation
    from app.models import Driver
    from app.services import driver_wallet_service as wallet

    form = await request.form()
    single = form.get("audience") == "driver"
    if single:
        back = form.get("back") or "/admin/driver-wallet"
    else:
        f, error = _wallet_filter(form)
        back = "/admin/driver-wallet?" + urllib.parse.urlencode(_wallet_filter_pairs(f))
        if error:
            return _wallet_redirect(back, error)

    try:
        amt = Decimal(str(form.get("amount") or "").strip()).quantize(Decimal("0.01"))
    except (InvalidOperation, ValueError):
        return _wallet_redirect(back, "Enter the bonus amount in rupees.")
    if amt <= 0 or amt > _WALLET_MAX_PER_DRIVER:
        return _wallet_redirect(back, f"The bonus must be between Rs.0.01 and Rs.{_WALLET_MAX_PER_DRIVER:,.0f} per driver.")
    expiry = _wallet_date(form.get("expires_on") or "")
    if expiry is None or expiry < wallet.today_lk():
        return _wallet_redirect(back, "Choose an expiry date from today onwards.")
    note = (form.get("note") or "").strip()[:150]
    if not note:
        return _wallet_redirect(back, "Add a short note, e.g. Avurudu bonus.")

    if single:
        driver_id = int(form.get("driver_id") or 0) if str(form.get("driver_id") or "").isdigit() else 0
        d = (await db.execute(select(Driver).where(Driver.id == driver_id))).scalars().first()
        if d is None:
            return _wallet_redirect(back, "Driver not found.")
        drivers, audience, filters = [d], f"driver:{d.id}", None
    else:
        drivers = [r["driver"] for r in await wallet.find_drivers(db, f)]
        expected = str(form.get("expected_count") or "")
        if not expected.isdigit() or int(expected) != len(drivers):
            return _wallet_redirect(back, f"The drivers matching these filters changed ({len(drivers)} now). "
                                          "Check the list and give the bonus again.")
        audience, filters = ("all", None) if f.is_everyone() else ("filtered", f)
    if not drivers:
        return _wallet_redirect(back, "No approved drivers match, so no bonus was given.")

    await wallet.give(db, drivers=drivers, amount=amt, expires_on=expiry, note=note, audience=audience,
                      filters=filters, admin_id=admin.id)
    who = "1 driver" if len(drivers) == 1 else f"{len(drivers)} drivers"
    return _wallet_redirect(back, f"Rs.{amt:,.2f} bonus given to {who} (Rs.{amt * len(drivers):,.2f} in total), usable until {expiry:%d %b %Y}.")


async def _wallet_credits(db: AsyncSession, grant_id: int = 0, credit_id: int = 0):
    from app.models import DriverWalletCredit
    q = select(DriverWalletCredit)
    q = q.where(DriverWalletCredit.grant_id == grant_id) if grant_id else q.where(DriverWalletCredit.id == credit_id)
    return list((await db.execute(q)).scalars().all())


@router.post("/driver-wallet/grants/{grant_id}/expiry")
async def admin_driver_wallet_grant_expiry(
    grant_id: int,
    expires_on: str = Form(...),
    db: AsyncSession = Depends(get_db),
    _: User = Depends(require_superadmin_or_admin),
):
    from app.models import DriverWalletGrant
    from app.services import driver_wallet_service as wallet

    expiry = _wallet_date(expires_on)
    if expiry is None:
        return _wallet_redirect("/admin/driver-wallet", "Choose a valid date.")
    grant = (await db.execute(select(DriverWalletGrant).where(DriverWalletGrant.id == grant_id))).scalars().first()
    if grant is None:
        raise HTTPException(status_code=404, detail="Bonus not found")
    grant.expires_on = expiry
    await wallet.change_expiry(db, await _wallet_credits(db, grant_id=grant_id), expiry)
    return _wallet_redirect("/admin/driver-wallet", f"\"{grant.note}\" now expires after {expiry:%d %b %Y}.")


@router.post("/driver-wallet/grants/{grant_id}/cancel")
async def admin_driver_wallet_grant_cancel(
    grant_id: int,
    db: AsyncSession = Depends(get_db),
    _: User = Depends(require_superadmin_or_admin),
):
    from app.services import driver_wallet_service as wallet

    credits = await _wallet_credits(db, grant_id=grant_id)
    if not credits:
        raise HTTPException(status_code=404, detail="Bonus not found")
    removed = await wallet.cancel(db, credits)
    return _wallet_redirect("/admin/driver-wallet", f"Removed Rs.{removed:,.2f} that drivers had not used yet.")


@router.post("/driver-wallet/credits/{credit_id}/expiry")
async def admin_driver_wallet_credit_expiry(
    credit_id: int,
    expires_on: str = Form(...),
    db: AsyncSession = Depends(get_db),
    _: User = Depends(require_superadmin_or_admin),
):
    from app.services import driver_wallet_service as wallet

    credits = await _wallet_credits(db, credit_id=credit_id)
    if not credits:
        raise HTTPException(status_code=404, detail="Bonus not found")
    back = f"/admin/finance/drivers/{credits[0].driver_id}"
    expiry = _wallet_date(expires_on)
    if expiry is None:
        return _wallet_redirect(back, "Choose a valid date.")
    await wallet.change_expiry(db, credits, expiry)
    return _wallet_redirect(back, f"Bonus now expires after {expiry:%d %b %Y}.")


@router.post("/driver-wallet/credits/{credit_id}/cancel")
async def admin_driver_wallet_credit_cancel(
    credit_id: int,
    db: AsyncSession = Depends(get_db),
    _: User = Depends(require_superadmin_or_admin),
):
    from app.services import driver_wallet_service as wallet

    credits = await _wallet_credits(db, credit_id=credit_id)
    if not credits:
        raise HTTPException(status_code=404, detail="Bonus not found")
    removed = await wallet.cancel(db, credits)
    return _wallet_redirect(f"/admin/finance/drivers/{credits[0].driver_id}", f"Removed Rs.{removed:,.2f} from this driver's wallet.")



def _spend_period(start: str, end: str):
    """The From and To days; a blank or invalid one is no limit, and a pair
    entered the wrong way round is swapped."""
    def day(value: str):
        try:
            return datetime.strptime((value or "").strip(), "%Y-%m-%d").date()
        except ValueError:
            return None

    first, last = day(start), day(end)
    if first and last and first > last:
        first, last = last, first
    return first, last


@router.get("/finance/customers", response_class=HTMLResponse)
async def admin_finance_customers(
    request: Request,
    page: int = 1,
    q: str = "",
    start: str = "",
    end: str = "",
    db: AsyncSession = Depends(get_db),
    _: User = Depends(require_superadmin_or_admin),
):
    q = q.strip()
    first, last = _spend_period(start, end)
    rows = fin.filter_customers(await fin.customer_finance_table(db, first, last), q)
    summary = {k: sum(r[k] for r in rows) for k in (
        "total_spend", "ride_spend", "flash_spend", "food_spend", "market_spend", "wallet_balance",
        "rides", "flash", "food_orders", "market_orders",
    )}
    limit = 50
    total = len(rows)
    total_pages = (total + limit - 1) // limit
    page = max(1, min(page, total_pages or 1))
    offset = (page - 1) * limit
    filters = {k: v for k, v in (
        ("q", q), ("start", first.isoformat() if first else ""), ("end", last.isoformat() if last else ""),
    ) if v}
    paginated_rows = rows[offset:offset+limit]

    start_idx = (page - 1) * limit + 1 if total > 0 else 0
    end_idx = min(page * limit, total)
    page_range = list(range(max(1, page - 3), min(total_pages, page + 3) + 1))

    return templates.TemplateResponse(
        request, "finance_customers.html",
        {
            "request": request,
            "active_page": "finance",
            "rows": paginated_rows,
            "page": page,
            "total_pages": total_pages,
            "total_customers": total,
            "summary": summary,
            "q": q,
            "start": filters.get("start", ""),
            "end": filters.get("end", ""),
            "query": urllib.parse.urlencode(filters),
            "start_idx": start_idx,
            "end_idx": end_idx,
            "page_range": page_range,
        },
    )


@router.get("/finance/customers/export/excel")
async def admin_finance_customers_export_excel(
    q: str = "",
    start: str = "",
    end: str = "",
    db: AsyncSession = Depends(get_db),
    _: User = Depends(require_superadmin_or_admin),
):
    """The Customer spend list as an Excel file, with the page's search and dates."""
    import io
    import openpyxl
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter

    q = q.strip()
    first, last = _spend_period(start, end)
    rows = fin.filter_customers(await fin.customer_finance_table(db, first, last), q)

    if first or last:
        period = f"{first:%d %b %Y}" if first else "the beginning"
        period += f" to {last:%d %b %Y}" if last else " to today"
    else:
        period = "All time"
    now = datetime.now(timezone(timedelta(hours=5, minutes=30)))

    columns = [
        ("Customer", "name", 28), ("Mobile Number", "phone", 18), ("Total Spend (Rs.)", "total_spend", 18),
        ("Rides", "rides", 9), ("Ride Spend (Rs.)", "ride_spend", 17),
        ("Flash", "flash", 9), ("Flash Spend (Rs.)", "flash_spend", 17),
        ("Food Orders", "food_orders", 13), ("Food Spend (Rs.)", "food_spend", 17),
        ("Market Orders", "market_orders", 14), ("Market Spend (Rs.)", "market_spend", 18),
        ("Wallet Balance Now (Rs.)", "wallet_balance", 23),
    ]
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Customer Spend"

    def put(row: int, col: int, value):
        cell = ws.cell(row=row, column=col, value=value)
        if isinstance(value, str):
            # Customers type their own names: one starting with "=" must stay text.
            cell.data_type = "s"
        elif isinstance(value, float):
            cell.number_format = "#,##0.00"
        return cell

    put(1, 1, "Ziggo customer spend").font = Font(bold=True, size=14, color="1E3A8A")
    put(2, 1, f"Period: {period}" + (f"  |  Search: {q}" if q else "")
        + f"  |  Customers: {len(rows)}  |  Generated: {now:%d %b %Y %I:%M %p}")
    for col, (title, _key, width) in enumerate(columns, start=1):
        cell = put(4, col, title)
        cell.font = Font(bold=True, color="FFFFFF")
        cell.fill = PatternFill("solid", fgColor="1E3A8A")
        cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        ws.column_dimensions[get_column_letter(col)].width = width
    for n, r in enumerate(rows, start=5):
        for col, (_title, key, _width) in enumerate(columns, start=1):
            put(n, col, r[key] if r[key] is not None else "")
    total_row = len(rows) + 5
    put(total_row, 1, "Total").font = Font(bold=True)
    for col, (_title, key, _width) in enumerate(columns[2:], start=3):
        put(total_row, col, round(sum(r[key] for r in rows), 2)).font = Font(bold=True)
    ws.freeze_panes = "A5"

    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    return StreamingResponse(
        buf,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="customer_spend_{now:%Y%m%d_%H%M}.xlsx"'},
    )


@router.get("/finance/customers/{customer_id}", response_class=HTMLResponse)
async def admin_finance_customer_detail(
    customer_id: int,
    request: Request,
    db: AsyncSession = Depends(get_db),
    _: User = Depends(require_superadmin_or_admin),
):
    data = await fin.customer_finance_detail(db, customer_id)
    if data is None:
        raise HTTPException(status_code=404, detail="Customer not found")
    return templates.TemplateResponse(
        request, "finance_customer_detail.html",
        {"request": request, "active_page": "finance", "data": data},
    )


@router.get("/finance/restaurants", response_class=HTMLResponse)
async def admin_finance_restaurants(
    request: Request,
    page: int = 1,
    db: AsyncSession = Depends(get_db),
    _: User = Depends(require_superadmin_or_admin),
):
    rows = await fin.restaurant_finance_table(db)
    limit = 50
    offset = (page - 1) * limit
    total = len(rows)
    total_pages = (total + limit - 1) // limit
    paginated_rows = rows[offset:offset+limit]

    start_idx = (page - 1) * limit + 1 if total > 0 else 0
    end_idx = min(page * limit, total)
    page_range = list(range(max(1, page - 3), min(total_pages, page + 3) + 1))

    return templates.TemplateResponse(
        request, "finance_restaurants.html",
        {
            "request": request,
            "active_page": "finance",
            "rows": paginated_rows,
            "page": page,
            "total_pages": total_pages,
            "total_restaurants": total,
            "start_idx": start_idx,
            "end_idx": end_idx,
            "page_range": page_range,
        },
    )


@router.get("/finance/restaurants/{restaurant_id}", response_class=HTMLResponse)
async def admin_finance_restaurant_detail(
    restaurant_id: int,
    request: Request,
    db: AsyncSession = Depends(get_db),
    _: User = Depends(require_superadmin_or_admin),
):
    data = await fin.restaurant_finance_detail(db, restaurant_id)
    if data is None:
        raise HTTPException(status_code=404, detail="Restaurant not found")
    return templates.TemplateResponse(
        request, "finance_restaurant_detail.html",
        {"request": request, "active_page": "finance", "data": data},
    )


@router.get("/finance/market", response_class=HTMLResponse)
async def admin_finance_market(
    request: Request,
    page: int = 1,
    db: AsyncSession = Depends(get_db),
    _: User = Depends(require_superadmin_or_admin),
):
    rows = await fin.vendor_finance_table(db)
    limit = 50
    offset = (page - 1) * limit
    total = len(rows)
    total_pages = (total + limit - 1) // limit
    paginated_rows = rows[offset:offset+limit]

    start_idx = (page - 1) * limit + 1 if total > 0 else 0
    end_idx = min(page * limit, total)
    page_range = list(range(max(1, page - 3), min(total_pages, page + 3) + 1))

    return templates.TemplateResponse(
        request, "finance_market.html",
        {
            "request": request,
            "active_page": "finance",
            "rows": paginated_rows,
            "page": page,
            "total_pages": total_pages,
            "total_vendors": total,
            "start_idx": start_idx,
            "end_idx": end_idx,
            "page_range": page_range,
        },
    )


@router.get("/finance/market/{vendor_id}", response_class=HTMLResponse)
async def admin_finance_vendor_detail(
    vendor_id: int,
    request: Request,
    db: AsyncSession = Depends(get_db),
    _: User = Depends(require_superadmin_or_admin),
):
    data = await fin.vendor_finance_detail(db, vendor_id)
    if data is None:
        raise HTTPException(status_code=404, detail="Vendor not found")
    return templates.TemplateResponse(
        request, "finance_vendor_detail.html",
        {"request": request, "active_page": "finance", "data": data},
    )


# ---------------------------------------------------------------------------
# Events / ticketing admin
# ---------------------------------------------------------------------------

@router.get("/events", response_class=HTMLResponse)
async def admin_events(
    request: Request,
    page: int = 1,
    db: AsyncSession = Depends(get_db),
    _: User = Depends(current_admin),
):
    from app.models import Event
    from sqlalchemy.orm import selectinload as _sel

    limit = 50
    offset = (page - 1) * limit

    total = (await db.execute(select(func.count(Event.id)))).scalar() or 0
    total_pages = (total + limit - 1) // limit

    q = await db.execute(
        select(Event)
        .options(_sel(Event.tiers))
        .order_by(desc(Event.starts_at))
        .offset(offset)
        .limit(limit)
    )
    events = q.scalars().all()

    start_idx = (page - 1) * limit + 1 if total > 0 else 0
    end_idx = min(page * limit, total)
    page_range = list(range(max(1, page - 3), min(total_pages, page + 3) + 1))

    return templates.TemplateResponse(
        request, "events.html",
        {
            "request": request,
            "active_page": "events",
            "events": events,
            "page": page,
            "total_pages": total_pages,
            "total_events": total,
            "start_idx": start_idx,
            "end_idx": end_idx,
            "page_range": page_range,
        },
    )


EVENTS_UPLOAD_DIR = os.path.join(current_dir, "static", "uploads", "events")
try:
    os.makedirs(EVENTS_UPLOAD_DIR, exist_ok=True)
except OSError:
    pass

async def _save_event_image(photo: UploadFile | None) -> str | None:
    if photo is None or not getattr(photo, "filename", None):
        return None
    ext = os.path.splitext(photo.filename)[1].lower()
    if ext not in ALLOWED_PHOTO_EXTS:
        return None
    data = await photo.read()
    if len(data) == 0:
        return None
    import secrets
    fname = f"{secrets.token_hex(8)}{ext}"
    fpath = os.path.join(EVENTS_UPLOAD_DIR, fname)
    with open(fpath, "wb") as f:
        f.write(data)
    return f"/static/uploads/events/{fname}"


@router.get("/events/new", response_class=HTMLResponse)
async def admin_events_new_form(
    request: Request,
    _: User = Depends(current_admin),
):
    return templates.TemplateResponse(
        request, "event_new.html",
        {"request": request, "active_page": "events", "error": None, "form": {}},
    )


@router.post("/events/new")
async def admin_events_new_submit(
    request: Request,
    name: str = Form(...),
    venue: str = Form(""),
    city: str = Form(""),
    category: str = Form(""),
    description: str = Form(""),
    image: UploadFile | None = File(None),
    organizer_name: str = Form(""),
    organizer_phone: str = Form(""),
    starts_at: str = Form(...),
    ends_at: str = Form(""),
    tier_names: list[str] = Form(default=[]),
    tier_prices: list[str] = Form(default=[]),
    tier_capacities: list[str] = Form(default=[]),
    field_labels: list[str] = Form(default=[]),
    field_values: list[str] = Form(default=[]),
    db: AsyncSession = Depends(get_db),
    _: User = Depends(current_admin),
):
    from decimal import Decimal as _D
    from app.models import Event as _E, EventTicketTier as _T

    def _parse_dt(s: str):
        # HTML datetime-local sends "2026-05-20T18:30" (no tz). Treat as UTC.
        if not s:
            return None
        try:
            dt = datetime.fromisoformat(s)
        except ValueError:
            return None
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)

    additional_fields = []
    for i in range(max(len(field_labels), len(field_values))):
        lbl = field_labels[i].strip() if i < len(field_labels) else ""
        val = field_values[i].strip() if i < len(field_values) else ""
        if lbl and val:
            additional_fields.append({"label": lbl, "value": val})

    form = {
        "name": name, "venue": venue, "city": city, "category": category, "description": description,
        "organizer_name": organizer_name,
        "organizer_phone": organizer_phone, "starts_at": starts_at, "ends_at": ends_at,
        "additional_fields": additional_fields,
    }
    sa = _parse_dt(starts_at)
    if sa is None:
        return templates.TemplateResponse(
            request, "event_new.html",
            {"request": request, "active_page": "events",
             "error": "Start date/time required", "form": form},
            status_code=400,
        )

    saved_image_url = await _save_event_image(image)

    ev = _E(
        name=name.strip(),
        description=description.strip() or None,
        venue=venue.strip() or None,
        city=city.strip() or None,
        category=category.strip() or None,
        image_url=saved_image_url,
        organizer_name=organizer_name.strip() or None,
        organizer_phone=organizer_phone.strip() or None,
        starts_at=sa,
        ends_at=_parse_dt(ends_at),
        is_published=True,
        additional_fields=additional_fields,
    )
    db.add(ev)
    await db.flush()

    # Pair up the parallel tier_* lists; ignore rows where name+price are blank.
    for i in range(max(len(tier_names), len(tier_prices), len(tier_capacities))):
        t_name = tier_names[i].strip() if i < len(tier_names) else ""
        t_price = tier_prices[i].strip() if i < len(tier_prices) else ""
        t_cap = tier_capacities[i].strip() if i < len(tier_capacities) else ""
        if not t_name and not t_price:
            continue
        try:
            price = _D(t_price or "0")
        except Exception:
            continue
        cap = int(t_cap) if t_cap.isdigit() else None
        db.add(_T(event_id=ev.id, name=t_name or "Regular", price=price, capacity=cap))

    await db.commit()
    return RedirectResponse(url="/admin/events", status_code=303)


@router.get("/events/{event_id}/edit", response_class=HTMLResponse)
async def admin_events_edit_form(
    event_id: int,
    request: Request,
    db: AsyncSession = Depends(get_db),
    _: User = Depends(current_admin),
):
    from app.models import Event as _E
    from sqlalchemy.orm import selectinload as _sel

    q = await db.execute(select(_E).options(_sel(_E.tiers)).where(_E.id == event_id))
    ev = q.scalars().first()
    if not ev:
        raise HTTPException(status_code=404, detail="Event not found")

    form = {
        "id": ev.id,
        "name": ev.name,
        "description": ev.description,
        "venue": ev.venue,
        "city": ev.city,
        "category": ev.category,
        "starts_at": ev.starts_at.strftime("%Y-%m-%dT%H:%M") if ev.starts_at else "",
        "ends_at": ev.ends_at.strftime("%Y-%m-%dT%H:%M") if ev.ends_at else "",
        "organizer_name": ev.organizer_name,
        "organizer_phone": ev.organizer_phone,
        "tiers": ev.tiers,
        "additional_fields": ev.additional_fields or [],
    }

    return templates.TemplateResponse(
        request, "event_edit.html",
        {"request": request, "active_page": "events", "error": None, "form": form},
    )


@router.post("/events/{event_id}/edit")
async def admin_events_edit_submit(
    event_id: int,
    request: Request,
    name: str = Form(...),
    venue: str = Form(""),
    city: str = Form(""),
    category: str = Form(""),
    description: str = Form(""),
    image: UploadFile | None = File(None),
    organizer_name: str = Form(""),
    organizer_phone: str = Form(""),
    starts_at: str = Form(...),
    ends_at: str = Form(""),
    tier_ids: list[str] = Form(default=[]),
    tier_names: list[str] = Form(default=[]),
    tier_prices: list[str] = Form(default=[]),
    tier_capacities: list[str] = Form(default=[]),
    field_labels: list[str] = Form(default=[]),
    field_values: list[str] = Form(default=[]),
    db: AsyncSession = Depends(get_db),
    _: User = Depends(current_admin),
):
    from decimal import Decimal as _D
    from app.models import Event as _E, EventTicketTier as _T

    def _parse_dt(s: str):
        if not s: return None
        try:
            dt = datetime.fromisoformat(s)
        except ValueError:
            return None
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)

    q = await db.execute(select(_E).where(_E.id == event_id))
    ev = q.scalars().first()
    if not ev:
        raise HTTPException(status_code=404, detail="Event not found")

    additional_fields = []
    for i in range(max(len(field_labels), len(field_values))):
        lbl = field_labels[i].strip() if i < len(field_labels) else ""
        val = field_values[i].strip() if i < len(field_values) else ""
        if lbl and val:
            additional_fields.append({"label": lbl, "value": val})

    sa = _parse_dt(starts_at)
    if sa is None:
        form = {
            "id": ev.id, "name": name, "venue": venue, "city": city, "category": category, "description": description,
            "organizer_name": organizer_name, "organizer_phone": organizer_phone, "starts_at": starts_at, "ends_at": ends_at,
            "tiers": [], "additional_fields": additional_fields
        }
        return templates.TemplateResponse(
            request, "event_edit.html",
            {"request": request, "active_page": "events",
             "error": "Start date/time required", "form": form},
            status_code=400,
        )

    ev.name = name.strip()
    ev.description = description.strip() or None
    ev.venue = venue.strip() or None
    ev.city = city.strip() or None
    ev.category = category.strip() or None
    ev.organizer_name = organizer_name.strip() or None
    ev.organizer_phone = organizer_phone.strip() or None
    ev.starts_at = sa
    ev.ends_at = _parse_dt(ends_at)
    ev.additional_fields = additional_fields

    saved_image_url = await _save_event_image(image)
    if saved_image_url:
        ev.image_url = saved_image_url

    t_q = await db.execute(select(_T).where(_T.event_id == event_id))
    existing_tiers = {str(t.id): t for t in t_q.scalars().all()}
    seen_tier_ids = set()

    for i in range(max(len(tier_names), len(tier_prices), len(tier_capacities))):
        t_id_str = tier_ids[i].strip() if i < len(tier_ids) else ""
        t_name = tier_names[i].strip() if i < len(tier_names) else ""
        t_price = tier_prices[i].strip() if i < len(tier_prices) else ""
        t_cap = tier_capacities[i].strip() if i < len(tier_capacities) else ""
        
        if not t_name and not t_price:
            continue
        try:
            price = _D(t_price or "0")
        except Exception:
            continue
        cap = int(t_cap) if t_cap.isdigit() else None

        if t_id_str and t_id_str in existing_tiers:
            t = existing_tiers[t_id_str]
            t.name = t_name or "Regular"
            t.price = price
            t.capacity = cap
            seen_tier_ids.add(t_id_str)
        else:
            db.add(_T(event_id=ev.id, name=t_name or "Regular", price=price, capacity=cap))

    for t_id_str, t in existing_tiers.items():
        if t_id_str not in seen_tier_ids:
            await db.delete(t)

    await db.commit()
    return RedirectResponse(url=f"/admin/events/{event_id}/edit?success=Event+updated+successfully", status_code=303)


@router.post("/events/{event_id}/publish")
async def admin_events_toggle_publish(
    event_id: int,
    db: AsyncSession = Depends(get_db),
    _: User = Depends(current_admin),
):
    from app.models import Event as _E

    q = await db.execute(select(_E).where(_E.id == event_id))
    ev = q.scalars().first()
    if ev is None:
        raise HTTPException(status_code=404, detail="Event not found")
    ev.is_published = not bool(ev.is_published)
    await db.commit()
    return RedirectResponse(url="/admin/events", status_code=303)


@router.post("/events/{event_id}/delete")
async def admin_events_delete(
    event_id: int,
    db: AsyncSession = Depends(get_db),
    _: User = Depends(require_superadmin_or_admin),
):
    from app.models import Event as _E

    q = await db.execute(select(_E).where(_E.id == event_id))
    ev = q.scalars().first()
    if ev is None:
        raise HTTPException(status_code=404, detail="Event not found")
    await db.delete(ev)
    await db.commit()
    return RedirectResponse(url="/admin/events", status_code=303)


@router.get("/messages", response_class=HTMLResponse)
async def admin_messages(
    request: Request,
    page: int = 1,
    db: AsyncSession = Depends(get_db),
    _: User = Depends(current_admin),
):
    from app.models import Notification
    import json

    limit = 50
    offset = (page - 1) * limit

    # Count the groups
    subq = (
        select(Notification.title)
        .where(Notification.type.in_(["broadcast", "broadcast_sms"]))
        .group_by(Notification.title, Notification.body, Notification.created_at, Notification.data, Notification.type)
        .subquery()
    )
    total = (await db.execute(select(func.count()).select_from(subq))).scalar() or 0
    total_pages = (total + limit - 1) // limit

    stmt = (
        select(
            Notification.title,
            Notification.body,
            Notification.created_at.label("sent_at"),
            Notification.data,
            Notification.type,
            func.count(Notification.id).label("count")
        )
        .where(Notification.type.in_(["broadcast", "broadcast_sms"]))
        .group_by(Notification.title, Notification.body, Notification.created_at, Notification.data, Notification.type)
        .order_by(desc(Notification.created_at))
        .offset(offset)
        .limit(limit)
    )
    res = await db.execute(stmt)
    batches = []
    for title, body, sent_at, data_str, n_type, count in res.all():
        audience = "all"
        channel = "sms" if n_type == "broadcast_sms" else "app"
        if data_str:
            try:
                parsed = json.loads(data_str)
                audience = parsed.get("audience", audience)
                channel = parsed.get("channel", channel)
            except Exception:
                pass
        batches.append({
            "title": title,
            "body": body,
            "sent_at": sent_at,
            "audience": audience,
            "channel": channel,
            "count": count
        })

    start_idx = (page - 1) * limit + 1 if total > 0 else 0
    end_idx = min(page * limit, total)
    page_range = list(range(max(1, page - 3), min(total_pages, page + 3) + 1))

    return templates.TemplateResponse(
        request, "messages.html",
        {
            "request": request,
            "active_page": "messages",
            "batches": batches,
            "page": page,
            "total_pages": total_pages,
            "total_messages": total,
            "start_idx": start_idx,
            "end_idx": end_idx,
            "page_range": page_range,
        },
    )


async def _async_broadcast_worker(audience: str, title: str, body: str, user_ids: list[int]) -> None:
    from app.database import AsyncSessionLocal
    from app.models import Notification
    from app.services.ws_manager import manager
    from app.services import fcm_service
    import json
    from datetime import datetime, timezone

    if not user_ids:
        return

    created_at_now = datetime.now(timezone.utc)
    data_str = json.dumps({"audience": audience, "channel": "app"})

    # 1. Bulk insert Notification records in chunks
    try:
        async with AsyncSessionLocal() as bg_db:
            chunk_size = 500
            for i in range(0, len(user_ids), chunk_size):
                chunk = user_ids[i : i + chunk_size]
                notifications = [
                    Notification(
                        user_id=uid,
                        title=title,
                        body=body,
                        type="broadcast",
                        data=data_str,
                        created_at=created_at_now,
                    )
                    for uid in chunk
                ]
                bg_db.add_all(notifications)
                await bg_db.commit()
    except Exception as e:
        print(f"[broadcast] DB bulk insert failed: {e}")

    # 2. WebSocket live dispatch for connected sockets
    for uid in user_ids:
        try:
            await manager.send(uid, "broadcast_message", {"title": title, "body": body})
        except Exception:
            pass

    # 3. Batch FCM push to mobile devices
    try:
        async with AsyncSessionLocal() as fcm_db:
            await fcm_service.send_to_users(fcm_db, user_ids, title, body, {"event": "broadcast_message"})
    except Exception as e:
        print(f"[broadcast] FCM send failed: {e}")


async def _async_sms_broadcast_worker(audience: str, title: str, body: str, users: list[tuple[int, str | None]]) -> None:
    from app.database import AsyncSessionLocal
    from app.models import Notification
    from app.services import notify_lk_service
    import asyncio
    import json
    from datetime import datetime, timezone

    if not users:
        return

    created_at_now = datetime.now(timezone.utc)
    data_str = json.dumps({"audience": audience, "channel": "sms"})
    user_ids = [uid for uid, _ in users]

    # 1. Bulk insert Notification records in chunks for audit/history
    try:
        async with AsyncSessionLocal() as bg_db:
            chunk_size = 500
            for i in range(0, len(user_ids), chunk_size):
                chunk = user_ids[i : i + chunk_size]
                notifications = [
                    Notification(
                        user_id=uid,
                        title=title,
                        body=body,
                        type="broadcast_sms",
                        data=data_str,
                        created_at=created_at_now,
                    )
                    for uid in chunk
                ]
                bg_db.add_all(notifications)
                await bg_db.commit()
    except Exception as e:
        print(f"[sms_broadcast] DB bulk insert failed: {e}")

    # 2. Format SMS message
    sms_message = body.strip()
    if title and title.strip() and title.strip().lower() not in sms_message.lower():
        sms_message = f"{title.strip()}:\n{sms_message}"

    # Extract distinct valid phone numbers
    phone_numbers = []
    seen = set()
    for _, phone in users:
        if phone:
            cleaned = str(phone).strip()
            if cleaned and cleaned not in seen:
                seen.add(cleaned)
                phone_numbers.append(cleaned)

    # Concurrently send SMS with semaphore
    sem = asyncio.Semaphore(5)

    async def _send_one(p: str):
        async with sem:
            await notify_lk_service.send_sms(p, sms_message)

    tasks = [_send_one(p) for p in phone_numbers]
    if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)


@router.post("/messages/send")
async def admin_messages_send(
    request: Request,
    channel: str = Form("app"),
    audience: str = Form(...),
    title: str = Form(...),
    body: str = Form(...),
    db: AsyncSession = Depends(get_db),
    _: User = Depends(current_admin),
):
    from app.models import User, UserRole

    if audience == "customer":
        stmt = select(User.id, User.phone_number).where(User.role == UserRole.CUSTOMER, User.is_active == True)
    elif audience == "driver":
        stmt = select(User.id, User.phone_number).where(User.role == UserRole.DRIVER, User.is_active == True)
    else:
        stmt = select(User.id, User.phone_number).where(User.role.in_([UserRole.CUSTOMER, UserRole.DRIVER]), User.is_active == True)

    q = await db.execute(stmt)
    user_rows = q.all()

    if user_rows:
        if channel == "sms":
            asyncio.create_task(_async_sms_broadcast_worker(audience, title, body, user_rows))
        else:
            user_ids = [row[0] for row in user_rows]
            asyncio.create_task(_async_broadcast_worker(audience, title, body, user_ids))

    return RedirectResponse(url=f"/admin/messages?queued=1&channel={channel}", status_code=303)


# ---------- Corporate Billing (BRD: PY-05 / AD-12) ----------

@router.get("/corporate", response_class=HTMLResponse)
async def admin_corporate(
    request: Request,
    db: AsyncSession = Depends(get_db),
    _: User = Depends(current_admin),
):
    from app.models import CorporateAccount, CorporateMember
    q = await db.execute(select(CorporateAccount).order_by(CorporateAccount.id.desc()))
    accounts = q.scalars().all()
    enriched = []
    for a in accounts:
        mq = await db.execute(
            select(func.count()).select_from(CorporateMember).where(CorporateMember.corporate_id == a.id)
        )
        count = mq.scalar() or 0
        enriched.append({"account": a, "member_count": count})
    return templates.TemplateResponse(
        request, "corporate.html",
        {"request": request, "active_page": "corporate", "accounts": enriched, "error": None, "success": None},
    )


@router.post("/corporate/create")
async def admin_corporate_create(
    request: Request,
    company_name: str = Form(...),
    billing_email: str = Form(""),
    db: AsyncSession = Depends(get_db),
    _: User = Depends(current_admin),
):
    from app.models import CorporateAccount
    from decimal import Decimal
    acct = CorporateAccount(
        company_name=company_name.strip(),
        billing_email=billing_email.strip() or None,
        balance=Decimal("0"),
    )
    db.add(acct)
    await db.commit()
    return RedirectResponse(url="/admin/corporate", status_code=303)


@router.post("/corporate/{account_id}/members/add")
async def admin_corporate_add_member(
    account_id: int,
    request: Request,
    phone_number: str = Form(...),
    db: AsyncSession = Depends(get_db),
    _: User = Depends(current_admin),
):
    from app.models import CorporateAccount, CorporateMember
    aq = await db.execute(select(CorporateAccount).where(CorporateAccount.id == account_id))
    acct = aq.scalars().first()
    if not acct:
        raise HTTPException(status_code=404, detail="Corporate account not found")
    uq = await db.execute(select(User).where(User.phone_number == phone_number.strip()))
    target = uq.scalars().first()
    if not target:
        raise HTTPException(status_code=404, detail="No user found with this phone number")
    eq = await db.execute(select(CorporateMember).where(CorporateMember.user_id == target.id))
    if eq.scalars().first():
        raise HTTPException(status_code=409, detail="User already linked to a corporate account")
    member = CorporateMember(corporate_id=account_id, user_id=target.id, status="active")
    db.add(member)
    await db.commit()
    return RedirectResponse(url="/admin/corporate", status_code=303)


@router.post("/corporate/{account_id}/topup")
async def admin_corporate_topup(
    account_id: int,
    request: Request,
    amount: float = Form(...),
    db: AsyncSession = Depends(get_db),
    _: User = Depends(current_admin),
):
    from app.models import CorporateAccount
    from decimal import Decimal
    if amount <= 0:
        raise HTTPException(status_code=400, detail="Amount must be positive")
    aq = await db.execute(select(CorporateAccount).where(CorporateAccount.id == account_id))
    acct = aq.scalars().first()
    if not acct:
        raise HTTPException(status_code=404, detail="Corporate account not found")
    acct.balance = Decimal(str(acct.balance or 0)) + Decimal(str(amount))
    await db.commit()
    return RedirectResponse(url="/admin/corporate", status_code=303)


@router.get("/corporate/{account_id}/members")
async def admin_corporate_members_json(
    account_id: int,
    db: AsyncSession = Depends(get_db),
    _: User = Depends(current_admin),
):
    from app.models import CorporateMember
    q = await db.execute(
        select(CorporateMember)
        .options(selectinload(CorporateMember.user))
        .where(CorporateMember.corporate_id == account_id)
        .order_by(CorporateMember.id.asc())
    )
    members = q.scalars().all()
    return [
        {
            "id": m.id,
            "user_id": m.user_id,
            "phone_number": m.user.phone_number if m.user else "",
            "full_name": m.user.full_name if m.user else "",
            "status": m.status,
        }
        for m in members
    ]


@router.post("/corporate/{account_id}/members/{member_id}/delete")
@router.post("/corporate/{account_id}/members/{member_id}/remove")
@router.delete("/corporate/{account_id}/members/{member_id}")
async def admin_corporate_remove_member(
    account_id: int,
    member_id: int,
    request: Request,
    db: AsyncSession = Depends(get_db),
    _: User = Depends(current_admin),
):
    from app.models import CorporateAccount, CorporateMember
    aq = await db.execute(select(CorporateAccount).where(CorporateAccount.id == account_id))
    acct = aq.scalars().first()
    if not acct:
        raise HTTPException(status_code=404, detail="Corporate account not found")

    mq = await db.execute(
        select(CorporateMember).where(
            CorporateMember.id == member_id,
            CorporateMember.corporate_id == account_id,
        )
    )
    member = mq.scalars().first()
    if not member:
        uq = await db.execute(
            select(CorporateMember).where(
                CorporateMember.user_id == member_id,
                CorporateMember.corporate_id == account_id,
            )
        )
        member = uq.scalars().first()

    if not member:
        raise HTTPException(status_code=404, detail="Corporate member not found")

    await db.delete(member)
    await db.commit()

    accept = request.headers.get("accept", "")
    if "application/json" in accept or request.headers.get("x-requested-with") == "XMLHttpRequest":
        return JSONResponse({"success": True, "detail": "Member removed successfully"})

    return RedirectResponse(url="/admin/corporate", status_code=303)


@router.post("/corporate/{account_id}/edit")
async def admin_corporate_edit(
    account_id: int,
    request: Request,
    company_name: str = Form(...),
    billing_email: str = Form(""),
    db: AsyncSession = Depends(get_db),
    _: User = Depends(current_admin),
):
    from app.models import CorporateAccount
    company_name = company_name.strip()
    billing_email = billing_email.strip() or None
    if not company_name:
        raise HTTPException(status_code=400, detail="Company name cannot be empty")
    aq = await db.execute(select(CorporateAccount).where(CorporateAccount.id == account_id))
    acct = aq.scalars().first()
    if not acct:
        raise HTTPException(status_code=404, detail="Corporate account not found")
    acct.company_name = company_name
    acct.billing_email = billing_email
    await db.commit()
    return RedirectResponse(url="/admin/corporate", status_code=303)


@router.post("/corporate/{account_id}/delete")
async def admin_corporate_delete(
    account_id: int,
    request: Request,
    db: AsyncSession = Depends(get_db),
    _: User = Depends(require_superadmin_or_admin),
):
    from app.models import CorporateAccount
    aq = await db.execute(select(CorporateAccount).where(CorporateAccount.id == account_id))
    acct = aq.scalars().first()
    if not acct:
        raise HTTPException(status_code=404, detail="Corporate account not found")
    await db.delete(acct)
    await db.commit()
    return RedirectResponse(url="/admin/corporate", status_code=303)


# ===========================================================================
# Food Home layout — banners / categories / collections / deals
# (drives the customer Food home screen via GET /api/v1/food/home)
# ===========================================================================
FOOD_HOME_UPLOAD_DIR = os.path.join(current_dir, "static", "uploads", "food_home")
try:
    os.makedirs(FOOD_HOME_UPLOAD_DIR, exist_ok=True)
except OSError:
    pass


async def _save_food_home_image(photo: UploadFile | None) -> str | None:
    if photo is None or not photo.filename:
        return None
    ext = os.path.splitext(photo.filename)[1].lower()
    if ext not in ALLOWED_PHOTO_EXTS:
        raise HTTPException(status_code=400, detail="Image must be JPG, PNG, WEBP, or AVIF")
    data = await photo.read()
    if len(data) == 0:
        return None
    if len(data) > MAX_PHOTO_BYTES:
        raise HTTPException(status_code=400, detail="Image must be under 5 MB")
    from app.utils.image import process_image_upload
    data = process_image_upload(data, is_profile=False)
    import secrets
    fname = f"{secrets.token_hex(8)}{ext}"
    fpath = os.path.join(FOOD_HOME_UPLOAD_DIR, fname)
    with open(fpath, "wb") as f:
        f.write(data)
    return f"/static/uploads/food_home/{fname}"


@router.get("/food-home", response_class=HTMLResponse)
async def admin_food_home(
    request: Request,
    db: AsyncSession = Depends(get_db),
    _: User = Depends(current_admin),
):
    from app.models import (
        FoodBanner,
        FoodCategory,
        FoodCollection,
        FoodDeal,
        Restaurant,
        PromoCode,
        MarketAd,
    )

    banners = (
        await db.execute(select(FoodBanner).order_by(FoodBanner.display_order, FoodBanner.id))
    ).scalars().all()
    categories = (
        await db.execute(select(FoodCategory).order_by(FoodCategory.display_order, FoodCategory.id))
    ).scalars().all()
    collections = (
        await db.execute(
            select(FoodCollection)
            .options(selectinload(FoodCollection.restaurants))
            .order_by(FoodCollection.display_order, FoodCollection.id)
        )
    ).scalars().all()
    deals = (
        await db.execute(
            select(FoodDeal)
            .options(selectinload(FoodDeal.promo_code))
            .order_by(FoodDeal.display_order, FoodDeal.id)
        )
    ).scalars().all()
    restaurants = (
        await db.execute(
            select(Restaurant).where(Restaurant.is_active == True).order_by(Restaurant.name)  # noqa: E712
        )
    ).scalars().all()
    promos = (
        await db.execute(
            select(PromoCode).where(PromoCode.is_active == True).order_by(PromoCode.code)  # noqa: E712
        )
    ).scalars().all()
    
    restaurant_ads = (
        await db.execute(
            select(MarketAd)
            .options(selectinload(MarketAd.restaurant))
            .where(MarketAd.restaurant_id != None)
            .order_by(MarketAd.display_order, MarketAd.id.desc())
        )
    ).scalars().all()

    return templates.TemplateResponse(
        request,
        "food_home.html",
        {
            "request": request,
            "active_page": "food-home",
            "banners": banners,
            "restaurant_ads": restaurant_ads,
            "categories": categories,
            "collections": collections,
            "deals": deals,
            "restaurants": restaurants,
            "promos": promos,
        },
    )


@router.post("/food-home/ads/new")
async def admin_food_ad_new(
    restaurant_id: int | None = Form(None),
    radius_km: float = Form(5.0),
    image_url: str = Form(""),
    display_order: int = Form(0),
    is_active: str = Form("off"),
    link_type: str = Form("none"),
    link_value: str = Form(""),
    image: UploadFile | None = File(None),
    db: AsyncSession = Depends(get_db),
    _: User = Depends(current_admin),
):
    from app.models import MarketAd

    url = await _save_market_home_image(image) or (image_url.strip() or None)
    if not url:
        raise HTTPException(status_code=400, detail="An ad image (upload or URL) is required")
    db.add(
        MarketAd(
            restaurant_id=restaurant_id if restaurant_id and restaurant_id > 0 else None,
            image_url=url,
            radius_km=Decimal(str(radius_km)),
            display_order=int(display_order or 0),
            is_active=(is_active == "on"),
            link_type=link_type,
            link_value=link_value.strip() or None,
        )
    )
    await db.commit()
    return RedirectResponse(url="/admin/food-home", status_code=303)


# ---------- Banners ----------
@router.post("/food-home/banners/new")
async def admin_food_banner_new(
    title: str = Form(""),
    link_type: str = Form("none"),
    link_value: str = Form(""),
    image_url: str = Form(""),
    display_order: int = Form(0),
    is_active: str = Form("on"),
    image: UploadFile | None = File(None),
    db: AsyncSession = Depends(get_db),
    _: User = Depends(current_admin),
):
    from app.models import FoodBanner

    url = await _save_food_home_image(image) or (image_url.strip() or None)
    if not url:
        raise HTTPException(status_code=400, detail="A banner image (upload or URL) is required")
    db.add(
        FoodBanner(
            title=title.strip() or None,
            image_url=url,
            link_type=(link_type.strip() or "none"),
            link_value=link_value.strip() or None,
            display_order=int(display_order or 0),
            is_active=(is_active == "on"),
        )
    )
    await db.commit()
    return RedirectResponse(url="/admin/food-home", status_code=303)


@router.post("/food-home/banners/{id}/edit")
async def admin_food_banner_edit(
    id: int,
    title: str = Form(""),
    link_type: str = Form("none"),
    link_value: str = Form(""),
    image_url: str = Form(""),
    display_order: int = Form(0),
    image: UploadFile | None = File(None),
    db: AsyncSession = Depends(get_db),
    _: User = Depends(current_admin),
):
    from app.models import FoodBanner

    b = (await db.execute(select(FoodBanner).where(FoodBanner.id == id))).scalars().first()
    if not b:
        raise HTTPException(status_code=404, detail="Banner not found")
    b.title = title.strip() or None
    b.link_type = link_type.strip() or "none"
    b.link_value = link_value.strip() or None
    b.display_order = int(display_order or 0)
    new_url = await _save_food_home_image(image)
    if new_url:
        b.image_url = new_url
    elif image_url.strip():
        b.image_url = image_url.strip()
    await db.commit()
    return RedirectResponse(url="/admin/food-home", status_code=303)


@router.post("/food-home/banners/{id}/toggle")
async def admin_food_banner_toggle(
    id: int,
    db: AsyncSession = Depends(get_db),
    _: User = Depends(current_admin),
):
    from app.models import FoodBanner

    b = (await db.execute(select(FoodBanner).where(FoodBanner.id == id))).scalars().first()
    if b:
        b.is_active = not b.is_active
        await db.commit()
    return RedirectResponse(url="/admin/food-home", status_code=303)


@router.post("/food-home/banners/{id}/delete")
async def admin_food_banner_delete(
    id: int,
    db: AsyncSession = Depends(get_db),
    _: User = Depends(require_superadmin_or_admin),
):
    from app.models import FoodBanner

    b = (await db.execute(select(FoodBanner).where(FoodBanner.id == id))).scalars().first()
    if b:
        await db.delete(b)
        await db.commit()
    return RedirectResponse(url="/admin/food-home", status_code=303)


# ---------- Categories ----------
@router.post("/food-home/categories/new")
async def admin_food_category_new(
    name: str = Form(...),
    icon_url: str = Form(""),
    display_order: int = Form(0),
    is_active: str = Form("on"),
    image: UploadFile | None = File(None),
    db: AsyncSession = Depends(get_db),
    _: User = Depends(current_admin),
):
    from app.models import FoodCategory

    if not name.strip():
        raise HTTPException(status_code=400, detail="Category name is required")
    url = await _save_food_home_image(image) or (icon_url.strip() or None)
    db.add(
        FoodCategory(
            name=name.strip(),
            icon_url=url,
            display_order=int(display_order or 0),
            is_active=(is_active == "on"),
        )
    )
    await db.commit()
    return RedirectResponse(url="/admin/food-home", status_code=303)


@router.post("/food-home/categories/{id}/edit")
async def admin_food_category_edit(
    id: int,
    name: str = Form(...),
    icon_url: str = Form(""),
    display_order: int = Form(0),
    image: UploadFile | None = File(None),
    db: AsyncSession = Depends(get_db),
    _: User = Depends(current_admin),
):
    from app.models import FoodCategory

    c = (await db.execute(select(FoodCategory).where(FoodCategory.id == id))).scalars().first()
    if not c:
        raise HTTPException(status_code=404, detail="Category not found")
    c.name = name.strip() or c.name
    c.display_order = int(display_order or 0)
    new_url = await _save_food_home_image(image)
    if new_url:
        c.icon_url = new_url
    elif icon_url.strip():
        c.icon_url = icon_url.strip()
    await db.commit()
    return RedirectResponse(url="/admin/food-home", status_code=303)


@router.post("/food-home/categories/{id}/toggle")
async def admin_food_category_toggle(
    id: int,
    db: AsyncSession = Depends(get_db),
    _: User = Depends(current_admin),
):
    from app.models import FoodCategory

    c = (await db.execute(select(FoodCategory).where(FoodCategory.id == id))).scalars().first()
    if c:
        c.is_active = not c.is_active
        await db.commit()
    return RedirectResponse(url="/admin/food-home", status_code=303)


@router.post("/food-home/categories/{id}/delete")
async def admin_food_category_delete(
    id: int,
    db: AsyncSession = Depends(get_db),
    _: User = Depends(require_superadmin_or_admin),
):
    from app.models import FoodCategory

    c = (await db.execute(select(FoodCategory).where(FoodCategory.id == id))).scalars().first()
    if c:
        await db.delete(c)
        await db.commit()
    return RedirectResponse(url="/admin/food-home", status_code=303)


# ---------- Collections ----------
@router.post("/food-home/collections/new")
async def admin_food_collection_new(
    name: str = Form(...),
    icon: str = Form("local_fire_department"),
    color: str = Form("blue"),
    display_order: int = Form(0),
    is_active: str = Form("on"),
    db: AsyncSession = Depends(get_db),
    _: User = Depends(current_admin),
):
    from app.models import FoodCollection

    if not name.strip():
        raise HTTPException(status_code=400, detail="Collection name is required")
    db.add(
        FoodCollection(
            name=name.strip(),
            icon=icon.strip() or "local_fire_department",
            color=color.strip() or "blue",
            display_order=int(display_order or 0),
            is_active=(is_active == "on"),
        )
    )
    await db.commit()
    return RedirectResponse(url="/admin/food-home", status_code=303)


@router.post("/food-home/collections/{id}/edit")
async def admin_food_collection_edit(
    id: int,
    name: str = Form(...),
    icon: str = Form("local_fire_department"),
    color: str = Form("blue"),
    display_order: int = Form(0),
    db: AsyncSession = Depends(get_db),
    _: User = Depends(current_admin),
):
    from app.models import FoodCollection

    c = (await db.execute(select(FoodCollection).where(FoodCollection.id == id))).scalars().first()
    if not c:
        raise HTTPException(status_code=404, detail="Collection not found")
    c.name = name.strip() or c.name
    c.icon = icon.strip() or "local_fire_department"
    c.color = color.strip() or "blue"
    c.display_order = int(display_order or 0)
    await db.commit()
    return RedirectResponse(url="/admin/food-home", status_code=303)


@router.post("/food-home/collections/{id}/restaurants")
async def admin_food_collection_restaurants(
    id: int,
    restaurant_ids: list[int] = Form(default=[]),
    db: AsyncSession = Depends(get_db),
    _: User = Depends(current_admin),
):
    from app.models import FoodCollection, Restaurant

    c = (
        await db.execute(
            select(FoodCollection)
            .options(selectinload(FoodCollection.restaurants))
            .where(FoodCollection.id == id)
        )
    ).scalars().first()
    if not c:
        raise HTTPException(status_code=404, detail="Collection not found")
    chosen = []
    if restaurant_ids:
        chosen = (
            await db.execute(select(Restaurant).where(Restaurant.id.in_(restaurant_ids)))
        ).scalars().all()
    c.restaurants = list(chosen)
    await db.commit()
    return RedirectResponse(url="/admin/food-home", status_code=303)


@router.post("/food-home/collections/{id}/toggle")
async def admin_food_collection_toggle(
    id: int,
    db: AsyncSession = Depends(get_db),
    _: User = Depends(current_admin),
):
    from app.models import FoodCollection

    c = (await db.execute(select(FoodCollection).where(FoodCollection.id == id))).scalars().first()
    if c:
        c.is_active = not c.is_active
        await db.commit()
    return RedirectResponse(url="/admin/food-home", status_code=303)


@router.post("/food-home/collections/{id}/delete")
async def admin_food_collection_delete(
    id: int,
    db: AsyncSession = Depends(get_db),
    _: User = Depends(require_superadmin_or_admin),
):
    from app.models import FoodCollection

    c = (await db.execute(select(FoodCollection).where(FoodCollection.id == id))).scalars().first()
    if c:
        await db.delete(c)
        await db.commit()
    return RedirectResponse(url="/admin/food-home", status_code=303)


# ---------- Deals ----------
@router.post("/food-home/deals/new")
async def admin_food_deal_new(
    title: str = Form(...),
    subtitle: str = Form(""),
    color: str = Form("primary"),
    promo_code_id: str = Form(""),
    image_url: str = Form(""),
    display_order: int = Form(0),
    is_active: str = Form("on"),
    link_type: str = Form("none"),
    link_value: str = Form(""),
    image: UploadFile | None = File(None),
    db: AsyncSession = Depends(get_db),
    _: User = Depends(current_admin),
):
    from app.models import FoodDeal

    if not title.strip():
        raise HTTPException(status_code=400, detail="Deal title is required")
    url = await _save_food_home_image(image) or (image_url.strip() or None)
    db.add(
        FoodDeal(
            title=title.strip(),
            subtitle=subtitle.strip() or None,
            color=color.strip() or "primary",
            promo_code_id=int(promo_code_id) if promo_code_id.strip() else None,
            image_url=url,
            display_order=int(display_order or 0),
            is_active=(is_active == "on"),
            link_type=link_type,
            link_value=link_value.strip() or None,
        )
    )
    await db.commit()
    return RedirectResponse(url="/admin/food-home", status_code=303)


@router.post("/food-home/deals/{id}/edit")
async def admin_food_deal_edit(
    id: int,
    title: str = Form(...),
    subtitle: str = Form(""),
    color: str = Form("primary"),
    promo_code_id: str = Form(""),
    image_url: str = Form(""),
    display_order: int = Form(0),
    link_type: str = Form("none"),
    link_value: str = Form(""),
    image: UploadFile | None = File(None),
    db: AsyncSession = Depends(get_db),
    _: User = Depends(current_admin),
):
    from app.models import FoodDeal

    d = (await db.execute(select(FoodDeal).where(FoodDeal.id == id))).scalars().first()
    if not d:
        raise HTTPException(status_code=404, detail="Deal not found")
    d.title = title.strip() or d.title
    d.subtitle = subtitle.strip() or None
    d.color = color.strip() or "primary"
    d.promo_code_id = int(promo_code_id) if promo_code_id.strip() else None
    d.display_order = int(display_order or 0)
    d.link_type = link_type
    d.link_value = link_value.strip() or None
    new_url = await _save_food_home_image(image)
    if new_url:
        d.image_url = new_url
    elif image_url.strip():
        d.image_url = image_url.strip()
    await db.commit()
    return RedirectResponse(url="/admin/food-home", status_code=303)


@router.post("/food-home/deals/{id}/toggle")
async def admin_food_deal_toggle(
    id: int,
    db: AsyncSession = Depends(get_db),
    _: User = Depends(current_admin),
):
    from app.models import FoodDeal

    d = (await db.execute(select(FoodDeal).where(FoodDeal.id == id))).scalars().first()
    if d:
        d.is_active = not d.is_active
        await db.commit()
    return RedirectResponse(url="/admin/food-home", status_code=303)


@router.post("/food-home/deals/{id}/delete")
async def admin_food_deal_delete(
    id: int,
    db: AsyncSession = Depends(get_db),
    _: User = Depends(require_superadmin_or_admin),
):
    from app.models import FoodDeal

    d = (await db.execute(select(FoodDeal).where(FoodDeal.id == id))).scalars().first()
    if d:
        await db.delete(d)
        await db.commit()
    return RedirectResponse(url="/admin/food-home", status_code=303)


# ---------- Restaurant cuisine-category tagging (restaurant detail page) ----------
@router.post("/restaurants/{restaurant_id}/cuisine-categories")
async def admin_restaurant_set_cuisine_categories(
    restaurant_id: int,
    category_ids: list[int] = Form(default=[]),
    db: AsyncSession = Depends(get_db),
    _: User = Depends(current_admin),
):
    from app.models import Restaurant, FoodCategory

    r = (
        await db.execute(
            select(Restaurant)
            .options(selectinload(Restaurant.food_categories))
            .where(Restaurant.id == restaurant_id)
        )
    ).scalars().first()
    if not r:
        raise HTTPException(status_code=404, detail="Restaurant not found")
    chosen = []
    if category_ids:
        chosen = (
            await db.execute(select(FoodCategory).where(FoodCategory.id.in_(category_ids)))
        ).scalars().all()
    r.food_categories = list(chosen)
    await db.commit()
    return RedirectResponse(url=f"/admin/restaurants/{restaurant_id}", status_code=303)


# ---------- Driver Incentives Management ----------
@router.get("/incentives")
async def admin_incentives(
    request: Request,
    db: AsyncSession = Depends(get_db),
    _: User = Depends(current_admin),
):
    return RedirectResponse(url="/admin/settings?tab=incentives", status_code=307)


@router.post("/incentives/new")
async def admin_incentives_new(
    title: str = Form(...),
    limit_days: int = Form(...),
    trips_required: int = Form(...),
    reward_amount: float = Form(...),
    db: AsyncSession = Depends(get_db),
    _: User = Depends(current_admin),
):
    from app.models import DriverIncentive
    from decimal import Decimal
    new_inc = DriverIncentive(
        title=title.strip(),
        limit_days=limit_days,
        trips_required=trips_required,
        reward_amount=Decimal(str(reward_amount)),
        is_active=True,
    )
    db.add(new_inc)
    await db.commit()
    return RedirectResponse(url="/admin/settings?tab=incentives", status_code=303)


@router.post("/incentives/{id}/edit")
async def admin_incentives_edit(
    id: int,
    title: str = Form(...),
    limit_days: int = Form(...),
    trips_required: int = Form(...),
    reward_amount: float = Form(...),
    is_active: str = Form(""),
    db: AsyncSession = Depends(get_db),
    _: User = Depends(current_admin),
):
    from app.models import DriverIncentive
    from decimal import Decimal
    q = await db.execute(select(DriverIncentive).where(DriverIncentive.id == id))
    inc = q.scalars().first()
    if not inc:
        raise HTTPException(status_code=404, detail="Incentive not found")
    inc.title = title.strip()
    inc.limit_days = limit_days
    inc.trips_required = trips_required
    inc.reward_amount = Decimal(str(reward_amount))
    inc.is_active = (is_active == "on")
    await db.commit()
    return RedirectResponse(url="/admin/settings?tab=incentives", status_code=303)


@router.post("/incentives/{id}/delete")
async def admin_incentives_delete(
    id: int,
    db: AsyncSession = Depends(get_db),
    _: User = Depends(require_superadmin_or_admin),
):
    from app.models import DriverIncentive
    q = await db.execute(select(DriverIncentive).where(DriverIncentive.id == id))
    inc = q.scalars().first()
    if inc:
        await db.delete(inc)
        await db.commit()
    return RedirectResponse(url="/admin/settings?tab=incentives", status_code=303)


@router.get("/forbidden", response_class=HTMLResponse)
async def admin_forbidden(request: Request, _: User = Depends(current_admin)):
    return templates.TemplateResponse(request, "forbidden.html", {"request": request})


@router.get("/admins", response_class=HTMLResponse)
async def admin_list_admins(
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_superadmin_or_admin),
):
    q = await db.execute(select(User).where(User.role == UserRole.ADMIN).order_by(User.id.desc()))
    admins = q.scalars().all()
    return templates.TemplateResponse(
        request, "admins.html",
        {"request": request, "active_page": "settings", "admins": admins}
    )


@router.post("/admins/new")
async def admin_create_admin(
    phone_number: str = Form(...),
    full_name: str = Form(...),
    email: str = Form(...),
    admin_role: str = Form(...),
    password: str = Form("admin123"),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_superadmin_or_admin),
):
    # Non-superadmins cannot assign the superadmin role
    if (current_user.admin_role or "admin") != "superadmin":
        if admin_role == "superadmin":
            raise _AdminForbidden()

    # check if phone number exists
    existing = await db.execute(select(User).where(User.phone_number == phone_number))
    if existing.scalars().first():
        # Redirect back to admins page with error query parameter
        import urllib.parse
        return RedirectResponse(url=f"/admin/admins?error={urllib.parse.quote('Phone number already in use')}", status_code=303)

    new_admin = User(
        phone_number=phone_number,
        role=UserRole.ADMIN,
        admin_role=admin_role,
        full_name=full_name,
        email=email,
        password=password,
        is_active=True
    )
    db.add(new_admin)
    await db.commit()
    return RedirectResponse(url="/admin/admins", status_code=303)


@router.post("/admins/{admin_id}/edit")
async def admin_edit_admin(
    admin_id: int,
    full_name: str = Form(...),
    email: str = Form(...),
    admin_role: str = Form(...),
    password: str = Form(None),
    is_active: str = Form(""),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_superadmin_or_admin),
):
    q = await db.execute(select(User).where(User.id == admin_id, User.role == UserRole.ADMIN))
    admin = q.scalars().first()
    if not admin:
        raise HTTPException(status_code=404, detail="Admin user not found")

    # Non-superadmins cannot modify a superadmin or assign/change role to superadmin
    if (current_user.admin_role or "admin") != "superadmin":
        if (admin.admin_role or "admin") == "superadmin" or admin_role == "superadmin":
            raise _AdminForbidden()

    # A superadmin's role is permanent and cannot be changed to another role
    if (admin.admin_role or "admin") == "superadmin" and admin_role != "superadmin":
        import urllib.parse
        return RedirectResponse(
            url=f"/admin/admins?error={urllib.parse.quote('Superadmin role is permanent and cannot be changed')}",
            status_code=303
        )

    admin.full_name = full_name
    admin.email = email
    admin.admin_role = admin_role
    admin.is_active = (is_active == "on" or is_active == "1")
    if password and password.strip():
        admin.password = password.strip()

    await db.commit()
    return RedirectResponse(url="/admin/admins", status_code=303)


@router.post("/admins/{admin_id}/delete")
async def admin_delete_admin(
    admin_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_superadmin_or_admin),
):
    if admin_id == current_user.id:
        import urllib.parse
        return RedirectResponse(url=f"/admin/admins?error={urllib.parse.quote('You cannot delete yourself')}", status_code=303)

    q = await db.execute(select(User).where(User.id == admin_id, User.role == UserRole.ADMIN))
    admin = q.scalars().first()
    if admin:
        # Non-superadmins cannot delete a superadmin account
        if (current_user.admin_role or "admin") != "superadmin":
            if (admin.admin_role or "admin") == "superadmin":
                raise _AdminForbidden()
        await db.delete(admin)
        await db.commit()
    return RedirectResponse(url="/admin/admins", status_code=303)



# --- SURGE ZONES UI ---
from app.models import SurgeZone

# ---------- Launch locations: commission-free periods (Phase 2, feature 02) ----------
@router.get("/launch-locations", response_class=HTMLResponse)
async def admin_launch_locations(
    request: Request,
    edit: int = 0,
    error: str = "",
    db: AsyncSession = Depends(get_db),
    _: User = Depends(require_superadmin),
):
    from app.models import LaunchLocation
    from app.services.district_service import DISTRICTS
    from app.services.launch_service import LAUNCH_SERVICES, status_of, today_lk

    locs = (await db.execute(select(LaunchLocation).order_by(desc(LaunchLocation.start_date), desc(LaunchLocation.id)))).scalars().all()
    today = today_lk()
    rows = [{"loc": l, "status": status_of(l, today), "days_left": (l.end_date - today).days + 1,
             "starts_in": (l.start_date - today).days} for l in locs]
    current = next((l for l in locs if l.id == edit), None)
    summary = await fin.launch_location_summary(db)
    for r in rows:
        r["summary"] = summary.get(r["loc"].id, {"jobs": 0, "trips": 0, "orders": 0, "income": 0.0,
                                                 "driver_earnings": 0.0, "waived": 0.0})
    return templates.TemplateResponse(
        request, "launch_locations.html",
        {"request": request, "active_page": "launch_locations", "rows": rows, "current": current,
         "districts": DISTRICTS, "services": LAUNCH_SERVICES, "today": today.isoformat(), "error": error,
         "gmap_key": (settings.GOOGLE_MAPS_BROWSER_KEY or settings.GOOGLE_MAPS_API_KEY or "")},
    )


@router.post("/launch-locations/save")
async def admin_launch_locations_save(
    request: Request,
    db: AsyncSession = Depends(get_db),
    _: User = Depends(require_superadmin),
):
    import json as _json
    from datetime import date
    from app.models import LaunchLocation
    from app.services.district_service import DISTRICTS
    from app.services.launch_service import LAUNCH_SERVICES

    form = await request.form()
    loc_id = int(form.get("id") or 0)
    back = f"/admin/launch-locations?edit={loc_id}" if loc_id else "/admin/launch-locations?edit=-1"

    def fail(msg):
        return RedirectResponse(url=back + "&error=" + urllib.parse.quote(msg), status_code=303)

    name = str(form.get("name") or "").strip()
    kind = str(form.get("kind") or "district")
    district = str(form.get("district") or "")
    services = [x for x in form.getlist("services") if x in LAUNCH_SERVICES]
    try:
        start = date.fromisoformat(str(form.get("start_date")))
        end = date.fromisoformat(str(form.get("end_date")))
    except ValueError:
        return fail("Please give a start and end date.")
    coords = None
    if not name:
        return fail("Please give the launch location a name.")
    if kind == "district":
        if district not in DISTRICTS:
            return fail("Please choose a district.")
    elif kind == "area":
        try:
            coords = _json.loads(str(form.get("coordinates") or "[]"))
            coords = [{"lat": float(p["lat"]), "lng": float(p["lng"])} for p in coords]
        except (ValueError, KeyError, TypeError):
            coords = []
        if len(coords) < 3:
            return fail("Please draw the area on the map (at least 3 points).")
        district = None
    else:
        return fail("Unknown area type.")
    if end < start:
        return fail("The end date can't be before the start date.")
    if not services:
        return fail("Tick at least one service.")

    loc = None
    if loc_id:
        loc = (await db.execute(select(LaunchLocation).where(LaunchLocation.id == loc_id))).scalars().first()
    if loc is None:
        loc = LaunchLocation()
        db.add(loc)
    loc.name, loc.kind, loc.district, loc.coordinates = name, kind, district, coords
    loc.start_date, loc.end_date, loc.services = start, end, services
    loc.waive_delivery_cut = form.get("waive_delivery_cut") == "on"
    loc.waive_merchant_commission = False  # merchants always pay their commission (owner's decision)
    loc.is_active = form.get("is_active") == "on"
    await db.commit()
    return RedirectResponse(url="/admin/launch-locations", status_code=303)


@router.post("/launch-locations/{loc_id}/delete")
async def admin_launch_locations_delete(
    loc_id: int,
    db: AsyncSession = Depends(get_db),
    _: User = Depends(require_superadmin),
):
    from app.models import LaunchLocation

    loc = (await db.execute(select(LaunchLocation).where(LaunchLocation.id == loc_id))).scalars().first()
    if loc is not None:
        await db.delete(loc)
        await db.commit()
    return RedirectResponse(url="/admin/launch-locations", status_code=303)


@router.get("/surge-zones", response_class=HTMLResponse)
async def surge_zones_page(request: Request, db: AsyncSession = Depends(get_db), admin_user: User = Depends(current_admin)):
    q = await db.execute(select(SurgeZone).order_by(desc(SurgeZone.id)))
    zones_objs = q.scalars().all()
    
    zones = [
        {
            "id": z.id,
            "name": z.name,
            "flat_extra_charge": float(z.flat_extra_charge) if z.flat_extra_charge is not None else 0.0,
            "start_time": z.start_time,
            "end_time": z.end_time,
            "is_active": z.is_active,
            "coordinates": z.coordinates,
            "color": z.color,
        }
        for z in zones_objs
    ]

    # Need GOOGLE_MAPS_API_KEY
    gmap_key = (settings.GOOGLE_MAPS_BROWSER_KEY or settings.GOOGLE_MAPS_API_KEY or "")
    return templates.TemplateResponse("surge_zones.html", {
        "request": request,
        "admin": admin_user,
        "zones": zones,
        "gmap_key": gmap_key,
    })


@router.get("/custom-fare-zones", response_class=HTMLResponse)
async def custom_fare_zones_page(request: Request, db: AsyncSession = Depends(get_db), admin_user: User = Depends(current_admin)):
    from app.models import CustomFareZone, FareSetting
    q = await db.execute(select(CustomFareZone).order_by(desc(CustomFareZone.id)))
    zones_objs = q.scalars().all()

    vq = await db.execute(
        select(FareSetting)
        .where(FareSetting.service_type != "courier")
        .order_by(FareSetting.display_order, FareSetting.id)
    )
    vehicles = [
        {
            "service_type": v.service_type,
            "display_name": v.display_name or v.service_type.title(),
            "base_fare": float(v.base_fare or 0),
            "min_fare": float(v.min_fare or 0),
            "search_radius_km": int(v.search_radius_km or 10),
            "per_km_rate": float(v.per_km_rate or 0),
        }
        for v in vq.scalars().all()
    ]
    if not vehicles:
        vehicles = [
            {"service_type": "tuk", "display_name": "Tuk-Tuk", "base_fare": 100.0, "min_fare": 100.0, "search_radius_km": 5, "per_km_rate": 80.0},
            {"service_type": "car", "display_name": "Standard Car", "base_fare": 200.0, "min_fare": 200.0, "search_radius_km": 8, "per_km_rate": 120.0},
            {"service_type": "van", "display_name": "Van", "base_fare": 350.0, "min_fare": 350.0, "search_radius_km": 10, "per_km_rate": 150.0},
            {"service_type": "bike", "display_name": "Motorbike", "base_fare": 80.0, "min_fare": 80.0, "search_radius_km": 4, "per_km_rate": 60.0},
            {"service_type": "delivery", "display_name": "Flash Delivery", "base_fare": 100.0, "min_fare": 100.0, "search_radius_km": 6, "per_km_rate": 70.0},
        ]

    zones = [
        {
            "id": z.id,
            "name": z.name,
            "coordinates": z.coordinates,
            "color": z.color or "#2563eb",
            "is_active": z.is_active,
            "exempt_peak_surge": z.exempt_peak_surge,
            "rates": z.rates or {},
            "created_at": z.created_at.strftime("%Y-%m-%d %H:%M") if z.created_at else "",
        }
        for z in zones_objs
    ]

    gmap_key = (settings.GOOGLE_MAPS_BROWSER_KEY or settings.GOOGLE_MAPS_API_KEY or "")
    return templates.TemplateResponse("custom_fare_zones.html", {
        "request": request,
        "admin": admin_user,
        "zones": zones,
        "vehicles": vehicles,
        "gmap_key": gmap_key,
        "active_page": "custom_fare_zones",
    })


@router.get("/referrals", response_class=HTMLResponse)
async def admin_referrals(
    request: Request,
    page: int = 1,
    search: str = "",
    status: str = "all",
    start: str = "",
    end: str = "",
    db: AsyncSession = Depends(get_db),
    _: User = Depends(current_admin),
):
    from app.models import ReferralBonus, User, ReferralStatus
    from sqlalchemy.orm import joinedload, aliased
    from sqlalchemy import and_, or_, func, select, desc
    
    ReferrerUser = aliased(User, name="referrer_user")
    ReferredUser = aliased(User, name="referred_user")

    # Global summary stats
    stats_q = await db.execute(
        select(
            func.count(ReferralBonus.id),
            func.count(ReferralBonus.id).filter(ReferralBonus.status == ReferralStatus.completed),
            func.count(ReferralBonus.id).filter(ReferralBonus.status == ReferralStatus.pending),
            func.coalesce(func.sum(ReferralBonus.referrer_amount).filter(ReferralBonus.status == ReferralStatus.completed), 0),
        )
    )
    stat_total, stat_completed, stat_pending, stat_paid_amount = stats_q.one()

    # Filter conditions
    conditions = []

    if search and search.strip():
        s_term = f"%{search.strip()}%"
        conditions.append(
            or_(
                ReferrerUser.full_name.ilike(s_term),
                ReferrerUser.phone_number.ilike(s_term),
                ReferrerUser.referral_code.ilike(s_term),
                ReferredUser.full_name.ilike(s_term),
                ReferredUser.phone_number.ilike(s_term),
                ReferredUser.referral_code.ilike(s_term),
            )
        )

    if status and status != "all":
        try:
            status_enum = ReferralStatus(status.lower())
            conditions.append(ReferralBonus.status == status_enum)
        except ValueError:
            pass

    if start:
        try:
            start_dt = datetime.strptime(start.strip(), "%Y-%m-%d").replace(tzinfo=timezone.utc, hour=0, minute=0, second=0, microsecond=0)
            conditions.append(ReferralBonus.created_at >= start_dt)
        except ValueError:
            pass
    if end:
        try:
            end_dt = datetime.strptime(end.strip(), "%Y-%m-%d").replace(tzinfo=timezone.utc, hour=23, minute=59, second=59, microsecond=0)
            conditions.append(ReferralBonus.created_at <= end_dt)
        except ValueError:
            pass

    # Count matching query
    count_stmt = (
        select(func.count(ReferralBonus.id))
        .outerjoin(ReferrerUser, ReferralBonus.referrer_user_id == ReferrerUser.id)
        .outerjoin(ReferredUser, ReferralBonus.referred_user_id == ReferredUser.id)
    )
    if conditions:
        count_stmt = count_stmt.where(and_(*conditions))
    
    total_count = (await db.execute(count_stmt)).scalar() or 0

    limit = 20
    page = max(1, page)
    total_pages = max(1, (total_count + limit - 1) // limit)
    if page > total_pages and total_count > 0:
        page = total_pages
    offset = (page - 1) * limit

    data_stmt = (
        select(ReferralBonus)
        .outerjoin(ReferrerUser, ReferralBonus.referrer_user_id == ReferrerUser.id)
        .outerjoin(ReferredUser, ReferralBonus.referred_user_id == ReferredUser.id)
        .options(joinedload(ReferralBonus.referrer), joinedload(ReferralBonus.referred))
        .order_by(ReferralBonus.created_at.desc())
        .offset(offset)
        .limit(limit)
    )
    if conditions:
        data_stmt = data_stmt.where(and_(*conditions))

    q = await db.execute(data_stmt)
    bonuses = q.scalars().all()

    start_idx = (page - 1) * limit + 1 if total_count > 0 else 0
    end_idx = min(page * limit, total_count)
    page_range = list(range(max(1, page - 3), min(total_pages, page + 3) + 1))

    s = await _get_or_create_settings(db)
    
    return templates.TemplateResponse(
        request, "referrals.html",
        {
            "request": request,
            "active_page": "referrals",
            "bonuses": bonuses,
            "s": s,
            "saved": request.query_params.get("saved") == "1",
            "page": page,
            "total_pages": total_pages,
            "total_count": total_count,
            "start_idx": start_idx,
            "end_idx": end_idx,
            "page_range": page_range,
            "search": search,
            "status": status,
            "start_date": start,
            "end_date": end,
            "stat_total": stat_total,
            "stat_completed": stat_completed,
            "stat_pending": stat_pending,
            "stat_paid_amount": stat_paid_amount,
        },
    )


@router.post("/referrals/settings")
async def admin_referrals_settings_save(
    referral_referrer_amount: float = Form(300.00),
    referral_referred_amount: float = Form(300.00),
    db: AsyncSession = Depends(get_db),
    _: User = Depends(current_admin),
):
    from decimal import Decimal
    s = await _get_or_create_settings(db)
    s.referral_referrer_amount = Decimal(str(referral_referrer_amount))
    s.referral_referred_amount = Decimal(str(referral_referred_amount))
    await db.commit()
    return RedirectResponse(url="/admin/referrals?saved=1", status_code=303)


# ============================================================================
# CAREERS & JOB ROLES MANAGEMENT
# ============================================================================

def _slugify(text: str) -> str:
    import re
    s = re.sub(r"[^\w\s-]", "", text.lower()).strip()
    return re.sub(r"[-\s]+", "-", s)


@router.get("/jobs", response_class=HTMLResponse)
async def admin_jobs_list(
    request: Request,
    q: str | None = None,
    department: str | None = None,
    status: str | None = None,
    db: AsyncSession = Depends(get_db),
    _: User = Depends(current_admin),
):
    from app.models import JobOpening, JobApplication
    from sqlalchemy.orm import selectinload

    stmt = select(JobOpening).options(selectinload(JobOpening.applications))

    if q and q.strip():
        term = f"%{q.strip()}%"
        stmt = stmt.where((JobOpening.title.ilike(term)) | (JobOpening.department.ilike(term)) | (JobOpening.location.ilike(term)))

    if department and department.strip():
        stmt = stmt.where(JobOpening.department == department.strip())

    if status == "active":
        stmt = stmt.where(JobOpening.is_active == True)
    elif status == "inactive":
        stmt = stmt.where(JobOpening.is_active == False)

    stmt = stmt.order_by(JobOpening.display_order.asc(), JobOpening.created_at.desc())
    res = await db.execute(stmt)
    jobs = res.scalars().all()

    # Get distinct departments for filter dropdown
    dept_res = await db.execute(select(JobOpening.department).distinct())
    departments = [d[0] for d in dept_res.all() if d[0]]

    # Stats
    total_jobs = (await db.execute(select(func.count(JobOpening.id)))).scalar() or 0
    active_jobs = (await db.execute(select(func.count(JobOpening.id)).where(JobOpening.is_active == True))).scalar() or 0
    total_apps = (await db.execute(select(func.count(JobApplication.id)))).scalar() or 0

    return templates.TemplateResponse(
        request,
        "jobs.html",
        {
            "request": request,
            "active_page": "jobs",
            "jobs": jobs,
            "departments": departments,
            "q": q or "",
            "selected_department": department or "",
            "selected_status": status or "",
            "total_jobs": total_jobs,
            "active_jobs": active_jobs,
            "total_apps": total_apps,
            "saved": request.query_params.get("saved") == "1",
            "deleted": request.query_params.get("deleted") == "1",
        },
    )


@router.get("/jobs/new", response_class=HTMLResponse)
async def admin_jobs_new_form(
    request: Request,
    _: User = Depends(current_admin),
):
    return templates.TemplateResponse(
        request,
        "job_new.html",
        {
            "request": request,
            "active_page": "jobs",
            "error": None,
            "form": {
                "location": "Colombo",
                "employment_type": "Full Time",
                "apply_email": "mail@ziggo.lk",
                "display_order": 0,
                "is_active": "on",
            },
        },
    )


@router.post("/jobs/new")
async def admin_jobs_new_submit(
    request: Request,
    title: str = Form(...),
    department: str = Form(...),
    location: str = Form("Colombo"),
    employment_type: str = Form("Full Time"),
    overview: str = Form(""),
    responsibilities: str = Form(""),
    requirements: str = Form(""),
    preferred_qualifications: str = Form(""),
    apply_email: str = Form("mail@ziggo.lk"),
    apply_url: str = Form(""),
    display_order: int = Form(0),
    is_active: str | None = Form(None),
    poster_image: UploadFile | None = File(None),
    db: AsyncSession = Depends(get_db),
    _: User = Depends(current_admin),
):
    from app.models import JobOpening
    import secrets

    title_clean = title.strip()
    if not title_clean:
        return templates.TemplateResponse(
            request, "job_new.html",
            {"request": request, "active_page": "jobs", "error": "Job title is required", "form": dict(await request.form())},
            status_code=400,
        )

    base_slug = _slugify(title_clean)
    if not base_slug:
        base_slug = f"job-{secrets.token_hex(4)}"

    # Ensure unique slug
    slug = base_slug
    idx = 1
    while True:
        existing = (await db.execute(select(JobOpening).where(JobOpening.slug == slug))).scalars().first()
        if not existing:
            break
        idx += 1
        slug = f"{base_slug}-{idx}"

    poster_url = await _save_job_poster_image(poster_image)

    job = JobOpening(
        title=title_clean,
        slug=slug,
        department=department.strip(),
        location=location.strip() or "Colombo",
        employment_type=employment_type.strip() or "Full Time",
        overview=overview.strip() or None,
        responsibilities=responsibilities.strip() or None,
        requirements=requirements.strip() or None,
        preferred_qualifications=preferred_qualifications.strip() or None,
        apply_email=apply_email.strip() or "mail@ziggo.lk",
        apply_url=apply_url.strip() or None,
        poster_image=poster_url,
        display_order=display_order,
        is_active=bool(is_active),
    )
    db.add(job)
    await db.commit()

    return RedirectResponse(url="/admin/jobs?saved=1", status_code=303)


@router.get("/jobs/{job_id}/edit", response_class=HTMLResponse)
async def admin_jobs_edit_form(
    request: Request,
    job_id: int,
    db: AsyncSession = Depends(get_db),
    _: User = Depends(current_admin),
):
    from app.models import JobOpening

    res = await db.execute(select(JobOpening).where(JobOpening.id == job_id))
    job = res.scalars().first()
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")

    return templates.TemplateResponse(
        request,
        "job_edit.html",
        {
            "request": request,
            "active_page": "jobs",
            "job": job,
            "error": None,
        },
    )


@router.post("/jobs/{job_id}/edit")
async def admin_jobs_edit_submit(
    request: Request,
    job_id: int,
    title: str = Form(...),
    department: str = Form(...),
    location: str = Form("Colombo"),
    employment_type: str = Form("Full Time"),
    overview: str = Form(""),
    responsibilities: str = Form(""),
    requirements: str = Form(""),
    preferred_qualifications: str = Form(""),
    apply_email: str = Form("mail@ziggo.lk"),
    apply_url: str = Form(""),
    display_order: int = Form(0),
    is_active: str | None = Form(None),
    poster_image: UploadFile | None = File(None),
    remove_poster: str | None = Form(None),
    db: AsyncSession = Depends(get_db),
    _: User = Depends(current_admin),
):
    from app.models import JobOpening

    res = await db.execute(select(JobOpening).where(JobOpening.id == job_id))
    job = res.scalars().first()
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")

    new_title = title.strip()
    if new_title and new_title != job.title:
        base_slug = _slugify(new_title)
        if not base_slug:
            base_slug = f"job-{job.id}"
        slug = base_slug
        idx = 1
        while True:
            existing = (await db.execute(select(JobOpening).where(JobOpening.slug == slug, JobOpening.id != job.id))).scalars().first()
            if not existing:
                break
            idx += 1
            slug = f"{base_slug}-{idx}"
        job.slug = slug

    if remove_poster:
        job.poster_image = None
    if poster_image and poster_image.filename:
        new_poster_url = await _save_job_poster_image(poster_image)
        if new_poster_url:
            job.poster_image = new_poster_url

    job.title = new_title
    job.department = department.strip()
    job.location = location.strip() or "Colombo"
    job.employment_type = employment_type.strip() or "Full Time"
    job.overview = overview.strip() or None
    job.responsibilities = responsibilities.strip() or None
    job.requirements = requirements.strip() or None
    job.preferred_qualifications = preferred_qualifications.strip() or None
    job.apply_email = apply_email.strip() or "mail@ziggo.lk"
    job.apply_url = apply_url.strip() or None
    job.display_order = display_order
    job.is_active = bool(is_active)

    await db.commit()
    return RedirectResponse(url=f"/admin/jobs/{job_id}/edit?success=Job+updated+successfully", status_code=303)


@router.post("/jobs/{job_id}/toggle-status")
async def admin_jobs_toggle_status(
    job_id: int,
    db: AsyncSession = Depends(get_db),
    _: User = Depends(current_admin),
):
    from app.models import JobOpening

    res = await db.execute(select(JobOpening).where(JobOpening.id == job_id))
    job = res.scalars().first()
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")

    job.is_active = not job.is_active
    await db.commit()
    return RedirectResponse(url="/admin/jobs?saved=1", status_code=303)


@router.post("/jobs/{job_id}/delete")
async def admin_jobs_delete(
    job_id: int,
    db: AsyncSession = Depends(get_db),
    _: User = Depends(require_superadmin_or_admin),
):
    from app.models import JobOpening

    res = await db.execute(select(JobOpening).where(JobOpening.id == job_id))
    job = res.scalars().first()
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")

    await db.delete(job)
    await db.commit()
    return RedirectResponse(url="/admin/jobs?deleted=1", status_code=303)


@router.get("/jobs/applications", response_class=HTMLResponse)
async def admin_jobs_applications(
    request: Request,
    job_id: int | None = None,
    db: AsyncSession = Depends(get_db),
    _: User = Depends(current_admin),
):
    from app.models import JobOpening, JobApplication
    from sqlalchemy.orm import joinedload

    stmt = select(JobApplication).options(joinedload(JobApplication.job)).order_by(JobApplication.created_at.desc())
    if job_id:
        stmt = stmt.where(JobApplication.job_id == job_id)

    res = await db.execute(stmt)
    applications = res.scalars().all()

    # Get list of jobs for filtering
    jobs_res = await db.execute(select(JobOpening).order_by(JobOpening.title.asc()))
    all_jobs = jobs_res.scalars().all()

    return templates.TemplateResponse(
        request,
        "job_applications.html",
        {
            "request": request,
            "active_page": "jobs",
            "applications": applications,
            "all_jobs": all_jobs,
            "selected_job_id": job_id,
        },
    )


