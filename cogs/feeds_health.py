# cogs/feeds_health.py
"""Feed health for FeedCog (cogs/feeds.py): failed deliveries, turning a
feed off, feed alerts (the server's alerts channel, else the owner by DM),
deleted channels, and which channel a feed may post to."""

from typing import Optional

import discord

from core.feeds_config import FAILURE_THRESHOLD
from core import feed_events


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


class FeedHealth:
    """Part of FeedCog, which inherits it: its methods use FeedCog's state
    (self.bot, self.log, self.stats)."""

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
