# cogs/feeds.py

import asyncio
import io
import time
from datetime import datetime
from typing import Any, Dict, Optional, List
import json

import discord
import aiohttp
import asyncpg
from discord import app_commands
from discord.ext import commands, tasks

from core import feeds_rss as rss
from core.feeds_config import (
    POLL_INTERVAL_MINUTES, FAILURE_THRESHOLD, POST_RETRIES,
    MAX_FEEDS_PER_GUILD, feed_limit_text,
)
from core import feed_events
from core import feeds_adult
from core import feeds_cv2
from core import feeds_video
from core import net_guard
from db.repositories.feed_repository import FeedLimitReached
from discord.webhook.async_ import _WebhookState

# How long FeedCog._post_retries remembers an entry offered again (seconds).
_RETRIES_KEPT_FOR = 24 * 60 * 60
# Feed posts never ping: their text comes from the feed (a title can say
# @everyone), and webhooks may always mention everyone. Passed on every send
# and edit, since webhooks made from the cache don't use the bot's default.
NO_MENTIONS = discord.AllowedMentions.none()


def _guild_id_of(channel) -> Optional[int]:
    """The ID of the server a channel is in; None for a DM or a stub without one.

    bot.get_channel() searches every server the bot is in, so callers compare
    this with the feed's own server before posting there."""
    return getattr(getattr(channel, "guild", None), "id", None)


def _deleted_channel_alert(where: str) -> str:
    """The feed alerts line (after the feed's name) for a feed whose channel
    `where` ("#name" or "(ID n)") was deleted."""
    return (f"turned off: its channel {discord.utils.escape_markdown(where)} was deleted. "
            f"Pick another channel for it and enable it again in /feeds or the web panel, "
            f"or delete the feed if it's no longer needed.")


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

        await self._turn_off_feed(
            guild_id, feed_cfg, f"after {count} consecutive delivery failures",
            f"Turned the feed off after {count} failed deliveries in a row: {reason}. "
            f"Fix the cause, then enable it again in /feeds or here.",
            f"turned off after {count} failed deliveries in a row: {reason}. "
            f"Fix the cause, then enable it again in /feeds or the web panel.")

    async def _turn_off_feed(self, guild_id: int, feed_cfg: dict, why: str,
                             log_text: str, alert_text: str, alert: bool = True) -> bool:
        """Turn a feed off (never delete it: its settings stay, and an admin can
        enable it again) and tell the admins: `log_text` goes to the web panel
        Log as feed_auto_disabled, `alert_text` to the feed alerts channel, or
        to the server owner by DM if that can't be used (`alert=False`: the
        caller sends one alert for several feeds). False when the database
        couldn't be changed: the feed is still on, and nothing is recorded (the
        next poll tries again)."""
        name, feed_id = feed_cfg.get("name"), feed_cfg.get("id")
        self.log.warning("Turning off feed '%s' (id=%s) in guild %s %s", name, feed_id, guild_id, why)
        try:
            if feed_id and self.bot.db:
                await self.bot.db.feeds.disable_feed(feed_id)
        except Exception:
            self.log.exception("Failed to turn off feed '%s' (id=%s)", name, feed_id)
            return False
        feed_cfg["enabled"] = False  # the cached entry; the next DB refresh agrees
        st = self.stats.get(guild_id, {}).get(name)
        if st is not None:
            st["delivery_failures"] = 0  # enabling it again starts a fresh count
        await feed_events.record(self.bot.db, guild_id, "error", "feed_auto_disabled", log_text, feed_cfg)
        if alert:
            await self._notify_monitor(guild_id, feed_cfg, "⛔", alert_text, owner_fallback=True)
        return True

    async def _turn_off_for_deleted_channel(self, guild_id: int, feed_cfg: dict,
                                            channel_name: Optional[str] = None,
                                            alert: bool = True) -> bool:
        """The feed's channel was deleted: turn the feed off now and say what an
        admin can do (pick another channel, or delete the feed)."""
        where = (f"#{channel_name}" if channel_name
                 else f"(ID {feed_cfg.get('channel_id')})")
        return await self._turn_off_feed(
            guild_id, feed_cfg, f"because its channel {where} was deleted",
            f"Turned the feed off: its channel {where} was deleted. Pick another channel for it "
            f"and enable it again in /feeds or here, or delete the feed if it's no longer needed.",
            _deleted_channel_alert(where), alert=alert)

    async def _alert_deleted_channel(self, guild_id: int, feeds: list, where: str) -> None:
        """One alert for all the feeds a deleted channel turned off (one DM to
        the owner, not one per feed, if there's no usable alerts channel)."""
        if len(feeds) == 1:
            await self._notify_monitor(guild_id, feeds[0], "⛔", _deleted_channel_alert(where),
                                       owner_fallback=True)
            return
        names = [f"**{discord.utils.escape_markdown(str(f.get('name') or 'a feed'))}**" for f in feeds]
        await self._send_alert(
            guild_id,
            f"⛔ {', '.join(names[:-1])} and {names[-1]} were turned off: their channel "
            f"{discord.utils.escape_markdown(where)} was deleted. Pick another channel for them and enable "
            f"them again in /feeds or the web panel, or delete the feeds that are no longer needed.",
            owner_fallback=True)

    async def _notify_monitor(self, guild_id: int, feed_cfg: dict, icon: str, text: str,
                              owner_fallback: bool = False) -> bool:
        """Post a one-line notice about a feed in the server's feed alerts
        channel (set in the web panel), if it has one. Only for things an admin
        should act on: a feed that keeps failing, recovers, or was turned off.
        `owner_fallback` (turned-off feeds): DM the server owner when the
        alerts channel can't be used. True if someone got it. Never raises;
        the web panel Log has the full record either way."""
        name = discord.utils.escape_markdown(str(feed_cfg.get("name") or "A feed"))
        return await self._send_alert(guild_id, f"{icon} **{name}** {text}", owner_fallback)

    async def _send_alert(self, guild_id: int, line: str, owner_fallback: bool = False) -> bool:
        """Post `line` in the server's feed alerts channel; failing that, with
        `owner_fallback`, DM it to the server owner. True if posted or sent.
        Never raises."""
        if await self._post_in_alerts_channel(guild_id, line):
            return True
        return owner_fallback and await self._dm_owner(guild_id, line)

    async def _post_in_alerts_channel(self, guild_id: int, line: str) -> bool:
        if not self.bot.db:
            return False
        try:
            channel_id = await self.bot.db.feeds.get_monitor_channel(guild_id)
        except Exception:
            self.log.warning("Couldn't read the monitor channel of guild %s", guild_id, exc_info=True)
            return False
        if not channel_id:
            self.log.debug("No feed alerts channel in guild %s: alert not posted there", guild_id)
            return False
        channel = self.bot.get_channel(channel_id)
        # get_channel() searches every server: only post inside this one.
        if channel is None or _guild_id_of(channel) != int(guild_id):
            self.log.warning("Monitor channel %s of guild %s is gone or not in that server",
                             channel_id, guild_id)
            if self._channel_gone(guild_id, channel_id):  # deleted while the bot was offline
                await self._forget_alerts_channel(guild_id, channel_id, f"(ID {channel_id})")
            return False
        try:
            await channel.send(line[:2000], suppress_embeds=True,
                               allowed_mentions=discord.AllowedMentions.none())
        except discord.HTTPException as exc:
            self.log.warning("Couldn't post in the monitor channel #%s of guild %s: %s",
                             getattr(channel, "name", channel_id), guild_id, exc)
            return False
        except Exception:  # network errors, timeouts: an alert must never stop polling
            self.log.warning("Couldn't post in the monitor channel #%s of guild %s",
                             getattr(channel, "name", channel_id), guild_id, exc_info=True)
            return False
        self.log.info("Feed alert posted in #%s (guild %s)", getattr(channel, "name", channel_id), guild_id)
        return True

    async def _dm_owner(self, guild_id: int, line: str) -> bool:
        """DM a feed alert to the server owner, for when the server has no
        usable feed alerts channel. True if sent. Never raises."""
        guild = self.bot.get_guild(int(guild_id))
        owner_id = getattr(guild, "owner_id", None)
        if not owner_id:
            return False
        server = discord.utils.escape_markdown(str(getattr(guild, "name", None) or "your server"))
        text = (f"{line[:1700]}\n-# You're getting this as the owner of **{server}**, which has no "
                f"feed alerts channel the bot can post in. Pick one in the web panel's Server Settings.")
        try:
            owner = self.bot.get_user(owner_id) or await self.bot.fetch_user(owner_id)
            await owner.send(text, suppress_embeds=True, allowed_mentions=discord.AllowedMentions.none())
        except Exception as exc:  # DMs closed, network: the Log still has it
            self.log.warning("Couldn't DM a feed alert to the owner of guild %s: %s", guild_id, exc)
            return False
        self.log.info("Feed alert sent to the owner of guild %s by DM", guild_id)
        return True

    async def _forget_alerts_channel(self, guild_id: int, channel_id: int, where: str) -> None:
        """The feed alerts channel was deleted: clear the setting (the panel
        then shows none) and say so in the Log. Until an admin picks another,
        turned-off feeds are reported to the server owner by DM. Never raises."""
        try:
            cleared = await self.bot.db.feeds.clear_monitor_channel(guild_id, channel_id)
        except Exception:
            self.log.warning("Couldn't clear the deleted feed alerts channel of guild %s",
                             guild_id, exc_info=True)
            return
        if not cleared:
            return
        self.log.info("Feed alerts channel %s of guild %s was deleted: setting cleared", channel_id, guild_id)
        await feed_events.record(
            self.bot.db, guild_id, "warning", "settings_updated",
            f"The feed alerts channel {where} was deleted, so feed alerts are off. Pick another channel "
            f"in Server Settings; until then, the server owner gets a DM when a feed is turned off.")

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

    async def get_or_create_webhook(self, channel: discord.TextChannel, feed_name: str,
                                    actor: Any = None) -> Optional[discord.Webhook]:
        """The channel's feed webhook, from the cache or newly created; None if the
        bot can't create one. actor: the admin behind it (the /feeds preview), for
        the Log entry; None when the bot posts on its own."""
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
                guild_id = _guild_id_of(channel)
                if guild_id:
                    await feed_events.record(
                        self.bot.db, guild_id, "info", "webhook_created",
                        (f"The feed webhook in #{channel.name} was deleted, so the bot created a new one."
                         if replaced else
                         f"Created a webhook in #{channel.name} so feeds there post with their own "
                         f"name and avatar (listed under the channel's Integrations)."),
                        {"name": feed_name}, actor=actor)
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

    async def post_latest(self, guild_id: int, feed_cfg: dict, actor=None,
                          source: Optional[str] = None) -> dict:
        """Post the feed's newest entry in its channel now, the way the poller
        would (category filter, image lookup, colour, Videos setting), so an
        admin can see a changed feed without waiting for a new entry. It's
        posted even if it was posted before, and for a disabled feed too (which
        stays disabled). The /feeds "Post latest" button and the panel's button
        (through the bot API) call this with a fresh copy of the feed.

        Returns {"ok": bool, "message": str for the admin, "title": str or None}.
        A post goes to the Log as latest_posted with `actor` (the /feeds user,
        or the panel user with source "panel"), even if the panel stopped
        waiting for the answer. Never raises."""
        name = feed_cfg.get("name") or "the feed"
        key = (int(guild_id), feed_cfg.get("name"))
        if key in self._posting_latest:
            return {"ok": False, "title": None,
                    "message": "Already posting its latest entry. Wait a moment, then check the channel."}
        self._posting_latest.add(key)
        try:
            return await self._post_latest(guild_id, feed_cfg, actor, source)
        except Exception as exc:
            self.log.exception("Manual post of the latest entry of '%s' (guild %s) failed", name, guild_id)
            return {"ok": False, "title": None,
                    "message": f"Something went wrong: {feed_events.short_error(exc)}"}
        finally:
            self._posting_latest.discard(key)

    async def _post_latest(self, guild_id: int, feed_cfg: dict, actor, source) -> dict:
        name, url = feed_cfg.get("name"), feed_cfg.get("feed_url")
        channel, problem = self._delivery_channel(guild_id, feed_cfg)
        if channel is None:
            if self._channel_deleted(guild_id, feed_cfg):
                problem = "its channel was deleted, so pick another channel for it first"
            self.log.info("Latest entry of '%s' (guild %s) not posted: %s", name, guild_id, problem)
            return {"ok": False, "title": None, "message": f"Nothing was posted: {problem}."}

        parsed = await rss.fetch_latest(url, await self._get_session())
        if parsed is None:
            reason = rss.last_fetch_error.get(url, "no usable response")
            self.log.info("Latest entry of '%s' (guild %s) not posted: fetch failed: %s",
                          name, guild_id, reason)
            return {"ok": False, "title": None,
                    "message": f"Couldn't fetch the feed ({reason}), so nothing was posted."}
        if not parsed.entries:
            return {"ok": False, "title": None,
                    "message": "The feed has no entries right now, so nothing was posted."}

        embed = await rss.latest_embed(parsed, feed_cfg, guild_id, self.bot.db)
        if embed is None:
            cats = rss.category_filter(feed_cfg)
            why = (f"none of its {len(parsed.entries)} entries is in its categories "
                   f"({', '.join(sorted(cats))})" if cats else "none of its entries has a link or ID")
            return {"ok": False, "title": None, "message": f"Nothing was posted: {why}."}
        title = self._entry_label(embed)
        if embed.get("being_posted"):  # posting it here too would make two cards
            self.log.info("Latest entry of '%s' (guild %s) not posted: the poller is posting it", name, guild_id)
            return {"ok": False, "title": title,
                    "message": f"“{title}” is being posted by the regular check right now. Look in the "
                               f"channel in a minute; if it isn't there, try again."}

        poster = self._post_cv2 if feed_cfg.get("cv2") else self._post_embeds
        posts, updates = await poster(guild_id, feed_cfg, channel, [embed])
        if posts + updates == 0:
            try:  # so the poller still posts it (or still sees an edit of it)
                await rss.undo_latest_mark(self.bot.db, guild_id, embed)
            except Exception:
                self.log.warning("Couldn't take back the record of '%s' after a failed manual post",
                                 embed.get("guid"), exc_info=True)
            try:
                gone = feed_cfg.get("id") is not None and await self.bot.db.feeds.get_feed(feed_cfg["id"]) is None
            except Exception:
                gone = False
            if gone:  # the card may be out: the database refused to store it for a deleted feed
                return {"ok": False, "title": title,
                        "message": f"The feed was deleted meanwhile, so “{title}” may or may not have been posted."}
            return {"ok": False, "title": title,  # every other failure is in the Log (post_failed)
                    "message": f"Couldn't post “{title}”. The reason is in the Log."}

        self.log.info("Posted the latest entry of '%s' (guild %s) by hand: %s", name, guild_id, title)
        if channel.id not in self._webhook_denied:
            # Posting as the bot because webhooks are denied stays a failed
            # delivery for the poller: don't end its streak (or say it's fixed).
            await self._reset_delivery_failures(guild_id, feed_cfg)
        await feed_events.record(self.bot.db, guild_id, "info", "latest_posted",
                                 f"Posted the latest entry by hand: “{title}”.", feed_cfg,
                                 actor=actor, source=source)
        how = (" as the bot: it can't create a webhook there (it needs Manage Webhooks)"
               if channel.id in self._webhook_denied else "")
        return {"ok": True, "title": title, "message": f"Posted “{title}” in #{channel.name}{how}."}

    async def _post_embeds(self, guild_id: int, feed_cfg: dict, channel, embeds: list) -> tuple:
        """Post/update a guild's embeds for one feed. Returns (posts, updates).
        An entry whose message went out gets `_sent` in its dict, even if
        storing the message failed after that (the poller's _retry_unsent
        offers the others again)."""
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
                            webhook = await self.get_or_create_webhook(channel, name)
                            if webhook:
                                await webhook.edit_message(message_id, embed=embed, allowed_mentions=NO_MENTIONS)
                                self.log.info("Updated existing embed for %s", name)
                                await rss.mark_entry_posted(guild_id, guid, message_id, channel.id, self.bot.db, feed_id=feed_cfg.get("id"), entry_link=entry_link)
                                updates_made += 1
                                continue
                        except Exception as ex:
                            self.log.warning("Failed to update message for %s: %s", name, ex)

                # Post new message
                webhook = await self.get_or_create_webhook(channel, name)
                if webhook:
                    msg = await webhook.send(
                        embed=embed,
                        username=name,
                        avatar_url=feed_cfg.get("avatar_url"),
                        allowed_mentions=NO_MENTIONS,
                        wait=True
                    )
                    self.log.info("Posted embed for %s", name)
                else:
                    msg = await self._post_via_bot_single(channel, embed, feed_cfg, name)

                if msg:
                    e["_sent"] = True  # out: never offered again, even if the next line fails
                    await rss.mark_entry_posted(guild_id, guid, msg.id, channel.id, self.bot.db, feed_id=feed_cfg.get("id"), entry_link=entry_link)
                    posts_made += 1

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

        Returns (posts_made, updates_made). An entry whose message went out
        gets `_sent` in its dict, as in _post_embeds.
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
                # Video/GIF hosts (Imgur/Giphy/Tenor) post the raw URL for Discord's
                # auto-embed. RedGifs entries get a normal card, and so does one
                # the adult filter caught.
                video_url = None if e.get("_adult") else feeds_cv2.find_raw_video_url(e, entry_link)
                if video_url:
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
                # Several images found with the entry (ITAD bundles, Bluesky posts)
                gallery_images = (e.get("_gallery_images") or [])[:feeds_cv2.MAX_MEDIA_ITEMS] or None
                attach_files = None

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
                            webhook = await self.get_or_create_webhook(channel, name)
                            if webhook:
                                edit_kwargs = dict(view=view, allowed_mentions=NO_MENTIONS)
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
                webhook = await self.get_or_create_webhook(channel, name)
                # Convert attachment refs to discord.File objects
                files = _make_files()
                if webhook:
                    kwargs = dict(view=view, username=name, allowed_mentions=NO_MENTIONS,
                                  avatar_url=feed_cfg.get("avatar_url"), wait=True)
                    if files:
                        kwargs["files"] = files
                    msg = await webhook.send(**kwargs)
                    self.log.info("Posted CV2 message for %s", name)
                else:
                    kwargs = dict(view=view, allowed_mentions=NO_MENTIONS)
                    if files:
                        kwargs["files"] = files
                    msg = await channel.send(**kwargs)
                if msg:
                    e["_sent"] = True  # out: never offered again, even if the next line fails
                    await rss.mark_entry_posted(
                        guild_id, guid, msg.id, channel.id,
                        self.bot.db, feed_id=feed_cfg.get("id"),
                        entry_link=entry_link, media_count=media_count)
                    posts_made += 1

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
        template = feed_cfg.get("embed_template")
        if not feeds_video.followups_on(template):
            return  # the feed's Videos setting is off: cards only
        if entry.get("_adult"):
            return  # caught by the feed's adult filter
        try:
            video_url = entry.get("_video_url")
            if not video_url and entry_link:
                video_url = await feeds_video.resolve_site_video(entry_link, await self._get_session())
                if video_url and feeds_adult.filter_on(template):
                    mark = await asyncio.to_thread(feeds_adult.video_mark, video_url)
                    if mark:
                        self.log.info("%s: video marked as adult (%s), not posted: %s", name, mark, video_url)
                        return
            if not video_url:
                return
            webhook = await self.get_or_create_webhook(channel, name)
            if webhook:
                await webhook.send(content=video_url, username=name, allowed_mentions=NO_MENTIONS,
                                   avatar_url=feed_cfg.get("avatar_url"), wait=True)
            else:
                await channel.send(content=video_url, allowed_mentions=NO_MENTIONS)
            self.log.info("Posted video for %s: %s", name, video_url)
        except Exception as exc:
            self.log.warning("Video follow-up failed for %s", name, exc_info=True)
            guild_id = _guild_id_of(channel)
            if guild_id:
                await feed_events.record(
                    self.bot.db, guild_id, "warning", "video_failed",
                    "Posted the card, but not the video below it: "
                    f"{feed_events.short_error(exc)}", feed_cfg)

    async def _post_raw_video_url(self, channel, feed_cfg: dict, entry: dict, guild_id: int,
                                   guid: str, video_url: str, is_update: bool, message_info):
        """Post just the raw video/GIF URL — no embed, no CV2.

        Discord auto-embeds Imgur GIFs, Giphy, Tenor, YouTube, etc.
        as inline players when given a bare URL.
        """
        name = feed_cfg.get("name")
        # If updating an old CV2 message, delete it — can't convert CV2 to raw URL
        if is_update and message_info:
            old_msg_id, old_channel_id = message_info
            if old_channel_id == channel.id:
                try:
                    webhook = await self.get_or_create_webhook(channel, name)
                    if webhook:
                        await webhook.delete_message(old_msg_id)
                    else:
                        old_msg = await channel.fetch_message(old_msg_id)
                        await old_msg.delete()
                except Exception:
                    pass
        webhook = await self.get_or_create_webhook(channel, name)
        if webhook:
            msg = await webhook.send(content=video_url, username=name, allowed_mentions=NO_MENTIONS,
                                     avatar_url=feed_cfg.get("avatar_url"), wait=True)
        else:
            msg = await channel.send(content=video_url, allowed_mentions=NO_MENTIONS)
        if msg:
            entry["_sent"] = True  # out (see _post_embeds)
            await rss.mark_entry_posted(guild_id, guid, msg.id, channel.id,
                                        self.bot.db, feed_id=feed_cfg.get("id"),
                                        entry_link=entry.get("entry_link"),
                                        media_count=1)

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

    async def _deliver(self, guild_id: int, feed_cfg: dict, embeds: list, deleted_off: dict) -> tuple:
        """Post one feed's entries of this poll in its channel and keep its
        failed-delivery streak. Returns (posts, updates). A feed whose channel
        was deleted while the bot was offline is turned off and added to
        `deleted_off` ((guild_id, channel_id) -> feeds), for one alert per channel."""
        channel, problem = self._delivery_channel(guild_id, feed_cfg)
        if channel is None:
            self.log.warning("Feed '%s' (guild %s) not delivered: %s",
                             feed_cfg.get("name"), guild_id, problem)
            if self._channel_deleted(guild_id, feed_cfg):
                # Deleted while the bot was offline (on_guild_channel_delete
                # handles the rest): off now, as if it had seen it happen.
                if await self._turn_off_for_deleted_channel(guild_id, feed_cfg, alert=False):
                    deleted_off.setdefault((guild_id, feed_cfg.get("channel_id")), []).append(feed_cfg)
            else:
                await self._record_delivery_failure(guild_id, feed_cfg, problem)
            return 0, 0
        if feed_cfg.get("cv2"):
            p, u = await self._post_cv2(guild_id, feed_cfg, channel, embeds)
        else:
            p, u = await self._post_embeds(guild_id, feed_cfg, channel, embeds)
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
        return p, u

    async def _retry_unsent(self, guild_id: int, feed_cfg: dict, embeds: list) -> None:
        """Offer this poll's new entries that didn't get out (the post failed,
        or the channel couldn't be used) again at the next poll, by forgetting
        the record extract_new_embeds wrote before posting them: a Discord
        error then delays an entry instead of losing it. At most POST_RETRIES
        times per entry, so one that can never be posted (a broken card)
        doesn't fail every poll; after that its record stays and the Log says
        it was given up. Edits, and entries whose message went out (`_sent`,
        even if storing it failed), aren't offered again. Never raises."""
        name = feed_cfg.get("name")
        for e in embeds:
            guid = e.get("guid")
            if not guid or e.get("is_update"):
                continue
            key = (guild_id, guid)
            retries = self._post_retries.pop(key, (0, 0.0))[0]
            if e.get("_sent"):
                continue
            if retries >= POST_RETRIES:
                if retries:  # (never offered again: the post's own error says it all)
                    self.log.warning("Feed '%s' (guild %s): gave up on %s after %d failed polls",
                                     name, guild_id, guid, retries + 1)
                    await feed_events.record(
                        self.bot.db, guild_id, "warning", "post_failed",
                        f"Gave up on \"{self._entry_label(e)}\" after {retries + 1} tries: "
                        f"it won't be posted.", feed_cfg)
                continue
            try:
                await self.bot.db.feeds.forget_unposted_entry(guild_id, guid)
            except Exception:
                self.log.warning("Couldn't forget the record of %s (feed '%s', guild %s), so it "
                                 "won't be posted", guid, name, guild_id, exc_info=True)
                continue
            self._post_retries[key] = (retries + 1, time.monotonic())
            self.log.info("Feed '%s' (guild %s): %s wasn't posted; offering it again at the next "
                          "poll (%d/%d)", name, guild_id, guid, retries + 1, POST_RETRIES)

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
        if _guild_id_of(channel) != int(guild_id):
            return None, f"channel {channel_id} belongs to another server"
        return channel, None

    def _channel_deleted(self, guild_id: int, feed_cfg: dict) -> bool:
        """True only when the feed's channel is certainly gone (_channel_gone)."""
        return self._channel_gone(guild_id, feed_cfg.get("channel_id"))

    def _channel_gone(self, guild_id: int, channel_id) -> bool:
        """True only when a channel of this server is certainly deleted: no
        server the bot is in has it, and this server is loaded and available.
        (While a server is unavailable, as in a Discord outage, its channels
        are missing too: that stays an ordinary failed delivery.)"""
        if not channel_id or self.bot.get_channel(channel_id) is not None:
            return False
        guild = self.bot.get_guild(int(guild_id))
        return guild is not None and not getattr(guild, "unavailable", False)

    async def _post_via_bot_single(self, channel, embed, feed_cfg, name) -> Optional[discord.Message]:
        """Post single embed via bot with thread button. Raises if Discord
        refuses it, so _post_embeds records why (post_failed), as for CV2."""
        # discord.py 2 removed Embed.Empty; None means "not set".
        embed.set_author(name=name or "Feed", icon_url=feed_cfg.get("avatar_url") or None)

        view = discord.ui.View()
        view.add_item(discord.ui.Button(
            label="Start Thread",
            style=discord.ButtonStyle.primary,
            custom_id=f"thread_{name}_{hash(embed.url or embed.title or 'unknown')}"
        ))

        return await channel.send(embed=embed, view=view, allowed_mentions=NO_MENTIONS)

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
