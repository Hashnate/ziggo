from sqlalchemy import (
    Column,
    Integer,
    String,
    Boolean,
    DateTime,
    Date,
    DECIMAL,
    ForeignKey,
    Text,
    JSON,
)
from sqlalchemy.orm import relationship
from sqlalchemy.sql import func
from decimal import Decimal

from ..database import Base


class WalletTransaction(Base):
    __tablename__ = "wallet_transactions"

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id"))
    amount = Column(DECIMAL(10, 2))
    type = Column(String(20))  # credit, debit
    description = Column(Text)
    reference_id = Column(String(100))
    balance_after = Column(DECIMAL(10, 2))
    created_at = Column(DateTime(timezone=True), server_default=func.now())

    user = relationship("User", back_populates="wallet_transactions")


class WalletTopupRequest(Base):
    __tablename__ = "wallet_topup_requests"

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id"))
    amount = Column(DECIMAL(10, 2))
    status = Column(String(20), default="pending")  # pending, approved, rejected
    note = Column(Text, nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())
    approved_by_id = Column(Integer, ForeignKey("users.id"), nullable=True)

    user = relationship("User", foreign_keys=[user_id])
    approved_by = relationship("User", foreign_keys=[approved_by_id])


class Complaint(Base):
    __tablename__ = "complaints"

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id"))
    booking_id = Column(Integer, ForeignKey("bookings.id"), nullable=True)
    category = Column(String(50))
    subject = Column(String(200))
    description = Column(Text)
    attachment_url = Column(String(255))
    status = Column(String(20), default="open")
    assigned_to = Column(Integer, ForeignKey("users.id"))
    resolved_at = Column(DateTime(timezone=True))
    created_at = Column(DateTime(timezone=True), server_default=func.now())

    user = relationship("User", foreign_keys=[user_id])
    messages = relationship(
        "ComplaintMessage",
        back_populates="complaint",
        cascade="all, delete-orphan",
        order_by="ComplaintMessage.id",
    )


class ComplaintMessage(Base):
    __tablename__ = "complaint_messages"

    id = Column(Integer, primary_key=True, index=True)
    complaint_id = Column(Integer, ForeignKey("complaints.id", ondelete="CASCADE"), index=True)
    sender_user_id = Column(Integer, ForeignKey("users.id"))
    # "customer" / "driver" / "admin" — keeps role on the message even if the
    # user's profile role later changes (rare, but cheap to denormalize).
    sender_role = Column(String(20), nullable=False)
    body = Column(Text, nullable=False)
    created_at = Column(DateTime(timezone=True), server_default=func.now())

    complaint = relationship("Complaint", back_populates="messages")
    sender = relationship("User", foreign_keys=[sender_user_id])


class Notification(Base):
    __tablename__ = "notifications"

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"))
    title = Column(String(200))
    body = Column(Text)
    type = Column(String(50))  # ride_update, promo, system, payment
    data = Column(Text)  # JSON string
    is_read = Column(Boolean, default=False)
    created_at = Column(DateTime(timezone=True), server_default=func.now())

    user = relationship("User", back_populates="notifications")


class FareSetting(Base):
    __tablename__ = "fare_settings"

    id = Column(Integer, primary_key=True, index=True)
    service_type = Column(String(20), unique=True, index=True)
    display_name = Column(String(60))
    image_url = Column(String(255))
    capacity = Column(Integer, default=0)
    description = Column(String(255))
    is_active = Column(Boolean, nullable=False, default=True)
    base_fare = Column(DECIMAL(10, 2))
    per_km_rate = Column(DECIMAL(10, 2))
    per_minute_rate = Column(DECIMAL(10, 2))
    min_fare = Column(DECIMAL(10, 2), default=0)
    platform_fee_percent = Column(DECIMAL(5, 2), default=15)
    surge_multiplier = Column(DECIMAL(3, 2), default=1.00)
    # Percentage of the driver's distance to the pickup; used only while pickup_fee_rs is empty.
    pickup_fee = Column(DECIMAL(10, 2), default=0.00)
    pickup_fee_rs = Column(DECIMAL(10, 2), nullable=True)  # fixed rupees per trip
    boost = Column(DECIMAL(10, 2), default=0.00)
    passenger_deductible = Column(DECIMAL(10, 2), default=0.00)
    promo_message = Column(String(255), nullable=True)
    discount_percentage = Column(DECIMAL(5, 2), default=0.00)
    display_order = Column(Integer, nullable=False, default=0)
    search_radius_km = Column(Integer, nullable=True)
    is_truck = Column(Boolean, nullable=False, default=False)
    is_delivery = Column(Boolean, nullable=False, default=False)
    rental_hourly_rate = Column(DECIMAL(10, 2), nullable=True)
    updated_at = Column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class DistrictFare(Base):
    """A district's own base fare and/or per-km rate for one vehicle type, for a period (Phase 2, feature 04).
    Trips starting in the district between start_date and end_date (Sri Lanka days,
    inclusive) use it while is_active; before and after, national rates apply.
    Switched-on periods of the same district and vehicle don't overlap (the admin page refuses it)."""
    __tablename__ = "district_fares"

    id = Column(Integer, primary_key=True, index=True)
    district = Column(String(30), nullable=False, index=True)
    service_type = Column(String(20), nullable=False)
    base_fare = Column(DECIMAL(10, 2), nullable=True)
    per_km_rate = Column(DECIMAL(10, 2), nullable=True)
    start_date = Column(Date)                # None = no start limit
    end_date = Column(Date)                  # None = no end limit
    is_active = Column(Boolean, nullable=False, default=True)
    display_order = Column(Integer, nullable=False, default=0)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())


class LaunchLocation(Base):
    """A new launch area where Ziggo waives its commission for a while (Phase 2,
    feature 02). The area is a whole district or a polygon drawn on the map; jobs
    starting there between start_date and end_date (Sri Lanka days, inclusive)
    for the ticked services pay no commission. Customer prices don't change."""
    __tablename__ = "launch_locations"

    id = Column(Integer, primary_key=True, index=True)
    name = Column(String(100), nullable=False)
    kind = Column(String(10), nullable=False, default="district")   # district | area
    district = Column(String(30), nullable=True)
    coordinates = Column(JSON, nullable=True)                        # [{"lat": .., "lng": ..}, ...]
    start_date = Column(Date, nullable=False)
    end_date = Column(Date, nullable=False)
    services = Column(JSON, nullable=False, default=list)            # subset of LAUNCH_SERVICES
    # Food/market only: waive Ziggo's cut of the driver's delivery fee. Restaurants
    # and shops always pay their commission (owner's decision, 2026-10-23); the
    # column stays so it could be added later, but nothing sets or applies it.
    waive_delivery_cut = Column(Boolean, nullable=False, default=True)
    waive_merchant_commission = Column(Boolean, nullable=False, default=False)
    is_active = Column(Boolean, nullable=False, default=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())


class SystemSettings(Base):
    __tablename__ = "system_settings"

    id = Column(Integer, primary_key=True, default=1)
    # General
    site_name = Column(String(100), default="Ziggo")
    admin_email = Column(String(120), default="")
    contact_phone = Column(String(20), default="")
    contact_email = Column(String(120), default="")
    address = Column(Text, default="")
    # Pricing
    commission_rate = Column(DECIMAL(5, 2), default=15)
    surge_start_hour = Column(Integer, default=17)
    surge_end_hour = Column(Integer, default=20)
    surge_multiplier = Column(DECIMAL(3, 2), default=1.5)
    cancellation_fee = Column(DECIMAL(10, 2), default=0)
    cancellation_grace_period_minutes = Column(Integer, default=3)
    rider_penalty = Column(DECIMAL(10, 2), default=0)
    # Search Radius
    driver_search_radius_km = Column(Integer, default=15)
    # Colombo-date (YYYY-MM-DD) of the last driver daily-stats reset. Lives in
    # the DB rather than a file on the container filesystem, which is wiped on
    # every image rebuild and silently skipped that day's reset.
    last_daily_reset_date = Column(String(10), nullable=True)
    # Security
    min_password_length = Column(Integer, default=6)
    session_timeout_minutes = Column(Integer, default=30)
    max_login_attempts = Column(Integer, default=5)
    password_reset_option = Column(String(20), default="email")
    # Notifications
    email_notifications_enabled = Column(Boolean, nullable=False, default=True)
    sms_notifications_enabled = Column(Boolean, nullable=False, default=True)
    push_notifications_enabled = Column(Boolean, nullable=False, default=True)
    # Driver incentives
    min_rides_daily_bonus = Column(Integer, default=15)
    daily_bonus_amount = Column(DECIMAL(10, 2), default=1000)
    commission_cycle_rides = Column(Integer, default=5)
    commission_per_cycle = Column(DECIMAL(10, 2), default=500)
    # Loyalty (BRD: RW-01, RW-02, AD-13)
    # Default: 1 point per Rs.10 spent (rate=10), each point worth Rs.0.50 (value=0.50)
    loyalty_earn_rupees_per_point = Column(DECIMAL(10, 2), nullable=False, default=10)
    loyalty_value_per_point = Column(DECIMAL(10, 4), nullable=False, default=Decimal("0.50"))
    loyalty_min_redeem_points = Column(Integer, nullable=False, default=100)
    loyalty_max_redeem_order_pct = Column(DECIMAL(5, 2), nullable=False, default=20)
    loyalty_is_active = Column(Boolean, nullable=False, default=True)
    # Gold membership (BRD: RW-03)
    gold_delivery_discount_pct = Column(DECIMAL(5, 2), nullable=False, default=50)
    # Self-pickup app usage charge
    self_pickup_app_usage_charge = Column(DECIMAL(10, 2), nullable=False, default=5.00)
    # Multi-stop trips (BRD: CD-19 / BE-16 / BR-9)
    multi_stop_max_count = Column(Integer, nullable=False, default=2)
    multi_stop_free_minutes = Column(Integer, nullable=False, default=3)
    multi_stop_excess_per_minute = Column(DECIMAL(10, 2), nullable=False, default=5)
    multi_stop_fee_per_stop = Column(DECIMAL(10, 2), nullable=False, default=50)
    max_settle_amount = Column(DECIMAL(10, 2), default=1000.00)
    # No longer read: each DistrictFare has its own switch and dates (kept: additive schema only).
    district_fares_enabled = Column(Boolean, nullable=False, default=False)
    # Ride and flash fares measure the road route (Google) instead of a straight line.
    road_distance_enabled = Column(Boolean, nullable=False, default=False)
    # Peak Hours
    peak_start_hour = Column(Integer, default=17)
    peak_end_hour = Column(Integer, default=20)
    peak_extra_amount = Column(DECIMAL(10, 2), default=0.00)
    peak_is_active = Column(Boolean, nullable=False, default=False)
    # Referral
    referral_referrer_amount = Column(DECIMAL(10, 2), nullable=False, default=Decimal("300.00"))
    referral_referred_amount = Column(DECIMAL(10, 2), nullable=False, default=Decimal("300.00"))
    # Branding
    logo_url = Column(String(255))
    favicon_url = Column(String(255))
    # Mobile App Version Control & Force Update
    app_min_version_android = Column(String(20), nullable=False, default="1.0.0")
    app_latest_version_android = Column(String(20), nullable=False, default="1.0.15")
    app_min_version_ios = Column(String(20), nullable=False, default="1.0.0")
    app_latest_version_ios = Column(String(20), nullable=False, default="1.0.15")
    app_update_title = Column(String(100), nullable=False, default="Update Available")
    app_update_message = Column(Text, nullable=False, default="A new version of Ziggo is ready with improvements and bug fixes.")
    app_force_update_message = Column(Text, nullable=False, default="This version of Ziggo is no longer supported. Please update to continue using Ziggo.")
    app_play_store_url = Column(String(255), nullable=False, default="https://play.google.com/store/apps/details?id=lk.ziggo.app")
    app_app_store_url = Column(String(255), nullable=False, default="https://apps.apple.com/app/ziggo-app/id6778739956")
    updated_at = Column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class Incident(Base):
    """Driver-reported road event (accident, traffic, closure, checkpoint).

    Used by:
    - other drivers nearby — to render warning pins on their map (BRD)
    - admin — to see hotspots in real time

    `kind` whitelist is enforced in the API, not at DB level, so admin can
    add new types later without a migration.
    """
    __tablename__ = "incidents"

    id = Column(Integer, primary_key=True, index=True)
    reported_by_user_id = Column(Integer, ForeignKey("users.id"))
    kind = Column(String(30), nullable=False)  # accident | traffic | closure | police | hazard | other
    lat = Column(DECIMAL(10, 7), nullable=False)
    lng = Column(DECIMAL(10, 7), nullable=False)
    note = Column(Text)
    status = Column(String(20), nullable=False, default="active")  # active | expired | dismissed
    created_at = Column(DateTime(timezone=True), server_default=func.now())

    reporter = relationship("User", foreign_keys=[reported_by_user_id])


class EmergencyAlert(Base):
    """A panic-button alert raised by a customer mid-ride (BRD: CD-17).

    `status` lifecycle: open → acknowledged → resolved | dismissed.
    Snapshot the rider's location + booking ref so admin sees what mattered
    even if the rider's phone later goes silent.
    """
    __tablename__ = "emergency_alerts"

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id"), index=True)
    booking_id = Column(Integer, ForeignKey("bookings.id"), nullable=True, index=True)
    booking_ref = Column(String(20))
    lat = Column(DECIMAL(10, 7))
    lng = Column(DECIMAL(10, 7))
    note = Column(Text)
    status = Column(String(20), nullable=False, default="open", index=True)
    acknowledged_by = Column(Integer, ForeignKey("users.id"), nullable=True)
    acknowledged_at = Column(DateTime(timezone=True))
    resolved_at = Column(DateTime(timezone=True))
    created_at = Column(DateTime(timezone=True), server_default=func.now())

    user = relationship("User", foreign_keys=[user_id])


class LoyaltyTransaction(Base):
    """Audit ledger for loyalty points (BRD: RW-01).

    `points` is signed: positive on earn, negative on redeem. The matching
    `customer.loyalty_points` balance is kept hot for fast reads.
    `source_kind` + `source_id` link back to the booking/order that caused
    the entry so the admin can trace any anomaly.
    """
    __tablename__ = "loyalty_transactions"

    id = Column(Integer, primary_key=True, index=True)
    customer_id = Column(Integer, ForeignKey("customers.id", ondelete="CASCADE"), index=True)
    points = Column(Integer, nullable=False)
    kind = Column(String(20), nullable=False)  # earn | redeem | adjust
    source_kind = Column(String(20))           # booking | food_order | market_order | manual
    source_id = Column(Integer)
    description = Column(Text)
    balance_after = Column(Integer, nullable=False)
    created_at = Column(DateTime(timezone=True), server_default=func.now())


class CustomerPromoClaim(Base):
    """Tracks which promos a customer has 'saved' to their inbox (BRD: RW-04).

    Claiming is purely a UX affordance — the promo can still be applied at
    checkout without claiming. Claimed promos float to the top of the inbox
    and get a 'Saved' badge.
    """
    __tablename__ = "customer_promo_claims"

    id = Column(Integer, primary_key=True, index=True)
    customer_id = Column(Integer, ForeignKey("customers.id", ondelete="CASCADE"), index=True)
    promo_code_id = Column(Integer, ForeignKey("promo_codes.id", ondelete="CASCADE"), index=True)
    claimed_at = Column(DateTime(timezone=True), server_default=func.now())


class AdminPhoneReveal(Base):
    """Each time an admin reveals a customer's phone on the Customer Map (Phase 2,
    feature 01). Names are copied in so the log still reads after an account goes.
    """
    __tablename__ = "admin_phone_reveals"

    id = Column(Integer, primary_key=True, index=True)
    admin_user_id = Column(Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True)
    admin_name = Column(String(100))
    customer_id = Column(Integer, ForeignKey("customers.id", ondelete="SET NULL"), nullable=True, index=True)
    customer_name = Column(String(100))
    booking_id = Column(Integer, ForeignKey("bookings.id", ondelete="SET NULL"), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), index=True)


class FlashWeightTier(Base):
    """Admin-configurable weight tier for Flash parcel deliveries.

    Each tier maps a weight band (min_kg .. max_kg) to a flat surcharge added
    on top of the base distance fare. `max_kg = None` represents the open-ended
    top tier ("> X kg"). Customers pick a tier on the parcel screen; the fare
    service looks up the row by weight and adds `surcharge` to the final fare.
    """
    __tablename__ = "flash_weight_tiers"

    id = Column(Integer, primary_key=True, index=True)
    label = Column(String(40), nullable=False)
    min_weight_kg = Column(DECIMAL(6, 2), nullable=False, default=0)
    max_weight_kg = Column(DECIMAL(6, 2), nullable=True)
    representative_weight_kg = Column(DECIMAL(6, 2), nullable=False, default=0)
    surcharge = Column(DECIMAL(10, 2), nullable=False, default=0)
    icon = Column(String(40), nullable=False, default="inventory_2")
    display_order = Column(Integer, nullable=False, default=0)
    is_active = Column(Boolean, nullable=False, default=True)
    updated_at = Column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class DriverPayout(Base):
    __tablename__ = "driver_payouts"

    id = Column(Integer, primary_key=True, index=True)
    driver_id = Column(Integer, ForeignKey("drivers.id", ondelete="CASCADE"), nullable=False, index=True)
    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    amount = Column(DECIMAL(10, 2), nullable=False)
    # payout | commission_payment | bonus | incentive_paid | offset — how the row
    # moves the driver's balance (see finance_service). NULL on older rows.
    kind = Column(String(30), nullable=True)
    description = Column(String(255))
    created_at = Column(DateTime(timezone=True), server_default=func.now())

    driver = relationship("Driver", foreign_keys=[driver_id])
    user = relationship("User", foreign_keys=[user_id])


class DriverWalletGrant(Base):
    """One "give bonus" action by an admin, to one driver or many. Each driver
    gets a DriverWalletCredit. See services/driver_wallet_service.py."""
    __tablename__ = "driver_wallet_grants"

    id = Column(Integer, primary_key=True, index=True)
    note = Column(String(150), nullable=False)
    amount = Column(DECIMAL(10, 2), nullable=False)           # per driver
    expires_on = Column(Date, nullable=False)                 # last usable Sri Lanka day
    audience = Column(String(60), nullable=False)             # all | filtered | driver:<id>
    filters = Column(JSON, nullable=True)                     # DriverFilter.to_json() when filtered
    drivers_count = Column(Integer, nullable=False, default=0)
    created_by_id = Column(Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())

    created_by = relationship("User", foreign_keys=[created_by_id])
    credits = relationship("DriverWalletCredit", back_populates="grant")


class DriverWalletCredit(Base):
    """Bonus money in a driver's wallet. It can only pay Ziggo commission (never
    withdrawn), until the end of expires_on. Whatever is unused then is lost."""
    __tablename__ = "driver_wallet_credits"

    id = Column(Integer, primary_key=True, index=True)
    grant_id = Column(Integer, ForeignKey("driver_wallet_grants.id", ondelete="CASCADE"), nullable=False, index=True)
    driver_id = Column(Integer, ForeignKey("drivers.id", ondelete="CASCADE"), nullable=False, index=True)
    amount = Column(DECIMAL(10, 2), nullable=False)
    used_amount = Column(DECIMAL(10, 2), nullable=False, default=0)
    expires_on = Column(Date, nullable=False)
    cancelled_at = Column(DateTime(timezone=True), nullable=True)   # admin removed what was left
    created_at = Column(DateTime(timezone=True), server_default=func.now())

    grant = relationship("DriverWalletGrant", back_populates="credits")
    driver = relationship("Driver", foreign_keys=[driver_id])


class DriverOnlineSession(Base):
    """Tracks driver online sessions and durations for online hours filtering and analytics."""
    __tablename__ = "driver_online_sessions"

    id = Column(Integer, primary_key=True, index=True)
    driver_id = Column(Integer, ForeignKey("drivers.id", ondelete="CASCADE"), nullable=False, index=True)
    started_at = Column(DateTime(timezone=True), nullable=False, index=True)
    ended_at = Column(DateTime(timezone=True), nullable=True, index=True)
    last_ping_at = Column(DateTime(timezone=True), nullable=False)
    duration_seconds = Column(Integer, default=0, nullable=False)

    driver = relationship("Driver", foreign_keys=[driver_id])


class DriverIncentive(Base):
    __tablename__ = "driver_incentives"

    id = Column(Integer, primary_key=True, index=True)
    title = Column(String(100), nullable=False)  # e.g., "One Day Incentives", "Weekday Incentives"
    limit_days = Column(Integer, default=1)  # e.g., 1 day, 6 days
    trips_required = Column(Integer, nullable=False)  # e.g., 3, 100, 120, 225
    reward_amount = Column(DECIMAL(10, 2), nullable=False)  # e.g., 350, 3500, 6000, 20000
    is_active = Column(Boolean, default=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())


class PeakHourSetting(Base):
    __tablename__ = "peak_hour_settings"

    id = Column(Integer, primary_key=True, index=True)
    start_hour = Column(Integer, nullable=True, default=9)
    end_hour = Column(Integer, nullable=True, default=11)
    start_time = Column(String(5), nullable=True, default="09:00")
    end_time = Column(String(5), nullable=True, default="11:00")
    extra_amount = Column(DECIMAL(10, 2), nullable=False, default=50.00)
    is_active = Column(Boolean, nullable=False, default=True)
    vehicle_category = Column(String(50), nullable=True)
    display_order = Column(Integer, nullable=False, default=0)


class SurgeZone(Base):
    """Geographic area (polygon) where peak hour/surge pricing applies."""
    __tablename__ = "surge_zones"

    id = Column(Integer, primary_key=True, index=True)
    name = Column(String(100), nullable=False)
    # Stored as a list of dicts: [{"lat": 6.9, "lng": 79.8}, ...]
    coordinates = Column(JSON, nullable=False)
    flat_extra_charge = Column(DECIMAL(10, 2), nullable=False, default=0.00)
    start_time = Column(String(5), nullable=True)  # e.g., "17:00"
    end_time = Column(String(5), nullable=True)    # e.g., "19:00"
    is_active = Column(Boolean, nullable=False, default=True)
    color = Column(String(7), nullable=False, server_default="#dc3545")
    created_at = Column(DateTime(timezone=True), server_default=func.now())


class CustomFareZone(Base):
    """Geographic area with granular per-vehicle pricing overrides and peak/surge exemptions."""
    __tablename__ = "custom_fare_zones"

    id = Column(Integer, primary_key=True, index=True)
    name = Column(String(100), nullable=False)
    # Stored as a list of dicts: [{"lat": 6.9, "lng": 79.8}, ...]
    coordinates = Column(JSON, nullable=False)
    color = Column(String(7), nullable=False, default="#2563eb")
    is_active = Column(Boolean, nullable=False, default=True)
    exempt_peak_surge = Column(Boolean, nullable=False, default=True)
    # JSON dictionary mapping vehicle types (tuk, car, van, etc.) to pricing configurations:
    # {"tuk": {"base_fare": 200.0, "min_fare": 200.0, "search_radius_km": 3.0, "per_km_rate": 80.0}, ...}
    rates = Column(JSON, nullable=False, default=dict)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())

