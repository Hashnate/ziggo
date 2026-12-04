"""Admin Notifications page: the "Today" filter keeps only the current Sri Lanka day."""
import sys
from datetime import timedelta

from sqlalchemy import delete
from starlette.requests import Request

import app.models  # noqa: F401
from app.database import AsyncSessionLocal, Base, engine
from app.models import Notification, User, UserRole

TEST_PHONE = "0779990500"
TEST_TYPE = "zz_today_filter_test"


def _make_request() -> Request:
    req = Request({
        "type": "http", "method": "GET", "path": "/admin/notifications",
        "headers": [], "query_string": b"", "state": {},
    })
    req.state.admin = None
    return req


async def _clean(db):
    await db.execute(delete(Notification).where(Notification.type == TEST_TYPE))
    await db.execute(delete(User).where(User.phone_number == TEST_PHONE))
    await db.commit()


async def test_today_filter_keeps_only_sri_lanka_today():
    if "/app" not in sys.path:
        sys.path.append("/app")
    from ziggo_admin_panel.routes import admin_notifications, colombo_today_utc_bounds

    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    day_start, _ = colombo_today_utc_bounds()
    try:
        async with AsyncSessionLocal() as db:
            await _clean(db)
            user = User(phone_number=TEST_PHONE, role=UserRole.CUSTOMER, full_name="Notif Test")
            db.add(user)
            await db.flush()
            db.add_all([
                Notification(user_id=user.id, type=TEST_TYPE, title="today-a",
                             created_at=day_start + timedelta(minutes=1)),
                Notification(user_id=user.id, type=TEST_TYPE, title="today-b", is_read=True,
                             created_at=day_start + timedelta(minutes=2)),
                Notification(user_id=user.id, type=TEST_TYPE, title="yesterday-late",
                             created_at=day_start - timedelta(minutes=1)),
                Notification(user_id=user.id, type=TEST_TYPE, title="last-week",
                             created_at=day_start - timedelta(days=7)),
            ])
            await db.commit()

            async def page(**kw):
                resp = await admin_notifications(
                    request=_make_request(), page=1, notification_type=TEST_TYPE, db=db, _=user, **kw
                )
                return resp.context, resp.body.decode()

            ctx, html = await page(period="today")
            today_unread = ctx["unread_count"]
            assert ctx["period"] == "today"
            assert [n.title for n in ctx["notifications"]] == ["today-b", "today-a"]
            assert ctx["total_notifications"] == 2
            assert ctx["by_type"][TEST_TYPE] == 2
            assert "&period=today" in html

            ctx, _ = await page(period="")
            assert ctx["period"] == ""
            assert ctx["total_notifications"] == 4
            assert ctx["by_type"][TEST_TYPE] == 4
            # the two older unread ones drop out of Unread under "Today"
            assert ctx["unread_count"] - today_unread >= 2

            ctx, _ = await page(period="bogus")
            assert ctx["period"] == ""
            assert ctx["total_notifications"] == 4
    finally:
        async with AsyncSessionLocal() as db:
            await _clean(db)
        await engine.dispose()
