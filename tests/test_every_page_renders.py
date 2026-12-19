"""Every page of the panel opens for the owner without a server error.

The routers are mostly thin, so their own tests cover the flows that matter. This one
catches the cheap regressions: a template referencing a missing variable, a renamed
service function, a broken import - on every GET page, including the ones nobody
clicks in a test.
"""

from fastapi.routing import APIRoute
from sqlalchemy import select

from app.models.user import ROLE_OWNER, User
from app.web.main import app
from tests.test_web_flows import client, logged_in  # noqa: F401 - fixtures

# JSON and binary endpoints that need query parameters or real exchange data.
SKIP = {"/healthz", "/market/api/candles"}
# Pages that answer an error on purpose but still render their template.
EXPECTED_STATUS = {"/register": 400}  # no invite code in the URL


def _page_routes() -> list[str]:
    paths: set[str] = set()
    for route in app.router.routes:
        routes = getattr(getattr(route, "original_router", None), "routes", [route])
        for r in routes:
            if isinstance(r, APIRoute) and "GET" in r.methods and "{" not in r.path:
                paths.add(r.path)
    return sorted(paths - SKIP)


PAGES = _page_routes()


def test_the_route_list_is_not_empty():
    # If FastAPI changes how included routers are stored, fail loudly instead of testing nothing.
    assert len(PAGES) > 15


async def test_every_page_opens_for_the_owner(logged_in, session):  # noqa: F811
    owner = await session.scalar(select(User).where(User.email == "owner@example.com"))
    owner.role = ROLE_OWNER  # owner-only pages (invites) are on the list too
    await session.commit()

    failures = []
    for path in PAGES:
        response = await logged_in.get(path, headers={"accept": "text/html"})
        if response.status_code != EXPECTED_STATUS.get(path, 200) and response.status_code != 303:
            failures.append(f"{path}: {response.status_code}")
    assert failures == [], "\n".join(failures)
