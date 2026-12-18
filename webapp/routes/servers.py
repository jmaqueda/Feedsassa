"""The server list (/guilds, with the bot owner's list of every server the bot
is in) and a server's page (/guild/{id}: feeds, feedback, Log, settings)."""

from __future__ import annotations

import datetime as dt

import asyncpg
from fastapi import APIRouter, Request, HTTPException
from fastapi.responses import HTMLResponse, RedirectResponse

from webapp import common
from webapp.common import (
    _bot_api_get, _fetch_bot_api, _is_bot_owner, _safe_image_type, _still_admin, templates,
)

router = APIRouter()


@router.get("/guilds", response_class=HTMLResponse)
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


def bot_server_totals(servers: list[dict]) -> dict:
    return {"members": sum(s.get("members") or 0 for s in servers),
            "feeds": sum(s.get("feeds") or 0 for s in servers),
            "feeds_on": sum(s.get("feeds_on") or 0 for s in servers)}


@router.get("/guild/{guild_id}", response_class=HTMLResponse)
async def dashboard(request: Request, guild_id: int):
    user = request.session.get("user")
    if not user:
        return RedirectResponse("/login")

    flash = request.session.pop("flash", None)

    if not await _still_admin(guild_id, user):
        raise HTTPException(status_code=403, detail="Access denied")

    async with common.pool.acquire() as conn:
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
