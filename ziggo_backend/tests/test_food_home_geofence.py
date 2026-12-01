"""Regression tests for geofenced restaurant partner ads on GET /food/home."""
from decimal import Decimal

from sqlalchemy import delete, select

import app.models  # noqa: F401
from app.api.v1.food import food_home
from app.database import AsyncSessionLocal, Base, engine
from app.models import FoodBanner, MarketAd, Restaurant, User, UserRole

TEST_PHONES = ["0779990491", "0779990492"]


async def _clean(db):
    owners = select(User.id).where(User.phone_number.in_(TEST_PHONES))
    rest_ids = select(Restaurant.id).where(Restaurant.owner_id.in_(owners))
    await db.execute(delete(MarketAd).where(MarketAd.restaurant_id.in_(rest_ids)))
    await db.execute(delete(Restaurant).where(Restaurant.owner_id.in_(owners)))
    await db.execute(delete(User).where(User.phone_number.in_(TEST_PHONES)))
    await db.execute(delete(FoodBanner).where(FoodBanner.title == "Global Promo Test"))
    await db.commit()


async def test_food_home_geofences_restaurant_partner_ads():
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    async with AsyncSessionLocal() as db:
        await _clean(db)
        try:
            owner_kk = User(phone_number=TEST_PHONES[0], role=UserRole.RESTAURANT_OWNER, full_name="KK Owner")
            owner_kn = User(phone_number=TEST_PHONES[1], role=UserRole.RESTAURANT_OWNER, full_name="KN Owner")
            db.add_all([owner_kk, owner_kn])
            await db.flush()

            rest_kk = Restaurant(
                name="Kattankudy Grill",
                owner_id=owner_kk.id,
                lat=Decimal("7.6800"),
                lng=Decimal("81.7270"),
                is_active=True,
            )
            rest_kn = Restaurant(
                name="Kinniya Biryani",
                owner_id=owner_kn.id,
                lat=Decimal("8.5000"),
                lng=Decimal("81.1830"),
                is_active=True,
            )
            db.add_all([rest_kk, rest_kn])
            await db.flush()

            banner = FoodBanner(
                title="Global Promo Test",
                image_url="/static/global.png",
                link_type="none",
                is_active=True,
                display_order=0,
            )
            ad_kk = MarketAd(
                restaurant_id=rest_kk.id,
                image_url="/static/kk.png",
                radius_km=Decimal("5.00"),
                is_active=True,
            )
            ad_kn = MarketAd(
                restaurant_id=rest_kn.id,
                image_url="/static/kn.png",
                radius_km=Decimal("5.00"),
                is_active=True,
            )
            db.add_all([banner, ad_kk, ad_kn])
            await db.commit()

            # 1. Missing coordinates: global banner shows, geofenced partner ads do NOT.
            no_loc = await food_home(lat=None, lng=None, db=db)
            titles_no_loc = [b["title"] for b in no_loc["banners"]]
            assert "Global Promo Test" in titles_no_loc
            assert "Kattankudy Grill" not in titles_no_loc
            assert "Kinniya Biryani" not in titles_no_loc

            # 2. User in Kinniya: sees Global Promo + Kinniya Biryani, NOT Kattankudy Grill.
            kinniya = await food_home(lat=8.4980, lng=81.1820, db=db)
            titles_kn = [b["title"] for b in kinniya["banners"]]
            assert "Global Promo Test" in titles_kn
            assert "Kinniya Biryani" in titles_kn
            assert "Kattankudy Grill" not in titles_kn

            # 3. User in Kattankudy: sees Global Promo + Kattankudy Grill, NOT Kinniya Biryani.
            kattankudy = await food_home(lat=7.6800, lng=81.7270, db=db)
            titles_kk = [b["title"] for b in kattankudy["banners"]]
            assert "Global Promo Test" in titles_kk
            assert "Kattankudy Grill" in titles_kk
            assert "Kinniya Biryani" not in titles_kk
        finally:
            await _clean(db)
