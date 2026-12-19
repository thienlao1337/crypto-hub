"""Security headers are added to HTTP responses and leave WebSockets alone."""

import httpx
from starlette.applications import Starlette
from starlette.responses import PlainTextResponse
from starlette.routing import Route

from app.web.main import app as real_app
from app.web.security_headers import SECURITY_HEADERS, SecurityHeadersMiddleware


async def plain(request):
    return PlainTextResponse("ok")


async def own_frame_policy(request):
    return PlainTextResponse("ok", headers={"X-Frame-Options": "SAMEORIGIN"})


def make_app() -> Starlette:
    app = Starlette(
        routes=[
            Route("/", plain),
            Route("/own", own_frame_policy),
        ]
    )
    app.add_middleware(SecurityHeadersMiddleware)
    return app


async def test_every_header_is_set():
    transport = httpx.ASGITransport(app=make_app())
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.get("/")
    for name, value in SECURITY_HEADERS.items():
        assert response.headers[name] == value
    assert "frame-ancestors 'none'" in response.headers["content-security-policy"]


async def test_header_set_by_the_route_wins():
    transport = httpx.ASGITransport(app=make_app())
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.get("/own")
    assert response.headers.get_list("x-frame-options") == ["SAMEORIGIN"]
    assert response.headers["x-content-type-options"] == "nosniff"


async def test_websockets_pass_through_untouched():
    seen = {}

    async def inner(scope, receive, send):
        seen["send"] = send

    async def receive():
        return {"type": "websocket.connect"}

    async def send(message):
        pass

    await SecurityHeadersMiddleware(inner)({"type": "websocket"}, receive, send)
    assert seen["send"] is send


def test_real_app_uses_the_middleware():
    assert any(m.cls is SecurityHeadersMiddleware for m in real_app.user_middleware)
