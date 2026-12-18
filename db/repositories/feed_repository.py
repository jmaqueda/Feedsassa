"""
Repository for RSS feed operations.
"""

from typing import List, Optional, Dict, Any, Tuple
import json

from db.repositories.base import BaseRepository
from db.models import Feed, PostedEntry


class FeedLimitReached(Exception):
    """create_feed refused: the server already has `count` feeds."""

    def __init__(self, count: int):
        super().__init__(f"the server has {count} feeds")
        self.count = count


# Held while counting a server's feeds and adding one, here and in the web
# panel's create route, so adds at the same moment can't pass the limit together.
LOCK_GUILD_ROW = "SELECT 1 FROM guilds WHERE id = $1 FOR NO KEY UPDATE"


class FeedRepository(BaseRepository):
    """Repository for RSS feed database operations."""

    # ==========================================
    # Feed Configuration
    # ==========================================

    async def get_guild_feeds(self, guild_id: int, enabled_only: bool = True) -> List[Feed]:
        """Get all feeds for a guild."""
        query = "SELECT * FROM feeds WHERE guild_id = $1"
        if enabled_only:
            query += " AND enabled = TRUE"
        query += " ORDER BY name"

        rows = await self.fetch(query, guild_id)
        return [Feed.from_record(row) for row in rows]

    async def get_feed(self, feed_id: int) -> Optional[Feed]:
        """Get a feed by ID."""
        row = await self.fetchrow("SELECT * FROM feeds WHERE id = $1", feed_id)
        return Feed.from_record(row) if row else None

    async def get_feed_by_name(self, guild_id: int, name: str) -> Optional[Feed]:
        """Get a feed by guild and name."""
        row = await self.fetchrow(
            "SELECT * FROM feeds WHERE guild_id = $1 AND name = $2",
            guild_id, name
        )
        return Feed.from_record(row) if row else None

    async def count_guild_feeds(self, guild_id: int) -> int:
        """How many feeds a guild has, enabled or not."""
        return await self.count("feeds", "guild_id = $1", guild_id)

    async def create_feed(self, guild_id: int, feed_data: Dict[str, Any],
                          max_feeds: Optional[int] = None) -> Feed:
        """Create a new feed. With `max_feeds`: FeedLimitReached when the server
        already has that many (enabled or not), counted under LOCK_GUILD_ROW in
        the same transaction as the insert."""
        embed_template = feed_data.get('embed_template')
        if embed_template and not isinstance(embed_template, str):
            embed_template = json.dumps(embed_template)

        async with self.pool.acquire() as conn:
            async with conn.transaction():
                if max_feeds is not None:
                    await conn.execute(LOCK_GUILD_ROW, guild_id)
                    count = await conn.fetchval("SELECT count(*) FROM feeds WHERE guild_id = $1", guild_id)
                    if count >= max_feeds:
                        raise FeedLimitReached(count)
                row = await conn.fetchrow(
                    """INSERT INTO feeds
                       (guild_id, name, feed_url, channel_id,
                        avatar_url, color, max_items, crosspost, embed_template)
                       VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9)
                       RETURNING *""",
                    guild_id,
                    feed_data['name'],
                    feed_data['feed_url'],
                    feed_data['channel_id'],
                    feed_data.get('avatar_url'),
                    feed_data.get('color'),
                    feed_data.get('max_items', 3),
                    feed_data.get('crosspost', False),
                    embed_template
                )
        return Feed.from_record(row)

    # The columns update_feed may set: what /feeds changes. Its keyword names
    # become column names in the SQL (the values are parameters), so anything
    # else is refused rather than written into the query.
    UPDATABLE_COLUMNS = frozenset({"name", "feed_url", "channel_id", "avatar_url", "color",
                                   "max_items", "embed_template", "enabled"})

    async def update_feed(self, feed_id: int, **kwargs) -> Optional[Feed]:
        """Update a feed's UPDATABLE_COLUMNS; any other name raises ValueError."""
        if not kwargs:
            return await self.get_feed(feed_id)
        unknown = set(kwargs) - self.UPDATABLE_COLUMNS
        if unknown:
            raise ValueError(f"update_feed can't set {', '.join(sorted(unknown))}")

        # Handle embed_template JSON conversion
        if 'embed_template' in kwargs and kwargs['embed_template'] is not None:
            if not isinstance(kwargs['embed_template'], str):
                kwargs['embed_template'] = json.dumps(kwargs['embed_template'])

        # Build dynamic update query
        set_parts = []
        values = []
        for i, (key, value) in enumerate(kwargs.items(), start=1):
            set_parts.append(f"{key} = ${i}")
            values.append(value)

        values.append(feed_id)
        query = f"""UPDATE feeds SET {', '.join(set_parts)}, updated_at = NOW()
                    WHERE id = ${len(values)} RETURNING *"""

        row = await self.fetchrow(query, *values)
        return Feed.from_record(row) if row else None

    async def delete_feed(self, feed_id: int) -> bool:
        """Delete a feed."""
        result = await self.execute("DELETE FROM feeds WHERE id = $1", feed_id)
        return result == "DELETE 1"

    async def delete_feed_by_name(self, guild_id: int, name: str) -> bool:
        """Delete a feed by name."""
        result = await self.execute(
            "DELETE FROM feeds WHERE guild_id = $1 AND name = $2",
            guild_id, name
        )
        return result == "DELETE 1"

    async def increment_failure_count(self, feed_id: int) -> int:
        """Increment failure count and return new value."""
        row = await self.fetchrow(
            """UPDATE feeds SET failure_count = failure_count + 1, updated_at = NOW()
               WHERE id = $1 RETURNING failure_count""",
            feed_id
        )
        return row['failure_count'] if row else 0

    async def reset_failure_count(self, feed_id: int) -> None:
        """Reset failure count and update last_success."""
        await self.execute(
            """UPDATE feeds SET failure_count = 0, last_success = NOW(), updated_at = NOW()
               WHERE id = $1""",
            feed_id
        )

    async def disable_feed(self, feed_id: int) -> None:
        """Disable a feed."""
        await self.execute(
            "UPDATE feeds SET enabled = FALSE, updated_at = NOW() WHERE id = $1",
            feed_id
        )

    async def enable_feed(self, feed_id: int) -> None:
        """Enable a feed."""
        await self.execute(
            "UPDATE feeds SET enabled = TRUE, failure_count = 0, updated_at = NOW() WHERE id = $1",
            feed_id
        )

    # ==========================================
    # Monitor Channel
    # ==========================================

    async def get_monitor_channel(self, guild_id: int) -> Optional[int]:
        """Get the monitor channel for a guild."""
        row = await self.fetchrow(
            "SELECT channel_id FROM feed_monitor_channels WHERE guild_id = $1",
            guild_id
        )
        return row['channel_id'] if row else None

    async def set_monitor_channel(self, guild_id: int, channel_id: int) -> None:
        """Set the monitor channel for a guild."""
        await self.execute(
            """INSERT INTO feed_monitor_channels (guild_id, channel_id)
               VALUES ($1, $2)
               ON CONFLICT (guild_id) DO UPDATE SET channel_id = $2""",
            guild_id, channel_id
        )

    async def clear_monitor_channel(self, guild_id: int, channel_id: int) -> bool:
        """Remove the guild's monitor channel if it is still `channel_id` (it was
        deleted). True if a row was removed."""
        status = await self.execute(
            "DELETE FROM feed_monitor_channels WHERE guild_id = $1 AND channel_id = $2",
            guild_id, channel_id
        )
        return status != "DELETE 0"

    # ==========================================
    # Posted Entries (Deduplication)
    # ==========================================

    async def is_entry_posted(self, guild_id: int, guid: str) -> bool:
        """Check if an entry has been posted."""
        result = await self.fetchval(
            "SELECT EXISTS(SELECT 1 FROM posted_entries WHERE guild_id = $1 AND guid = $2)",
            guild_id, guid
        )
        return result

    async def get_entry(self, guild_id: int, guid: str) -> Optional[PostedEntry]:
        """Get a posted entry by GUID."""
        row = await self.fetchrow(
            "SELECT * FROM posted_entries WHERE guild_id = $1 AND guid = $2",
            guild_id, guid
        )
        return PostedEntry.from_record(row) if row else None

    async def get_message_info(self, guild_id: int, guid: str) -> Optional[Tuple[int, int]]:
        """Get message_id and channel_id for an entry."""
        row = await self.fetchrow(
            """SELECT message_id, channel_id FROM posted_entries
               WHERE guild_id = $1 AND guid = $2
               AND message_id IS NOT NULL AND channel_id IS NOT NULL""",
            guild_id, guid
        )
        return (row['message_id'], row['channel_id']) if row else None

    async def mark_entry_posted(
        self,
        guild_id: int,
        guid: str,
        message_id: int = None,
        channel_id: int = None,
        content_hash: str = None,
        feed_id: int = None,
        entry_link: str = None,
        media_count: int = None,
    ) -> None:
        """Mark an entry as posted."""
        await self.execute(
            """INSERT INTO posted_entries
               (guild_id, guid, message_id, channel_id, content_hash, feed_id, entry_link, media_count)
               VALUES ($1, $2, $3, $4, $5, $6, $7, $8)
               ON CONFLICT (guild_id, guid) DO UPDATE SET
                   message_id = COALESCE($3, posted_entries.message_id),
                   channel_id = COALESCE($4, posted_entries.channel_id),
                   content_hash = COALESCE($5, posted_entries.content_hash),
                   feed_id = COALESCE($6, posted_entries.feed_id),
                   entry_link = COALESCE($7, posted_entries.entry_link),
                   media_count = COALESCE($8, posted_entries.media_count),
                   posted_at = NOW()""",
            guild_id, guid, message_id, channel_id, content_hash, feed_id, entry_link, media_count
        )

    async def forget_unposted_entry(self, guild_id: int, guid: str) -> None:
        """Remove an entry recorded before posting whose post failed (it has no
        message), so the poller posts it later."""
        await self.execute(
            "DELETE FROM posted_entries WHERE guild_id = $1 AND guid = $2 AND message_id IS NULL",
            guild_id, guid
        )

    async def restore_entry(self, guild_id: int, guid: str, content_hash: Optional[str],
                            posted_at, if_hash: Optional[str]) -> None:
        """Put back an entry's content hash and time after a failed manual post,
        unless its hash is no longer `if_hash` (something changed it since)."""
        await self.execute(
            """UPDATE posted_entries SET content_hash = $3, posted_at = $4
               WHERE guild_id = $1 AND guid = $2 AND content_hash IS NOT DISTINCT FROM $5""",
            guild_id, guid, content_hash, posted_at, if_hash
        )

    async def update_entry_message(
        self,
        guild_id: int,
        guid: str,
        message_id: int,
        channel_id: int
    ) -> None:
        """Update message info for an entry."""
        await self.execute(
            """UPDATE posted_entries
               SET message_id = $3, channel_id = $4, posted_at = NOW()
               WHERE guild_id = $1 AND guid = $2""",
            guild_id, guid, message_id, channel_id
        )

    async def cleanup_old_entries(self, guild_id: int, days: int = 7) -> int:
        """Remove entries older than specified days. Returns count deleted."""
        result = await self.execute(
            """DELETE FROM posted_entries
               WHERE guild_id = $1
               AND posted_at < NOW() - make_interval(days => $2)""",
            guild_id, int(days)
        )
        # Parse "DELETE N" to get count
        try:
            return int(result.split()[-1])
        except (ValueError, IndexError):
            return 0

    async def get_entry_stats(self, guild_id: int) -> Dict[str, int]:
        """Get statistics about posted entries."""
        row = await self.fetchrow(
            """SELECT
                COUNT(*) as total,
                COUNT(*) FILTER (WHERE posted_at > NOW() - INTERVAL '24 hours') as last_24h,
                COUNT(*) FILTER (WHERE posted_at > NOW() - INTERVAL '7 days') as last_week
               FROM posted_entries WHERE guild_id = $1""",
            guild_id
        )
        return {
            'total': row['total'],
            'last_24h': row['last_24h'],
            'last_week': row['last_week'],
        }

    async def get_entries_by_feed(self, feed_id: int, limit: int = 50) -> List[PostedEntry]:
        """Get posted entries for a specific feed."""
        rows = await self.fetch(
            """SELECT * FROM posted_entries
               WHERE feed_id = $1
               ORDER BY posted_at DESC
               LIMIT $2""",
            feed_id, limit
        )
        return [PostedEntry.from_record(row) for row in rows]
