from datetime import timedelta

from fastapi import APIRouter, Body, Depends, HTTPException, Request, status
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import delete, select, update
from sqlalchemy.orm import selectinload

from ...config import settings
from ...database import get_db
from ...models import User, UserRole, Customer, Driver
from ...schemas import OTPRequest, OTPVerify, OTPResponse, Token, UserResponse, SwitchRoleRequest
from ...services.auth_service import (
    create_access_token,
    create_and_send_otp,
    verify_otp_code,
    get_current_user,
)

router = APIRouter()


def _normalize_phone(raw: str) -> str:
    cleaned = raw.strip().replace(" ", "").replace("-", "")
    if cleaned.startswith("+94"):
        cleaned = "0" + cleaned[3:]
    elif cleaned.startswith("94") and len(cleaned) == 11:
        cleaned = "0" + cleaned[2:]
    elif len(cleaned) == 9 and not cleaned.startswith("0"):
        cleaned = "0" + cleaned
    elif len(cleaned) > 10:
        cleaned = cleaned[-10:]
    return cleaned


@router.get("/check-phone")
async def check_phone(phone_number: str, db: AsyncSession = Depends(get_db)):
    clean_phone = _normalize_phone(phone_number)

    result = await db.execute(
        select(User).where(User.phone_number.in_([phone_number, clean_phone]))
    )
    user = result.scalars().first()

    if user and not getattr(user, "is_preregistered", False):
        return {
            "registered": True,
            "role": user.role.value if hasattr(user.role, "value") else str(user.role),
            "message": "This phone number is already registered. Please sign in.",
        }

    return {"registered": False}


@router.post("/send-otp", response_model=OTPResponse)
async def send_otp(request: OTPRequest, db: AsyncSession = Depends(get_db)):
    clean_phone = _normalize_phone(request.phone_number)
    result = await db.execute(
        select(User).where(User.phone_number.in_([request.phone_number, clean_phone]))
    )
    user = result.scalars().first()

    if request.purpose == "register" and user and not getattr(user, "is_preregistered", False):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="This phone number is already registered. Please sign in.",
        )

    if user and getattr(user, "is_preregistered", False):
        user.is_preregistered = False
        await db.commit()
        await db.refresh(user)

        expires = timedelta(minutes=settings.ACCESS_TOKEN_EXPIRE_MINUTES)
        token = create_access_token(
            data={"sub": user.phone_number, "role": user.role.value},
            expires_delta=expires,
        )
        return OTPResponse(
            message="OTP bypassed for pre-registered user",
            otp_bypass=True,
            access_token=token,
            user_id=user.id,
            role=user.role,
        )

    code = await create_and_send_otp(db, request.phone_number)
    return OTPResponse(
        message="OTP sent successfully",
        dev_otp=code if settings.DEV_MODE else None,
    )


@router.post("/verify-otp", response_model=Token)
async def verify_otp(request: OTPVerify, db: AsyncSession = Depends(get_db)):
    ok = await verify_otp_code(db, request.phone_number, request.otp)
    if not ok:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or expired OTP",
        )

    result = await db.execute(
        select(User)
        .where(User.phone_number == request.phone_number)
        .options(
            selectinload(User.customer_profile),
            selectinload(User.driver_profile),
        )
    )
    user = result.scalars().first()
    is_new = user is None

    if user and not user.is_active:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Your account has been deactivated. Please contact support.",
        )

    if not user:
        user = User(
            phone_number=request.phone_number,
            role=request.role,
            full_name=request.full_name.strip() if request.full_name else None,
            is_active=True,
        )
        db.add(user)
        await db.flush()

        if request.role == UserRole.CUSTOMER:
            db.add(Customer(user_id=user.id))
        elif request.role == UserRole.DRIVER:
            db.add(Driver(user_id=user.id))

        await db.commit()
        await db.refresh(user)

        if request.role == UserRole.DRIVER:
            try:
                from ...services.ws_manager import manager
                await manager.publish("admin_live", "driver_joined", {
                    "driver_id": None,
                    "driver_name": user.full_name or "New Driver",
                    "phone": user.phone_number,
                    "status": "pending",
                })
            except Exception as e:
                print(f"[ws] driver_joined publish error: {e}")
    else:
        # Existing user — handle role switching.
        #
        # Customer <-> Driver: allow the same phone to operate as both.
        # When a customer logs in as driver (or vice versa), auto-create
        # the missing profile and switch the active role.
        #
        switchable_roles = {
            UserRole.CUSTOMER,
            UserRole.DRIVER,
            UserRole.RESTAURANT_OWNER,
            UserRole.MARKET_OWNER,
        }

        roles_match = user.role == request.role

        if not roles_match:
            # Allow switching among switchable roles (customer, driver, restaurant_owner, market_owner)
            if user.role in switchable_roles and request.role in switchable_roles:
                # Auto-create the missing profile for the requested role
                if request.role == UserRole.DRIVER and not user.driver_profile:
                    db.add(Driver(user_id=user.id, is_online=False))
                elif request.role == UserRole.CUSTOMER and not user.customer_profile:
                    db.add(Customer(user_id=user.id))

                # Manage driver online status on role switch:
                # If switching to customer (passenger), ensure driver profile goes offline.
                # If switching to driver, only set online if already approved.
                if request.role == UserRole.CUSTOMER and user.driver_profile:
                    user.driver_profile.is_online = False
                    from ...services.driver_wallet_service import end_online_session
                    await end_online_session(db, user.driver_profile.id)
                elif request.role == UserRole.DRIVER and user.driver_profile:
                    if user.driver_profile.is_approved:
                        user.driver_profile.is_online = True
                        from ...services.driver_wallet_service import start_online_session
                        await start_online_session(db, user.driver_profile.id)
                    else:
                        user.driver_profile.is_online = False
                        from ...services.driver_wallet_service import end_online_session
                        await end_online_session(db, user.driver_profile.id)

                # Switch the user's active role
                user.role = request.role
                await db.commit()
                await db.refresh(user)
            else:
                if user.role == UserRole.RESTAURANT_OWNER:
                    raise HTTPException(
                        status_code=status.HTTP_409_CONFLICT,
                        detail="This phone number is registered to a Restaurant. Please log in using the 'Run a Restaurant' portal.",
                    )
                if user.role == UserRole.MARKET_OWNER:
                    raise HTTPException(
                        status_code=status.HTTP_409_CONFLICT,
                        detail="This phone number is registered to a Market. Please log in using the 'Manage Market Place' portal.",
                    )
                if request.role in {UserRole.RESTAURANT_OWNER, UserRole.MARKET_OWNER}:
                    raise HTTPException(
                        status_code=status.HTTP_409_CONFLICT,
                        detail=f"This account is registered as a {user.role.value}. Please register your merchant account or contact support.",
                    )
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail=f"Phone already registered as {user.role.value}",
                )

    expires = timedelta(minutes=settings.ACCESS_TOKEN_EXPIRE_MINUTES)
    token = create_access_token(
        data={"sub": user.phone_number, "role": user.role.value},
        expires_delta=expires,
    )
    return Token(access_token=token, user_id=user.id, role=user.role, is_new=is_new)


@router.post("/switch-role", response_model=Token)
async def switch_role(
    request: SwitchRoleRequest,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """Switch the active role between switchable roles (customer, driver, etc.).
    
    Auto-provisions the required profile (Customer or Driver) if it doesn't exist,
    takes the driver offline when switching to customer mode, sets the driver online
    when switching to driver mode, and returns a new JWT token scoped to the target role.
    """
    switchable_roles = {
        UserRole.CUSTOMER,
        UserRole.DRIVER,
        UserRole.RESTAURANT_OWNER,
        UserRole.MARKET_OWNER,
    }
    if request.role not in switchable_roles:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Role '{request.role.value}' is not switchable.",
        )

    # 1. Profile auto-creation & state transition
    if request.role == UserRole.CUSTOMER:
        cq = await db.execute(select(Customer).where(Customer.user_id == user.id))
        customer_prof = cq.scalars().first()
        if not customer_prof:
            customer_prof = Customer(user_id=user.id)
            db.add(customer_prof)

        # If switching to customer, take driver profile offline
        dq = await db.execute(select(Driver).where(Driver.user_id == user.id))
        driver_prof = dq.scalars().first()
        if driver_prof:
            driver_prof.is_online = False
            from ...services.driver_wallet_service import end_online_session
            await end_online_session(db, driver_prof.id)

    elif request.role == UserRole.DRIVER:
        dq = await db.execute(select(Driver).where(Driver.user_id == user.id))
        driver_prof = dq.scalars().first()
        if not driver_prof:
            driver_prof = Driver(user_id=user.id, is_online=False)
            db.add(driver_prof)
        else:
            # When switching back to driver mode, only go online if approved
            if driver_prof.is_approved:
                driver_prof.is_online = True
                from ...services.driver_wallet_service import start_online_session
                await start_online_session(db, driver_prof.id)
            else:
                driver_prof.is_online = False
                from ...services.driver_wallet_service import end_online_session
                await end_online_session(db, driver_prof.id)

    # 2. Update user's active role
    user.role = request.role
    await db.commit()
    await db.refresh(user)

    expires = timedelta(minutes=settings.ACCESS_TOKEN_EXPIRE_MINUTES)
    token = create_access_token(
        data={"sub": user.phone_number, "role": user.role.value},
        expires_delta=expires,
    )
    return Token(access_token=token, user_id=user.id, role=user.role, is_new=False)


@router.put("/fcm-token")
async def update_fcm_token(
    request: Request,
    payload: dict = Body(...),
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """Save the device's FCM token on the user row and per-device token table.

    The Flutter app calls this after `FirebaseMessaging.getToken()` succeeds
    AND any time the token rotates. An empty/null token clears it (useful on
    logout so the device stops receiving pushes for a different user).
    Body: {"token": "<fcm-registration-token>" | null, "old_token"?: "...", "platform"?: "..."}
    """
    from ...models import UserPushToken

    token = (payload.get("token") or "").strip() or None
    old_token = (payload.get("old_token") or "").strip() or None
    platform = (payload.get("platform") or request.headers.get("x-app-platform") or user.app_platform or "").strip().lower()[:10] or None
    app_version = (payload.get("app_version") or request.headers.get("x-app-version") or user.app_version or "").strip()[:20] or None

    if token:
        await db.execute(
            update(User)
            .where(User.notification_token == token, User.id != user.id)
            .values(notification_token=None)
        )
        user.notification_token = token
        if old_token and old_token != token:
            await db.execute(
                delete(UserPushToken).where(
                    UserPushToken.user_id == user.id,
                    UserPushToken.token == old_token,
                )
            )
        existing_q = await db.execute(
            select(UserPushToken).where(UserPushToken.token == token)
        )
        existing = existing_q.scalars().first()
        if existing:
            existing.user_id = user.id
            existing.platform = platform or existing.platform
            existing.app_version = app_version or existing.app_version
        else:
            db.add(UserPushToken(
                user_id=user.id,
                token=token,
                platform=platform,
                app_version=app_version,
            ))
    else:
        if old_token:
            await db.execute(
                delete(UserPushToken).where(
                    UserPushToken.user_id == user.id,
                    UserPushToken.token == old_token,
                )
            )
            if user.notification_token == old_token:
                rem_q = await db.execute(
                    select(UserPushToken.token).where(UserPushToken.user_id == user.id).limit(1)
                )
                user.notification_token = rem_q.scalars().first()
        else:
            await db.execute(
                delete(UserPushToken).where(UserPushToken.user_id == user.id)
            )
            user.notification_token = None

    if not token:
        dq = await db.execute(select(Driver).where(Driver.user_id == user.id))
        drv = dq.scalars().first()
        if drv and drv.is_online:
            drv.is_online = False
            from ...services.driver_wallet_service import end_online_session
            await end_online_session(db, drv.id)
    await db.commit()
    return {"ok": True, "saved": bool(token)}


OLD_APP_VERSION = "<=1.1.4"


def _note_app_version(user: User, request: Request) -> bool:
    """Remember the app version and platform the user runs. The app sends them from
    1.1.5; anything older is recorded as OLD_APP_VERSION. True if something changed."""
    if user.role == UserRole.ADMIN:
        return False
    version = (request.headers.get("x-app-version") or "").strip()[:20] or OLD_APP_VERSION
    platform = (request.headers.get("x-app-platform") or "").strip().lower()[:10] or None
    changed = False
    if user.app_version != version:
        user.app_version = version
        changed = True
    if platform and user.app_platform != platform:
        user.app_platform = platform
        changed = True
    return changed


@router.get("/me", response_model=UserResponse)
async def get_me(
    request: Request,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user)
):
    if _note_app_version(user, request):
        db.add(user)
        await db.commit()
        await db.refresh(user)

    if not user.referral_code:
        from ...models.user import generate_referral_code
        user.referral_code = generate_referral_code()
        db.add(user)
        await db.commit()
        await db.refresh(user)

    # Check driver profile existence
    dq = await db.execute(select(Driver).where(Driver.user_id == user.id))
    has_driver = dq.scalars().first() is not None

    # Check customer profile existence
    cq = await db.execute(select(Customer).where(Customer.user_id == user.id))
    has_customer = cq.scalars().first() is not None

    # BRD: CD-34 — attach profile completeness so the mobile widget can render.
    from ...services.auth_service import compute_profile_completeness
    return UserResponse(
        id=user.id,
        phone_number=user.phone_number,
        full_name=user.full_name,
        email=user.email,
        role=user.role,
        is_active=user.is_active,
        profile_photo=user.profile_photo,
        rating=float(user.rating) if user.rating is not None else None,
        total_rides=user.total_rides,
        referral_code=user.referral_code,
        referred_by_user_id=user.referred_by_user_id,
        profile_completeness=compute_profile_completeness(user),
        has_driver_profile=has_driver,
        has_customer_profile=has_customer,
        gender=user.gender,
    )
