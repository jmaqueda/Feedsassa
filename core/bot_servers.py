"""The servers the bot is in, for its owner: the /servers command
(cogs/owner.py) and the web panel's owner-only section (through the bot API's
GET /api/bot/servers) both use server_list(); the owner's join/leave alert
(cogs/owner.py, OWNER_ALERT_CHANNEL_ID) uses alert_text().
"""

from __future__ import annotations

from typing import Any

import discord

# A CV2 message holds at most 4000 characters of text; leave room for the header.
_MAX_TEXT = 3800


def server_list(bot: Any) -> list[dict]:
    """Every server the bot is in, biggest first: id, name, icon, members,
    when the bot joined, its feeds (from the feed cache) and whether Discord
    can reach the server right now."""
    cog = bot.get_cog("FeedCog")
    feeds_by_guild = getattr(cog, "_feeds_cache", None) or {}
    servers = []
    for guild in bot.guilds:
        feeds = feeds_by_guild.get(guild.id) or []
        me = getattr(guild, "me", None)
        joined = getattr(me, "joined_at", None)
        icon = getattr(guild, "icon", None)
        servers.append({
            "id": str(guild.id),
            "name": getattr(guild, "name", None) or None,
            "icon": getattr(icon, "key", None),
            "members": getattr(guild, "member_count", None),
            "joined_at": joined.isoformat() if joined else None,
            "unavailable": bool(getattr(guild, "unavailable", False)),
            "feeds": len(feeds),
            "feeds_on": sum(1 for f in feeds if f.get("enabled", True)),
        })
    servers.sort(key=lambda s: (-(s["members"] or 0), (s["name"] or "").lower(), s["id"]))
    return servers


def _plural(n: int, word: str) -> str:
    return f"{n:,} {word}" if n == 1 else f"{n:,} {word}s"


def _feeds_text(feeds: int, on: int) -> str:
    text = _plural(feeds, "feed")
    return f"{text} ({on:,} on)" if feeds and on != feeds else text


def servers_text(servers: list[dict], bot_name: str = "The bot") -> str:
    """The /servers answer: the count, totals, then one line per server."""
    members = sum(s["members"] or 0 for s in servers)
    feeds = sum(s["feeds"] for s in servers)
    on = sum(s["feeds_on"] for s in servers)
    lines = [
        f"## 🌐 {discord.utils.escape_markdown(bot_name)} is in {_plural(len(servers), 'server')}",
        f"-# {_plural(members, 'member')} in all · {_feeds_text(feeds, on)}",
    ]
    used = sum(len(line) + 1 for line in lines)
    for i, s in enumerate(servers):
        if s["unavailable"] or not s["name"]:
            line = f"- *A server Discord can't reach right now* (ID {s['id']})"
        else:
            line = (f"- **{discord.utils.escape_markdown(s['name'])}** · "
                    f"{_plural(s['members'] or 0, 'member')} · {_feeds_text(s['feeds'], s['feeds_on'])}")
            if s["joined_at"]:
                joined = discord.utils.parse_time(s["joined_at"])
                line += f" · added {discord.utils.format_dt(joined, 'D')}"
        more = f"-# …and {len(servers) - i} more"
        if used + len(line) + 1 + len(more) > _MAX_TEXT:
            lines.append(more)
            break
        lines.append(line)
        used += len(line) + 1
    return "\n".join(lines)


def alert_text(guild: Any, joined: bool, servers: int) -> str:
    """The owner's alert when the bot joins or leaves `guild`: which it was,
    the server's name (no formatting), ID and members, and how many servers
    the bot is in now."""
    name = getattr(guild, "name", None)
    name = f"**{discord.utils.escape_markdown(name)}**" if name else "a server"
    details = [f"ID {guild.id}"]
    members = getattr(guild, "member_count", None)
    if members is not None:
        details.append(_plural(members, "member"))
    details.append(f"now in {_plural(servers, 'server')}")
    head = f"📥 Joined {name}" if joined else f"📤 Left {name}"
    return head + "\n" + " · ".join(details)
