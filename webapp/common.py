"""What the panel's routes (webapp/routes/) share: settings from .env, the
`webapp` logger, the database pool, page templates, the bot's internal API,
the access checks, Log entries, notices and channel checks.

Settings are read here. The functions here that use BOT_OWNER_ID,
BOT_API_BASE and BOT_API_SECRET read them when called, and the routes read
BOT_OWNER_ID as common.BOT_OWNER_ID, so a test patches them on this module
(webapp.common).
"""

from __future__ import annotations

import json
import logging
import os
import secrets
from pathlib import Path
from typing import Any, Optional

import asyncpg
import httpx
from dotenv import load_dotenv
from fastapi import Request, HTTPException
from fastapi.responses import RedirectResponse
from fastapi.templating import Jinja2Templates

# The bot's colour parser, copied into the webapp image (Dockerfile.webapp).
from core.colors import ColorUtil
# SUPPORT_SERVER_URL's check, shared with the bot (also copied into the image).
from core import support_link
from webapp.feed_rules import (
    MAX_FEEDS_PER_GUILD, feed_adult_filter_on, feed_categories, feed_color_hex,
    feed_limit_text, feed_videos_on,
)

load_dotenv()

# The panel's own log lines (uvicorn's access log is separate). LOG_LEVEL=DEBUG
# adds admin checks, bot API answers, refused channels and URLs, and image
# requests. Never log tokens, cookies or webhook URLs. Every module of the
# panel logs through this one logger, so every line says "webapp".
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

# ── Database and templates ───────────────────────────────────────────────────
# The app's lifespan (webapp.main) opens the pool at startup and closes it at
# shutdown, so other modules use it as common.pool, never as an imported name
# (that would stay None).
pool: Optional[asyncpg.Pool] = None
BASE = Path(__file__).parent
templates = Jinja2Templates(directory=str(BASE / "templates"))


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
# The feed limit (webapp.feed_rules): the server page shows a note instead of
# the Add feed form at the limit.
templates.env.globals["max_feeds_per_guild"] = MAX_FEEDS_PER_GUILD
templates.env.globals["feed_limit_text"] = feed_limit_text

# ── The bot's internal API ───────────────────────────────────────────────────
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


# ── Access: login and the admin re-check ─────────────────────────────────────

def _is_bot_owner(user: dict) -> bool:
    """The session user is the bot owner: marked so at login and still
    BOT_OWNER_ID now (a 7-day session outlives a changed setting)."""
    return bool(user.get("is_owner")) and BOT_OWNER_ID != 0 and str(user.get("id")) == str(BOT_OWNER_ID)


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


# ── Notices ──────────────────────────────────────────────────────────────────

def _back_with_notice(request: Request, guild_id: int, text: str, kind: str = "error",
                      anchor: str = "") -> RedirectResponse:
    """Back to the server page (optionally a card: "#settings"), showing text once
    as an error or success notice: in that card, else at the top of the page."""
    request.session["flash"] = {"type": kind, "text": text, "card": anchor.lstrip("#")}
    return RedirectResponse(f"/guild/{guild_id}{anchor}", status_code=303)


# ── A server's channels (from the bot) ───────────────────────────────────────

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


# ── Feedback: statuses and DM images ─────────────────────────────────────────

# The status menu's values (dashboard.html; db/schema.sql's feedback.status).
FEEDBACK_STATUSES = ("new", "important", "in_progress", "archived")
templates.env.globals["feedback_statuses"] = FEEDBACK_STATUSES

# Images users send with DM replies: only common raster types are served (an
# SVG or HTML "image" could run script on the panel's origin). The server page
# shows only these, and the image route serves only these.
SAFE_IMAGE_TYPES = {"image/png", "image/jpeg", "image/gif", "image/webp"}


def _safe_image_type(mime: Optional[str]) -> Optional[str]:
    """The stored type without parameters, if the panel may serve it."""
    mime = (mime or "").split(";")[0].strip().lower()
    return mime if mime in SAFE_IMAGE_TYPES else None
