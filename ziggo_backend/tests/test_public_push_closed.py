"""The website's public API must not be able to send push notifications."""
from app.api.v1 import public


def test_no_public_push_address():
    paths = {r.path for r in public.router.routes}
    assert "/estimate" in paths
    assert not [p for p in paths if "push" in p]
