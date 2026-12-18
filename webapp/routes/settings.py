"""A server's settings (the Server Settings card): the channel for feed alerts
(/guild/{id}/monitor-channel)."""

from __future__ import annotations

from typing import Optional

from fastapi import APIRouter, Request, Form
from fastapi.responses import RedirectResponse

from webapp import common
from webapp.common import (
    _back_with_notice, _channel_labels, _checked_channel, _guild_channels, _log_event,
    _require_guild_access,
)

router = APIRouter()


# ── Feed monitor channel ────────────────────────────────────────────────────
# The bot posts a one-line notice there when a feed keeps failing, recovers,
# or is turned off after failed deliveries (cogs/feeds_health.py _notify_monitor).

@router.post("/guild/{guild_id}/monitor-channel")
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
        async with common.pool.acquire() as conn:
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
        async with common.pool.acquire() as conn:
            gone = await conn.fetchval(
                "DELETE FROM feed_monitor_channels WHERE guild_id=$1 RETURNING channel_id", guild_id)
        if gone:
            await _log_event(guild_id, "settings_updated",
                             "Turned feed alerts off (no monitor channel).", user)
    return RedirectResponse(f"/guild/{guild_id}#settings", status_code=303)
