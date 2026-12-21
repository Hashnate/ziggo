"""Drivers page: find a driver by NIC or license, and say who holds a number
when a new registration or an edit clashes with it."""
import csv
import io
import sys
from pathlib import Path
from types import SimpleNamespace

for _candidate in (str(Path(__file__).resolve().parents[2]), "/app"):
    if Path(_candidate, "ziggo_admin_panel").is_dir() and _candidate not in sys.path:
        sys.path.append(_candidate)

import httpx
import pytest
from fastapi import FastAPI, Request
from sqlalchemy import delete, func, select

import app.models  # noqa: F401  (registers every table for create_all)
import app.api.v1.public  # noqa: F401  (driver applications, shown on the drivers page)
from app.database import AsyncSessionLocal, Base, engine, get_db
from app.models import Customer, Driver, DriverStatus, User, UserRole
from ziggo_admin_panel import routes as admin_routes

PHONES = [f"07799908{i:02d}" for i in range(6)]


async def _clean(db):
    users = select(User.id).where(User.phone_number.in_(PHONES))
    await db.execute(delete(Driver).where(Driver.user_id.in_(users)))
    await db.execute(delete(Customer).where(Customer.user_id.in_(users)))
    await db.execute(delete(User).where(User.phone_number.in_(PHONES)))
    await db.commit()


@pytest.fixture
async def ctx():
    # An earlier test can leave pooled connections bound to its own event loop.
    await engine.dispose(close=False)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    async with AsyncSessionLocal() as db:
        await _clean(db)
        names = ["Nicsearch Alpha", "Nicsearch Beta", "Nicsearch Draft"]
        users = [User(phone_number=PHONES[i], role=UserRole.DRIVER, full_name=n) for i, n in enumerate(names)]
        rider = User(phone_number=PHONES[3], role=UserRole.CUSTOMER, full_name="Nicsearch Rider")
        db.add_all([*users, rider])
        await db.flush()
        done = dict(status=DriverStatus.APPROVED, is_approved=True, vehicle_type="truck")
        alpha = Driver(user_id=users[0].id, nic_number="199877702435", license_number="QX934-2146",
                       vehicle_number="NS - 0001", **done)
        beta = Driver(user_id=users[1].id, nic_number="98777 2436v", license_number="QX777",
                      vehicle_number="NS - 0002", **done)
        draft = Driver(user_id=users[2].id, nic_number="199877709999", vehicle_type="tuk")
        db.add_all([alpha, beta, draft])
        await db.commit()
        ids = SimpleNamespace(alpha=alpha.id, beta=beta.id, draft=draft.id)

    app = FastAPI()
    app.include_router(admin_routes.router, prefix="/admin")

    async def _db():
        async with AsyncSessionLocal() as session:
            yield session

    async def _admin(request: Request):
        admin = SimpleNamespace(id=1, role=UserRole.ADMIN, admin_role="admin", phone_number="0700000001",
                                full_name="Test Admin", email="admin@ziggo.com")
        request.state.admin = admin
        return admin

    app.dependency_overrides[get_db] = _db
    app.dependency_overrides[admin_routes.current_admin] = _admin
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as c:
            yield c, ids
    finally:
        async with AsyncSessionLocal() as db:
            await _clean(db)
        await engine.dispose()


async def _found(c, search, **params):
    r = await c.get("/admin/drivers", params={"search": search, **params})
    assert r.status_code == 200
    return {n for n in ("Alpha", "Beta", "Draft") if f"Nicsearch {n}" in r.text}


@pytest.mark.parametrize("search,names", [
    ("199877702435", {"Alpha"}),
    (" 1998 7770 2435 ", {"Alpha"}),
    ("987772436V", {"Beta"}),
    ("qx9342146", {"Alpha"}),
    ("199877709999", {"Draft"}),       # an unfinished registration
    ("Nicsearch", {"Alpha", "Beta"}),  # by name, unfinished ones stay hidden
    (PHONES[1], {"Beta"}),
    ("NS - 0001", {"Alpha"}),
    ("1998777%2435", set()),
    ("nobody-has-this", set()),
])
async def test_search(ctx, search, names):
    assert await _found(ctx[0], search) == names


async def test_blank_search_and_other_filters(ctx):
    c, _ = ctx
    assert await _found(c, "   ") == {"Alpha", "Beta"}
    assert await _found(c, "199877709999", status="approved") == set()
    assert await _found(c, "199877709999", status="incomplete") == {"Draft"}


async def test_export_matches_the_page(ctx):
    for search, expected in [("987772436V", {PHONES[1]}), ("199877709999", {PHONES[2]}), ("Nicsearch", set(PHONES[:2]))]:
        r = await ctx[0].get("/admin/drivers/export", params={"search": search})
        assert r.status_code == 200
        rows = list(csv.reader(io.StringIO(r.text)))
        assert len(rows) - 1 == len(expected)
        assert all(any(p[1:] in cell for cell in row for p in expected) for row in rows[1:])


def _form(**changes):
    return {"phone_number": PHONES[5], "full_name": "Nicsearch New", "nic_number": "199877701111",
            "license_number": "QX111", "vehicle_type": "truck", "vehicle_number": "NS - 0009",
            "vehicle_model": "Mahindra", "vehicle_color": "White", **changes}


async def _driver_count():
    async with AsyncSessionLocal() as db:
        return (await db.execute(select(func.count(Driver.id)))).scalar()


@pytest.mark.parametrize("changes,label,who", [
    ({"nic_number": "199877702435"}, "NIC", "alpha"),
    ({"license_number": "QX777"}, "License", "beta"),
    ({"vehicle_number": "NS - 0001"}, "Vehicle number", "alpha"),
    ({"phone_number": PHONES[1]}, "Phone number", "beta"),
    ({"nic_number": "199877709999"}, "NIC", "draft"),
])
async def test_new_driver_clash_names_the_holder(ctx, changes, label, who):
    c, ids = ctx
    before = await _driver_count()
    r = await c.post("/admin/drivers/new", data=_form(**changes))
    driver_id, phone = getattr(ids, who), PHONES[["alpha", "beta", "draft"].index(who)]
    assert r.status_code == 409
    assert f"{label} already in use by Nicsearch {who.title()}, {phone} (Driver #{driver_id})" in r.text
    assert f'href="/admin/drivers/{driver_id}/edit"' in r.text
    assert await _driver_count() == before


async def test_new_driver_with_a_customers_phone(ctx):
    r = await ctx[0].post("/admin/drivers/new", data=_form(phone_number=PHONES[3]))
    assert r.status_code == 409
    assert "Phone number already registered to a customer account" in r.text


async def test_new_driver_without_a_clash_is_created(ctx):
    r = await ctx[0].post("/admin/drivers/new", data=_form())
    assert r.status_code == 303
    assert await _found(ctx[0], "199877701111") == set()
    r = await ctx[0].get("/admin/drivers", params={"search": "199877701111"})
    assert "Nicsearch New" in r.text


async def test_edit_clash_names_the_holder(ctx):
    c, ids = ctx
    r = await c.post(f"/admin/drivers/{ids.beta}/edit", data=_form(phone_number=PHONES[1], nic_number="199877702435"))
    assert r.status_code == 409
    assert f"NIC already in use by Nicsearch Alpha, {PHONES[0]} (Driver #{ids.alpha})" in r.text
    assert f'href="/admin/drivers/{ids.alpha}/edit"' in r.text
    async with AsyncSessionLocal() as db:
        assert (await db.get(Driver, ids.beta)).nic_number == "98777 2436v"
