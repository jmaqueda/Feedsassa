"""Tausendsassa Web Admin Panel.

Discord OAuth2 login + per-guild settings interface.

Run (dev):
    uvicorn webapp.main:app --host 0.0.0.0 --port 8081 --reload

This module builds the app (webapp.main:app, what uvicorn runs): the database
pool, sessions, the security headers on every response, /static and the
routes, one APIRouter per area in webapp/routes/:
    auth.py          /  /login  /auth/discord  /auth/callback  /logout
    servers.py       /guilds (server list), /guild/{id} (a server's page)
    feeds.py         /guild/{id}/feeds...: add, edit, enable/disable, delete,
                     Post latest; /api/validate/feed-url
    legal_pages.py   /privacy  /terms
    settings.py      /guild/{id}/monitor-channel (Server Settings)
    feedback.py      /guild/{id}/feedback...: status, DM reply, DM images
What they share (settings, logger, pool, templates, the bot API, access
checks, Log entries, notices) is in webapp/common.py; the panel's copies of
the bot's feed rules are in webapp/feed_rules.py.
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from urllib.parse import urlsplit

import asyncpg
from fastapi import FastAPI, Request
from fastapi.responses import RedirectResponse
from fastapi.staticfiles import StaticFiles
from starlette.middleware.sessions import SessionMiddleware

from webapp import common
from webapp.common import (
    BASE, DB_HOST, DB_NAME, DB_PASSWORD, DB_PORT, DB_USER, WEBAPP_BASE_URL, WEBAPP_SECRET_KEY,
)
from webapp.routes import auth, feedback, feeds, legal_pages, servers, settings

# ── App Setup ────────────────────────────────────────────────────────────────


@asynccontextmanager
async def lifespan(app: FastAPI):
    common.pool = await asyncpg.create_pool(
        host=DB_HOST, port=DB_PORT, database=DB_NAME,
        user=DB_USER, password=DB_PASSWORD,
        min_size=2, max_size=10,
    )
    yield
    if common.pool:
        await common.pool.close()


# No /docs, /redoc or /openapi.json: the panel is public through the tunnel,
# and those pages list every route to anyone.
app = FastAPI(title="Tausendsassa Admin", lifespan=lifespan,
              docs_url=None, redoc_url=None, openapi_url=None)
app.add_middleware(
    SessionMiddleware,
    secret_key=WEBAPP_SECRET_KEY,
    max_age=86400 * 7,  # 7 days
    https_only=WEBAPP_BASE_URL.startswith("https"),
)

# Every response: no framing by other sites, scripts only from /static (no
# inline JavaScript: dashboard.js), no MIME sniffing, no full URLs (server and
# feed IDs) sent to other sites. Behind https, browsers are told to use https
# only (HSTS) and a visitor who came over plain http (Cloudflare's tunnel says
# so) is sent to WEBAPP_BASE_URL's https address.
SECURITY_HEADERS = {
    "Content-Security-Policy": (
        "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
        "img-src 'self' https: data:; connect-src 'self'; form-action 'self'; "
        "frame-ancestors 'none'; base-uri 'none'; object-src 'none'"),
    "X-Frame-Options": "DENY",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "same-origin",
}
HSTS = "max-age=31536000"
HTTPS_ONLY = WEBAPP_BASE_URL.startswith("https://")
_BASE_ORIGIN = "{0.scheme}://{0.netloc}".format(urlsplit(WEBAPP_BASE_URL))


def _visitor_used_http(request: Request) -> bool:
    """The visitor reached Cloudflare over plain http (X-Forwarded-Proto, or
    Cloudflare's CF-Visitor). A request without either (the panel's own
    health check, 127.0.0.1) isn't redirected."""
    proto = request.headers.get("x-forwarded-proto", "").split(",")[0].strip().lower()
    if proto:
        return proto == "http"
    return '"scheme":"http"' in request.headers.get("cf-visitor", "").replace(" ", "")


@app.middleware("http")
async def security_headers(request: Request, call_next):
    if HTTPS_ONLY and _visitor_used_http(request):
        query = f"?{request.url.query}" if request.url.query else ""
        response = RedirectResponse(f"{_BASE_ORIGIN}{request.url.path}{query}", status_code=308)
    else:
        response = await call_next(request)
    for name, value in SECURITY_HEADERS.items():
        response.headers.setdefault(name, value)  # the DM image route sets a stricter CSP
    if HTTPS_ONLY:
        response.headers.setdefault("Strict-Transport-Security", HSTS)
    return response


try:
    app.mount("/static", StaticFiles(directory=str(BASE / "static")), name="static")
except RuntimeError:
    pass  # static dir not populated yet

# ── Routes (webapp/routes/) ──────────────────────────────────────────────────
for _routes in (auth, servers, feeds, legal_pages, settings, feedback):
    app.include_router(_routes.router)
