"""Tausendsassa Web Admin Panel.

Discord OAuth2 login + per-guild settings interface.

Run (dev):
    uvicorn webapp.main:app --host 0.0.0.0 --port 8081 --reload

Endpoints:
    /                    -> Redirect to login or guilds
    /login               -> Login page
    /auth/discord        -> Start Discord OAuth2 flow
    /auth/callback       -> OAuth2 callback
    /logout              -> Clear session
    /guilds              -> Guild selection
    /guild/{id}          -> Guild dashboard
"""

from __future__ import annotations

import asyncio
import ipaddress
import json
import logging
import os
import secrets
import socket
import datetime as dt
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Optional
from urllib.parse import urlsplit

import asyncpg
import httpx
from dotenv import load_dotenv
from fastapi import FastAPI, Request, HTTPException, Form
from fastapi.responses import HTMLResponse, RedirectResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.middleware.sessions import SessionMiddleware

# The bot's colour parser, copied into the webapp image (Dockerfile.webapp).
from core.colors import ColorUtil, get_discord_embed_color
# SUPPORT_SERVER_URL's check, shared with the bot (also copied into the image).
from core import support_link

load_dotenv()

# The panel's own log lines (uvicorn's access log is separate). LOG_LEVEL=DEBUG
# adds admin checks, bot API answers, refused channels and URLs, and image
# requests. Never log tokens, cookies or webhook URLs.
log = logging.getLogger("webapp")
if not log.handlers:
    _log_handler = logging.StreamHandler()
    _log_handler.setFormatter(logging.Formatter(
        "%(asctime)s %(levelname)s %(name)s: %(message)s", "%Y-%m-%d %H:%M:%S"))
    log.addHandler(_log_handler)
    log.propagate = False
_log_level = logging.getLevelName(os.getenv("LOG_LEVEL", "INFO").strip().upper())
log.setLevel(_log_level if isinstance(_log_level, int) else logging.INFO)

# ── Config ───────────────────────────────────────────────────────────────────
DISCORD_CLIENT_ID     = os.getenv("DISCORD_CLIENT_ID", "")
DISCORD_CLIENT_SECRET = os.getenv("DISCORD_CLIENT_SECRET", "")
# .env.example's old placeholder session key: it's public, so anyone could
# sign a session cookie with it (even a bot owner's).
PLACEHOLDER_SESSION_KEYS = {"your_random_secret_key_here"}


def _session_key(value: Optional[str]) -> str:
    """WEBAPP_SECRET_KEY, or a random key (sessions then end when the panel
    restarts) if it's unset, blank or the public placeholder."""
    value = (value or "").strip()
    if not value or value in PLACEHOLDER_SESSION_KEYS:
        log.error("WEBAPP_SECRET_KEY is %s: using a random key, so logins end at every restart. "
                  "Set it to a random value (python -c \"import secrets; print(secrets.token_hex(32))\")",
                  "the public placeholder from .env.example" if value else "unset")
        return secrets.token_hex(32)
    if len(value) < 32:
        log.warning("WEBAPP_SECRET_KEY is short (under 32 characters): a long random value is safer")
    return value


WEBAPP_SECRET_KEY     = _session_key(os.getenv("WEBAPP_SECRET_KEY"))
WEBAPP_BASE_URL       = os.getenv("WEBAPP_BASE_URL", "http://localhost:8081").rstrip("/")
BOT_OWNER_ID          = int(os.getenv("BOT_OWNER_ID") or 0)  # 0 = nobody has owner access

DB_HOST     = os.getenv("DB_HOST", "localhost")
DB_PORT     = int(os.getenv("DB_PORT", "5432"))
DB_NAME     = os.getenv("DB_NAME", "tausendsassa")
DB_USER     = os.getenv("DB_USER", "tausendsassa")
DB_PASSWORD = os.getenv("DB_PASSWORD", "")

DISCORD_API = "https://discord.com/api/v10"
REDIRECT_URI = f"{WEBAPP_BASE_URL}/auth/callback"
OAUTH_SCOPES = "identify guilds"

ADMINISTRATOR_PERMISSION = 0x8

# ── App Setup ────────────────────────────────────────────────────────────────
pool: Optional[asyncpg.Pool] = None
BASE = Path(__file__).parent
templates = Jinja2Templates(directory=str(BASE / "templates"))


@asynccontextmanager
async def lifespan(app: FastAPI):
    global pool
    pool = await asyncpg.create_pool(
        host=DB_HOST, port=DB_PORT, database=DB_NAME,
        user=DB_USER, password=DB_PASSWORD,
        min_size=2, max_size=10,
    )
    yield
    if pool:
        await pool.close()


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


# ── Helpers ──────────────────────────────────────────────────────────────────

async def get_bot_guild_ids() -> set[int]:
    """Return all guild IDs the bot is present in (from DB)."""
    async with pool.acquire() as conn:
        rows = await conn.fetch("SELECT id FROM guilds")
        return {int(r["id"]) for r in rows}


def has_admin_permission(permissions: int) -> bool:
    return bool(permissions & ADMINISTRATOR_PERMISSION)


def guild_icon_url(guild_id: str, icon_hash: Optional[str]) -> Optional[str]:
    if not icon_hash:
        return None
    ext = "gif" if icon_hash.startswith("a_") else "png"
    return f"https://cdn.discordapp.com/icons/{guild_id}/{icon_hash}.{ext}"


def user_avatar_url(user_id: str, avatar_hash: Optional[str]) -> str:
    if not avatar_hash:
        discriminator = int(user_id) % 5
        return f"https://cdn.discordapp.com/embed/avatars/{discriminator}.png"
    ext = "gif" if avatar_hash.startswith("a_") else "png"
    return f"https://cdn.discordapp.com/avatars/{user_id}/{avatar_hash}.{ext}"


DEFAULT_FEED_COLOR = 0x3498DB  # the bot's default card colour


def _template_of(feed: dict) -> dict:
    """A feed row's embed_template as a dict (asyncpg returns jsonb as text).
    Read like the bot reads it (db.models.Feed + FeedCog._feed_to_dict): a
    template stored as a JSON string holding the object is decoded too, and
    anything that isn't an object counts as no template."""
    tpl = feed.get("embed_template")
    for _ in range(2):
        if not isinstance(tpl, str):
            break
        try:
            tpl = json.loads(tpl)
        except ValueError:
            tpl = None
    return tpl if isinstance(tpl, dict) else {}


def feed_color(feed: dict) -> int:
    """The colour CV2 cards use: the color column, else the template's colour
    (older /feeds writes only set that), else the default. Same value /feeds
    shows and edits (core.feeds_dashboard._feed_color)."""
    color = feed.get("color")
    if color is None:
        color = _template_of(feed).get("color")
    return DEFAULT_FEED_COLOR if color is None else int(color)


def feed_color_hex(feed: dict) -> str:
    return f"{feed_color(feed):06X}"


def _parse_color(value: Optional[str]) -> Optional[int]:
    """Same input as the /feeds Edit modal: a name (red, discordblue, ...),
    'R, G, B' or hex with or without '#'. None if blank or invalid."""
    return get_discord_embed_color(value) if value and value.strip() else None


def _back_with_notice(request: Request, guild_id: int, text: str, kind: str = "error",
                      anchor: str = "") -> RedirectResponse:
    """Back to the server page (optionally a card: "#settings"), showing text once
    as an error or success notice: in that card, else at the top of the page."""
    request.session["flash"] = {"type": kind, "text": text, "card": anchor.lstrip("#")}
    return RedirectResponse(f"/guild/{guild_id}{anchor}", status_code=303)


def _bad_color_text(value: Optional[str]) -> str:
    return (f"Invalid colour “{(value or '').strip()[:50]}”: use a name like red or discordblue, "
            f"R, G, B like 214, 25, 33, or hex like D61921. Nothing was saved.")


def feed_categories(feed: dict) -> list[str]:
    """A feed's category filter as stored by the bot: embed_template["categories"],
    a list (or a comma-separated string), original casing. [] = posts everything.
    Mirrors core.feeds_dashboard._feed_categories, which the webapp can't import."""
    raw = _template_of(feed).get("categories")
    if not raw:
        return []
    if isinstance(raw, str):
        raw = raw.split(",")
    return [str(c).strip() for c in raw if str(c).strip()]


def _parse_categories(value: Optional[str]) -> list[str]:
    """'Anime, Manga' -> ['Anime', 'Manga']; blank -> []."""
    return [c.strip() for c in (value or "").split(",") if c.strip()]


def feed_videos_on(feed: dict) -> bool:
    """The feed's Videos setting (YouTube players and X links below its cards):
    embed_template["video_followups"], absent = on. Mirrors
    core.feeds_video.followups_on, which the webapp can't import."""
    return _template_of(feed).get("video_followups") is not False


def feed_adult_filter_on(feed: dict) -> bool:
    """The feed's adult filter (no pictures or videos their site marks as
    adult): embed_template["adult_filter"], absent = on. Mirrors
    core.feeds_adult.filter_on, which the webapp can't import."""
    return _template_of(feed).get("adult_filter") is not False


def _checkbox(form, field: str) -> Optional[bool]:
    """A checkbox sent with a hidden "0" before it: True if ticked (its "1" is
    also sent), False if not, None if the form has no such field."""
    return ("1" in form.getlist(field)) if field in form else None


# Register helpers as template globals
templates.env.globals["feed_categories"] = feed_categories
templates.env.globals["feed_videos_on"] = feed_videos_on
templates.env.globals["feed_adult_filter_on"] = feed_adult_filter_on
templates.env.globals["feed_color_hex"] = feed_color_hex
# Colour names the bot accepts, so the panel's swatch can preview them.
templates.env.globals["color_names_json"] = json.dumps(
    {name: hex_ for name, (hex_, _rgb) in ColorUtil.COLOR_DICTIONARY.items()})
templates.env.globals["guild_icon_url"] = guild_icon_url
templates.env.globals["user_avatar_url"] = user_avatar_url
templates.env.globals["now"] = __import__("datetime").datetime.utcnow
# The bot's support server, linked in the footer (unset or invalid: no link).
if support_link.is_invalid(os.getenv("SUPPORT_SERVER_URL")):
    log.warning(support_link.WARNING + ": no Support server link in the footer")
templates.env.globals["support_server_url"] = support_link.from_env()


def _static_version(name: str) -> str:
    """A short hash of a static file, added to its URL (?v=) so browsers fetch
    it again after an update instead of using an old cached copy."""
    try:
        return __import__("hashlib").sha1((BASE / "static" / name).read_bytes()).hexdigest()[:10]
    except OSError:
        return "0"


templates.env.globals["tailwind_version"] = _static_version("tailwind.css")
templates.env.globals["dashboard_js_version"] = _static_version("dashboard.js")

BOT_API_BASE = os.getenv("BOT_API_BASE", "http://tausendsassa-bot:8090")
# Sent with every bot API request; the bot refuses requests without it (and
# every request when it's unset), so the panel then works as if the bot
# couldn't be reached.
BOT_API_SECRET = os.getenv("BOT_API_SECRET", "").strip()
BOT_API_SECRET_HEADER = "X-Bot-Api-Secret"  # core.api_server.SECRET_HEADER
if not BOT_API_SECRET:
    log.warning("BOT_API_SECRET isn't set: the bot refuses the panel's requests (channel lists, "
                "admin checks, Post latest, feedback replies, the bot owner's server list)")


def _bot_api_headers() -> dict[str, str]:
    return {BOT_API_SECRET_HEADER: BOT_API_SECRET} if BOT_API_SECRET else {}


def _bot_api_refused(method: str, path: str) -> None:
    log.warning("The bot API refused the panel (%s %s -> 401): BOT_API_SECRET must be set, "
                "to the same value, for the bot and the webapp", method, path)


async def _bot_api_get(path: str) -> tuple[Optional[int], Any]:
    """(HTTP status, parsed JSON or None) from the bot's internal API, or
    (None, None) if the bot can't be reached."""
    try:
        async with httpx.AsyncClient(timeout=5.0, headers=_bot_api_headers()) as client:
            resp = await client.get(f"{BOT_API_BASE}{path}")
    except Exception as exc:  # noqa: BLE001
        log.warning("Bot API unreachable (GET %s): %r", path, exc)
        return None, None
    try:
        body = resp.json()
    except ValueError:
        body = None
    if resp.status_code == 401:
        _bot_api_refused("GET", path)
    elif resp.status_code != 200:
        log.debug("Bot API GET %s -> %d %r", path, resp.status_code, body)
    return resp.status_code, body


async def _fetch_bot_api(path: str) -> list[dict] | dict | None:
    """Fetch data from the bot's internal API. Returns None on failure."""
    status, body = await _bot_api_get(path)
    return body if status == 200 else None


async def _post_bot_api(path: str, json: dict, timeout: float = 15.0) -> dict | None:
    """POST JSON to the bot's internal API. Returns parsed JSON, None if the bot
    can't be reached or refused the panel's secret, or {"timeout": True, ...}
    if it took the request but didn't answer in time (it may still carry it
    out)."""
    try:
        async with httpx.AsyncClient(timeout=timeout, headers=_bot_api_headers()) as client:
            resp = await client.post(f"{BOT_API_BASE}{path}", json=json)
            if resp.status_code == 401:
                _bot_api_refused("POST", path)
                return None
            return {"status": resp.status_code, **resp.json()}
    except httpx.ReadTimeout:
        log.warning("Bot API POST %s: no answer within %g seconds", path, timeout)
        return {"status": 0, "ok": False, "timeout": True, "error": "the bot didn't answer in time"}
    except Exception as exc:  # noqa: BLE001
        log.warning("Bot API unreachable (POST %s): %r", path, exc)
        return None


# ── Routes ───────────────────────────────────────────────────────────────────

@app.get("/", response_class=HTMLResponse)
async def index(request: Request):
    if request.session.get("user"):
        return RedirectResponse("/guilds")
    return RedirectResponse("/login")


@app.get("/login", response_class=HTMLResponse)
async def login_page(request: Request):
    if request.session.get("user"):
        return RedirectResponse("/guilds")
    error = request.query_params.get("error")
    return templates.TemplateResponse(request, "login.html", {"error": error})


@app.get("/auth/discord")
async def auth_discord(request: Request):
    """Redirect user to Discord OAuth2 authorization page."""
    state = secrets.token_urlsafe(16)
    request.session["oauth_state"] = state
    url = (
        "https://discord.com/api/oauth2/authorize"
        f"?client_id={DISCORD_CLIENT_ID}"
        f"&redirect_uri={REDIRECT_URI}"
        f"&response_type=code"
        f"&scope={OAUTH_SCOPES.replace(' ', '%20')}"
        f"&state={state}"
    )
    return RedirectResponse(url)


@app.get("/auth/callback")
async def auth_callback(
    request: Request,
    code: Optional[str] = None,
    state: Optional[str] = None,
    error: Optional[str] = None,
):
    """Handle Discord OAuth2 callback, establish session."""
    if error:
        log.info("Login cancelled at Discord: %s", error[:100])
        return RedirectResponse("/login?error=access_denied")
    if not code:
        log.info("Login callback without a code")
        return RedirectResponse("/login?error=no_code")

    expected_state = request.session.pop("oauth_state", None)
    if not state or state != expected_state:
        log.warning("Login refused: the OAuth state doesn't match (an old or reused login "
                    "link, or the session cookie was lost on the way back)")
        return RedirectResponse("/login?error=invalid_state")

    async with httpx.AsyncClient() as client:
        # 1. Exchange authorization code for access token
        token_resp = await client.post(
            f"{DISCORD_API}/oauth2/token",
            data={
                "client_id": DISCORD_CLIENT_ID,
                "client_secret": DISCORD_CLIENT_SECRET,
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": REDIRECT_URI,
            },
        )
        if token_resp.status_code != 200:
            # Discord's error body names the problem (e.g. invalid_client,
            # invalid_grant); it never contains the secret or the code.
            log.warning("Login failed: token exchange -> %d %s. Check DISCORD_CLIENT_ID, "
                        "DISCORD_CLIENT_SECRET and that %s is a redirect URI of the app.",
                        token_resp.status_code, token_resp.text[:200], REDIRECT_URI)
            return RedirectResponse("/login?error=token_exchange_failed")

        access_token = token_resp.json()["access_token"]
        headers = {"Authorization": f"Bearer {access_token}"}

        # 2. Fetch user identity
        user_resp = await client.get(f"{DISCORD_API}/users/@me", headers=headers)
        if user_resp.status_code != 200:
            log.warning("Login failed: Discord user lookup -> %d", user_resp.status_code)
            return RedirectResponse("/login?error=user_fetch_failed")
        user_data = user_resp.json()

        # 3. Fetch user's guild list
        guilds_resp = await client.get(f"{DISCORD_API}/users/@me/guilds", headers=headers)
        if guilds_resp.status_code != 200:
            log.warning("Login failed: Discord server list -> %d", guilds_resp.status_code)
            return RedirectResponse("/login?error=guilds_fetch_failed")
        guilds_data = guilds_resp.json()

    user_id = int(user_data["id"])
    is_owner = user_id == BOT_OWNER_ID

    # Filter to guilds where user is admin AND bot is present
    bot_guild_ids = await get_bot_guild_ids()
    admin_guilds = []
    for g in guilds_data:
        gid = int(g["id"])
        perms = int(g.get("permissions", 0))
        if (is_owner or has_admin_permission(perms)) and gid in bot_guild_ids:
            admin_guilds.append({
                "id": g["id"],
                "name": g["name"],
                "icon": g.get("icon"),
            })

    log.debug("Login: user %s is in %d servers, the bot in %d", user_id, len(guilds_data), len(bot_guild_ids))
    if not admin_guilds and not is_owner:
        log.info("Login refused: user %s isn't an admin of any server the bot is in", user_id)
        return RedirectResponse("/login?error=no_admin_guilds")
    log.info("Login: user %s, %d server(s)%s", user_id, len(admin_guilds), " (bot owner)" if is_owner else "")

    request.session["user"] = {
        "id": str(user_data["id"]),
        "username": user_data["username"],
        "avatar": user_data.get("avatar"),
        "is_owner": is_owner,
        "guilds": admin_guilds,
    }
    return RedirectResponse("/guilds")


@app.get("/logout")
async def logout(request: Request):
    request.session.clear()
    return RedirectResponse("/login")


@app.get("/guilds", response_class=HTMLResponse)
async def guild_select(request: Request):
    user = request.session.get("user")
    if not user:
        return RedirectResponse("/login")
    owner = _is_bot_owner(user)
    bot_servers = None
    if owner:
        status, answer = await _bot_api_get("/api/bot/servers")
        if status == 200 and isinstance(answer, dict) and isinstance(answer.get("servers"), list):
            bot_servers = answer["servers"]
    return templates.TemplateResponse(request, "guild_select.html", {
        "user": user,
        "guilds": user["guilds"],
        "show_bot_servers": owner,
        "bot_servers": bot_servers,
        "bot_totals": bot_server_totals(bot_servers) if bot_servers is not None else None,
    })


def _is_bot_owner(user: dict) -> bool:
    """The session user is the bot owner: marked so at login and still
    BOT_OWNER_ID now (a 7-day session outlives a changed setting)."""
    return bool(user.get("is_owner")) and BOT_OWNER_ID != 0 and str(user.get("id")) == str(BOT_OWNER_ID)


def bot_server_totals(servers: list[dict]) -> dict:
    return {"members": sum(s.get("members") or 0 for s in servers),
            "feeds": sum(s.get("feeds") or 0 for s in servers),
            "feeds_on": sum(s.get("feeds_on") or 0 for s in servers)}


@app.get("/guild/{guild_id}", response_class=HTMLResponse)
async def dashboard(request: Request, guild_id: int):
    user = request.session.get("user")
    if not user:
        return RedirectResponse("/login")

    flash = request.session.pop("flash", None)

    if not await _still_admin(guild_id, user):
        raise HTTPException(status_code=403, detail="Access denied")

    async with pool.acquire() as conn:
        guild = await conn.fetchrow("SELECT * FROM guilds WHERE id = $1", guild_id)
        if not guild:
            raise HTTPException(status_code=404, detail="Guild not found")

        # Not webhook_url: it holds a token and the bot doesn't use it.
        feeds = await conn.fetch(
            "SELECT id, name, feed_url, channel_id, "
            "avatar_url, color, enabled, failure_count, embed_template "
            "FROM feeds WHERE guild_id = $1 ORDER BY name",
            guild_id,
        )
        monitor_row = await conn.fetchrow(
            "SELECT channel_id FROM feed_monitor_channels WHERE guild_id = $1",
            guild_id,
        )

        # Feedback for this guild
        feedback_rows = await conn.fetch(
            "SELECT id, user_id, is_anonymous, subject, message, status, read, admin_note, created_at "
            "FROM feedback WHERE guild_id = $1 "
            "ORDER BY created_at DESC LIMIT 50",
            guild_id,
        )
        feedback_unread = await conn.fetchval(
            "SELECT COUNT(*) FROM feedback WHERE guild_id = $1 AND NOT read", guild_id,
        )
        # DM replies both ways (admin replies sent from here, the user's answers),
        # shown under each feedback. Images are fetched separately.
        thread_rows = await conn.fetch(
            "SELECT id, feedback_id, direction, content, image_size IS NOT NULL AS has_image, "
            "image_mime, read, created_at FROM feedback_messages "
            "WHERE guild_id = $1 AND feedback_id = ANY($2::bigint[]) ORDER BY created_at, id",
            guild_id, [r["id"] for r in feedback_rows],
        )
        # Feed problems and recoveries the bot recorded for this guild (Log card).
        try:
            events = await conn.fetch(
                "SELECT level, kind, feed_name, message, actor_name, source, created_at "
                "FROM bot_events WHERE guild_id = $1 ORDER BY created_at DESC LIMIT 100",
                guild_id,
            )
        except (asyncpg.exceptions.UndefinedTableError, asyncpg.exceptions.UndefinedColumnError):
            events = None  # db/migrations/002_bot_events.sql not applied yet

    monitor_channel_id = str(monitor_row["channel_id"]) if monitor_row else None
    feedback_threads: dict[int, list] = {}
    for m in thread_rows:
        msg = dict(m)
        msg["image_shown"] = m["has_image"] and _safe_image_type(m["image_mime"]) is not None
        feedback_threads.setdefault(m["feedback_id"], []).append(msg)

    # Fetch Discord-side data from bot API (drops gracefully if bot unreachable)
    bot_channels = await _fetch_bot_api(f"/api/bot/guild/{guild_id}/channels") or []

    # ID set for stale-reference checking in dropdowns
    channel_id_set = {ch["id"] for ch in bot_channels}

    day_ago = dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=1)
    log_problems_24h = sum(1 for e in events or ()
                           if e["level"] != "info" and e["created_at"] and e["created_at"] > day_ago)

    return templates.TemplateResponse(request, "dashboard.html", {
        "user": user,
        "guild": dict(guild),
        "guild_id": guild_id,
        "feeds": [dict(f) for f in feeds],
        "bot_channels": bot_channels,
        "channel_id_set": channel_id_set,
        "monitor_channel_id": monitor_channel_id,
        "feedback_rows": [dict(r) for r in feedback_rows],
        "feedback_threads": feedback_threads,
        "feedback_unread": feedback_unread or 0,
        "events": None if events is None else [dict(e) for e in events],
        "log_problems_24h": log_problems_24h,
        "flash": flash,
    })


# ── Auth helper for write routes ─────────────────────────────────────────────

def _require_login(request: Request):
    """Return the session user or raise 401."""
    user = request.session.get("user")
    if not user:
        raise HTTPException(status_code=401, detail="Not logged in")
    return user


async def _still_admin(guild_id: int, user: dict) -> bool:
    """Whether the session user may manage this server right now.

    The server list in the session comes from login and lasts 7 days, so for
    everyone but the bot owner (marked so at login and still BOT_OWNER_ID:
    _is_bot_owner) the bot is asked whether the user still has
    administrator permission there (it caches answers for a minute). If the
    bot can't answer (restarting, unreachable, Discord lookup failed), the
    login-time list decides, so a bot restart doesn't lock admins out. "Not in
    that server" (the bot left it) is an answer: no access. So is a refused
    BOT_API_SECRET (401): a wrong setting lasts until it's fixed, so it must
    not turn the re-check off.
    """
    if _is_bot_owner(user):  # still BOT_OWNER_ID, not just marked so at login
        return True
    if guild_id not in {int(g["id"]) for g in user.get("guilds", [])}:
        return False
    status, answer = await _bot_api_get(f"/api/bot/guild/{guild_id}/admin/{user.get('id')}")
    if status == 200 and isinstance(answer, dict) and "admin" in answer:
        log.debug("Admin check: user %s in guild %s -> %s", user.get("id"), guild_id, answer["admin"])
        if not answer["admin"]:
            log.info("User %s is no longer an admin of guild %s: access refused", user.get("id"), guild_id)
        return bool(answer["admin"])
    # The bot's own 404 (JSON), not a route an older bot doesn't have yet.
    if status == 404 and isinstance(answer, dict) and answer.get("error") == "guild not found":
        log.info("The bot isn't in guild %s: access refused for user %s", guild_id, user.get("id"))
        return False
    if status == 401:
        log.warning("Access refused for user %s in guild %s: the bot rejected the panel's "
                    "BOT_API_SECRET, so their admin rights can't be checked", user.get("id"), guild_id)
        return False
    log.warning("Couldn't confirm user %s is still an admin of guild %s; using the login-time list",
                user.get("id"), guild_id)
    return True


async def _require_guild_access(request: Request, guild_id: int):
    """Return the session user or raise 401/403."""
    user = _require_login(request)
    if not await _still_admin(guild_id, user):
        raise HTTPException(status_code=403, detail="Access denied")
    return user


# ── Log card: admin actions (table bot_events, shared with the bot) ───────────

async def _log_event(guild_id: int, kind: str, message: str, user: dict,
                     feed_id: Optional[int] = None, feed_name: Optional[str] = None) -> None:
    """Record an admin action from the panel in the guild's Log.

    Runs after the change, on its own connection, so a missing table (migration
    002 not applied) can never undo the change itself. Never raises."""
    actor_id = str(user.get("id") or "")
    log.info("Guild %s: %s by user %s: %s", guild_id, kind, actor_id or "?", message)
    try:
        async with pool.acquire() as conn:
            await conn.execute(
                """INSERT INTO bot_events (guild_id, feed_id, feed_name, level, kind, message,
                                           actor_id, actor_name, source)
                   VALUES ($1, $2, $3, 'info', $4, $5, $6, $7, 'panel')""",
                guild_id, feed_id, feed_name, kind, message[:500],
                int(actor_id) if actor_id.isdigit() else None,
                (user.get("username") or "")[:100] or None,
            )
    except Exception as exc:  # noqa: BLE001
        log.warning("Couldn't record %s in the Log for guild %s: %r", kind, guild_id, exc)


async def _guild_channels(guild_id: int) -> Optional[list]:
    """The server's text channels from the bot API, or None if it's unreachable."""
    channels = await _fetch_bot_api(f"/api/bot/guild/{guild_id}/channels")
    return channels if isinstance(channels, list) else None


def _channel_labels(channels: Optional[list]) -> dict[str, str]:
    """channel id -> '#name' (empty when the channels are unknown)."""
    return {str(ch["id"]): f"#{ch['name']}" for ch in channels or []}


def _checked_channel(channel_id: str, channels: Optional[list]) -> tuple[Optional[int], Optional[str]]:
    """(channel ID, None) if it's a text channel of this server, else (None, why).

    The bot looks a feed's channel up across every server it is in, so the
    panel must only store channels of the server being edited; otherwise an
    admin of one server could make the bot post into another.
    """
    try:
        cid = int(str(channel_id).strip())
    except ValueError:
        log.info("Channel refused: %r isn't a channel ID", str(channel_id)[:40])
        return None, "Pick a channel. Nothing was saved."
    if channels is None:
        log.warning("Channel %s refused: the bot couldn't list this server's channels", cid)
        return None, "Couldn't reach the bot to check the channel. Nothing was saved; try again in a moment."
    if str(cid) not in {str(ch["id"]) for ch in channels}:
        log.info("Channel %s refused: not a text channel of this server", cid)
        return None, "That channel isn't a text channel of this server. Nothing was saved."
    return cid, None


def _feed_url_problem(feed_url: str) -> Optional[str]:
    """Why a feed URL can't be saved, or None. Only http(s) URLs with a host;
    the bot itself refuses addresses that aren't public (core.net_guard)."""
    try:
        parts = urlsplit(feed_url.strip())
    except ValueError:  # e.g. "https://[broken/feed"
        log.info("Feed URL refused: not a valid URL")
        return "The feed URL isn't valid. Nothing was saved."
    if parts.scheme not in ("http", "https") or not parts.hostname:
        log.info("Feed URL refused: %r isn't an http(s) URL", feed_url[:80])
        return "The feed URL must start with http:// or https://. Nothing was saved."
    return None


def ended_feed_text(url: str) -> Optional[str]:
    """Why a feed at this URL could never post, or None: Reddit ended its RSS
    feeds. A copy of core.feeds_config.ended_feed_text (this image has no bot
    code); tests/test_panel_template.py checks they match."""
    try:
        host = (urlsplit(url.strip()).hostname or "").rstrip(".")
    except ValueError:  # not a URL; refused elsewhere
        return None
    if host == "reddit.com" or host.endswith(".reddit.com"):
        return "Reddit ended its RSS feeds in November 2026, so a Reddit feed can't post anything."
    return None


def _new_feed_template(name: str, feed_url: str, color: int) -> dict:
    """The template /feeds gives a new feed, as a CV2 card whose title comes from
    the entry: a copy of core.feeds_config.new_feed_template, which the webapp
    image can't import. tests/test_panel_template.py checks they match."""
    template = {
        "title": "{title}",
        "description": "{description}",
        "url": "{link}",
        "color": color,
        "timestamp": "{published_custom}",
        "footer": {"text": name},
        "image": {"url": "{thumbnail}"},
        "cv2": True,
    }
    if "bsky.app/profile/" in feed_url:
        template.update(title=f"{name} just posted on Bluesky", description="{summary}")
    return template


def _describe_feed_changes(old: dict, new: dict, labels: dict[str, str]) -> list[str]:
    """What a panel save changes, mirroring core.feed_events.describe_feed_changes
    (the webapp image doesn't include the bot code)."""
    def label(cid):
        return labels.get(str(cid), f"channel {cid}")

    changes = []
    if new["name"] != old["name"]:
        changes.append(f'renamed "{old["name"]}" → "{new["name"]}"')
    if new["feed_url"] != old["feed_url"]:
        changes.append(f"URL → {new['feed_url']}")
    if new["channel_id"] != old["channel_id"]:
        changes.append(f"channel → {label(new['channel_id'])} (was {label(old['channel_id'])})")
    if new["avatar_url"] != old["avatar_url"]:
        changes.append("avatar removed" if not new["avatar_url"] else "avatar changed")
    if new["color"] is not None and new["color"] != feed_color(dict(old)):
        changes.append(f"colour → #{new['color']:06X}")
    if new.get("categories") is not None:
        before = feed_categories(dict(old))
        if new["categories"] != before:
            changes.append(f"categories {', '.join(before) or 'all'} → "
                           f"{', '.join(new['categories']) or 'all'}")
    if new.get("videos") is not None and new["videos"] != feed_videos_on(dict(old)):
        changes.append("video follow-ups " + ("on" if new["videos"] else "off"))
    if new.get("adult_filter") is not None and new["adult_filter"] != feed_adult_filter_on(dict(old)):
        changes.append("adult filter " + ("on" if new["adult_filter"] else "off"))
    return changes


# ── Feed CRUD routes ──────────────────────────────────────────────────────────

# The most feeds one server can have, enabled or not. A copy of
# core.feeds_config.MAX_FEEDS_PER_GUILD (this image has no bot code);
# tests/test_panel_template.py checks the two match.
MAX_FEEDS_PER_GUILD = 50
# Held while counting a server's feeds and adding one. The bot takes the same
# lock (db.repositories.feed_repository.LOCK_GUILD_ROW), so adds at the same
# moment, here or in /feeds, can't pass the limit together.
LOCK_GUILD_ROW = "SELECT 1 FROM guilds WHERE id = $1 FOR NO KEY UPDATE"


def feed_limit_text(count: int) -> str:
    """What an admin sees when their server has no room for another feed
    (the bot's copy: core.feeds_config.feed_limit_text)."""
    return (f"This server has {count} feeds, and {MAX_FEEDS_PER_GUILD} is the most a server "
            "can have. Delete one to add another.")


templates.env.globals["max_feeds_per_guild"] = MAX_FEEDS_PER_GUILD
templates.env.globals["feed_limit_text"] = feed_limit_text


@app.post("/guild/{guild_id}/feeds")
async def feed_create(
    request: Request,
    guild_id: int,
    name: str = Form(...),
    feed_url: str = Form(...),
    channel_id: str = Form(...),
    avatar_url: Optional[str] = Form(None),
    color: Optional[str] = Form(None),
    categories: Optional[str] = Form(None),
):
    user = await _require_guild_access(request, guild_id)
    feed_url = feed_url.strip()
    if problem := _feed_url_problem(feed_url):
        return _back_with_notice(request, guild_id, problem)
    if problem := ended_feed_text(feed_url):
        return _back_with_notice(request, guild_id, f"{problem} Nothing was saved.")
    # Videos and the adult filter: on unless the form says otherwise (a form
    # without them gets the default).
    form = await request.form()
    videos = _checkbox(form, "video_followups") is not False
    adult_filter = _checkbox(form, "adult_filter") is not False
    color_value = _parse_color(color) if (color or "").strip() else DEFAULT_FEED_COLOR
    if color_value is None:
        return _back_with_notice(request, guild_id, _bad_color_text(color))
    channels = await _guild_channels(guild_id)
    channel, problem = _checked_channel(channel_id, channels)
    if problem:
        return _back_with_notice(request, guild_id, problem)
    # Same template /feeds gives a new feed: a Components V2 card whose title
    # comes from the entry.
    template = _new_feed_template(name, feed_url, color_value)
    cats = _parse_categories(categories)
    if cats:
        template["categories"] = cats
    if not videos:
        template["video_followups"] = False
    if not adult_filter:
        template["adult_filter"] = False
    async with pool.acquire() as conn:
        async with conn.transaction():
            await conn.execute(LOCK_GUILD_ROW, guild_id)
            count = await conn.fetchval("SELECT count(*) FROM feeds WHERE guild_id = $1", guild_id)
            new_id = None if count >= MAX_FEEDS_PER_GUILD else await conn.fetchval(
                """INSERT INTO feeds
                   (guild_id, name, feed_url, channel_id, avatar_url,
                    color, embed_template, enabled, failure_count)
                   VALUES ($1,$2,$3,$4,$5,$6,$7::jsonb,true,0)
                   RETURNING id""",
                guild_id, name, feed_url, channel, avatar_url or None,
                color_value, json.dumps(template),
            )
    if new_id is None:
        return _back_with_notice(request, guild_id, f"{feed_limit_text(count)} Nothing was saved.")
    labels = _channel_labels(channels)
    extras = (([f"only categories: {', '.join(cats)}"] if cats else [])
              + ([] if videos else ["video follow-ups off"])
              + ([] if adult_filter else ["adult filter off"]))
    await _log_event(
        guild_id, "feed_added",
        f"Added the feed, posting to {labels.get(str(channel), f'channel {channel}')}: "
        f"{feed_url}" + (f" ({'; '.join(extras)})" if extras else ""),
        user, feed_id=new_id, feed_name=name)
    return RedirectResponse(f"/guild/{guild_id}", status_code=303)


@app.post("/guild/{guild_id}/feeds/{feed_id}/update")
async def feed_update(
    request: Request,
    guild_id: int,
    feed_id: int,
    name: str = Form(...),
    feed_url: str = Form(...),
    channel_id: str = Form(...),
    avatar_url: Optional[str] = Form(None),
    color: Optional[str] = Form(None),
):
    user = await _require_guild_access(request, guild_id)
    feed_url = feed_url.strip()
    if problem := _feed_url_problem(feed_url):
        return _back_with_notice(request, guild_id, problem)
    # In embed_template only the "categories" key changes here ("color",
    # "video_followups" and "adult_filter" below), so the rest of the template
    # (cv2 flag, legacy embed fields) stays as the bot left it. Read from the
    # raw form: FastAPI turns a blank optional field into None, but blank means
    # "clear the filter" here, while a form without the field (NULL param)
    # leaves it alone.
    form = await request.form()
    cats = _parse_categories(form["categories"]) if "categories" in form else None
    cats_json = None if cats is None else json.dumps(cats)
    # Checkboxes: a hidden "0" plus the box's "1" when ticked (an unticked box
    # sends nothing). A form without the field leaves the setting alone.
    videos = _checkbox(form, "video_followups")
    adult_filter = _checkbox(form, "adult_filter")
    # Colour: same input as the /feeds Edit modal; blank keeps the current one.
    color_value = _parse_color(color)
    if (color or "").strip() and color_value is None:
        return _back_with_notice(request, guild_id, _bad_color_text(color))
    async with pool.acquire() as conn:
        old = await conn.fetchrow(
            "SELECT name, feed_url, channel_id, avatar_url, color, embed_template, "
            "jsonb_typeof(embed_template) AS template_kind "
            "FROM feeds WHERE id=$1 AND guild_id=$2", feed_id, guild_id)
    if not old:
        raise HTTPException(status_code=404, detail="Feed not found")
    # Only for a new address: a feed that has one already can still be edited.
    if feed_url != old["feed_url"] and (problem := ended_feed_text(feed_url)):
        return _back_with_notice(request, guild_id, f"{problem} Nothing was saved.")
    channels = await _guild_channels(guild_id)
    if str(channel_id).strip() == str(old["channel_id"]):
        channel = old["channel_id"]   # unchanged: editable even if that channel is gone
    else:
        channel, problem = _checked_channel(channel_id, channels)
        if problem:
            return _back_with_notice(request, guild_id, problem)
    new = {"name": name, "feed_url": feed_url, "channel_id": channel,
           "avatar_url": avatar_url or None, "color": color_value, "categories": cats,
           "videos": videos, "adult_filter": adult_filter}
    async with pool.acquire() as conn:
        async with conn.transaction():
            if old["template_kind"] not in (None, "object"):
                # A template stored as a JSON scalar (null, or a string holding
                # the object) breaks the key updates below ("cannot delete
                # from scalar"): store it as the object the bot reads it as.
                await conn.execute(
                    "UPDATE feeds SET embed_template = $1::jsonb WHERE id=$2 AND guild_id=$3",
                    json.dumps(_template_of(dict(old))), feed_id, guild_id,
                )
            await conn.execute(
                """UPDATE feeds SET name=$1, feed_url=$2, channel_id=$3,
                   avatar_url=$4, color=COALESCE($5, color),
                   embed_template = CASE
                       WHEN $8::jsonb IS NULL THEN embed_template
                       WHEN $8::jsonb = '[]'::jsonb THEN embed_template - 'categories'
                       ELSE COALESCE(embed_template, '{}'::jsonb)
                            || jsonb_build_object('categories', $8::jsonb)
                   END
                   WHERE id=$6 AND guild_id=$7""",
                name, feed_url, channel, avatar_url or None,
                color_value,
                feed_id, guild_id, cats_json,
            )
            if color_value is not None:
                # Keep the template's colour in step: /feeds reads it as a
                # fallback and legacy (non-CV2) embeds use it.
                await conn.execute(
                    """UPDATE feeds SET embed_template = embed_template
                           || jsonb_build_object('color', $1::int)
                       WHERE id=$2 AND guild_id=$3 AND embed_template IS NOT NULL""",
                    color_value, feed_id, guild_id,
                )
            for key, on in (("video_followups", videos), ("adult_filter", adult_filter)):
                if on is None:
                    continue
                # These settings are template keys (absent = on), like the
                # category filter; the rest of the template stays as it is.
                await conn.execute(
                    """UPDATE feeds SET embed_template = CASE
                           WHEN $1::boolean THEN embed_template - $2::text
                           ELSE COALESCE(embed_template, '{}'::jsonb)
                                || jsonb_build_object($2::text, false)
                       END
                       WHERE id=$3 AND guild_id=$4""",
                    on, key, feed_id, guild_id,
                )
    changes = _describe_feed_changes(dict(old), new, _channel_labels(channels))
    if changes:
        await _log_event(guild_id, "feed_updated", "Changed " + "; ".join(changes) + ".",
                         user, feed_id=feed_id, feed_name=name)
    return RedirectResponse(f"/guild/{guild_id}", status_code=303)


@app.post("/guild/{guild_id}/feeds/{feed_id}/delete")
async def feed_delete(request: Request, guild_id: int, feed_id: int):
    user = await _require_guild_access(request, guild_id)
    async with pool.acquire() as conn:
        gone = await conn.fetchrow(
            "DELETE FROM feeds WHERE id=$1 AND guild_id=$2 RETURNING name, feed_url",
            feed_id, guild_id,
        )
    if gone:  # the row is gone, so the event keeps the name only
        await _log_event(guild_id, "feed_deleted", f"Deleted the feed ({gone['feed_url']}).",
                         user, feed_name=gone["name"])
    return RedirectResponse(f"/guild/{guild_id}", status_code=303)


@app.post("/guild/{guild_id}/feeds/{feed_id}/toggle")
async def feed_toggle(request: Request, guild_id: int, feed_id: int):
    user = await _require_guild_access(request, guild_id)
    async with pool.acquire() as conn:
        current = await conn.fetchrow(
            "SELECT name, enabled, channel_id FROM feeds WHERE id=$1 AND guild_id=$2", feed_id, guild_id)
    if current is None:
        return RedirectResponse(f"/guild/{guild_id}", status_code=303)
    if not current["enabled"]:
        # Enabling a feed whose channel is gone would only get it turned off
        # again at its next new entry. (Bot unreachable: we can't tell, allow it.)
        channels = await _guild_channels(guild_id)
        if channels is not None and str(current["channel_id"]) not in {ch["id"] for ch in channels}:
            return _back_with_notice(
                request, guild_id,
                f"{current['name']}: its channel was deleted, so it stays off. Open the feed, pick "
                f"another channel and save, then enable it.")
    async with pool.acquire() as conn:
        # `enabled = $3`: a double click toggles once, not back again.
        row = await conn.fetchrow(
            "UPDATE feeds SET enabled = NOT enabled WHERE id=$1 AND guild_id=$2 AND enabled = $3 "
            "RETURNING name, enabled",
            feed_id, guild_id, current["enabled"],
        )
    if row:
        await _log_event(
            guild_id, "feed_enabled" if row["enabled"] else "feed_disabled",
            "Enabled the feed." if row["enabled"] else
            "Disabled the feed: it doesn't post until it's enabled again.",
            user, feed_id=feed_id, feed_name=row["name"])
    return RedirectResponse(f"/guild/{guild_id}", status_code=303)


# Fetching a feed and its article page, then posting, can take a while; this
# stays under Cloudflare's 100-second limit for the whole request.
POST_LATEST_TIMEOUT = 90.0


@app.post("/guild/{guild_id}/feeds/{feed_id}/post-latest")
async def feed_post_latest(request: Request, guild_id: int, feed_id: int):
    """Ask the bot to post the feed's newest entry in its channel now, to see a
    changed feed without waiting for a new entry (FeedCog.post_latest)."""
    user = await _require_guild_access(request, guild_id)
    async with pool.acquire() as conn:
        row = await conn.fetchrow("SELECT name FROM feeds WHERE id=$1 AND guild_id=$2", feed_id, guild_id)
    if not row:
        return _back_with_notice(request, guild_id, "That feed doesn't exist any more.")
    name = row["name"]
    # The bot writes the Log entry, with this user, even if we stop waiting.
    who = {"actor_id": str(user.get("id") or ""), "actor_name": (user.get("username") or "")[:100]}
    result = await _post_bot_api(f"/api/bot/guild/{guild_id}/feeds/{feed_id}/post-latest", who,
                                 timeout=POST_LATEST_TIMEOUT)
    if result is None:
        return _back_with_notice(request, guild_id,
                                 f"{name}: the bot can't be reached, so nothing was posted. Try again in a minute.")
    if result.get("timeout"):
        return _back_with_notice(request, guild_id,
                                 f"{name}: the bot is still working on it (the feed or its article page is slow), "
                                 f"so it may still post the entry. Check the channel and the Log in a minute "
                                 f"before trying again.")
    if result.get("ok"):
        return _back_with_notice(request, guild_id, f"{name}: {result.get('message')}", kind="success")
    log.info("Post latest for feed %s of guild %s: %s", feed_id, guild_id,
             result.get("message") or result.get("error"))
    return _back_with_notice(request, guild_id,
                             f"{name}: {result.get('message') or result.get('error') or 'nothing was posted.'}")


# ── Feed URL validation ─────────────────────────────────────────────────────

async def _public_addresses(url: str) -> tuple[list[str], Optional[str]]:
    """(addresses to connect to, None) if the panel may fetch this URL, else
    ([], why not).

    The panel runs next to the bot API and the database, so it only fetches
    http(s) URLs whose host resolves to public addresses only: no loopback,
    private (Docker network included), link-local or reserved ranges. The
    caller connects to these addresses, not the host name: looking the name up
    again could get a different, internal answer (DNS rebinding).
    """
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        return [], "Only http:// and https:// URLs can be checked."
    try:
        port = parts.port or (443 if parts.scheme == "https" else 80)
        infos = await asyncio.get_running_loop().getaddrinfo(
            parts.hostname, port, type=socket.SOCK_STREAM)
    except (OSError, UnicodeError, ValueError):
        return [], "Host not found."
    addresses: list[str] = []
    for info in infos:
        try:
            address = ipaddress.ip_address(str(info[4][0]).split("%", 1)[0])
        except ValueError:
            return [], "That address can't be checked."
        if not address.is_global:
            return [], "That address is inside a private network, so it isn't checked."
        if str(address) not in addresses:
            addresses.append(str(address))
    if not addresses:
        return [], "Host not found."
    return addresses, None


def _url_check_error(exc: Exception) -> str:
    """What the panel shows when a feed URL check fails: the error's own text, or
    a plain sentence when it has none (some connection failures and timeouts
    carry no message, which left the panel showing an empty error)."""
    text = str(exc).strip()
    if text:
        return text[:200]
    if isinstance(exc, httpx.TimeoutException):
        return "The server didn't answer in time."
    if isinstance(exc, httpx.ConnectError):
        return "Couldn't connect to the server."
    return f"The check failed ({type(exc).__name__})."


@app.post("/api/validate/feed-url")
async def validate_feed_url(request: Request):
    """Check a feed URL for the add/edit forms: reachable, and looks like a feed.

    Logged-in users only, and never inside the server's own network
    (_public_addresses), connecting to an address that was checked. Redirects
    aren't followed, so a public URL can't bounce the request to an internal
    one; a redirect still counts as reachable.
    """
    _require_login(request)
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"valid": False, "error": "Invalid JSON"}, status_code=400)
    url = (body.get("url") or "").strip()
    if not url:
        return JSONResponse({"valid": False, "error": "URL required"}, status_code=400)
    if problem := ended_feed_text(url):
        return JSONResponse({"valid": False, "error": problem})
    try:
        host = urlsplit(url).hostname
    except ValueError:  # e.g. "https://[broken/feed"
        return JSONResponse({"valid": False, "error": "That isn't a valid URL."})
    addresses, problem = await _public_addresses(url)
    if problem:
        log.info("Feed URL check refused for %s: %s", host, problem)
        return JSONResponse({"valid": False, "error": problem})
    try:
        target = httpx.URL(url)
        async with httpx.AsyncClient(timeout=8.0, follow_redirects=False) as client:
            for i, address in enumerate(addresses[:3]):  # the next one if a connect fails
                try:
                    resp = await client.get(
                        target.copy_with(host=address),
                        headers={
                            "Host": target.netloc.decode("ascii"),
                            "User-Agent": "Tausendsassa/1.0 (Feed Validator)",
                            "Accept": "application/rss+xml, application/atom+xml, application/xml, text/xml, */*",
                        },
                        # TLS still checks the certificate against the host name.
                        extensions={"sni_hostname": target.raw_host.decode("ascii")}
                        if target.scheme == "https" else None,
                    )
                    break
                except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
                    log.debug("Feed URL check %s: connecting to %s failed: %r", host, address, exc)
                    if i == min(len(addresses), 3) - 1:
                        raise
        log.debug("Feed URL check %s (%s) -> %d %s", host, address, resp.status_code,
                  resp.headers.get("content-type", ""))
        content_type = resp.headers.get("content-type", "")
        is_xml = any(t in content_type for t in ("xml", "rss", "atom"))
        return JSONResponse({
            "valid": resp.status_code < 400,
            "status": resp.status_code,
            "content_type": content_type,
            "is_feed": is_xml or ".xml" in url or "/feed" in url or "/rss" in url,
        })
    except Exception as e:
        log.info("Feed URL check for %s failed: %r", host, e)
        return JSONResponse({"valid": False, "error": _url_check_error(e)})


# ── Privacy & Terms ──────────────────────────────────────────────────────────

import re as _re

def _joined_lines(text: str) -> list[str]:
    """Lines with wrapped ones joined: a line that continues a list item or a
    paragraph (no heading, list marker or blank line before it) is added to
    the line before, as Markdown does."""
    lines: list[str] = []
    for line in text.split("\n"):
        starts_block = (not line.strip() or line.startswith("#") or line.startswith("- ")
                        or _re.match(r"^\d+\. ", line))
        if not starts_block and lines and lines[-1].strip() and not lines[-1].startswith("#"):
            lines[-1] += " " + line.strip()
        else:
            lines.append(line)
    return lines


def _simple_md_to_html(text: str) -> str:
    """Minimal markdown → HTML: headers, bold, code, links, lists, paragraphs."""
    out = []
    in_list = None  # None, "ul", or "ol"
    for line in _joined_lines(text):
        # Bold, inline code
        line = _re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", line)
        line = _re.sub(r"`([^`]+)`", r"<code>\1</code>", line)
        # Inline links [text](url)
        line = _re.sub(r"\[([^\]]+)\]\(([^)]+)\)", r'<a href="\2" class="text-discord hover:underline">\1</a>', line)
        # H3
        if line.startswith("### "):
            if in_list:
                out.append(f"</{in_list}>")
                in_list = None
            out.append(f'<h3 class="text-lg font-semibold text-white mt-6 mb-2">{line[4:]}</h3>')
        # H2
        elif line.startswith("## "):
            if in_list:
                out.append(f"</{in_list}>")
                in_list = None
            out.append(f'<h2 class="text-xl font-semibold text-white mt-8 mb-3">{line[3:]}</h2>')
        # H1
        elif line.startswith("# "):
            if in_list:
                out.append(f"</{in_list}>")
                in_list = None
            out.append(f'<h1 class="text-2xl font-bold text-white mt-6 mb-4">{line[2:]}</h1>')
        # Unordered list
        elif line.startswith("- "):
            if in_list != "ul":
                if in_list:
                    out.append(f"</{in_list}>")
                out.append('<ul class="list-disc pl-5 space-y-1 text-text-2 mb-3">')
                in_list = "ul"
            out.append(f"<li>{line[2:]}</li>")
        # Numbered list
        elif _re.match(r"^\d+\. ", line):
            if in_list != "ol":
                if in_list:
                    out.append(f"</{in_list}>")
                out.append('<ol class="list-decimal pl-5 space-y-1 text-text-2 mb-3">')
                in_list = "ol"
            list_text = _re.sub(r"^\d+\. ", "", line)
            out.append(f"<li>{list_text}</li>")
        # Empty line
        elif line.strip() == "":
            if in_list:
                out.append(f"</{in_list}>")
                in_list = None
        # Paragraph
        else:
            if in_list:
                out.append(f"</{in_list}>")
                in_list = None
            out.append(f'<p class="text-text-2 mb-3">{line}</p>')
    if in_list:
        out.append(f"</{in_list}>")
    return "\n".join(out)


@app.get("/privacy", response_class=HTMLResponse)
async def privacy_page(request: Request):
    from webapp.legal import privacy_policy
    return templates.TemplateResponse(request, "privacy.html", {
        "title": "Privacy Policy",
        "content_html": _simple_md_to_html(privacy_policy()),
    })


@app.get("/terms", response_class=HTMLResponse)
async def terms_page(request: Request):
    from webapp.legal import terms_of_service
    return templates.TemplateResponse(request, "terms.html", {
        "title": "Terms of Service",
        "content_html": _simple_md_to_html(terms_of_service()),
    })


# ── Feed monitor channel ────────────────────────────────────────────────────
# The bot posts a one-line notice there when a feed keeps failing, recovers,
# or is turned off after failed deliveries (cogs/feeds.py _notify_monitor).

@app.post("/guild/{guild_id}/monitor-channel")
async def monitor_channel_update(
    request: Request,
    guild_id: int,
    channel_id: Optional[str] = Form(None),
):
    user = await _require_guild_access(request, guild_id)
    if (channel_id or "").strip():
        channels = await _guild_channels(guild_id)
        channel, problem = _checked_channel(channel_id, channels)
        if problem:
            return _back_with_notice(request, guild_id, problem, anchor="#settings")
        async with pool.acquire() as conn:
            old = await conn.fetchval(
                "SELECT channel_id FROM feed_monitor_channels WHERE guild_id=$1", guild_id)
            await conn.execute(
                """INSERT INTO feed_monitor_channels (guild_id, channel_id)
                   VALUES ($1, $2)
                   ON CONFLICT (guild_id) DO UPDATE SET channel_id=$2""",
                guild_id, channel,
            )
        if old != channel:
            label = _channel_labels(channels).get(str(channel), f"channel {channel}")
            await _log_event(guild_id, "settings_updated",
                             f"Feed alerts now go to {label}.", user)
    else:
        async with pool.acquire() as conn:
            gone = await conn.fetchval(
                "DELETE FROM feed_monitor_channels WHERE guild_id=$1 RETURNING channel_id", guild_id)
        if gone:
            await _log_event(guild_id, "settings_updated",
                             "Turned feed alerts off (no monitor channel).", user)
    return RedirectResponse(f"/guild/{guild_id}#settings", status_code=303)


# ── Feedback management ─────────────────────────────────────────────────────

# The status menu's values (dashboard.html; db/schema.sql's feedback.status).
FEEDBACK_STATUSES = ("new", "important", "in_progress", "archived")
templates.env.globals["feedback_statuses"] = FEEDBACK_STATUSES


@app.post("/guild/{guild_id}/feedback/{feedback_id}/status")
async def feedback_status_update(
    request: Request,
    guild_id: int,
    feedback_id: int,
    status: str = Form(...),
    admin_note: Optional[str] = Form(None),
):
    user = await _require_guild_access(request, guild_id)
    if status not in FEEDBACK_STATUSES:
        log.info("Feedback #%s of guild %s: status %r refused", feedback_id, guild_id, status[:40])
        return _back_with_notice(request, guild_id, "Unknown feedback status. Nothing was saved.",
                                 anchor="#feedback")
    async with pool.acquire() as conn:
        old = await conn.fetchrow(
            "SELECT status, admin_note FROM feedback WHERE id=$1 AND guild_id=$2",
            feedback_id, guild_id,
        )
        await conn.execute(
            "UPDATE feedback SET status=$1, admin_note=$2, read=true WHERE id=$3 AND guild_id=$4",
            status, admin_note or None, feedback_id, guild_id,
        )
        await _mark_thread_read(conn, guild_id, feedback_id)
    if old:
        changes = []
        if old["status"] != status:
            changes.append(f"status {old['status'].replace('_', ' ')} → {status.replace('_', ' ')}")
        if (old["admin_note"] or None) != (admin_note or None):
            changes.append("note removed" if not admin_note else "note updated")
        if changes:
            await _log_event(guild_id, "feedback_updated",
                             f"Feedback #{feedback_id}: " + "; ".join(changes) + ".", user)
    return RedirectResponse(f"/guild/{guild_id}", status_code=303)


@app.post("/guild/{guild_id}/feedback/{feedback_id}/dm")
async def feedback_dm_reply(
    request: Request,
    guild_id: int,
    feedback_id: int,
    message: str = Form(...),
):
    """Reply to a feedback sender via a bot DM."""
    user = await _require_guild_access(request, guild_id)
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT user_id, is_anonymous FROM feedback WHERE id=$1 AND guild_id=$2",
            feedback_id, guild_id,
        )
        if not row:
            raise HTTPException(status_code=404, detail="Feedback not found")
        if row["is_anonymous"] or not row["user_id"]:
            return _back_with_notice(request, guild_id, "Anonymous feedback cannot be replied to by DM.",
                                     anchor="#feedback")

    text = message.strip()
    if not text:
        return _back_with_notice(request, guild_id, "Reply message must not be empty.", anchor="#feedback")

    result = await _post_bot_api("/api/bot/dm", {"user_id": row["user_id"], "message": text, "feedback_id": feedback_id})
    if result is None:
        return _back_with_notice(request, guild_id, "Bot API unreachable — DM not sent.", anchor="#feedback")

    if result.get("ok"):
        async with pool.acquire() as conn:
            await conn.execute(
                "UPDATE feedback SET read=true WHERE id=$1 AND guild_id=$2",
                feedback_id, guild_id,
            )
            await _mark_thread_read(conn, guild_id, feedback_id)
        # Who replied, not what: the text stays in the feedback thread.
        await _log_event(guild_id, "feedback_replied",
                         f"Replied by DM to feedback #{feedback_id}.", user)
        return _back_with_notice(request, guild_id, "DM sent to the feedback sender.",
                                 kind="success", anchor="#feedback")
    error = result.get("error", "unknown error")
    log.warning("DM reply to feedback #%s of guild %s failed: %s", feedback_id, guild_id, error)
    return _back_with_notice(request, guild_id, f"DM failed: {error}", anchor="#feedback")


async def _mark_thread_read(conn, guild_id: int, feedback_id: int) -> None:
    """An admin acted on this feedback: its user's DM answers count as read."""
    await conn.execute(
        "UPDATE feedback_messages SET read=true "
        "WHERE feedback_id=$1 AND guild_id=$2 AND direction='in' AND NOT read",
        feedback_id, guild_id,
    )


# Images users send with DM replies: only common raster types are served (an
# SVG or HTML "image" could run script on the panel's origin).
SAFE_IMAGE_TYPES = {"image/png", "image/jpeg", "image/gif", "image/webp"}


def _safe_image_type(mime: Optional[str]) -> Optional[str]:
    """The stored type without parameters, if the panel may serve it."""
    mime = (mime or "").split(";")[0].strip().lower()
    return mime if mime in SAFE_IMAGE_TYPES else None


@app.get("/guild/{guild_id}/feedback/messages/{message_id}/image")
async def feedback_message_image(request: Request, guild_id: int, message_id: int):
    """An image from a user's DM answer, for the feedback thread."""
    await _require_guild_access(request, guild_id)
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT image, image_mime FROM feedback_messages "
            "WHERE id=$1 AND guild_id=$2 AND image IS NOT NULL",
            message_id, guild_id,
        )
    mime = _safe_image_type(row["image_mime"]) if row else None
    if mime is None:
        log.debug("Feedback image %s of guild %s not served: %s", message_id, guild_id,
                  "no such image in this server" if row is None else f"type {row['image_mime']!r}")
        raise HTTPException(status_code=404, detail="Image not found")
    return Response(bytes(row["image"]), media_type=mime, headers={
        "X-Content-Type-Options": "nosniff",
        "Content-Security-Policy": "default-src 'none'; sandbox",
        "Cache-Control": "private, max-age=3600",
    })
