"""Lightweight self-healing schema sync that runs on FastAPI startup.

Two responsibilities, in order:

1. **Create missing tables** — runs ``Base.metadata.create_all`` so any newly
   added model class appears in the DB on next boot.

2. **Add missing columns** — for each entry in ``PENDING_COLUMNS``, inspect the
   table and ``ALTER TABLE`` the column in if it's not there. Idempotent.

3. **Seed defaults** — populate small lookup tables (e.g. FlashWeightTier) on
   first creation. Safe to re-run — only inserts when the table is empty.

To add a new column migration, append to ``PENDING_COLUMNS``. To add a new
table, just declare the model class anywhere under ``app/models`` and import
it via ``app/models/__init__.py`` — ``create_all`` picks it up automatically.
"""
from datetime import datetime, timezone, timedelta
from decimal import Decimal
from typing import Iterable

from sqlalchemy import inspect, select, text
from sqlalchemy.ext.asyncio import AsyncEngine

from ..database import Base
from ..models import Event, EventTicketTier, EventOrder, EventOrderItem, FlashWeightTier, CorporateAccount, CorporateMember, DriverPayout, MarketAd, MarketDeal, DriverIncentive, ReferralBonus, PeakHourSetting, JobOpening, JobApplication, Driver, DriverVehicle, DriverOnlineSession, CustomFareZone, BookingDispatchLog, UserPushToken  # noqa: F401 — ensures import for create_all

# (table_name, column_name, column_ddl)
PENDING_COLUMNS: Iterable[tuple[str, str, str]] = (
    ("bookings", "trip_type", "VARCHAR(20) NOT NULL DEFAULT 'one_way'"),
    ("restaurants", "is_open", "BOOLEAN NOT NULL DEFAULT TRUE"),
    ("food_orders", "confirmed_at", "TIMESTAMP"),
    ("food_orders", "ready_at", "TIMESTAMP"),
    ("food_orders", "picked_up_at", "TIMESTAMP"),
    ("food_orders", "cancellation_reason", "TEXT"),
    ("market_vendors", "is_open", "BOOLEAN NOT NULL DEFAULT TRUE"),
    ("market_vendors", "opening_time", "VARCHAR(10)"),
    ("market_vendors", "closing_time", "VARCHAR(10)"),
    ("market_vendors", "delivery_fee", "NUMERIC(10, 2) NOT NULL DEFAULT 0"),
    ("market_vendors", "eta_minutes", "INTEGER NOT NULL DEFAULT 40"),
    ("market_vendors", "owner_id", "INTEGER"),
    ("market_orders", "instructions", "TEXT"),
    ("market_orders", "cancellation_reason", "TEXT"),
    ("market_orders", "confirmed_at", "TIMESTAMP"),
    ("market_orders", "ready_at", "TIMESTAMP"),
    ("market_orders", "picked_up_at", "TIMESTAMP"),
    ("market_orders", "delivery_mode", "VARCHAR(20)"),
    ("market_orders", "delivery_distance_km", "NUMERIC(10, 2)"),
    ("market_orders", "total_weight_kg", "NUMERIC(10, 3)"),
    ("products", "weight_kg", "NUMERIC(10, 3)"),
    ("market_vendors", "self_delivery", "BOOLEAN NOT NULL DEFAULT FALSE"),
    ("market_vendors", "marketplace_delivery", "BOOLEAN NOT NULL DEFAULT TRUE"),
    ("market_vendors", "delivery_radius_km", "NUMERIC(10, 2)"),
    ("bookings", "is_rental", "BOOLEAN NOT NULL DEFAULT FALSE"),
    ("bookings", "rental_hours", "INTEGER"),
    ("users", "notification_token", "VARCHAR(255)"),
    ("drivers", "relative_name", "VARCHAR(100)"),
    ("drivers", "relative_contact", "VARCHAR(20)"),
    ("drivers", "relative_relationship", "VARCHAR(50)"),
    ("drivers", "billing_proof_url", "VARCHAR(255)"),
    ("bookings", "is_corporate", "BOOLEAN NOT NULL DEFAULT FALSE"),
    ("bookings", "corporate_id", "INTEGER"),
    ("market_vendors", "logo_url", "VARCHAR(255)"),
    ("event_ticket_tiers", "sale_starts_at", "TIMESTAMP"),
    ("event_ticket_tiers", "sale_ends_at", "TIMESTAMP"),
    ("drivers", "current_heading", "NUMERIC(5, 2)"),
    ("users", "password", "VARCHAR(100)"),
    ("bookings", "otp", "VARCHAR(4)"),
    ("users", "admin_role", "VARCHAR(30)"),
    ("drivers", "bank_name", "VARCHAR(100)"),
    ("drivers", "account_holder_name", "VARCHAR(100)"),
    ("drivers", "account_number", "VARCHAR(50)"),
    ("drivers", "branch_name", "VARCHAR(100)"),
    ("system_settings", "cancellation_grace_period_minutes", "INTEGER NOT NULL DEFAULT 3"),
    ("system_settings", "max_settle_amount", "NUMERIC(10, 2) NOT NULL DEFAULT 1000"),
    ("users", "referral_code", "VARCHAR(16) UNIQUE"),
    ("users", "referred_by_user_id", "INTEGER"),
    ("peak_hour_settings", "start_time", "VARCHAR(5)"),
    ("peak_hour_settings", "end_time", "VARCHAR(5)"),
    ("fare_settings", "display_order", "INTEGER NOT NULL DEFAULT 0"),
    ("fare_settings", "search_radius_km", "INTEGER"),
    ("fare_settings", "discount_percentage", "DECIMAL(5, 2) DEFAULT 0"),
    ("fare_settings", "promo_message", "VARCHAR(255)"),
    ("fare_settings", "pickup_fee_rs", "DECIMAL(10, 2)"),
    ("fare_settings", "is_truck", "BOOLEAN NOT NULL DEFAULT 0"),
    ("fare_settings", "is_delivery", "BOOLEAN NOT NULL DEFAULT FALSE"),
    ("drivers", "driver_type", "VARCHAR(20) NOT NULL DEFAULT 'ride'"),
    ("system_settings", "driver_search_radius_km", "INTEGER"),
    ("bookings", "peak_surcharge", "NUMERIC(10, 2) DEFAULT 0"),
    ("users", "referral_code", "VARCHAR(16)"),
    ("users", "referred_by_user_id", "INTEGER"),
    ("market_ads", "link_type", "VARCHAR(20) NOT NULL DEFAULT 'none'"),
    ("market_ads", "link_value", "VARCHAR(255)"),
    ("market_ads", "restaurant_id", "INTEGER REFERENCES restaurants(id) ON DELETE CASCADE"),
    ("market_deals", "link_type", "VARCHAR(20) NOT NULL DEFAULT 'none'"),
    ("market_deals", "link_value", "VARCHAR(255)"),
    ("food_deals", "link_type", "VARCHAR(20) NOT NULL DEFAULT 'none'"),
    ("food_deals", "link_value", "VARCHAR(255)"),
    ("food_orders", "is_self_pickup", "BOOLEAN NOT NULL DEFAULT FALSE"),
    ("market_orders", "is_self_pickup", "BOOLEAN NOT NULL DEFAULT FALSE"),
    ("food_orders", "app_usage_charge", "DECIMAL(10, 2) NOT NULL DEFAULT 0.00"),
    ("market_orders", "app_usage_charge", "DECIMAL(10, 2) NOT NULL DEFAULT 0.00"),
    ("system_settings", "self_pickup_app_usage_charge", "DECIMAL(10, 2) NOT NULL DEFAULT 5.00"),
    ("bookings", "requested_drop_lat", "NUMERIC(10, 7)"),
    ("bookings", "requested_drop_lng", "NUMERIC(10, 7)"),
    ("bookings", "requested_drop_address", "TEXT"),
    ("users", "is_preregistered", "BOOLEAN NOT NULL DEFAULT FALSE"),
    ("bookings", "scheduled_dispatch_sent", "BOOLEAN NOT NULL DEFAULT FALSE"),
    ("system_settings", "loyalty_is_active", "BOOLEAN NOT NULL DEFAULT TRUE"),
    ("peak_hour_settings", "vehicle_category", "VARCHAR(50)"),
    ("peak_hour_settings", "display_order", "INTEGER NOT NULL DEFAULT 0"),
    ("menu_items", "packing_charge", "NUMERIC(10, 2) NOT NULL DEFAULT 0.00"),
    ("food_orders", "packing_charge", "NUMERIC(10, 2) NOT NULL DEFAULT 0.00"),
    ("job_openings", "poster_image", "VARCHAR(500)"),
    ("bookings", "dispatch_started_at", "TIMESTAMP WITH TIME ZONE"),
    ("system_settings", "last_daily_reset_date", "VARCHAR(10)"),
    ("system_settings", "app_min_version_android", "VARCHAR(20) NOT NULL DEFAULT '1.0.0'"),
    ("system_settings", "app_latest_version_android", "VARCHAR(20) NOT NULL DEFAULT '1.0.15'"),
    ("system_settings", "app_min_version_ios", "VARCHAR(20) NOT NULL DEFAULT '1.0.0'"),
    ("system_settings", "app_latest_version_ios", "VARCHAR(20) NOT NULL DEFAULT '1.0.15'"),
    ("system_settings", "app_update_title", "VARCHAR(100) NOT NULL DEFAULT 'Update Available'"),
    ("system_settings", "app_update_message", "TEXT NOT NULL DEFAULT 'A new version of Ziggo is ready with improvements and bug fixes.'"),
    ("system_settings", "app_force_update_message", "TEXT NOT NULL DEFAULT 'This version of Ziggo is no longer supported. Please update to continue using Ziggo.'"),
    ("system_settings", "app_play_store_url", "VARCHAR(255) NOT NULL DEFAULT 'https://play.google.com/store/apps/details?id=lk.ziggo.app'"),
    ("system_settings", "app_app_store_url", "VARCHAR(255) NOT NULL DEFAULT 'https://apps.apple.com/app/ziggo-app/id6778739956'"),
    ("bookings", "packages", "JSON"),
    ("driver_payouts", "kind", "VARCHAR(30)"),
    ("bookings", "district", "VARCHAR(30)"),
    ("bookings", "fare_breakdown", "JSON"),
    ("driver_wallet_grants", "filters", "JSON"),
    ("food_orders", "district", "VARCHAR(30)"),
    ("market_orders", "district", "VARCHAR(30)"),
    ("system_settings", "district_fares_enabled", "BOOLEAN NOT NULL DEFAULT FALSE"),
    ("system_settings", "road_distance_enabled", "BOOLEAN NOT NULL DEFAULT FALSE"),
    ("district_fares", "start_date", "DATE"),
    ("district_fares", "end_date", "DATE"),
    ("district_fares", "is_active", "BOOLEAN NOT NULL DEFAULT TRUE"),
    ("district_fares", "created_at", "TIMESTAMP WITH TIME ZONE DEFAULT now()"),
    ("district_fares", "per_km_rate", "NUMERIC(10, 2)"),
    ("district_fares", "display_order", "INTEGER NOT NULL DEFAULT 0"),
    ("bookings", "launch_location_id", "INTEGER"),
    ("food_orders", "launch_location_id", "INTEGER"),
    ("food_orders", "waive_delivery_cut", "BOOLEAN NOT NULL DEFAULT FALSE"),
    ("food_orders", "waive_merchant_commission", "BOOLEAN NOT NULL DEFAULT FALSE"),
    ("market_orders", "launch_location_id", "INTEGER"),
    ("market_orders", "waive_delivery_cut", "BOOLEAN NOT NULL DEFAULT FALSE"),
    ("market_orders", "waive_merchant_commission", "BOOLEAN NOT NULL DEFAULT FALSE"),
    ("promo_codes", "per_customer_limit", "INTEGER"),
    ("promo_codes", "new_customers_only", "BOOLEAN NOT NULL DEFAULT FALSE"),
    ("promo_codes", "vehicle_types", "VARCHAR(255)"),
    ("promo_codes", "return_use_on_cancel", "BOOLEAN NOT NULL DEFAULT FALSE"),
    ("food_orders", "promo_code", "VARCHAR(50)"),
    ("market_orders", "promo_code", "VARCHAR(50)"),
    ("event_orders", "promo_code", "VARCHAR(50)"),
    ("users", "gender", "VARCHAR(10)"),
    ("users", "gender_source", "VARCHAR(10)"),
    ("drivers", "female_passengers_only", "BOOLEAN NOT NULL DEFAULT FALSE"),
    ("bookings", "lady_driver_requested", "BOOLEAN NOT NULL DEFAULT FALSE"),
    ("bookings", "include_bikes", "BOOLEAN NOT NULL DEFAULT FALSE"),
    ("bookings", "passenger_sharing", "BOOLEAN NOT NULL DEFAULT FALSE"),
    ("bookings", "passenger_lat", "NUMERIC(10, 7)"),
    ("bookings", "passenger_lng", "NUMERIC(10, 7)"),
    ("bookings", "passenger_location_at", "TIMESTAMP WITH TIME ZONE"),
    ("bookings", "custom_fare_zone_id", "INTEGER"),
    ("bookings", "applied_search_radius_km", "NUMERIC(6, 2)"),
    ("bookings", "search_radius_source", "VARCHAR(100)"),
    ("booking_dispatch_logs", "delivery_channel", "VARCHAR(50)"),
    ("bookings", "trip_route", "JSON"),
    ("users", "app_version", "VARCHAR(20)"),
    ("users", "app_platform", "VARCHAR(10)"),
    ("drivers", "area", "VARCHAR(100)"),
    ("food_orders", "rider_assigned_at", "TIMESTAMP WITH TIME ZONE"),
    ("food_orders", "cancelled_at", "TIMESTAMP WITH TIME ZONE"),
    ("food_orders", "cancelled_by", "VARCHAR(20)"),
    ("food_orders", "delivery_route", "JSON"),
    ("market_orders", "delivery_route", "JSON"),
)




DEFAULT_FLASH_TIERS = [
    {
        "label": "Light",
        "min_weight_kg": Decimal("0"),
        "max_weight_kg": Decimal("1"),
        "representative_weight_kg": Decimal("0.5"),
        "surcharge": Decimal("0"),
        "icon": "feed",
        "display_order": 1,
    },
    {
        "label": "Medium",
        "min_weight_kg": Decimal("1"),
        "max_weight_kg": Decimal("5"),
        "representative_weight_kg": Decimal("3"),
        "surcharge": Decimal("80"),
        "icon": "shopping_bag",
        "display_order": 2,
    },
    {
        "label": "Heavy",
        "min_weight_kg": Decimal("5"),
        "max_weight_kg": Decimal("15"),
        "representative_weight_kg": Decimal("10"),
        "surcharge": Decimal("250"),
        "icon": "inventory_2",
        "display_order": 3,
    },
    {
        "label": "X-Large",
        "min_weight_kg": Decimal("15"),
        "max_weight_kg": None,
        "representative_weight_kg": Decimal("20"),
        "surcharge": Decimal("600"),
        "icon": "local_shipping",
        "display_order": 4,
    },
]


# Default Food home-screen layout, seeded on first boot so the customer Food
# screen renders content out of the box. Admin-editable at /admin/food-home.
# Category/collection names are shared with seed.py (get-or-create by name) so
# the demo restaurants can be tagged without duplicating the lists.
DEFAULT_FOOD_BANNERS = [
    {"title": "Pizza Festival", "image_url": "https://images.unsplash.com/photo-1513104890138-7c749659a591?q=80&w=800&auto=format&fit=crop", "link_type": "none", "link_value": None, "display_order": 1},
    {"title": "Combo Deals", "image_url": "https://images.unsplash.com/photo-1504674900247-0877df9cc836?q=80&w=800&auto=format&fit=crop", "link_type": "none", "link_value": None, "display_order": 2},
]

DEFAULT_FOOD_CATEGORIES = [
    {"name": "Rice & Curry", "icon_url": "https://images.unsplash.com/photo-1546833999-b9f581a1996d?q=80&w=200&auto=format&fit=crop", "display_order": 1},
    {"name": "Burgers", "icon_url": "https://images.unsplash.com/photo-1568901346375-23c9450c58cd?q=80&w=200&auto=format&fit=crop", "display_order": 2},
    {"name": "Shawarma", "icon_url": "https://images.unsplash.com/photo-1628840042765-356cda07504e?q=80&w=200&auto=format&fit=crop", "display_order": 3},
    {"name": "Desserts", "icon_url": "https://images.unsplash.com/photo-1551024506-0bccd828d307?q=80&w=200&auto=format&fit=crop", "display_order": 4},
    {"name": "Beverages", "icon_url": "https://images.unsplash.com/photo-1513558161293-cdaf765ed2fd?q=80&w=200&auto=format&fit=crop", "display_order": 5},
    {"name": "Chinese", "icon_url": "https://images.unsplash.com/photo-1585032226651-759b368d7246?q=80&w=200&auto=format&fit=crop", "display_order": 6},
    {"name": "Indian", "icon_url": "https://images.unsplash.com/photo-1585937421612-70a008356fbe?q=80&w=200&auto=format&fit=crop", "display_order": 7},
    {"name": "Pizza", "icon_url": "https://images.unsplash.com/photo-1565299624946-b28f40a0ae38?q=80&w=200&auto=format&fit=crop", "display_order": 8},
]

DEFAULT_FOOD_COLLECTIONS = [
    {"name": "Popular", "icon": "local_fire_department", "color": "blue", "display_order": 1},
    {"name": "Newly Joined", "icon": "fiber_new", "color": "cyan", "display_order": 2},
    {"name": "Featured Outlets", "icon": "verified", "color": "red", "display_order": 3},
    {"name": "Family Friendly", "icon": "family_restroom", "color": "indigo", "display_order": 4},
]

DEFAULT_FOOD_DEALS = [
    {"title": "30% OFF", "subtitle": "Save up to Rs.360", "image_url": "https://images.unsplash.com/photo-1604908176997-125f25cc6f3d?q=80&w=400&auto=format&fit=crop", "color": "orange", "promo_code": "ZIGGO50", "display_order": 1},
    {"title": "Rs.100 OFF", "subtitle": "Flat Rs.100 off your order", "image_url": "https://images.unsplash.com/photo-1555939594-58d7cb561ad1?q=80&w=400&auto=format&fit=crop", "color": "purple", "promo_code": "FLAT100", "display_order": 2},
    {"title": "Spend more, Save more", "subtitle": "Deals from your favourite outlets!", "image_url": "https://images.unsplash.com/photo-1576867757603-05b134ebc379?q=80&w=400&auto=format&fit=crop", "color": "green", "promo_code": None, "display_order": 3},
]

DEFAULT_MARKET_DEALS = [
    {"title": "Spend more\nSave more", "subtitle": "Deals from your favourite outlets!", "image_url": "local:spend_save", "color": "green", "promo_code": None, "display_order": 1},
    {"title": "Buy 1\nGet 1 Free!", "subtitle": "Double your delight!", "image_url": "local:bag", "color": "orange", "promo_code": "WELCOME", "display_order": 2},
    {"title": "Combo Deals!", "subtitle": "Best compliments for the day", "image_url": "local:combo", "color": "purple", "promo_code": "FLAT100", "display_order": 3},
    {"title": "Discount Offers!", "subtitle": "Lowest price deals", "image_url": "local:discount", "color": "blue", "promo_code": "ZIGGO50", "display_order": 4},
]


DEFAULT_MARKET_CATEGORIES = [
    {"name": "Groceries", "image_url": "local:groceries", "color": "green", "display_order": 1},
    {"name": "Pharmaceutical", "image_url": "local:pharmaceutical", "color": "red", "display_order": 2},
    {"name": "Fresh Produce", "image_url": "local:freshproduce", "color": "green", "display_order": 3},
    {"name": "Household", "image_url": "local:household", "color": "blue", "display_order": 4},
    {"name": "Dairy", "image_url": "local:dairy", "color": "orange", "display_order": 5},
    {"name": "Baby Care", "image_url": "local:babycare", "color": "purple", "display_order": 6},
    {"name": "Poultry and Meat", "image_url": "local:poultryandmeat", "color": "red", "display_order": 7},
    {"name": "Personal Care", "image_url": "local:personalcare", "color": "purple", "display_order": 8},
    {"name": "Seafood", "image_url": "local:seafood", "color": "cyan", "display_order": 9},
    {"name": "Pet Care", "image_url": "local:petcare", "color": "orange", "display_order": 10},
    {"name": "Frozen Foods", "image_url": "local:frozenfoods", "color": "blue", "display_order": 11},
    {"name": "Cosmetics", "image_url": "local:cosmetics", "color": "red", "display_order": 12},
    {"name": "Fresh Flowers", "image_url": "local:freshflower", "color": "purple", "display_order": 13},
    {"name": "Bakery", "image_url": "local:bakery", "color": "orange", "display_order": 14},
    {"name": "Stationery", "image_url": "local:stationery", "color": "indigo", "display_order": 15},
    {"name": "Electronics", "image_url": "local:electronics", "color": "indigo", "display_order": 16},
    {"name": "Ayurvedic", "image_url": "local:ayurvedic", "color": "green", "display_order": 17},
    {"name": "21+", "image_url": "local:21+", "color": "primary", "display_order": 18},
    {"name": "Intimacy", "image_url": "local:intimacy", "color": "purple", "display_order": 19},
]


async def ensure_schema(engine: AsyncEngine) -> None:
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

        def _alter(sync_conn) -> list[str]:
            insp = inspect(sync_conn)
            tables = set(insp.get_table_names())
            added: list[str] = []
            for table, column, ddl in PENDING_COLUMNS:
                if table not in tables:
                    continue
                existing = {c["name"] for c in insp.get_columns(table)}
                if column in existing:
                    continue
                sync_conn.execute(text(f"ALTER TABLE {table} ADD COLUMN {column} {ddl}"))
                added.append(f"{table}.{column}")
            return added

        added = await conn.run_sync(_alter)
        if added:
            print(f"[schema_sync] Added columns: {', '.join(added)}")
        if conn.dialect.name == "postgresql":
            # District fares were one row per district and vehicle; now each row is a
            # dated period, so a district and vehicle can have several.
            await conn.execute(text(
                "ALTER TABLE district_fares DROP CONSTRAINT IF EXISTS uq_district_fares_district_service"))
            await conn.execute(text(
                "ALTER TABLE district_fares ALTER COLUMN base_fare DROP NOT NULL"))

        await _seed_flash_tiers(conn)
        await _seed_sample_events(conn)
        await _seed_food_home(conn)
        await _seed_market_home(conn)
        await _seed_market_categories(conn)
        await _seed_incentives(conn)
        await _seed_peak_hours(conn)
        await _seed_sample_jobs(conn)
        await _backfill_driver_vehicles(conn)
        await _backfill_districts(conn)
        await _backfill_driver_genders(conn)


async def _seed_flash_tiers(conn) -> None:
    existing = await conn.execute(select(FlashWeightTier))
    if existing.scalars().first() is not None:
        return
    for row in DEFAULT_FLASH_TIERS:
        await conn.execute(
            FlashWeightTier.__table__.insert().values(**row, is_active=True)
        )
    print(f"[schema_sync] Seeded {len(DEFAULT_FLASH_TIERS)} default flash weight tiers")


async def _seed_sample_events(conn) -> None:
    """Drop in two demo events on first boot so the customer Events screen has
    something to show. Skipped if any rows already exist."""
    existing = await conn.execute(select(Event))
    if existing.scalars().first() is not None:
        return

    now = datetime.now(timezone.utc)
    samples = [
        {
            "event": {
                "name": "Colombo Music Night 2026",
                "description": (
                    "An open-air evening of local indie + reggae acts at the "
                    "Galle Face Green. Food trucks, late-night DJ set."
                ),
                "venue": "Galle Face Green",
                "city": "Colombo",
                "image_url": "https://images.unsplash.com/photo-1470229722913-7c0e2dbbafd3?w=1200&q=80",
                "organizer_name": "Ziggo Live",
                "organizer_phone": "0771234567",
                "starts_at": now + timedelta(days=14),
                "ends_at": now + timedelta(days=14, hours=5),
                "is_published": True,
            },
            "tiers": [
                {"name": "Regular", "price": Decimal("1500"), "capacity": 300},
                {"name": "Premium", "price": Decimal("3500"), "capacity": 100},
                {"name": "VIP", "price": Decimal("7500"), "capacity": 40},
            ],
        },
        {
            "event": {
                "name": "Kandy Cultural Festival",
                "description": (
                    "A weekend of traditional dance, drumming and craft stalls "
                    "in the heart of the hill country. Family-friendly."
                ),
                "venue": "Bogambara Stadium",
                "city": "Kandy",
                "image_url": "https://images.unsplash.com/photo-1514525253161-7a46d19cd819?w=1200&q=80",
                "organizer_name": "Hill Country Arts Council",
                "organizer_phone": "0812223344",
                "starts_at": now + timedelta(days=30),
                "ends_at": now + timedelta(days=32),
                "is_published": True,
            },
            "tiers": [
                {"name": "Day Pass", "price": Decimal("800"), "capacity": 500},
                {"name": "Weekend Pass", "price": Decimal("1800"), "capacity": 250},
            ],
        },
    ]

    for s in samples:
        result = await conn.execute(
            Event.__table__.insert().values(**s["event"])
        )
        event_id = result.inserted_primary_key[0]
        for t in s["tiers"]:
            await conn.execute(
                EventTicketTier.__table__.insert().values(event_id=event_id, **t)
            )
    print(f"[schema_sync] Seeded {len(samples)} sample events")


async def _seed_food_home(conn) -> None:
    """Seed the four food home-layout tables on first boot. Each is guarded
    independently, so a table added later still gets its defaults. Deals link
    to seeded promo codes by code when one exists. Restaurant tagging
    (category/collection membership) happens in seed.py, which owns the demo
    restaurants."""
    from ..models import FoodBanner, FoodCategory, FoodCollection, FoodDeal, PromoCode

    seeded: list[str] = []

    if (await conn.execute(select(FoodBanner))).scalars().first() is None:
        for row in DEFAULT_FOOD_BANNERS:
            await conn.execute(FoodBanner.__table__.insert().values(is_active=True, **row))
        seeded.append(f"{len(DEFAULT_FOOD_BANNERS)} banners")

    if (await conn.execute(select(FoodCategory))).scalars().first() is None:
        for row in DEFAULT_FOOD_CATEGORIES:
            await conn.execute(FoodCategory.__table__.insert().values(is_active=True, **row))
        seeded.append(f"{len(DEFAULT_FOOD_CATEGORIES)} categories")

    if (await conn.execute(select(FoodCollection))).scalars().first() is None:
        for row in DEFAULT_FOOD_COLLECTIONS:
            await conn.execute(FoodCollection.__table__.insert().values(is_active=True, **row))
        seeded.append(f"{len(DEFAULT_FOOD_COLLECTIONS)} collections")

    if (await conn.execute(select(FoodDeal))).scalars().first() is None:
        for row in DEFAULT_FOOD_DEALS:
            values = {k: v for k, v in row.items() if k != "promo_code"}
            code = row.get("promo_code")
            promo_id = None
            if code:
                pq = await conn.execute(select(PromoCode.id).where(PromoCode.code == code))
                promo_id = pq.scalar_one_or_none()
            await conn.execute(
                FoodDeal.__table__.insert().values(is_active=True, promo_code_id=promo_id, **values)
            )
        seeded.append(f"{len(DEFAULT_FOOD_DEALS)} deals")

    if seeded:
        print(f"[schema_sync] Seeded food home: {', '.join(seeded)}")


async def _seed_market_home(conn) -> None:
    from ..models import MarketDeal, PromoCode

    if (await conn.execute(select(MarketDeal))).scalars().first() is None:
        for row in DEFAULT_MARKET_DEALS:
            values = {k: v for k, v in row.items() if k != "promo_code"}
            code = row.get("promo_code")
            promo_id = None
            if code:
                pq = await conn.execute(select(PromoCode.id).where(PromoCode.code == code))
                promo_id = pq.scalar_one_or_none()
            await conn.execute(
                MarketDeal.__table__.insert().values(is_active=True, promo_code_id=promo_id, **values)
            )
        print(f"[schema_sync] Seeded market home: {len(DEFAULT_MARKET_DEALS)} deals")


async def _seed_market_categories(conn) -> None:
    from ..models import MarketCategory

    if (await conn.execute(select(MarketCategory))).scalars().first() is None:
        for row in DEFAULT_MARKET_CATEGORIES:
            await conn.execute(
                MarketCategory.__table__.insert().values(is_active=True, **row)
            )
        print(f"[schema_sync] Seeded market categories: {len(DEFAULT_MARKET_CATEGORIES)}")


async def _seed_incentives(conn) -> None:
    from ..models import DriverIncentive
    existing = await conn.execute(select(DriverIncentive))
    if existing.scalars().first() is not None:
        return
    
    defaults = [
        {"title": "One Day Incentives", "limit_days": 1, "trips_required": 3, "reward_amount": Decimal("350.00")},
        {"title": "Weekday Incentives", "limit_days": 6, "trips_required": 100, "reward_amount": Decimal("3500.00")},
        {"title": "Weekday Incentives", "limit_days": 6, "trips_required": 120, "reward_amount": Decimal("6000.00")},
        {"title": "Weekday Incentives", "limit_days": 6, "trips_required": 225, "reward_amount": Decimal("20000.00")},
    ]
    for row in defaults:
        await conn.execute(DriverIncentive.__table__.insert().values(**row, is_active=True))
    print(f"[schema_sync] Seeded {len(defaults)} default driver incentive tiers")


async def _seed_peak_hours(conn) -> None:
    from ..models import PeakHourSetting
    existing_q = await conn.execute(select(PeakHourSetting.id, PeakHourSetting.start_hour, PeakHourSetting.end_hour, PeakHourSetting.start_time, PeakHourSetting.end_time))
    existing_rows = existing_q.all()
    
    if not existing_rows:
        defaults = [
            {"start_hour": 7, "end_hour": 9, "start_time": "07:00", "end_time": "09:00", "extra_amount": Decimal("50.00"), "is_active": True, "display_order": 0},
            {"start_hour": 9, "end_hour": 11, "start_time": "09:00", "end_time": "11:00", "extra_amount": Decimal("50.00"), "is_active": True, "display_order": 1},
            {"start_hour": 12, "end_hour": 14, "start_time": "12:00", "end_time": "14:00", "extra_amount": Decimal("50.00"), "is_active": False, "display_order": 2},
            {"start_hour": 16, "end_hour": 18, "start_time": "16:00", "end_time": "18:00", "extra_amount": Decimal("50.00"), "is_active": False, "display_order": 3},
            {"start_hour": 18, "end_hour": 20, "start_time": "18:00", "end_time": "20:00", "extra_amount": Decimal("50.00"), "is_active": False, "display_order": 4},
            {"start_hour": 21, "end_hour": 23, "start_time": "21:00", "end_time": "23:00", "extra_amount": Decimal("50.00"), "is_active": False, "display_order": 5},
        ]
        for row in defaults:
            await conn.execute(PeakHourSetting.__table__.insert().values(**row))
        print(f"[schema_sync] Seeded {len(defaults)} default peak hour settings")
    else:
        # Backfill start_time/end_time for existing rows if they are null
        for row in existing_rows:
            updated = False
            new_st = row.start_time
            new_et = row.end_time
            if row.start_time is None and row.start_hour is not None:
                new_st = f"{row.start_hour:02d}:00"
                updated = True
            if row.end_time is None and row.end_hour is not None:
                new_et = f"{row.end_hour:02d}:00"
                updated = True
            if updated:
                await conn.execute(
                    PeakHourSetting.__table__.update()
                    .where(PeakHourSetting.id == row.id)
                    .values(start_time=new_st, end_time=new_et)
                )
        print("[schema_sync] Backfilled start_time and end_time for existing peak hour settings")


async def _seed_sample_jobs(conn) -> None:
    """Seed initial sample job roles matching the careers layout if none exist."""
    existing = await conn.execute(select(JobOpening))
    if existing.scalars().first() is not None:
        return

    sample_jobs = [
        {
            "title": "Senior Business Analyst – Search Experience",
            "slug": "senior-business-analyst-search-experience",
            "department": "Product Engineering",
            "location": "Colombo",
            "employment_type": "Full Time",
            "overview": (
                "We are seeking a highly analytical and product-oriented Senior Business Analyst to own the evolution "
                "of the Search Experience for Ziggo. This role bridges Product, Business, and Search Operations to ensure "
                "customers can easily discover relevant merchants, dishes, and products while driving business growth "
                "through improved search performance and monetization. The successful candidate will own the Search roadmap, "
                "identify opportunities to improve search relevance and conversion, provide actionable business insights, "
                "and lead a small Search Operations team responsible for maintaining high-quality search data."
            ),
            "responsibilities": (
                "Search Product Ownership\n"
                "• Own and maintain the roadmap for the Ziggo Food Search experience, aligning initiatives with business priorities and customer needs.\n"
                "• Gather business requirements and convert them into product requirements, user stories, and functional specifications.\n"
                "• Work closely with Engineering, Design, Data Science, and Business teams to prioritize and deliver search enhancements.\n"
                "• Define success metrics and monitor the performance of launched features to ensure expected business outcomes are achieved.\n"
                "• Communicate roadmap progress, feature impact, and search performance to senior stakeholders.\n\n"
                "Search Analytics & Business Insights\n"
                "• Continuously monitor search performance across key business metrics including search conversion, click-through rate, no-result searches, keyword performance, and ranking quality.\n"
                "• Analyze search behaviour to identify trends, customer intent, and opportunities for improving discoverability.\n"
                "• Provide regular performance reports and actionable recommendations to Product, Commercial, and Operations leadership.\n"
                "• Design and execute A/B tests to validate search algorithm changes, UI improvements, and ranking optimizations."
            ),
            "requirements": (
                "• Bachelor's degree in Business, Information Technology, Computer Science, Marketing, Engineering, or a related discipline.\n"
                "• Minimum 3+ years of experience as a Business Analyst, Product Analyst, Product Owner or similar role.\n"
                "• Strong analytical skills with experience interpreting data to drive product decisions.\n"
                "• Experience working in Agile product development environments.\n"
                "• Excellent communication and stakeholder management skills."
            ),
            "preferred_qualifications": (
                "1. Experience with search platforms such as Algolia, Elasticsearch, OpenSearch, or similar search technologies.\n"
                "2. Experience in e-commerce, marketplaces, food delivery, or other consumer digital products.\n"
                "3. Knowledge of search relevance, ranking strategies, taxonomy management, and metadata enrichment."
            ),
            "apply_email": "mail@ziggo.lk",
            "is_active": True,
            "display_order": 1,
        },
        {
            "title": "Senior Project Manager",
            "slug": "senior-project-manager",
            "department": "Engineering",
            "location": "Colombo",
            "employment_type": "Full Time",
            "overview": (
                "We are looking for a Senior Project Manager to drive cross-functional engineering initiatives across Ziggo's "
                "core mobility, deliveries, and super-app platforms. You will coordinate between technical leads, product managers, "
                "and operations teams to deliver mission-critical software on time with high quality."
            ),
            "responsibilities": (
                "Project Delivery & Governance\n"
                "• Lead end-to-end execution of large engineering programs and product launches.\n"
                "• Maintain sprint velocity, unblock engineering teams, and manage project dependencies across squads.\n"
                "• Define clear milestone schedules, risk mitigation plans, and stakeholder status communications.\n"
                "• Facilitate agile ceremonies including sprint planning, standups, and retrospectives."
            ),
            "requirements": (
                "• 5+ years of technical project or program management experience in high-scale tech companies.\n"
                "• PMP, Scrum Master, or equivalent Agile certifications preferred.\n"
                "• Strong leadership, problem-solving, and cross-team collaboration skills.\n"
                "• Proven track record of shipping complex multi-platform software systems."
            ),
            "preferred_qualifications": (
                "1. Prior experience in mobility, logistics, or on-demand consumer technology apps.\n"
                "2. Hands-on familiarity with Jira, Confluence, and CI/CD development pipelines."
            ),
            "apply_email": "mail@ziggo.lk",
            "is_active": True,
            "display_order": 2,
        },
        {
            "title": "Executive – Airport Business",
            "slug": "executive-airport-business",
            "department": "Operations",
            "location": "Colombo",
            "employment_type": "Full Time",
            "overview": (
                "Join our Airport Operations division to manage and optimize Ziggo's airport shuttle, tourist rides, "
                "and driver concierge operations at Bandaranaike International Airport (BIA). You will ensure seamless arrival "
                "and departure pickups for local and international travelers."
            ),
            "responsibilities": (
                "Airport Hub Operations\n"
                "• Oversee daily airport ground operations, driver marshalling, and passenger pickup queues.\n"
                "• Coordinate with airport authorities, tourism partners, and fleet operators.\n"
                "• Ensure high customer service ratings and prompt turnaround times for airport bookings.\n"
                "• Resolve on-ground driver queries and passenger logistics efficiently."
            ),
            "requirements": (
                "• Degree or Diploma in Business Management, Hospitality, Logistics, or related field.\n"
                "• 2+ years of on-ground operations, airport logistics, or hospitality experience.\n"
                "• Fluency in English and Sinhala (Tamil or additional languages is a plus).\n"
                "• Willingness to work flexible shifts based on flight arrival peaks."
            ),
            "preferred_qualifications": (
                "1. Prior experience with transportation or tourism hubs in Sri Lanka.\n"
                "2. Excellent customer engagement and problem-resolution abilities."
            ),
            "apply_email": "mail@ziggo.lk",
            "is_active": True,
            "display_order": 3,
        },
    ]

    for job in sample_jobs:
        await conn.execute(JobOpening.__table__.insert().values(**job))
    print(f"[schema_sync] Seeded {len(sample_jobs)} default job roles")


async def _backfill_driver_vehicles(conn) -> None:
    """Safe idempotent backfill: for any driver with a vehicle_number who has no
    rows in `driver_vehicles`, automatically create their initial active vehicle record.
    """
    try:
        stmt = select(
            Driver.id,
            Driver.vehicle_type,
            Driver.vehicle_number,
            Driver.vehicle_model,
            Driver.vehicle_color,
            Driver.vehicle_year,
            Driver.vehicle_photo_url,
            Driver.is_approved,
            Driver.approved_at,
        ).where(Driver.vehicle_number.isnot(None))
        res = await conn.execute(stmt)
        drivers = res.fetchall()
        count = 0
        for d in drivers:
            d_id = d[0]
            v_type = d[1]
            v_num = d[2]
            v_model = d[3]
            v_color = d[4]
            v_year = d[5]
            v_photo = d[6]
            is_app = bool(d[7])
            app_at = d[8]

            if not v_num or not v_type:
                continue

            # If the driver already has ANY vehicles registered, do not create duplicate
            v_check = await conn.execute(
                select(DriverVehicle.id).where(
                    DriverVehicle.driver_id == d_id,
                )
            )
            if v_check.first() is None:
                await conn.execute(
                    DriverVehicle.__table__.insert().values(
                        driver_id=d_id,
                        vehicle_type=v_type,
                        vehicle_number=v_num,
                        vehicle_model=v_model,
                        vehicle_color=v_color,
                        vehicle_year=v_year,
                        vehicle_photo_url=v_photo,
                        is_approved=is_app,
                        is_active=True,
                        approved_at=app_at,
                    )
                )
                count += 1
        if count > 0:
            print(f"[schema_sync] Backfilled {count} driver vehicle records into driver_vehicles table")
    except Exception as ex:
        print(f"[schema_sync] Error during _backfill_driver_vehicles: {ex}")



async def _backfill_districts(conn) -> None:
    """Fill in the district of trips and food/market orders saved without one (all of
    them before districts existed). Points outside Sri Lanka stay empty."""
    from ..models import Booking, FoodOrder, MarketOrder, MarketVendor, Restaurant
    from .district_service import district_for

    jobs = (
        (Booking, select(Booking.id, Booking.pickup_lat, Booking.pickup_lng)
         .where(Booking.district.is_(None), Booking.pickup_lat.isnot(None))),
        (FoodOrder, select(FoodOrder.id, Restaurant.lat, Restaurant.lng)
         .join(Restaurant, Restaurant.id == FoodOrder.restaurant_id)
         .where(FoodOrder.district.is_(None), Restaurant.lat.isnot(None))),
        (MarketOrder, select(MarketOrder.id, MarketVendor.lat, MarketVendor.lng)
         .join(MarketVendor, MarketVendor.id == MarketOrder.vendor_id)
         .where(MarketOrder.district.is_(None), MarketVendor.lat.isnot(None))),
    )
    filled = []
    for model, stmt in jobs:
        by_district: dict[str, list[int]] = {}
        for row_id, lat, lng in (await conn.execute(stmt)).all():
            d = district_for(lat, lng)
            if d:
                by_district.setdefault(d, []).append(row_id)
        for d, ids in by_district.items():
            await conn.execute(model.__table__.update().where(model.id.in_(ids)).values(district=d))
        n = sum(len(ids) for ids in by_district.values())
        if n:
            filled.append(f"{n} {model.__tablename__}")
    if filled:
        print(f"[schema_sync] Filled in districts: {', '.join(filled)}")


async def _backfill_driver_genders(conn) -> None:
    """Drivers registered before genders existed get theirs from their NIC."""
    from ..models import User
    from .gender_service import SOURCE_NIC, gender_from_nic

    rows = (await conn.execute(
        select(User.id, Driver.nic_number)
        .join(Driver, Driver.user_id == User.id)
        .where(User.gender.is_(None), Driver.nic_number.isnot(None))
    )).all()
    by_gender: dict[str, list[int]] = {}
    for user_id, nic in rows:
        g = gender_from_nic(nic)
        if g:
            by_gender.setdefault(g, []).append(user_id)
    for g, ids in by_gender.items():
        await conn.execute(User.__table__.update().where(User.id.in_(ids)).values(gender=g, gender_source=SOURCE_NIC))
    if by_gender:
        print("[schema_sync] Driver genders from NIC: " + ", ".join(f"{len(v)} {k}" for k, v in sorted(by_gender.items())))
