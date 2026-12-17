"""Per-guild events for the web panel's Log card (table bot_events).

Only things a server admin can act on or should know about are recorded:
a feed that keeps failing to fetch (and when it recovers), entries that
couldn't be delivered or posted, feeds the bot deleted, webhooks it created,
and what admins changed through /feeds (with who did it). The panel records
its own admin actions in the same table. Each is one row, so the panel shows
a server only its own events, unlike the bot's log files.
"""
from __future__ import annotations

import logging
from typing import Any, Callable, List, Optional

import asyncpg

from core.feeds_adult import filter_on
from core.feeds_video import followups_on

log = logging.getLogger("tausendsassa.feed_events")

_MAX_MESSAGE = 500
_table_missing = False  # set once bot_events turns out not to exist


async def record(db: Any, guild_id: int, level: str, kind: str, message: str,
                 feed_cfg: Optional[dict] = None, actor: Any = None,
                 source: Optional[str] = None) -> None:
    """Store one event. Never raises: posting must not depend on the Log.

    actor: the Discord user behind an admin change (source "discord"); None
    for things the bot did on its own (source "bot"). `source` overrides
    that, e.g. "panel" for a panel request the bot carried out (actor: an
    object with the panel user's id and name)."""
    global _table_missing
    if db is None or _table_missing:
        return
    feed_cfg = feed_cfg or {}
    message = message if len(message) <= _MAX_MESSAGE else message[:_MAX_MESSAGE - 1] + "…"
    feed_id, feed_name = feed_cfg.get("id"), feed_cfg.get("name")
    who = {"actor_id": None, "actor_name": None, "source": source or "bot"}
    if actor is not None:
        who = {"actor_id": getattr(actor, "id", None),
               "actor_name": getattr(actor, "display_name", None) or getattr(actor, "name", None),
               "source": source or "discord"}
    for attempt in (1, 2):
        try:
            await db.events.add(int(guild_id), level, kind, message,
                                feed_id=feed_id, feed_name=feed_name, **who)
            log.debug("Event %s/%s for guild %s, feed %r: %s",
                      level, kind, guild_id, feed_name, message)
            return
        except asyncpg.exceptions.UndefinedTableError:
            _table_missing = True
            log.warning("Table bot_events is missing, so feed events aren't recorded for "
                        "the web panel's Log. Run db/migrations/002_bot_events.sql.")
            return
        except asyncpg.exceptions.ForeignKeyViolationError:
            if attempt == 1 and feed_id is not None:
                feed_id = None  # the feed was just deleted; keep its name only
                continue
            log.warning("Couldn't record %s event for guild %s (guild not registered)",
                        kind, guild_id)
            return
        except Exception:
            log.warning("Couldn't record %s event for guild %s", kind, guild_id, exc_info=True)
            return


def categories_of(tpl: Any) -> List[str]:
    raw = tpl.get("categories") if isinstance(tpl, dict) else None
    if not raw:
        return []
    if isinstance(raw, str):
        raw = raw.split(",")
    return [str(c).strip() for c in raw if str(c).strip()]


def describe_feed_changes(old: dict, updates: dict,
                          channel_name: Callable[[Any], str] = lambda cid: str(cid)) -> List[str]:
    """Human-readable list of what `updates` changes on feed `old` (feed dicts
    as the cog keeps them). Webhook URLs are never shown: they hold a token.
    `enabled` is left out; callers record it as feed_enabled/feed_disabled."""
    changes: List[str] = []

    def differs(key):
        return key in updates and updates[key] != old.get(key)

    if differs("name"):
        changes.append(f'renamed "{old.get("name")}" → "{updates["name"]}"')
    if differs("feed_url"):
        changes.append(f"URL → {updates['feed_url']}")
    if differs("channel_id"):
        changes.append(f"channel → {channel_name(updates['channel_id'])} "
                       f"(was {channel_name(old.get('channel_id'))})")
    if differs("avatar_url"):
        changes.append("avatar removed" if not updates["avatar_url"] else "avatar changed")
    if differs("max_items"):
        changes.append(f"max items {old.get('max_items')} → {updates['max_items']}")
    if "embed_template" in updates:
        old_tpl, new_tpl = old.get("embed_template") or {}, updates["embed_template"] or {}
        if categories_of(old_tpl) != categories_of(new_tpl):
            changes.append(f"categories {', '.join(categories_of(old_tpl)) or 'all'} → "
                           f"{', '.join(categories_of(new_tpl)) or 'all'}")
        if followups_on(old_tpl) != followups_on(new_tpl):
            changes.append("video follow-ups " + ("on" if followups_on(new_tpl) else "off"))
        if filter_on(old_tpl) != filter_on(new_tpl):
            changes.append("adult filter " + ("on" if filter_on(new_tpl) else "off"))
    # Colour: the feed's effective colour (color column, else the template's).
    old_color = old.get("color")
    if old_color is None and isinstance(old.get("embed_template"), dict):
        old_color = old["embed_template"].get("color")
    new_color = updates.get("color")
    if new_color is None and isinstance(updates.get("embed_template"), dict):
        new_color = updates["embed_template"].get("color")
    if new_color is not None and new_color != old_color:
        changes.append(f"colour → #{int(new_color):06X}")
    return changes


def short_error(exc: BaseException) -> str:
    """One-line description of an exception for an admin-facing message."""
    text = str(exc).strip().splitlines()[0] if str(exc).strip() else ""
    return f"{type(exc).__name__}: {text}" if text else type(exc).__name__
