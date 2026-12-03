"""Event repository: per-guild events shown in the web panel's Log card."""

from typing import List, Optional

import asyncpg

from db.repositories.base import BaseRepository

LEVELS = ("info", "warning", "error")
SOURCES = ("bot", "discord", "panel")


class EventRepository(BaseRepository):
    """Writes and prunes rows in bot_events."""

    async def add(self, guild_id: int, level: str, kind: str, message: str,
                  feed_id: Optional[int] = None, feed_name: Optional[str] = None,
                  actor_id: Optional[int] = None, actor_name: Optional[str] = None,
                  source: str = "bot") -> None:
        if level not in LEVELS:
            raise ValueError(f"unknown event level {level!r}")
        if source not in SOURCES:
            raise ValueError(f"unknown event source {source!r}")
        await self.execute(
            """INSERT INTO bot_events (guild_id, feed_id, feed_name, level, kind, message,
                                       actor_id, actor_name, source)
               VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9)""",
            guild_id, feed_id, feed_name, level, kind[:32], message,
            actor_id, (actor_name or None) and actor_name[:100], source,
        )

    async def recent(self, guild_id: int, limit: int = 100) -> List[asyncpg.Record]:
        return await self.fetch(
            """SELECT level, kind, feed_name, message, actor_name, source, created_at
               FROM bot_events WHERE guild_id = $1 ORDER BY created_at DESC LIMIT $2""",
            guild_id, limit,
        )

    async def cleanup(self, days: int = 30) -> int:
        """Delete events older than `days`. Returns the number deleted."""
        status = await self.execute(
            "DELETE FROM bot_events WHERE created_at < NOW() - make_interval(days => $1)", days)
        return int(status.split()[-1]) if status else 0
