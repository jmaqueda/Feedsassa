"""Lightweight aiohttp API server for the web panel.

Shares the bot's asyncio event loop. Exposes the Discord-dependent endpoints
the panel can't serve from the database alone: a server's text channels,
whether a user is still an admin there, sending a feedback reply by DM,
posting a feed's latest entry now, and the servers the bot is in (for the
bot owner).

Only the Compose network reaches it, but other containers share that network
(the Cloudflare tunnel), so every request must carry BOT_API_SECRET in the
X-Bot-Api-Secret header; anything else gets 401 before a handler runs. With
the secret unset every request is refused.
"""

from __future__ import annotations

import hmac
import logging
import time
import types
from typing import Any, Optional

import discord
from aiohttp import web

log = logging.getLogger("tausendsassa.api")

# The panel sends BOT_API_SECRET in this header (webapp.common._bot_api_headers).
SECRET_HEADER = "X-Bot-Api-Secret"

# ── Simple in-memory cache ───────────────────────────────────────────────

_guild_cache: dict[str, tuple[float, Any]] = {}
_CACHE_TTL = 60  # seconds


def _cache_get(key: str) -> Any | None:
    entry = _guild_cache.get(key)
    if entry and time.time() - entry[0] < _CACHE_TTL:
        return entry[1]
    return None


def _cache_set(key: str, value: Any) -> None:
    _guild_cache[key] = (time.time(), value)


# ── Helpers ──────────────────────────────────────────────────────────────

def _guild_channels(bot: Any, guild_id: int) -> list[dict] | None:
    """List text channels for a guild."""
    guild = bot.get_guild(guild_id)
    if not guild:
        return None
    channels = []
    for ch in guild.text_channels:
        channels.append({
            "id": str(ch.id),
            "name": ch.name,
            "category": ch.category.name if ch.category else None,
            "position": ch.position,
        })
    channels.sort(key=lambda c: c["position"])
    return channels


# ── Guild data handlers ──────────────────────────────────────────────────

async def handle_guild_channels(request: web.Request) -> web.Response:
    bot = request.app["bot"]
    try:
        guild_id = int(request.match_info["guild_id"])
    except (ValueError, KeyError):
        return web.json_response({"error": "invalid guild_id"}, status=400)
    cache_key = f"channels:{guild_id}"
    data = _cache_get(cache_key)
    if data is None:
        data = _guild_channels(bot, guild_id)
        if data is None:
            return web.json_response({"error": "guild not found"}, status=404)
        _cache_set(cache_key, data)
    return web.json_response(data)


async def handle_guild_admin(request: web.Request) -> web.Response:
    """GET /api/bot/guild/{guild_id}/admin/{user_id} -> {"admin": bool}

    Whether the user has administrator permission there right now (or owns the
    server). The web panel asks on every server page and change, so a demoted
    admin loses access within the cache time instead of keeping it until their
    7-day session expires. Works without the members intent (REST fallback).
    """
    bot = request.app["bot"]
    try:
        guild_id = int(request.match_info["guild_id"])
        user_id = int(request.match_info["user_id"])
    except (ValueError, KeyError):
        return web.json_response({"error": "invalid id"}, status=400)
    cache_key = f"admin:{guild_id}:{user_id}"
    data = _cache_get(cache_key)
    if data is not None:
        return web.json_response(data)
    guild = bot.get_guild(guild_id)
    if not guild:
        return web.json_response({"error": "guild not found"}, status=404)
    member = guild.get_member(user_id)
    if member is None:
        try:
            member = await guild.fetch_member(user_id)
        except discord.NotFound:
            member = None
        except Exception as exc:
            log.warning("Admin check for user %s in guild %s failed: %r", user_id, guild_id, exc)
            return web.json_response({"error": "lookup failed"}, status=503)
    is_admin = bool(member and (guild.owner_id == user_id or member.guild_permissions.administrator))
    data = {"admin": is_admin}
    _cache_set(cache_key, data)
    log.debug("Admin check: user %s in guild %s -> %s", user_id, guild_id, is_admin)
    return web.json_response(data)


async def handle_dm(request: web.Request) -> web.Response:
    """POST /api/bot/dm — send a DM to a user from the bot.

    Body: {"user_id": int, "message": str, "feedback_id": int (optional)}
    Returns 200 {"ok": true} on success, 4xx/5xx {"ok": false, "error"} on failure.
    """
    bot = request.app["bot"]
    try:
        data = await request.json()
    except Exception:
        return web.json_response({"ok": False, "error": "invalid JSON body"}, status=400)

    try:
        user_id = int(data.get("user_id", 0))
    except (TypeError, ValueError):
        return web.json_response({"ok": False, "error": "invalid user_id"}, status=400)
    message = (data.get("message") or "").strip()
    if user_id <= 0:
        return web.json_response({"ok": False, "error": "invalid user_id"}, status=400)
    if not message:
        return web.json_response({"ok": False, "error": "empty message"}, status=400)
    feedback_id = None
    try:
        raw_fid = data.get("feedback_id")
        if raw_fid is not None:
            feedback_id = int(raw_fid)
    except (TypeError, ValueError):
        feedback_id = None

    user = bot.get_user(user_id)
    if user is None:
        try:
            user = await bot.fetch_user(user_id)
        except discord.NotFound:
            log.warning("DM for feedback #%s not sent: user=%s not found", feedback_id, user_id)
            return web.json_response({"ok": False, "error": "user not found"}, status=404)
        except Exception as exc:
            log.warning("DM for feedback #%s not sent: looking up user=%s failed: %r",
                        feedback_id, user_id, exc)
            return web.json_response({"ok": False, "error": f"failed to fetch user: {exc}"}, status=500)

    try:
        await user.send(message)
    except discord.Forbidden:
        log.info("DM for feedback #%s not sent: user=%s has DMs closed or shares no server",
                 feedback_id, user_id)
        return web.json_response(
            {"ok": False, "error": "user has DMs disabled or shares no guild with the bot"},
            status=403,
        )
    except discord.HTTPException as exc:
        log.warning("DM for feedback #%s to user=%s failed: %s", feedback_id, user_id, exc)
        return web.json_response({"ok": False, "error": f"failed to send DM: {exc}"}, status=500)

    # Persist the outgoing message to the feedback conversation thread.
    # Must never fail the request — logging is best-effort.
    try:
        db = getattr(bot, "db", None)
        if db and db.is_connected:
            if feedback_id:
                row = await db.feedback.fetchrow(
                    "SELECT guild_id FROM feedback WHERE id = $1", feedback_id)
                guild_id = row["guild_id"] if row else 0
            else:
                guild_id = 0
            await db.feedback.add_message(
                feedback_id=feedback_id or 0,
                guild_id=guild_id,
                user_id=user_id,
                direction="out",
                content=message,
            )
    except Exception:
        log.exception("Failed to record outgoing DM for user=%s", user_id)

    log.info("DM sent to user=%s for feedback #%s", user_id, feedback_id)
    return web.json_response({"ok": True})


async def handle_post_latest(request: web.Request) -> web.Response:
    """POST /api/bot/guild/{guild_id}/feeds/{feed_id}/post-latest

    The panel's "Post latest" button: post the feed's newest entry in its
    channel now (FeedCog.post_latest). The panel has checked the user is an
    admin of that server and sends {"actor_id", "actor_name"}: the bot writes
    the Log entry with them (source "panel"), so it's there even if the panel
    stopped waiting. 200 with {"ok", "message", "title"} whether or not it
    posted; 404 for a feed that isn't in that server.
    """
    bot = request.app["bot"]
    try:
        guild_id = int(request.match_info["guild_id"])
        feed_id = int(request.match_info["feed_id"])
    except (ValueError, KeyError):
        return web.json_response({"ok": False, "error": "invalid id"}, status=400)
    cog = bot.get_cog("FeedCog")
    db = getattr(bot, "db", None)
    if cog is None or db is None:
        return web.json_response({"ok": False, "error": "the bot isn't ready yet"}, status=503)
    try:
        feed = await db.feeds.get_feed(feed_id)
    except Exception as exc:
        log.warning("Post latest: reading feed %s failed: %r", feed_id, exc)
        return web.json_response({"ok": False, "error": "couldn't read the feed"}, status=503)
    if feed is None or feed.guild_id != guild_id:  # never another server's feed
        return web.json_response({"ok": False, "error": "feed not found"}, status=404)
    try:
        body = await request.json() if request.can_read_body else {}
    except Exception:  # not JSON: post anyway, the Log entry just has no name
        body = {}
    body = body if isinstance(body, dict) else {}
    actor_id = str(body.get("actor_id") or "")
    actor = (types.SimpleNamespace(id=int(actor_id), name=str(body.get("actor_name") or "")[:100] or None)
             if actor_id.isdigit() else None)
    result = await cog.post_latest(guild_id, cog._feed_to_dict(feed), actor=actor, source="panel")
    return web.json_response(result)


async def handle_servers(request: web.Request) -> web.Response:
    """Every server the bot is in, for the panel's owner-only section (the
    panel asks only when the bot owner is logged in)."""
    from core.bot_servers import server_list
    return web.json_response({"servers": server_list(request.app["bot"])})


# ── Shared secret ────────────────────────────────────────────────────────

def secret_matches(given: Optional[str], secret: str) -> bool:
    """Whether the header's value is the configured secret. An unset secret
    matches nothing (not even an empty header). Constant-time comparison."""
    if not secret or not given:
        return False
    # aiohttp decodes header bytes with surrogateescape; encode them back the
    # same way, so odd bytes compare as unequal instead of raising.
    return hmac.compare_digest(given.encode("utf-8", "surrogateescape"),
                               secret.encode("utf-8", "surrogateescape"))


@web.middleware
async def require_secret(request: web.Request, handler):
    """Refuse a request without the right secret with 401, before routing's
    handler (or its 404) runs. The log line says why, never the header's
    value, and shows the path as sent (percent-encoded), so an encoded
    newline can't add a fake line to the log."""
    secret = request.app["api_secret"]
    given = request.headers.get(SECRET_HEADER)
    if secret_matches(given, secret):
        return await handler(request)
    if not secret:
        why = "BOT_API_SECRET isn't set"
    elif given is None:
        why = f"no {SECRET_HEADER} header"
    else:
        why = f"wrong {SECRET_HEADER}"
    log.warning("Bot API: refused %s %s from %s: %s", request.method, request.raw_path, request.remote, why)
    return web.json_response({"ok": False, "error": "unauthorized"}, status=401)


# ── App factory ──────────────────────────────────────────────────────────

def create_app(bot: Any, secret: Optional[str] = None) -> web.Application:
    """The API app. `secret` defaults to BOT_API_SECRET (core.config)."""
    if secret is None:
        from core.config import config
        secret = config.bot_api_secret
    app = web.Application(middlewares=[require_secret])
    app["bot"] = bot
    app["api_secret"] = secret

    app.router.add_post("/api/bot/dm", handle_dm)
    app.router.add_get("/api/bot/servers", handle_servers)
    app.router.add_get("/api/bot/guild/{guild_id}/channels", handle_guild_channels)
    app.router.add_get("/api/bot/guild/{guild_id}/admin/{user_id}", handle_guild_admin)
    app.router.add_post("/api/bot/guild/{guild_id}/feeds/{feed_id}/post-latest", handle_post_latest)

    return app


async def start_api_server(bot: Any, port: int = 8090) -> web.AppRunner:
    """Start the API server on the bot's event loop. Returns the runner for cleanup."""
    app = create_app(bot)
    if not app["api_secret"]:
        log.error("BOT_API_SECRET isn't set: the API refuses every request, so the web panel can't "
                  "list channels, check admins, post a feed's latest entry, reply to feedback or show "
                  "the bot's servers. Set the same value for the bot and the webapp in .env.")
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", port)
    await site.start()
    log.info(f"API server listening on port {port}")
    return runner
