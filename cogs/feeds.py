# cogs/feeds.py

import asyncio
import io
import os
from datetime import datetime
from typing import Dict, Optional, List
import json

import discord
import aiohttp
import asyncpg
from discord import app_commands
from discord.ext import commands, tasks

from core import feeds_rss as rss
from core.feeds_config import (
    POLL_INTERVAL_MINUTES, FAILURE_THRESHOLD,
)
from core.retry_handler import retry_handler
from core.config import config
from core.validation import ConfigValidator
from core.timezone_util import get_current_time, get_current_timestamp
from core import feed_events
from core import feeds_cv2
from core import feeds_video
from discord.webhook.async_ import _WebhookState


class FeedCog(commands.Cog):
    """Cog for polling RSS feeds, posting embeds, buttons, health monitoring
    and dynamic feed management with database-backed configuration."""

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

        # Health stats per feed
        self.stats: Dict[int, Dict[str, dict]] = {}  # guild_id -> feed_name -> stats

        # HTTP session for feed fetching
        self._session: Optional[aiohttp.ClientSession] = None

        # Start retry handler
        retry_handler.start_cleanup_task()

        # Cookie-authenticated media downloader (Reddit galleries, RedGifs)
        cookie_path = os.environ.get("COOKIES_PATH", "/app/data/cookies.txt")
        try:
            from core.media_downloader import get_downloader
            self.media_downloader = get_downloader(cookie_path)
        except Exception:
            self.media_downloader = None
            self.log.warning("media_downloader not available")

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
        """Get or create aiohttp session"""
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession()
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

    async def _record_delivery_failure(self, guild_id: int, feed_cfg: dict,
                                       reason: str = "nothing could be posted"):
        """Record a poll cycle in which a feed's entries could not be delivered
        (the channel is gone, the bot can't create a webhook there, or nothing
        got through). After FAILURE_THRESHOLD consecutive such cycles the feed
        is turned off, not deleted: its settings stay, and an admin can enable
        it again in /feeds or the web panel once the cause is fixed. Each step
        goes to the guild's web panel Log with `reason`; the first failure and
        turning it off are also posted in the server's feed alerts channel.
        """
        name = feed_cfg.get("name")
        st = self.stats.setdefault(guild_id, {}).setdefault(
            name, {"last_run": None, "last_success": None, "failures": 0})
        st["delivery_failures"] = st.get("delivery_failures", 0) + 1
        count = st["delivery_failures"]
        self.log.warning(
            "Feed '%s' in guild %s failed delivery (%d/%d consecutive failures): %s",
            name, guild_id, count, FAILURE_THRESHOLD, reason)

        if count < FAILURE_THRESHOLD:
            await feed_events.record(
                self.bot.db, guild_id, "warning", "delivery_failed",
                f"Couldn't deliver new entries ({count}/{FAILURE_THRESHOLD}): {reason}. "
                f"The feed is turned off after {FAILURE_THRESHOLD} failed polls in a row.",
                feed_cfg)
            if count == 1:  # once per streak: later polls only go to the Log
                await self._notify_monitor(
                    guild_id, feed_cfg, "⚠️",
                    f"couldn't deliver new entries: {reason}. It's turned off after "
                    f"{FAILURE_THRESHOLD} failed polls in a row unless that's fixed.")
            return

        feed_id = feed_cfg.get("id")
        self.log.warning(
            "Turning off feed '%s' (id=%s) in guild %s after %d consecutive delivery failures",
            name, feed_id, guild_id, count)
        try:
            if feed_id and self.bot.db:
                await self.bot.db.feeds.disable_feed(feed_id)
        except Exception:
            self.log.exception("Failed to turn off feed '%s' (id=%s)", name, feed_id)
            return  # still enabled in the database: try again next poll
        feed_cfg["enabled"] = False  # the cached entry; the next DB refresh agrees
        st["delivery_failures"] = 0  # enabling it again starts a fresh count
        await feed_events.record(
            self.bot.db, guild_id, "error", "feed_auto_disabled",
            f"Turned the feed off after {count} failed deliveries in a row: {reason}. "
            f"Fix the cause, then enable it again in /feeds or here.", feed_cfg)
        await self._notify_monitor(
            guild_id, feed_cfg, "⛔",
            f"turned off after {count} failed deliveries in a row: {reason}. "
            f"Fix the cause, then enable it again in /feeds or the web panel.")

    async def _notify_monitor(self, guild_id: int, feed_cfg: dict, icon: str, text: str) -> None:
        """Post a one-line notice about a feed in the server's feed monitor
        channel (set in the web panel), if it has one. Only for things an admin
        should act on: a feed that keeps failing, recovers, or was turned off.
        Never raises; the web panel Log has the full record either way.
        """
        if not self.bot.db:
            return
        try:
            channel_id = await self.bot.db.feeds.get_monitor_channel(guild_id)
        except Exception:
            self.log.warning("Couldn't read the monitor channel of guild %s", guild_id, exc_info=True)
            return
        if not channel_id:
            self.log.debug("No feed alerts channel in guild %s: alert for '%s' not posted",
                           guild_id, feed_cfg.get("name"))
            return
        channel = self.bot.get_channel(channel_id)
        # get_channel() searches every server: only post inside this one.
        if channel is None or getattr(getattr(channel, "guild", None), "id", None) != int(guild_id):
            self.log.warning("Monitor channel %s of guild %s is gone or not in that server",
                             channel_id, guild_id)
            return
        name = discord.utils.escape_markdown(str(feed_cfg.get("name") or "A feed"))
        try:
            await channel.send(f"{icon} **{name}** {text}"[:2000], suppress_embeds=True,
                               allowed_mentions=discord.AllowedMentions.none())
        except discord.HTTPException as exc:
            self.log.warning("Couldn't post in the monitor channel #%s of guild %s: %s",
                             getattr(channel, "name", channel_id), guild_id, exc)
            return
        except Exception:  # network errors, timeouts: an alert must never stop polling
            self.log.warning("Couldn't post in the monitor channel #%s of guild %s",
                             getattr(channel, "name", channel_id), guild_id, exc_info=True)
            return
        self.log.info("Feed alert for '%s' posted in #%s (guild %s)",
                      feed_cfg.get("name"), getattr(channel, "name", channel_id), guild_id)

    @staticmethod
    def _entry_label(entry: dict) -> str:
        """Short name of an entry for the web panel Log: its title, else its link."""
        label = str(entry.get("title") or entry.get("entry_link") or "an entry").strip()
        return label if len(label) <= 120 else label[:119] + "…"

    async def _reset_delivery_failures(self, guild_id: int, feed_cfg: dict):
        """Clear a feed's consecutive delivery-failure streak after a success.
        Ending a streak goes to the Log and the feed alerts channel, like a
        fetch recovery."""
        st = self.stats.get(guild_id, {}).get(feed_cfg.get("name"))
        if not st or not st.get("delivery_failures"):
            return
        count = st["delivery_failures"]
        st["delivery_failures"] = 0
        self.log.info("Feed '%s' (guild %s) is posting again after %d failed deliveries",
                      feed_cfg.get("name"), guild_id, count)
        await feed_events.record(
            self.bot.db, guild_id, "info", "delivery_recovered",
            f"Posting again after {count} failed deliveries.", feed_cfg)
        await self._notify_monitor(guild_id, feed_cfg, "✅",
                                   f"is posting again after {count} failed deliveries.")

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
            "webhook_url": feed.webhook_url,
            "username": feed.username,
            "avatar_url": feed.avatar_url,
            "color": color,
            "max_items": feed.max_items,
            "crosspost": feed.crosspost,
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

    async def add_feed(self, guild_id: int, feed_data: dict, actor=None) -> bool:
        """Add a new feed to the database. `actor`: the admin, for the web panel Log."""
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
            feed = await self.bot.db.feeds.create_feed(guild_id, feed_data)
            # Update cache
            if guild_id not in self._feeds_cache:
                self._feeds_cache[guild_id] = []
            self._feeds_cache[guild_id].append(self._feed_to_dict(feed))

            # Initialize stats
            if guild_id not in self.stats:
                self.stats[guild_id] = {}
            self.stats[guild_id][feed.name] = {"last_run": None, "last_success": None, "failures": 0, "delivery_failures": 0}

            self.log.info(f"Added feed '{feed.name}' for guild {guild_id}")
            cats = feed_events.categories_of(feed_data.get("embed_template"))
            await feed_events.record(
                self.bot.db, guild_id, "info", "feed_added",
                f"Added the feed, posting to {self._channel_label(feed.channel_id)}: {feed.feed_url}"
                + (f" (only categories: {', '.join(cats)})" if cats else ""),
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
    # Webhook Cache
    # ==========================================

    async def _load_webhook_cache(self):
        """Load webhook cache from database"""
        if not self.bot.db:
            return

        try:
            webhooks = await self.bot.db.cache.get_all_webhooks()
            for channel_id_str, data in webhooks.items():
                try:
                    channel_id = int(channel_id_str)
                    webhook = discord.Webhook.partial(
                        id=data["id"],
                        token=data["token"],
                        session=await self._get_session()
                    )
                    self._webhook_cache[channel_id] = webhook
                except (ValueError, KeyError) as e:
                    self.log.warning(f"Error loading webhook for channel {channel_id_str}: {e}")

            self.log.info(f"Loaded {len(self._webhook_cache)} webhooks from database")
        except Exception as e:
            self.log.warning(f"Error loading webhook cache: {e}")

    async def _save_webhook(self, channel_id: int, webhook: discord.Webhook):
        """Save webhook to database cache"""
        if not self.bot.db or not webhook.token:
            return

        try:
            await self.bot.db.cache.set_webhook(
                channel_id,
                webhook.id,
                webhook.token,
                webhook.name
            )
        except Exception as e:
            self.log.warning(f"Error saving webhook: {e}")

    async def _delete_webhook_cache(self, channel_id: int):
        """Delete webhook from database cache"""
        if self.bot.db:
            await self.bot.db.cache.delete_webhook(channel_id)

    async def _get_or_create_webhook(self, channel: discord.TextChannel,
                                      feed_name: str) -> Optional[discord.Webhook]:
        """Get webhook for channel from cache or create new one"""
        webhook = None

        replaced = False
        if channel.id in self._webhook_cache:
            webhook = self._webhook_cache[channel.id]
            try:
                await webhook.fetch()
                self._webhook_denied.discard(channel.id)
            except discord.NotFound:
                del self._webhook_cache[channel.id]
                await self._delete_webhook_cache(channel.id)
                webhook = None
                replaced = True
            except Exception:
                webhook = None

        if webhook is None:
            # Create new webhook
            try:
                webhook = await channel.create_webhook(
                    name=f"RSS Bot - {feed_name}",
                    reason="Auto-created webhook for RSS feed"
                )
                self._webhook_cache[channel.id] = webhook
                self._webhook_denied.discard(channel.id)
                await self._save_webhook(channel.id, webhook)
                self.log.info(f"Created new webhook for channel #{channel.name}")
                guild_id = getattr(getattr(channel, "guild", None), "id", None)
                if guild_id:
                    await feed_events.record(
                        self.bot.db, guild_id, "info", "webhook_created",
                        (f"The feed webhook in #{channel.name} was deleted, so the bot created a new one."
                         if replaced else
                         f"Created a webhook in #{channel.name} so feeds there post with their own "
                         f"name and avatar (listed under the channel's Integrations)."),
                        {"name": feed_name})
            except discord.Forbidden:
                self._webhook_denied.add(channel.id)
                self.log.error(f"No permission to create webhook in #{channel.name}")
                return None
            except Exception:
                self.log.exception(f"Error creating webhook in #{channel.name}")
                return None

        # discord.py requires real ConnectionState (not _WebhookState)
        # for views with interactive components like the Feedback button
        if isinstance(webhook._state, _WebhookState):
            webhook._state = self.bot._connection

        return webhook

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

    async def _post_embeds(self, guild_id: int, feed_cfg: dict, channel, embeds: list) -> tuple:
        """Post/update a guild's embeds for one feed. Returns (posts, updates)."""
        posts_made = 0
        updates_made = 0
        name = feed_cfg.get("name")

        for e in embeds:
            try:
                embed = discord.Embed.from_dict(e)
                is_update = e.get("is_update", False)
                message_info = e.get("message_info")
                guid = e.get("guid")
                entry_link = e.get("entry_link")

                # The entry IS a YouTube video: bare URL -> Discord's native player.
                if e.get("_video_url") and e.get("_video_only"):
                    if not is_update:
                        await self._post_raw_video_url(channel, feed_cfg, e, guild_id, guid,
                                                       e["_video_url"], False, None)
                        posts_made += 1
                    else:
                        # [C1] Nothing to edit on a bare-URL post, but it isn't a failure:
                        # p+u == 0 would count toward poll_loop's feed auto-delete.
                        updates_made += 1
                    continue

                self.log.debug("%s: guid=%s %s (embed)", name, guid,
                               "edit" if is_update else "new post")
                if is_update and message_info:
                    message_id, old_channel_id = message_info
                    if old_channel_id == channel.id:
                        try:
                            webhook = await self._get_or_create_webhook(channel, name)
                            if webhook:
                                await webhook.edit_message(message_id, embed=embed)
                                self.log.info("Updated existing embed for %s", name)
                                await rss.mark_entry_posted(guild_id, guid, message_id, channel.id, self.bot.db, feed_id=feed_cfg.get("id"), entry_link=entry_link)
                                updates_made += 1
                                continue
                        except Exception as ex:
                            self.log.warning("Failed to update message for %s: %s", name, ex)

                # Post new message
                webhook = await self._get_or_create_webhook(channel, name)
                if webhook:
                    msg = await webhook.send(
                        embed=embed,
                        username=name,
                        avatar_url=feed_cfg.get("avatar_url"),
                        wait=True
                    )
                    self.log.info("Posted embed for %s", name)
                else:
                    msg = await self._post_via_bot_single(channel, embed, feed_cfg, name)

                if msg:
                    await rss.mark_entry_posted(guild_id, guid, msg.id, channel.id, self.bot.db, feed_id=feed_cfg.get("id"), entry_link=entry_link)
                    posts_made += 1

                    if feed_cfg.get("crosspost"):
                        try:
                            await msg.publish()
                        except discord.HTTPException as exc:
                            self.log.warning("Publish failed for %s: %s", name, exc)
                            await feed_events.record(
                                self.bot.db, guild_id, "warning", "publish_failed",
                                "Posted, but couldn't publish (crosspost) it: "
                                f"{feed_events.short_error(exc)}", feed_cfg)

                    if not is_update:
                        await self._post_video_followup(channel, feed_cfg, e, entry_link)

            except asyncpg.exceptions.ForeignKeyViolationError:
                # The feed was deleted out-of-band (e.g. via the webapp dashboard)
                # while still in our cache. The message above is already posted;
                # evict the feed so it stops polling and re-posting.
                self.log.warning("Feed %s no longer exists in database - removing from cache", name)
                self._evict_feed(guild_id, name)
            except Exception as ex:
                self.log.exception("Failed to process embed for %s: %s", name, ex)
                await feed_events.record(
                    self.bot.db, guild_id, "error", "post_failed",
                    f"Couldn't post \"{self._entry_label(e)}\": {feed_events.short_error(ex)}",
                    feed_cfg)

        return posts_made, updates_made


    async def _post_cv2(self, guild_id: int, feed_cfg: dict, channel, embeds: list) -> tuple:
        """Post/update feed entries as CV2 LayoutView messages via webhook.

        Unlike _post_embeds, this builds a discord.ui.LayoutView per entry
        and sends it with the webhook's `view=` parameter (supported in
        discord.py 2.7.1+). Per-feed username/avatar are preserved.

        Returns (posts_made, updates_made).
        """
        posts_made = 0
        updates_made = 0
        name = feed_cfg.get("name")
        color = feed_cfg.get("color")
        if color is None:  # not "or": 0 (black) is a valid colour
            color = 0x3498DB
        if isinstance(color, str):
            color = int(color.lstrip("#"), 16)

        for e in embeds:
            try:
                is_update = e.get("is_update", False)
                message_info = e.get("message_info")
                guid = e.get("guid")
                entry_link = e.get("entry_link")
                # Video/GIF hosts: detect and handle. RedGifs gets CV2 attachment,
                # other hosts (Imgur/Giphy/Tenor) post raw URL for Discord auto-embed.
                video_url = feeds_cv2.find_raw_video_url(e, entry_link)
                is_redgifs = video_url and "redgifs.com" in video_url
                if video_url and not is_redgifs:
                    self.log.debug("%s: guid=%s posted as raw video URL %s", name, guid, video_url)
                    await self._post_raw_video_url(channel, feed_cfg, e, guild_id, guid, video_url, is_update, message_info)
                    posts_made += 1
                    continue
                # The entry IS a YouTube video: bare URL -> Discord's native player.
                if e.get("_video_url") and e.get("_video_only"):
                    if not is_update:  # a re-post would just duplicate the player
                        await self._post_raw_video_url(channel, feed_cfg, e, guild_id, guid,
                                                       e["_video_url"], False, None)
                        posts_made += 1
                    else:
                        # [C1] Nothing to edit on a bare-URL post, but it isn't a failure:
                        # p+u == 0 would count toward poll_loop's feed auto-delete.
                        updates_made += 1
                    continue
                # Collect images: cookie-based Reddit gallery + RedGifs
                gallery_images = None
                attach_files = None
                if entry_link:
                    if self.media_downloader and "reddit.com" in entry_link and int(guild_id) == 694270970558546051:
                        try:
                            gallery_images, attach_files = await self.media_downloader.resolve_entry_media(e, entry_link)
                        except Exception:
                            pass
                    if not gallery_images:
                        if "reddit.com" in entry_link:
                            gallery_images = await feeds_cv2.fetch_gallery_images(entry_link)
                        elif "bsky.app" in entry_link:
                            try:
                                from core.feeds_thumbnails import get_image_urls
                                gallery_images = get_image_urls(entry_link)
                            except Exception:
                                pass

                # Hosts Discord can't hotlink (e.g. ANN behind Cloudflare): download
                # the image and upload it, or drop it rather than show a broken tile.
                if not gallery_images and not attach_files:
                    img_url = (e.get("image") or {}).get("url", "")
                    if img_url and feeds_cv2.needs_image_attachment(img_url):
                        att = await feeds_cv2.fetch_image_attachment(
                            img_url, await self._get_session(), referer=entry_link)
                        if att:
                            gallery_images = [att[0]]
                            attach_files = [att]
                        else:
                            self.log.debug("%s: guid=%s image dropped, download failed: %s",
                                           name, guid, img_url)
                            e["image"] = {}

                # Compute media resolution count for dashboard markers (an
                # attachment shown in the gallery is one item, not two)
                media_refs = set(gallery_images or []) | {ref for ref, _ in (attach_files or [])}
                media_count = len(media_refs)
                self.log.debug("%s: guid=%s %s, %d gallery images, %d attachments",
                               name, guid, "edit" if is_update else "new post",
                               len(gallery_images or []), len(attach_files or []))

                view = feeds_cv2.build_entry_view(e, name, int(color), gallery_images=gallery_images, guild_id=int(guild_id))

                def _make_files() -> list:
                    # Fresh discord.File objects per request: a File is consumed
                    # once sent, so a failed edit must not leave the post empty.
                    out = []
                    for ref, data in (attach_files or [])[:feeds_cv2.MAX_MEDIA_ITEMS]:
                        raw = data.getvalue() if hasattr(data, "getvalue") else data
                        out.append(discord.File(io.BytesIO(raw), filename=ref.split("://", 1)[-1]))
                    return out

                if is_update and message_info:
                    message_id, old_channel_id = message_info
                    if old_channel_id == channel.id:
                        webhook = None
                        try:
                            webhook = await self._get_or_create_webhook(channel, name)
                            if webhook:
                                edit_kwargs = dict(view=view)
                                if attach_files:
                                    # attachment:// refs in the view must match the
                                    # message's attachments, so replace them too.
                                    edit_kwargs["attachments"] = _make_files()
                                await webhook.edit_message(message_id, **edit_kwargs)
                                self.log.info("Updated CV2 message for %s", name)
                                await rss.mark_entry_posted(
                                    guild_id, guid, message_id, channel.id,
                                    self.bot.db, feed_id=feed_cfg.get("id"),
                                    entry_link=entry_link, media_count=media_count)
                                updates_made += 1
                                continue
                        except Exception as ex:
                            self.log.warning("Failed to update CV2 message for %s: %s", name, ex)
                            # Legacy embed posts can't be edited into a CV2 message
                            # ("embeds field cannot be used with IS_COMPONENTS_V2").
                            # Delete the stale message so the fresh CV2 post below
                            # replaces it instead of leaving a duplicate; subsequent
                            # updates then edit the new CV2 message cleanly.
                            try:
                                if webhook:
                                    await webhook.delete_message(message_id)
                            except Exception:
                                pass

                # Post new CV2 message via webhook
                webhook = await self._get_or_create_webhook(channel, name)
                # Convert attachment refs to discord.File objects
                files = _make_files()
                if webhook:
                    kwargs = dict(view=view, username=name,
                                  avatar_url=feed_cfg.get("avatar_url"), wait=True)
                    if files:
                        kwargs["files"] = files
                    msg = await webhook.send(**kwargs)
                    self.log.info("Posted CV2 message for %s", name)
                else:
                    kwargs = dict(view=view)
                    if files:
                        kwargs["files"] = files
                    msg = await channel.send(**kwargs)
                if msg:
                    await rss.mark_entry_posted(
                        guild_id, guid, msg.id, channel.id,
                        self.bot.db, feed_id=feed_cfg.get("id"),
                        entry_link=entry_link, media_count=media_count)
                    posts_made += 1

                    if feed_cfg.get("crosspost"):
                        try:
                            await msg.publish()
                        except discord.HTTPException as exc:
                            self.log.warning("Publish failed for %s: %s", name, exc)
                            await feed_events.record(
                                self.bot.db, guild_id, "warning", "publish_failed",
                                "Posted, but couldn't publish (crosspost) it: "
                                f"{feed_events.short_error(exc)}", feed_cfg)

                    if not is_update:
                        await self._post_video_followup(channel, feed_cfg, e, entry_link)

            except asyncpg.exceptions.ForeignKeyViolationError:
                # The feed was deleted out-of-band (e.g. via the webapp dashboard)
                # while still in our cache. The message above is already posted;
                # evict the feed so it stops polling and re-posting.
                self.log.warning("Feed %s no longer exists in database - removing from cache", name)
                self._evict_feed(guild_id, name)
            except Exception as ex:
                self.log.exception("Failed to process CV2 entry for %s: %s", name, ex)
                await feed_events.record(
                    self.bot.db, guild_id, "error", "post_failed",
                    f"Couldn't post \"{self._entry_label(e)}\": {feed_events.short_error(ex)}",
                    feed_cfg)

        return posts_made, updates_made

    async def _post_video_followup(self, channel, feed_cfg: dict, entry: dict, entry_link: str):
        """Post an article's YouTube video as a bare URL right below its card.

        Cards (CV2 or embed) can't hold a playable YouTube player; a message
        whose content is just the URL gets Discord's native player. Failures
        are logged only — the card itself is already posted and recorded.
        """
        name = feed_cfg.get("name")
        try:
            video_url = entry.get("_video_url")
            if not video_url and entry_link:
                video_url = await feeds_video.resolve_site_video(entry_link, await self._get_session())
            if not video_url:
                return
            webhook = await self._get_or_create_webhook(channel, name)
            if webhook:
                msg = await webhook.send(content=video_url, username=name,
                                         avatar_url=feed_cfg.get("avatar_url"), wait=True)
            else:
                msg = await channel.send(content=video_url)
            self.log.info("Posted video for %s: %s", name, video_url)
            if msg and feed_cfg.get("crosspost"):
                try:
                    await msg.publish()
                except discord.HTTPException as exc:
                    self.log.warning("Publish failed for %s video: %s", name, exc)
        except Exception as exc:
            self.log.warning("Video follow-up failed for %s", name, exc_info=True)
            guild_id = getattr(getattr(channel, "guild", None), "id", None)
            if guild_id:
                await feed_events.record(
                    self.bot.db, guild_id, "warning", "video_failed",
                    "Posted the card, but not the video below it: "
                    f"{feed_events.short_error(exc)}", feed_cfg)

    async def _post_raw_video_url(self, channel, feed_cfg: dict, entry: dict, guild_id: int,
                                   guid: str, video_url: str, is_update: bool, message_info):
        """Post just the raw video/GIF URL — no embed, no CV2.

        Discord auto-embeds RedGifs, Imgur GIFs, v.redd.it, Giphy, Tenor, etc.
        as inline players when given a bare URL.
        """
        name = feed_cfg.get("name")
        # If updating an old CV2 message, delete it — can't convert CV2 to raw URL
        if is_update and message_info:
            old_msg_id, old_channel_id = message_info
            if old_channel_id == channel.id:
                try:
                    webhook = await self._get_or_create_webhook(channel, name)
                    if webhook:
                        await webhook.delete_message(old_msg_id)
                    else:
                        old_msg = await channel.fetch_message(old_msg_id)
                        await old_msg.delete()
                except Exception:
                    pass
        webhook = await self._get_or_create_webhook(channel, name)
        if webhook:
            msg = await webhook.send(content=video_url, username=name,
                                     avatar_url=feed_cfg.get("avatar_url"), wait=True)
        else:
            msg = await channel.send(content=video_url)
        if msg:
            await rss.mark_entry_posted(guild_id, guid, msg.id, channel.id,
                                        self.bot.db, feed_id=feed_cfg.get("id"),
                                        entry_link=entry.get("entry_link"),
                                        media_count=1)
            if feed_cfg.get("crosspost"):
                try:
                    await msg.publish()
                except discord.HTTPException as exc:
                    self.log.warning("Publish failed for %s: %s", name, exc)
                    await feed_events.record(
                        self.bot.db, guild_id, "warning", "publish_failed",
                        "Posted, but couldn't publish (crosspost) it: "
                        f"{feed_events.short_error(exc)}", feed_cfg)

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
        for res in results:
            if isinstance(res, Exception):
                self.log.error(f"Feed URL polling error: {res}")
                continue
            for guild_id, feed_cfg, embeds in res:
                if not embeds:
                    continue
                channel, problem = self._delivery_channel(guild_id, feed_cfg)
                if channel is None:
                    self.log.warning("Feed '%s' (guild %s) not delivered: %s",
                                     feed_cfg.get("name"), guild_id, problem)
                    await self._record_delivery_failure(guild_id, feed_cfg, problem)
                    continue
                if feed_cfg.get("cv2"):
                    p, u = await self._post_cv2(guild_id, feed_cfg, channel, embeds)
                else:
                    p, u = await self._post_embeds(guild_id, feed_cfg, channel, embeds)
                posts_made += p
                updates_made += u
                # A cycle counts as a delivery failure when nothing got through,
                # or when the channel forbids webhooks (the feed can never post
                # with its intended webhook and the operator can't fix it).
                # Skip feeds evicted out-of-band during posting (stats entry gone).
                if channel.id in self._webhook_denied or p + u == 0:
                    if feed_cfg.get("name") in self.stats.get(guild_id, {}):
                        reason = (f"the bot can't create a webhook in #{channel.name} "
                                  f"(it needs the Manage Webhooks permission there)"
                                  if channel.id in self._webhook_denied else
                                  "none of the new entries could be posted (see the errors above)")
                        await self._record_delivery_failure(guild_id, feed_cfg, reason)
                else:
                    await self._reset_delivery_failures(guild_id, feed_cfg)

        if posts_made > 0 or updates_made > 0:
            self.log.info(f"Completed: {posts_made} new posts, {updates_made} updates")
        self.log.debug("Poll cycle done in %.1fs", asyncio.get_running_loop().time() - started)

    def _delivery_channel(self, guild_id: int, feed_cfg: dict):
        """(channel, None) for the channel a feed posts to, or (None, reason).

        The channel must be in the feed's own server: get_channel() searches
        every server the bot is in, and the web panel stores whatever channel
        ID it is sent, so without this an admin could post into other servers.
        """
        channel_id = feed_cfg.get("channel_id")
        channel = self.bot.get_channel(channel_id) if channel_id else None
        if channel is None:
            return None, f"channel {channel_id} doesn't exist or the bot can't see it"
        if getattr(getattr(channel, "guild", None), "id", None) != int(guild_id):
            return None, f"channel {channel_id} belongs to another server"
        return channel, None

    async def _post_via_bot_single(self, channel, embed, feed_cfg, name) -> Optional[discord.Message]:
        """Post single embed via bot with thread button"""
        try:
            # discord.py 2 removed Embed.Empty; None means "not set".
            embed.set_author(name=name or "Feed", icon_url=feed_cfg.get("avatar_url") or None)

            view = discord.ui.View()
            view.add_item(discord.ui.Button(
                label="Start Thread",
                style=discord.ButtonStyle.primary,
                custom_id=f"thread_{name}_{hash(embed.url or embed.title or 'unknown')}"
            ))

            msg = await channel.send(embed=embed, view=view)
            return msg
        except Exception:
            self.log.exception(f"Failed to post embed for {name}")
            return None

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
