"""Tests for admin Vehicle Management Excel/CSV export."""
import io
import sys
from pathlib import Path
from types import SimpleNamespace

for _candidate in (str(Path(__file__).resolve().parents[2]), "/app"):
    if Path(_candidate, "ziggo_admin_panel").is_dir() and _candidate not in sys.path:
        sys.path.append(_candidate)

import httpx
import openpyxl
from fastapi import FastAPI, Request
from fastapi.responses import Response
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

import app.models  # noqa: F401
from app.config import settings
from app.database import Base, get_db
from app.models import Driver, DriverStatus, DriverVehicle, FareSetting, User, UserRole
from ziggo_admin_panel import routes as admin_routes

TEST_PHONES = ["0779988001", "0779988002", "0779988003"]


def _build_test_app(session_factory, authenticated: bool = True) -> FastAPI:
    app = FastAPI()

    @app.exception_handler(admin_routes._AdminRedirect)
    async def _redirect_handler(request: Request, exc: admin_routes._AdminRedirect):
        return Response(status_code=303, headers={"Location": "/admin/login"})

    app.include_router(admin_routes.router, prefix="/admin")

    async def _override_db():
        async with session_factory() as session:
            yield session

    app.dependency_overrides[get_db] = _override_db

    if authenticated:
        async def _fake_admin(request: Request):
            admin = SimpleNamespace(
                id=1,
                role=UserRole.ADMIN,
                admin_role="admin",
                phone_number="0700000001",
                full_name="Test Admin",
                email="admin@ziggo.com",
            )
            request.state.admin = admin
            return admin

        app.dependency_overrides[admin_routes.current_admin] = _fake_admin

    return app


async def _clean(db: AsyncSession):
    user_ids = select(User.id).where(User.phone_number.in_(TEST_PHONES))
    driver_ids = select(Driver.id).where(Driver.user_id.in_(user_ids))
    await db.execute(delete(DriverVehicle).where(DriverVehicle.driver_id.in_(driver_ids)))
    await db.execute(delete(Driver).where(Driver.user_id.in_(user_ids)))
    await db.execute(delete(User).where(User.phone_number.in_(TEST_PHONES)))
    await db.commit()


async def test_vehicles_export_excel_filters_and_security():
    local_engine = create_async_engine(settings.DATABASE_URL, future=True)
    session_factory = async_sessionmaker(local_engine, class_=AsyncSession, expire_on_commit=False)

    try:
        async with local_engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)

        async with session_factory() as db:
            await _clean(db)
            u1 = User(phone_number=TEST_PHONES[0], role=UserRole.DRIVER, full_name="Nayani Erandika", email="nayani@example.com")
            u2 = User(phone_number=TEST_PHONES[1], role=UserRole.DRIVER, full_name="=CMD('calc')", email="pending@example.com")
            u3 = User(phone_number=TEST_PHONES[2], role=UserRole.DRIVER, full_name="Rejected Owner", email="rej@example.com")
            db.add_all([u1, u2, u3])
            await db.flush()

            d1 = Driver(user_id=u1.id, status=DriverStatus.APPROVED, is_approved=True, area="Colombo", vehicle_number="BBS-3618", vehicle_type="scooter")
            d2 = Driver(user_id=u2.id, status=DriverStatus.PENDING, is_approved=False, area="Kandy", vehicle_number="YP-9315", vehicle_type="tuk")
            d3 = Driver(user_id=u3.id, status=DriverStatus.SUSPENDED, is_approved=False, area="Galle", vehicle_number="CBZ-8786", vehicle_type="car")
            db.add_all([d1, d2, d3])
            await db.flush()

            v1 = DriverVehicle(
                driver_id=d1.id,
                vehicle_type="scooter",
                vehicle_number="BBS-3618",
                vehicle_model="Honda Dio",
                vehicle_color="Black",
                vehicle_year=2021,
                registration_doc_url="/static/uploads/vehicles/cr1.jpg",
                is_approved=True,
                is_active=True,
            )
            v2 = DriverVehicle(
                driver_id=d2.id,
                vehicle_type="tuk",
                vehicle_number="YP-9315",
                vehicle_model="Bajaj RE",
                vehicle_color="Red",
                vehicle_year=2020,
                is_approved=False,
                is_active=True,
            )
            v3 = DriverVehicle(
                driver_id=d3.id,
                vehicle_type="car",
                vehicle_number="CBZ-8786",
                vehicle_model="Wagon R",
                vehicle_color="Blue",
                vehicle_year=2019,
                is_approved=False,
                is_active=False,
                rejection_reason="Blurry CR document",
            )
            db.add_all([v1, v2, v3])
            await db.commit()

            # Ensure FareSetting exists for category display check
            existing_fs = (await db.execute(select(FareSetting).where(FareSetting.service_type == "scooter"))).scalar_one_or_none()
            if not existing_fs:
                db.add(FareSetting(service_type="scooter", display_name="Moto Scooter", base_fare=100, per_km_rate=50, per_minute_rate=5, min_fare=100))
                await db.commit()

        # 1) Unauthenticated access must fail closed
        unauth_app = _build_test_app(session_factory, authenticated=False)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=unauth_app), base_url="http://test") as client:
            unauth_resp = await client.get("/admin/vehicles/export")
            assert unauth_resp.status_code in (303, 401, 403)

        # 2) Authenticated Excel export of filtered verified vehicles
        app = _build_test_app(session_factory, authenticated=True)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            # Page renders Export Excel button with active filter params
            page_resp = await client.get("/admin/vehicles?status=approved&category=scooter&search=BBS-3618")
            assert page_resp.status_code == 200
            assert '/admin/vehicles/export?format=xlsx&status=approved&category=scooter&search=BBS-3618' in page_resp.text
            assert "Export Excel" in page_resp.text

            # Filtered Excel export
            resp = await client.get("/admin/vehicles/export?status=approved&category=scooter&search=BBS-3618")
            assert resp.status_code == 200
            assert resp.headers["content-type"].startswith(
                "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
            )
            assert "attachment;" in resp.headers.get("content-disposition", "")
            assert resp.headers.get("x-content-type-options") == "nosniff"
            assert ".xlsx" in resp.headers.get("content-disposition", "")

            wb = openpyxl.load_workbook(io.BytesIO(resp.content))
            ws = wb.active
            assert ws.title == "Vehicles Report"
            assert ws["A1"].value == "Ziggo Vehicle Management Report"

            headers = [ws.cell(row=3, column=c).value for c in range(1, 20)]
            assert headers[:8] == [
                "Vehicle ID",
                "Vehicle Model",
                "Category",
                "Reg No.",
                "Year",
                "Color",
                "Active Vehicle",
                "Verification Status",
            ]
            # Exactly one matching row (row 4)
            assert ws.max_row == 4
            assert ws.cell(row=4, column=2).value == "Honda Dio"
            assert ws.cell(row=4, column=4).value == "BBS-3618"
            assert ws.cell(row=4, column=8).value == "Verified"
            assert ws.cell(row=4, column=11).value == TEST_PHONES[0]
            assert ws.cell(row=4, column=11).number_format == "@"
            assert ws.cell(row=4, column=15).value == "Uploaded"
            assert ws.cell(row=4, column=16).value == "Missing"

            # 3) Alias /vehicles/export/excel works and neutralizes formula injection
            alias_resp = await client.get("/admin/vehicles/export/excel?search=YP-9315")
            assert alias_resp.status_code == 200
            wb2 = openpyxl.load_workbook(io.BytesIO(alias_resp.content))
            ws2 = wb2.active
            assert ws2.max_row == 4
            owner_cell = ws2.cell(row=4, column=10)
            assert owner_cell.data_type == "s"
            assert owner_cell.value == "'=CMD('calc')"
            assert ws2.cell(row=4, column=8).value == "Pending"

            # 4) Rejected status filter + CSV export
            csv_resp = await client.get("/admin/vehicles/export?format=csv&status=rejected&search=CBZ-8786")
            assert csv_resp.status_code == 200
            assert "text/csv" in csv_resp.headers["content-type"]
            csv_text = csv_resp.content.decode("utf-8-sig")
            assert "Wagon R" in csv_text
            assert "Rejected" in csv_text
            assert "Blurry CR document" in csv_text
    finally:
        async with session_factory() as db:
            await _clean(db)
        await local_engine.dispose()
