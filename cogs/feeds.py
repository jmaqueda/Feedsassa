# cogs/feeds.py

import asyncio
import time
from datetime import datetime
from typing import Dict, Optional, List
import json

import discord
import aiohttp
from discord import app_commands
from discord.ext import commands, tasks

from core import feeds_rss as rss
from core.feeds_config import (
    POLL_INTERVAL_MINUTES, FAILURE_THRESHOLD,
    MAX_FEEDS_PER_GUILD, feed_limit_text,
)
from core import feed_events
from core import feeds_adult
from core import net_guard
from db.repositories.feed_repository import FeedLimitReached
from cogs.feeds_health import FeedHealth, _guild_id_of
from cogs.feeds_posting import FeedPosting
from cogs.feeds_webhooks import FeedWebhooks

# How long FeedCog._post_retries remembers an entry offered again (seconds).
_RETRIES_KEPT_FOR = 24 * 60 * 60


class FeedCog(FeedPosting, FeedHealth, FeedWebhooks, commands.Cog):
    """Cog for polling RSS feeds, posting embeds, buttons, health monitoring
    and dynamic feed management with database-backed configuration.

    Posting (cogs/feeds_posting.py), feed health and alerts
    (cogs/feeds_health.py) and webhooks (cogs/feeds_webhooks.py) are in
    the classes it inherits; their methods use the state set up here. The
    listeners, loops and /feeds stay here, where discord.py registers them."""

    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self.log = bot.get_cog_logger("feeds")

        # In-memory caches (backed by database)
        self._feeds_cache: Dict[int, List[dict]] = {}  # guild_id -> feeds list
        self._webhook_cache: Dict[int, discord.Webhook] = {}  # channel_id -> webhook
        # Channels where webhook creation was denied (missing Manage Webhooks).
        # Feeds posting there fall back to the bot, but after FAILURE_THRESHOLD
        # cycles they're turned off until an admin fixes the permission.
        self._webhook_denied: set[int] = set()
        # (guild_id, feed name) of manual "post the latest entry" requests running
        # now, so a double click doesn't post it twice.
        self._posting_latest: set = set()
        # (guild_id, guid) of new entries a poll couldn't post and offered again
        # -> (times offered again, time.monotonic() of the last); see _retry_unsent.
        self._post_retries: Dict[tuple, tuple] = {}

        # Health stats per feed
        self.stats: Dict[int, Dict[str, dict]] = {}  # guild_id -> feed_name -> stats

        # HTTP session for feed fetching
        self._session: Optional[aiohttp.ClientSession] = None

    async def cog_load(self):
        """Load configuration from database and start tasks"""
        await self._load_all_configs()
        await self._load_webhook_cache()

    def cog_unload(self):
        """Cleanup when cog is unloaded"""
        if self.poll_loop.is_running():
            self.poll_loop.cancel()
        if self.cleanup_loop.is_running():
            self.cleanup_loop.cancel()
        if self._session and not self._session.closed:
            asyncio.create_task(self._session.close())

    async def _get_session(self) -> aiohttp.ClientSession:
        """The session for feeds, article images and webhooks: it only reaches
        public internet addresses (core.net_guard), since feed and image URLs
        come from server admins and feed authors."""
        if self._session is None or self._session.closed:
            self._session = net_guard.public_session()
        return self._session

    # ==========================================
    # Database Configuration Methods
    # ==========================================

    async def _load_all_configs(self):
        """Load all feed configurations from database"""
        self._feeds_cache.clear()
        self.stats.clear()

        if not self.bot.db:
            self.log.warning("Database not available, skipping config load")
            return

        # Get all guilds the bot is in
        for guild in self.bot.guilds:
            feeds = await self.bot.db.feeds.get_guild_feeds(guild.id, enabled_only=False)
            if feeds:
                self._feeds_cache[guild.id] = [self._feed_to_dict(f) for f in feeds]
                # Initialize stats. Fetch failures continue from the database so
                # an outage spanning a restart isn't reported twice, and its
                # recovery still reaches the web panel Log.
                self.stats[guild.id] = {
                    f.name: {"last_run": None, "last_success": None,
                             "failures": f.failure_count or 0, "delivery_failures": 0}
                    for f in feeds
                }

        total_feeds = sum(len(feeds) for feeds in self._feeds_cache.values())
        self.log.info(f"Loaded {total_feeds} feeds for {len(self._feeds_cache)} guilds from database")

    async def _refresh_configs_from_db(self):
        """Reload feed configs from the database, preserving per-feed stats.

        The webapp dashboard edits feeds directly in Postgres, so the
        in-memory cache goes stale between restarts. A deleted feed left in
        the cache keeps posting and then fails on posted_entries' feed_id
        foreign key - refreshing every cycle keeps the cache in sync with
        out-of-band changes (add/delete/toggle/edit)."""
        new_cache = {}
        for guild in self.bot.guilds:
            feeds = await self.bot.db.feeds.get_guild_feeds(guild.id, enabled_only=False)
            if feeds:
                new_cache[guild.id] = [self._feed_to_dict(f) for f in feeds]

        self._feeds_cache = new_cache

        # Drop stats for feeds that no longer exist. New feeds initialize
        # their stats lazily in _poll_url via setdefault.
        for guild_id in list(self.stats.keys()):
            names = {f["name"] for f in new_cache.get(guild_id, [])}
            self.stats[guild_id] = {
                name: entry
                for name, entry in self.stats[guild_id].items()
                if name in names
            }

    def _evict_feed(self, guild_id: int, name: str):
        """Remove a feed from the in-memory cache and its stats entry."""
        feeds = self._feeds_cache.get(guild_id)
        if feeds:
            feeds = [f for f in feeds if f.get("name") != name]
            if feeds:
                self._feeds_cache[guild_id] = feeds
            else:
                self._feeds_cache.pop(guild_id, None)
        if guild_id in self.stats:
            self.stats[guild_id].pop(name, None)

    def _feed_to_dict(self, feed) -> dict:
        """Convert Feed model to dict for compatibility"""
        embed_template = feed.embed_template
        if embed_template and isinstance(embed_template, str):
            try:
                embed_template = json.loads(embed_template)
            except json.JSONDecodeError:
                embed_template = {}

        tpl = embed_template or {}
        # One colour per feed: the color column, else the template's colour
        # (older /feeds writes only set the template). CV2 cards, /feeds and
        # the web panel all show and edit this value; writers keep both in sync.
        color = feed.color
        if color is None and isinstance(tpl, dict):
            color = tpl.get("color")
        return {
            "id": feed.id,
            "name": feed.name,
            "feed_url": feed.feed_url,
            "channel_id": feed.channel_id,
            "avatar_url": feed.avatar_url,
            "color": color,
            "max_items": feed.max_items,
            "embed_template": tpl,
            "enabled": feed.enabled,
            "cv2": tpl.get("cv2", False) if isinstance(tpl, dict) else False,
        }

    async def get_guild_feeds(self, guild_id: int) -> List[dict]:
        """Get feeds for a guild from cache or database"""
        if guild_id in self._feeds_cache:
            return self._feeds_cache[guild_id]

        if self.bot.db:
            feeds = await self.bot.db.feeds.get_guild_feeds(guild_id, enabled_only=False)
            if feeds:
                self._feeds_cache[guild_id] = [self._feed_to_dict(f) for f in feeds]
                return self._feeds_cache[guild_id]

        return []

    async def get_feed_fresh(self, guild_id: int, feed_name: str) -> Optional[dict]:
        """The feed as the database has it now, or None. The cache above is
        refreshed once per poll, so it can miss a change made in the web panel
        since; /feeds edits that write the whole embed_template back start from
        this instead, so they don't undo that change."""
        if not self.bot.db:
            return None
        feed = await self.bot.db.feeds.get_feed_by_name(guild_id, feed_name)
        return self._feed_to_dict(feed) if feed else None

    def _channel_label(self, channel_id) -> str:
        """'#name' for a channel the bot can see, else 'channel <id>' (web panel Log)."""
        try:
            ch = self.bot.get_channel(int(channel_id)) if channel_id else None
        except (TypeError, ValueError):
            ch = None
        return f"#{ch.name}" if ch else f"channel {channel_id}"

    async def _record_feed_change(self, guild_id: int, old: dict, updates: dict, actor) -> None:
        """Web panel Log entries for an admin's edit of a feed via /feeds."""
        cfg = {"id": old.get("id"), "name": updates.get("name", old.get("name"))}
        if "enabled" in updates and bool(updates["enabled"]) != bool(old.get("enabled", True)):
            on = bool(updates["enabled"])
            await feed_events.record(
                self.bot.db, guild_id, "info", "feed_enabled" if on else "feed_disabled",
                "Enabled the feed." if on else
                "Disabled the feed: it doesn't post until it's enabled again.", cfg, actor)
        changes = feed_events.describe_feed_changes(old, updates, self._channel_label)
        if changes:
            await feed_events.record(self.bot.db, guild_id, "info", "feed_updated",
                                     "Changed " + "; ".join(changes) + ".", cfg, actor)

    async def feed_limit_problem(self, guild_id: int) -> Optional[str]:
        """Why this server can't have another feed (MAX_FEEDS_PER_GUILD), or None.
        Counts in the database, which the panel writes too."""
        if not self.bot.db:
            return None
        count = await self.bot.db.feeds.count_guild_feeds(guild_id)
        return feed_limit_text(count) if count >= MAX_FEEDS_PER_GUILD else None

    async def add_feed(self, guild_id: int, feed_data: dict, actor=None) -> bool:
        """Add a new feed to the database. `actor`: the admin, for the web panel Log.
        Refused (False) when the server has MAX_FEEDS_PER_GUILD feeds, counted in
        the insert's transaction (FeedRepository.create_feed); the /feeds buttons
        check `feed_limit_problem` first to say why."""
        if not self.bot.db:
            return False

        # All new feeds must use CV2 (Components V2) — legacy embed-only feeds
        # are no longer supported and won't get the Open/Feedback buttons.
        tpl = feed_data.get("embed_template")
        if tpl:
            tpl["cv2"] = True
            # Store the chosen colour in the column too: CV2 cards read it there.
            if feed_data.get("color") is None and tpl.get("color") is not None:
                feed_data["color"] = tpl["color"]
        else:
            feed_data["embed_template"] = {"cv2": True}

        try:
            try:
                feed = await self.bot.db.feeds.create_feed(guild_id, feed_data, max_feeds=MAX_FEEDS_PER_GUILD)
            except FeedLimitReached as full:
                self.log.warning(f"Feed not added for guild {guild_id}: {feed_limit_text(full.count)}")
                return False
            # Update cache
            if guild_id not in self._feeds_cache:
                self._feeds_cache[guild_id] = []
            self._feeds_cache[guild_id].append(self._feed_to_dict(feed))

            # Initialize stats
            if guild_id not in self.stats:
                self.stats[guild_id] = {}
            self.stats[guild_id][feed.name] = {"last_run": None, "last_success": None, "failures": 0, "delivery_failures": 0}

            self.log.info(f"Added feed '{feed.name}' for guild {guild_id}")
            template = feed_data.get("embed_template")
            cats = feed_events.categories_of(template)
            extras = (([f"only categories: {', '.join(cats)}"] if cats else [])
                      + ([] if feeds_adult.filter_on(template) else ["adult filter off"]))
            await feed_events.record(
                self.bot.db, guild_id, "info", "feed_added",
                f"Added the feed, posting to {self._channel_label(feed.channel_id)}: {feed.feed_url}"
                + (f" ({'; '.join(extras)})" if extras else ""),
                {"id": feed.id, "name": feed.name}, actor)
            return True
        except Exception as e:
            self.log.error(f"Error adding feed: {e}")
            return False

    async def remove_feed(self, guild_id: int, feed_name: str, actor=None) -> bool:
        """Remove a feed from the database. `actor`: the admin, for the web panel Log."""
        if not self.bot.db:
            return False

        try:
            cached = next((f for f in self._feeds_cache.get(guild_id, []) if f["name"] == feed_name), {})
            result = await self.bot.db.feeds.delete_feed_by_name(guild_id, feed_name)
            if result:
                # The row is gone, so the event keeps the name only.
                await feed_events.record(
                    self.bot.db, guild_id, "info", "feed_deleted",
                    "Deleted the feed" + (f" ({cached['feed_url']})." if cached.get("feed_url") else "."),
                    {"name": feed_name}, actor)
                # Update cache
                if guild_id in self._feeds_cache:
                    self._feeds_cache[guild_id] = [
                        f for f in self._feeds_cache[guild_id] if f["name"] != feed_name
                    ]
                # Remove stats
                if guild_id in self.stats:
                    self.stats[guild_id].pop(feed_name, None)

                self.log.info(f"Removed feed '{feed_name}' from guild {guild_id}")
            return result
        except Exception as e:
            self.log.error(f"Error removing feed: {e}")
            return False

    async def update_feed(self, guild_id: int, feed_name: str, updates: dict, actor=None) -> bool:
        """Update a feed in the database. `actor`: the admin, for the web panel Log."""
        if not self.bot.db:
            return False

        try:
            feed = await self.bot.db.feeds.get_feed_by_name(guild_id, feed_name)
            if not feed:
                return False
            old = self._feed_to_dict(feed)
            # The Edit modal sets the colour in the template; keep the color
            # column (what CV2 cards use) in step with it.
            new_tpl = updates.get("embed_template")
            if isinstance(new_tpl, dict) and new_tpl.get("color") is not None and "color" not in updates:
                updates = {**updates, "color": new_tpl["color"]}

            updated = await self.bot.db.feeds.update_feed(feed.id, **updates)
            if updated:
                # Refresh cache
                feeds = await self.bot.db.feeds.get_guild_feeds(guild_id, enabled_only=False)
                self._feeds_cache[guild_id] = [self._feed_to_dict(f) for f in feeds]
                self.log.info(f"Updated feed '{feed_name}' for guild {guild_id}")
                await self._record_feed_change(guild_id, old, updates, actor)
                return True
            return False
        except Exception as e:
            self.log.error(f"Error updating feed: {e}")
            return False

    # ==========================================
    # Event Handlers
    # ==========================================

    @commands.Cog.listener()
    async def on_ready(self):
        # Reload configs now that bot.guilds is populated. Command sync happens
        # once in bot.py setup_hook — no per-cog tree.sync() here (avoids the
        # redundant global sync and its rate-limit risk).
        await self._load_all_configs()

        if not self.poll_loop.is_running():
            self.log.info("Starting poll_loop...")
            self.poll_loop.start()

        if not self.cleanup_loop.is_running():
            self.log.info("Starting cleanup_loop...")
            self.cleanup_loop.start()

    @commands.Cog.listener()
    async def on_db_ready(self):
        """Database connection (re)established — load feed configs we missed at startup."""
        self.log.info("Database available - reloading feed configs")
        await self._load_all_configs()
        await self._load_webhook_cache()

    @commands.Cog.listener()
    async def on_guild_remove(self, guild: discord.Guild):
        """Handle bot being removed from a guild"""
        guild_id = guild.id
        self.log.info(f"Bot removed from guild {guild.name} (ID: {guild_id})")

        # Clean up database
        if self.bot.db:
            feeds = await self.bot.db.feeds.get_guild_feeds(guild_id, enabled_only=False)
            for feed in feeds:
                await self.bot.db.feeds.delete_feed(feed.id)
            await self.bot.db.guilds.delete(guild_id)

        # Clean up caches
        self._feeds_cache.pop(guild_id, None)
        self.stats.pop(guild_id, None)

        # Remove webhooks for this guild's channels
        for channel in guild.channels:
            if hasattr(channel, 'id'):
                self._webhook_cache.pop(channel.id, None)
                if self.bot.db:
                    await self._delete_webhook_cache(channel.id)

        self.log.info(f"Cleaned up all data for removed guild {guild_id}")

    @commands.Cog.listener()
    async def on_guild_channel_delete(self, channel):
        """A channel was deleted: turn off, right away, this server's feeds that
        post there. Counting failed polls instead (as for a locked channel)
        could take days for a slow feed, and the entries of those polls would
        be lost. Feeds stay listed, so an admin can move them or delete them.
        If it was the feed alerts channel, that setting is cleared first, so
        the alert about those feeds goes to the server owner by DM."""
        guild_id = _guild_id_of(channel)
        if guild_id is None:
            return
        name = getattr(channel, "name", None)
        where = f"#{name}" if name else f"(ID {channel.id})"
        if self.bot.db:
            try:
                alerts_channel = await self.bot.db.feeds.get_monitor_channel(guild_id)
            except Exception:
                alerts_channel = None
                self.log.warning("Couldn't read the monitor channel of guild %s", guild_id, exc_info=True)
            if alerts_channel == channel.id:
                await self._forget_alerts_channel(guild_id, channel.id, where)
        cached = self._feeds_cache.get(guild_id, [])
        # The database rather than the cache: the panel may have moved a feed
        # to this channel, or renamed it, since the last poll refreshed the cache.
        feeds = cached
        if self.bot.db:
            try:
                feeds = [self._feed_to_dict(f) for f in
                         await self.bot.db.feeds.get_guild_feeds(guild_id, enabled_only=True)]
            except Exception:
                self.log.warning("Couldn't read the feeds of guild %s after channel %s was deleted; "
                                 "using the cached list", guild_id, channel.id, exc_info=True)
        by_id = {f.get("id"): f for f in cached}
        turned_off = []
        for feed in feeds:
            if feed.get("enabled", True) and feed.get("channel_id") == channel.id:
                if await self._turn_off_for_deleted_channel(guild_id, feed, name, alert=False):
                    turned_off.append(feed)
                    if by_id.get(feed.get("id")) is not None:
                        by_id[feed.get("id")]["enabled"] = False  # so this poll cycle skips it
        if turned_off:
            await self._alert_deleted_channel(guild_id, turned_off, where)

    # ==========================================
    # Polling Logic
    # ==========================================

    async def _poll_url(self, url: str, consumers: list, session) -> list:
        """Fetch one feed URL once and fan the parse out to every guild using it.

        `consumers` is a list of (guild_id, feed_cfg, guild_stats). Returns a list
        of (guild_id, feed_cfg, embeds) for the posting stage. Health bookkeeping
        mirrors the old per-feed behaviour: a completed fetch (even with no new
        items) resets the failure count; only a raised fetch error increments it.
        """
        now = datetime.utcnow()
        fetch_failed = False
        fail_reason = None
        parsed = None
        try:
            parsed = await rss.fetch_parsed(url, session, self.bot.db)
        except Exception as e:
            fetch_failed = True
            fail_reason = repr(e)
            self.log.error(f"Error fetching feed {url}: {e}", exc_info=True)
        else:
            # None means nothing usable came back (HTTP error, unparseable body,
            # network error, all caught inside fetch_parsed). Count it as a
            # failure too, or a feed that's down would look healthy forever.
            if parsed is None:
                fetch_failed = True
                fail_reason = rss.last_fetch_error.get(url, "no usable response")

        out = []
        for guild_id, feed_cfg, guild_stats in consumers:
            name = feed_cfg.get("name")
            st = guild_stats.setdefault(name, {"last_run": None, "last_success": None, "failures": 0, "delivery_failures": 0})
            st["last_run"] = now
            feed_id = feed_cfg.get("id")
            embeds = []

            if not fetch_failed:
                if st.get("failures", 0) >= FAILURE_THRESHOLD:
                    self.log.info("Feed '%s' (guild %s) is fetching again after %d failed polls",
                                  name, guild_id, st["failures"])
                    await feed_events.record(
                        self.bot.db, guild_id, "info", "fetch_recovered",
                        f"Fetching again after {st['failures']} failed polls.", feed_cfg)
                    await self._notify_monitor(guild_id, feed_cfg, "✅",
                                               f"is fetching again after {st['failures']} failed polls.")
                st["failures"] = 0
                st["last_success"] = now
                if feed_id and self.bot.db:
                    try:
                        await self.bot.db.feeds.reset_failure_count(feed_id)
                    except Exception:
                        self.log.warning(f"Failed to persist feed health for {name}", exc_info=True)
                if parsed is not None:
                    try:
                        embeds = await rss.extract_new_embeds(parsed, feed_cfg, guild_id, self.bot.db)
                    except Exception as exc:
                        self.log.exception(f"Failed to extract embeds for {name} in guild {guild_id}")
                        await feed_events.record(
                            self.bot.db, guild_id, "error", "read_failed",
                            f"Couldn't read the feed's entries: {feed_events.short_error(exc)}",
                            feed_cfg)
            else:
                st["failures"] = st.get("failures", 0) + 1
                if st["failures"] == FAILURE_THRESHOLD:
                    # Once per outage; the reason of every poll is in the DEBUG log.
                    self.log.warning("Feed '%s' (guild %s) failed %d polls in a row: %s",
                                     name, guild_id, st["failures"], fail_reason)
                    await feed_events.record(
                        self.bot.db, guild_id, "warning", "fetch_failing",
                        f"Couldn't fetch the feed {st['failures']} polls in a row: "
                        f"{fail_reason}. The bot keeps trying every poll.", feed_cfg)
                    await self._notify_monitor(
                        guild_id, feed_cfg, "⚠️",
                        f"couldn't be fetched {st['failures']} polls in a row ({fail_reason}). "
                        f"The bot keeps trying every poll.")
                if feed_id and self.bot.db:
                    try:
                        await self.bot.db.feeds.increment_failure_count(feed_id)
                    except Exception:
                        self.log.warning(f"Failed to persist feed health for {name}", exc_info=True)

            out.append((guild_id, feed_cfg, embeds))
        return out

    @tasks.loop(minutes=POLL_INTERVAL_MINUTES, reconnect=True)
    async def poll_loop(self):
        """Main polling loop: fetch each unique URL once, fan out to all guilds."""
        if not self.bot.db:
            return

        # Refresh feed configs from the DB so out-of-band changes (webapp
        # dashboard CRUD) apply within one cycle; see _refresh_configs_from_db.
        try:
            await self._refresh_configs_from_db()
        except Exception as e:
            self.log.warning(f"Failed to refresh feed configs from DB: {e}")

        # Group enabled feeds by URL so a URL shared across guilds is fetched a
        # single time and every guild gets its own posting decision (per-guild
        # posted_entries dedup). Previously each guild fetched independently and
        # the global feed cache let an update reach only whichever guild won the
        # race; now the fetch and the per-guild decision are decoupled.
        url_to_consumers = {}  # url -> [(guild_id, feed_cfg, guild_stats), ...]
        for guild_id, feeds in self._feeds_cache.items():
            guild_stats = self.stats.get(guild_id, {})
            for feed_cfg in feeds:
                if not feed_cfg.get("enabled", True):
                    continue
                url = feed_cfg.get("feed_url")
                if not url:
                    continue
                url_to_consumers.setdefault(url, []).append((guild_id, feed_cfg, guild_stats))

        if not url_to_consumers:
            return

        started = asyncio.get_running_loop().time()
        self.log.debug("Poll cycle: %d URLs for %d feeds", len(url_to_consumers),
                       sum(len(c) for c in url_to_consumers.values()))
        session = await self._get_session()
        tasks_ = [self._poll_url(url, consumers, session) for url, consumers in url_to_consumers.items()]
        results = await asyncio.gather(*tasks_, return_exceptions=True)

        posts_made = 0
        updates_made = 0
        deleted_off = {}  # (guild_id, channel_id) -> feeds turned off: one alert each
        for res in results:
            if isinstance(res, Exception):
                self.log.error(f"Feed URL polling error: {res}")
                continue
            for guild_id, feed_cfg, embeds in res:
                if not embeds:
                    continue
                if feed_cfg.get("enabled", True):  # (not turned off during this cycle, e.g. its channel deleted)
                    p, u = await self._deliver(guild_id, feed_cfg, embeds, deleted_off)
                    posts_made += p
                    updates_made += u
                await self._retry_unsent(guild_id, feed_cfg, embeds)

        for (guild_id, channel_id), feeds in deleted_off.items():
            await self._alert_deleted_channel(guild_id, feeds, f"(ID {channel_id})")

        # An entry that wasn't offered again for a day (gone from the feed, or
        # too old now) won't come back: forget its count.
        oldest = time.monotonic() - _RETRIES_KEPT_FOR
        self._post_retries = {k: v for k, v in self._post_retries.items() if v[1] >= oldest}

        if posts_made > 0 or updates_made > 0:
            self.log.info(f"Completed: {posts_made} new posts, {updates_made} updates")
        self.log.debug("Poll cycle done in %.1fs", asyncio.get_running_loop().time() - started)

    # ==========================================
    # Background Tasks
    # ==========================================

    @tasks.loop(hours=168)  # Weekly cleanup
    async def cleanup_loop(self):
        """Weekly cleanup of old posted entries"""
        if not self.bot.db:
            return

        self.log.info("Running weekly cleanup of posted entries")
        for guild_id in self._feeds_cache.keys():
            try:
                await rss.cleanup_old_entries(guild_id, self.bot.db)
            except Exception:
                self.log.exception(f"Error during cleanup for guild {guild_id}")
        try:
            removed = await self.bot.db.events.cleanup(days=30)
            self.log.info("Pruned %d web panel Log events older than 30 days", removed)
        except Exception as exc:
            self.log.warning("Couldn't prune web panel Log events: %s", exc)

    @poll_loop.before_loop
    async def before_poll(self):
        await self.bot.wait_until_ready()
        self.log.info("poll_loop is ready")

    @cleanup_loop.before_loop
    async def before_cleanup(self):
        await self.bot.wait_until_ready()
        self.log.info("cleanup_loop is ready")

    # ==========================================
    # Interaction Handlers
    # ==========================================

    @commands.Cog.listener()
    async def on_interaction(self, interaction: discord.Interaction):
        """Handle thread creation button interactions"""
        custom_id = interaction.data.get("custom_id", "")
        if not custom_id.startswith("thread_"):
            return

        await interaction.response.defer(ephemeral=True)
        parts = custom_id.split("_", 2)
        if len(parts) != 3:
            return

        _, feed_name, guid = parts
        thread = await interaction.channel.create_thread(
            name=f"{feed_name} Discussion",
            message=interaction.message
        )
        await interaction.followup.send(
            f"Thread '{thread.name}' created!", ephemeral=True
        )

    # ==========================================
    # Slash Commands
    # ==========================================

    @app_commands.command(
        name="feeds",
        description="Manage RSS/Bluesky feeds (add, edit, enable/disable, remove)"
    )
    @app_commands.default_permissions(administrator=True)
    async def feeds_dashboard(self, interaction: discord.Interaction):
        """Single Components-V2 dashboard replacing /feeds_add, _remove, _list, _configure."""
        if not interaction.user.guild_permissions.administrator:
            await interaction.response.send_message(
                "You need administrator permissions to use this command.", ephemeral=True)
            return
        from core.feeds_dashboard import build_feeds_dashboard
        view = await build_feeds_dashboard(self, interaction.guild.id)
        await interaction.response.send_message(view=view, ephemeral=True)

async def setup(bot: commands.Bot):
    await bot.add_cog(FeedCog(bot))
