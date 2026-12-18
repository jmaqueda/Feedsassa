"""Web panel Log events (core.feed_events + the feed cog), without Discord or a database.

Run: python tests/test_events.py /path/to/Tausendsassa
"""
import asyncio
import logging
import sys
import types
from pathlib import Path

REPO = Path(sys.argv[1]).resolve()
sys.path.insert(0, str(REPO))

import aiohttp
import asyncpg
import discord

from cogs.feeds import FeedCog
from core import feed_events
from core.feeds_config import FAILURE_THRESHOLD
from db.models import Feed as FeedRow

ok_count = 0


def check(cond, msg):
    global ok_count
    if not cond:
        raise AssertionError(msg)
    ok_count += 1
    print("  ok -", msg)


class Events:
    def __init__(self, fail=None):
        self.rows, self.calls, self.fail = [], 0, fail

    async def add(self, guild_id, level, kind, message, feed_id=None, feed_name=None, **who):
        self.calls += 1
        if self.fail:
            exc = self.fail.pop(0) if isinstance(self.fail, list) else self.fail
            if exc:
                raise exc
        self.rows.append(dict(guild_id=guild_id, level=level, kind=kind, message=message,
                              feed_id=feed_id, feed_name=feed_name, **who))


class Feeds:
    def __init__(self, order, monitor=None, fail_disable=False):
        self.order, self.monitor, self.fail_disable = order, monitor, fail_disable

    async def delete_feed(self, feed_id):
        self.order.append("delete")

    async def disable_feed(self, feed_id):
        if self.fail_disable:
            raise RuntimeError("pool closed")
        self.order.append("disable:%s" % feed_id)

    async def get_monitor_channel(self, guild_id):
        return self.monitor

    async def clear_monitor_channel(self, guild_id, channel_id):
        if self.monitor != channel_id:
            return False
        self.order.append("clear_monitor:%s" % channel_id)
        self.monitor = None
        return True


# The alert path: feed alerts channel, else a DM to the server owner.
ALERT_METHODS = ("_notify_monitor", "_send_alert", "_post_in_alerts_channel", "_dm_owner",
                 "_channel_gone", "_forget_alerts_channel", "_alert_deleted_channel")


def bind(stub, *names):
    """Attach FeedCog's methods `names`, and the alert path's, to a stub."""
    for name in names + ALERT_METHODS:
        setattr(stub, name, types.MethodType(getattr(FeedCog, name), stub))
    return stub


class Owner:
    """The server owner: DMs land in `sent`; `fail` = DMs closed."""
    def __init__(self, fail=False):
        self.sent, self.fail = [], fail

    async def send(self, content=None, **kw):
        if self.fail:
            raise discord.Forbidden(types.SimpleNamespace(status=403, reason="Forbidden"),
                                    "Cannot send messages to this user")
        self.sent.append((content, kw))


class Channel:
    def __init__(self, cid, guild_id, fail=False):
        self.id, self.name, self.guild = cid, "alerts", types.SimpleNamespace(id=guild_id)
        self.sent, self.fail = [], fail

    async def send(self, content=None, **kw):
        if self.fail == "network":
            raise asyncio.TimeoutError()
        if self.fail:
            raise discord.Forbidden(types.SimpleNamespace(status=403, reason="Forbidden"), "Missing Access")
        self.sent.append((content, kw))


class Records(logging.Handler):
    def __init__(self):
        super().__init__()
        self.records = []

    def emit(self, record):
        self.records.append(record)


async def main():
    log = logging.getLogger("test.events")
    log.propagate = False
    log.addHandler(logging.NullHandler())

    print("delivery failures, then the feed is turned off (not deleted)")
    order = []
    events = Events()
    orig_add = events.add

    async def add_and_note(*a, **kw):
        order.append("event:" + a[2])
        await orig_add(*a, **kw)

    events.add = add_and_note
    alerts = Channel(77, 1)
    channels = {77: alerts, 88: Channel(88, 2)}
    db = types.SimpleNamespace(events=events, feeds=Feeds(order, monitor=77))
    stub = types.SimpleNamespace(log=log, bot=types.SimpleNamespace(db=db, get_channel=channels.get),
                                 stats={}, _feeds_cache={1: [{"name": "F"}]})
    bind(stub, "_evict_feed", "_turn_off_feed")
    cfg = {"id": 9, "name": "F", "channel_id": 5, "enabled": True}
    reason = "channel 5 doesn't exist or the bot can't see it"
    for _ in range(FAILURE_THRESHOLD):
        await FeedCog._record_delivery_failure(stub, 1, cfg, reason)
    kinds = [r["kind"] for r in events.rows]
    check(kinds == ["delivery_failed"] * (FAILURE_THRESHOLD - 1) + ["feed_auto_disabled"],
          "warnings for each failed poll, then feed_auto_disabled: %s" % kinds)
    check("(1/%d)" % FAILURE_THRESHOLD in events.rows[0]["message"] and reason in events.rows[0]["message"]
          and "turned off" in events.rows[0]["message"],
          "delivery_failed gives the count, the reason and what happens next")
    last = events.rows[-1]
    check(last["level"] == "error" and reason in last["message"] and last["feed_id"] == 9
          and last["source"] == "bot" and last["actor_id"] is None,
          "feed_auto_disabled is an error from the bot, with the reason and the feed id")
    check("delete" not in order and order[-2:] == ["disable:9", "event:feed_auto_disabled"],
          "the feed row is turned off, never deleted: %s" % order)
    check(cfg["enabled"] is False and stub._feeds_cache == {1: [{"name": "F"}]},
          "the cached feed is marked off and stays listed (so /feeds can enable it)")
    check(stub.stats[1]["F"]["delivery_failures"] == 0, "the failure streak starts over")
    check(len(alerts.sent) == 2, "two alerts for the streak (the first failure, turning off): %r" % alerts.sent)
    first, off = alerts.sent[0][0], alerts.sent[-1][0]
    check(first.startswith("⚠️ **F**") and reason in first and "%d failed polls" % FAILURE_THRESHOLD in first,
          "the first failed delivery is an alert, with the reason and what happens next")
    check(off.startswith("⛔ **F**") and "turned off" in off and reason in off,
          "turning it off is an alert, with the reason")
    kw = alerts.sent[-1][1]
    check(kw.get("suppress_embeds") is True and kw.get("allowed_mentions") is not None
          and not kw["allowed_mentions"].everyone and not kw["allowed_mentions"].users
          and not kw["allowed_mentions"].roles, "the notice can't ping anyone or unfurl links")

    print("turning the feed off fails: it stays on and tries again next poll")
    order, events = [], Events()
    db = types.SimpleNamespace(events=events, feeds=Feeds(order, monitor=77, fail_disable=True))
    alerts = Channel(77, 1)
    stub = types.SimpleNamespace(log=log, bot=types.SimpleNamespace(db=db, get_channel={77: alerts}.get),
                                 stats={}, _feeds_cache={})
    bind(stub, "_turn_off_feed")
    cfg = {"id": 9, "name": "F", "enabled": True}
    for _ in range(FAILURE_THRESHOLD + 1):
        await FeedCog._record_delivery_failure(stub, 1, cfg, reason)
    check(cfg["enabled"] is True and "feed_auto_disabled" not in [r["kind"] for r in events.rows]
          and not any(c.startswith("⛔") for c, _ in alerts.sent),
          "no 'turned off' entry or alert while the database still has it on")

    print("delivering again ends the streak")
    events = Events()
    alerts = Channel(77, 1)
    db = types.SimpleNamespace(events=events, feeds=Feeds([], monitor=77))
    stub = types.SimpleNamespace(log=log, bot=types.SimpleNamespace(db=db, get_channel={77: alerts}.get),
                                 stats={1: {"F": {"delivery_failures": 0}}})
    bind(stub)
    cfg = {"id": 9, "name": "F"}
    await FeedCog._reset_delivery_failures(stub, 1, cfg)
    check(not events.rows and not alerts.sent, "a normal successful poll records nothing")
    stub.stats[1]["F"]["delivery_failures"] = 2
    await FeedCog._reset_delivery_failures(stub, 1, cfg)
    check(stub.stats[1]["F"]["delivery_failures"] == 0, "the streak is cleared")
    check([(r["kind"], r["level"]) for r in events.rows] == [("delivery_recovered", "info")]
          and "2 failed deliveries" in events.rows[0]["message"], "the recovery is in the Log")
    check(len(alerts.sent) == 1 and alerts.sent[0][0].startswith("✅ **F**"), "and is an alert")
    await FeedCog._reset_delivery_failures(stub, 1, {"name": "evicted"})
    check(len(events.rows) == 1, "a feed without stats (evicted meanwhile) is skipped")

    print("a feed's channel is deleted: the feed is turned off at once, and admins are told what to do")
    other_server = Channel(88, 2)

    def row(fid, name, channel_id, enabled=True, guild_id=1):
        return FeedRow(id=fid, guild_id=guild_id, name=name, feed_url="https://ex/" + name,
                       channel_id=channel_id, embed_template={"cv2": True}, enabled=enabled)

    def channel_cog(cached_rows, db_rows=None, db_fails=False, fail_disable=False,
                    guilds=None, channels=None, monitor=77, owner=None):
        """A FeedCog stub: `cached_rows` in its cache, `db_rows` in the database
        (default: the same), server 1 loaded with the alerts channel `monitor`
        (77) and its owner `stub.owner` (user 42)."""
        alerts = Channel(77, 1)
        order, events = [], Events()
        repo = Feeds(order, monitor=monitor, fail_disable=fail_disable)
        rows = cached_rows if db_rows is None else db_rows

        async def get_guild_feeds(gid, enabled_only=False):
            order.append("db_read")
            if db_fails:
                raise RuntimeError("pool closed")
            return [r for r in rows if r.guild_id == gid and (r.enabled or not enabled_only)]

        repo.get_guild_feeds = get_guild_feeds
        chans = {77: alerts, 88: other_server} if channels is None else channels
        servers = ({1: types.SimpleNamespace(id=1, unavailable=False, owner_id=42, name="Test *server*")}
                   if guilds is None else guilds)
        the_owner = owner or Owner()
        stub = types.SimpleNamespace(
            log=log, stats={}, owner=the_owner,
            bot=types.SimpleNamespace(db=types.SimpleNamespace(events=events, feeds=repo),
                                      get_channel=chans.get, get_guild=servers.get,
                                      get_user={42: the_owner}.get))
        bind(stub, "_feed_to_dict", "_turn_off_feed", "_turn_off_for_deleted_channel",
             "_record_delivery_failure", "_channel_deleted", "_delivery_channel",
             "_deliver", "_retry_unsent")
        stub._feeds_cache, stub._post_retries = {}, {}
        for r in cached_rows:
            stub._feeds_cache.setdefault(r.guild_id, []).append(stub._feed_to_dict(r))
        return stub, order, events, alerts

    def cached(stub, name, guild_id=1):
        return next(f for f in stub._feeds_cache[guild_id] if f["name"] == name)

    deleted = types.SimpleNamespace(id=5, name="game_deals", guild=types.SimpleNamespace(id=1))
    stub, order, events, alerts = channel_cog([row(9, "Giveaways", 5), row(10, "Anime", 6),
                                       row(11, "Old", 5, enabled=False)])
    await FeedCog.on_guild_channel_delete(stub, deleted)
    check([o for o in order if o != "db_read"] == ["disable:9"],
          "only the enabled feed that posted there is turned off, never deleted: %s" % order)
    check(cached(stub, "Giveaways")["enabled"] is False and cached(stub, "Anime")["enabled"] is True,
          "the cached feed is off now (this poll skips it) and stays listed; the other feed is untouched")
    check([(r["kind"], r["level"], r["feed_id"]) for r in events.rows] == [("feed_auto_disabled", "error", 9)],
          "one feed_auto_disabled error in the Log, no failed-delivery countdown: %s" % events.rows)
    msg = events.rows[0]["message"]
    check("#game_deals was deleted" in msg and "Pick another channel" in msg and "/feeds or here" in msg
          and "delete the feed" in msg, "the Log says why, and to move it or delete it: " + msg)
    check(len(alerts.sent) == 1, "one alert in the feed alerts channel: %r" % alerts.sent)
    alert = alerts.sent[0][0]
    check(alert.startswith("⛔ **Giveaways** turned off") and "#game\\_deals was deleted" in alert
          and "Pick another channel" in alert and "/feeds or the web panel" in alert
          and "delete the feed" in alert,
          "the alert says why (channel name escaped), and to move it or delete it: " + alert)
    check(alerts.sent[0][1].get("allowed_mentions") is not None, "the alert pings no one")

    print("the panel moved a feed to that channel since the last poll")
    stub, order, events, alerts = channel_cog([row(9, "Giveaways", 6)], db_rows=[row(9, "Giveaways", 5)])
    await FeedCog.on_guild_channel_delete(stub, deleted)
    check(order == ["db_read", "disable:9"] and cached(stub, "Giveaways")["enabled"] is False,
          "the database's channel counts, not the cache's: %s" % order)

    print("the database can't be read: the cached list is used")
    stub, order, events, alerts = channel_cog([row(9, "Giveaways", 5)], db_fails=True)
    await FeedCog.on_guild_channel_delete(stub, deleted)
    check("disable:9" in order and len(alerts.sent) == 1, "still turned off, with an alert: %s" % order)

    print("turning it off fails: nothing claims it's off")
    stub, order, events, alerts = channel_cog([row(9, "Giveaways", 5)], fail_disable=True)
    await FeedCog.on_guild_channel_delete(stub, deleted)
    check(cached(stub, "Giveaways")["enabled"] is True and not events.rows and not alerts.sent,
          "still on, no Log entry or alert (the next poll tries again)")

    print("channels of other servers, and DMs, change nothing")
    stub, order, events, alerts = channel_cog([row(9, "Giveaways", 5)])
    await FeedCog.on_guild_channel_delete(stub, types.SimpleNamespace(
        id=5, name="x", guild=types.SimpleNamespace(id=2)))
    await FeedCog.on_guild_channel_delete(stub, types.SimpleNamespace(id=5, name="dm", guild=None))
    check("disable:9" not in order and cached(stub, "Giveaways")["enabled"] is True and not alerts.sent,
          "a deleted channel only affects feeds of its own server: %s" % order)

    print("deleted while the bot was offline: the next poll with new entries turns it off")
    stub, order, events, alerts = channel_cog([row(9, "Giveaways", 5)])
    check(stub._channel_deleted(1, {"channel_id": 5}), "server loaded and available, channel gone: deleted")
    check(not stub._channel_deleted(1, {"channel_id": 88}),
          "a channel of another server isn't 'deleted' (that stays a refused delivery)")
    check(not stub._channel_deleted(1, {"channel_id": None}), "no channel ID: not 'deleted'")
    outage, *_ = channel_cog([], guilds={1: types.SimpleNamespace(id=1, unavailable=True)})
    check(not outage._channel_deleted(1, {"channel_id": 5}), "server unavailable (outage): not 'deleted'")
    unloaded, *_ = channel_cog([], guilds={})
    check(not unloaded._channel_deleted(1, {"channel_id": 5}), "server not loaded: not 'deleted'")

    async def run_poll(stub):
        async def none(*a):
            return None

        async def one_new_entry(url, consumers, session):
            return [(gid, cfg, [{"title": "Free game"}]) for gid, cfg, _ in consumers]

        stub._refresh_configs_from_db, stub._get_session, stub._poll_url = none, none, one_new_entry
        await FeedCog.poll_loop.coro(stub)

    await run_poll(stub)
    check(cached(stub, "Giveaways")["enabled"] is False
          and [r["kind"] for r in events.rows] == ["feed_auto_disabled"]
          and "(ID 5) was deleted" in events.rows[0]["message"]
          and "delete the feed" in events.rows[0]["message"],
          "turned off at the first poll, not after %d: %s" % (FAILURE_THRESHOLD, events.rows))
    check(len(alerts.sent) == 1 and "(ID 5) was deleted" in alerts.sent[0][0], "with an alert")
    await run_poll(stub)
    check(len(events.rows) == 1, "a feed that's off isn't polled again")

    stub, order, events, alerts = channel_cog([row(9, "Giveaways", 5), row(10, "Deals", 5)], monitor=None)
    await run_poll(stub)
    check(order.count("disable:9") == 1 and order.count("disable:10") == 1 and len(stub.owner.sent) == 1
          and "**Giveaways** and **Deals** were turned off" in stub.owner.sent[0][0],
          "two feeds of one channel deleted offline: one alert (here one DM), not two: %r" % stub.owner.sent)

    print("deleted while a poll was fetching the feed")
    stub, order, events, alerts = channel_cog([row(9, "Giveaways", 5)])

    async def none(*a):
        return None

    async def deleted_mid_fetch(url, consumers, session):
        await FeedCog.on_guild_channel_delete(stub, deleted)
        return [(gid, cfg, [{"title": "Free game"}]) for gid, cfg, _ in consumers]

    stub._refresh_configs_from_db, stub._get_session, stub._poll_url = none, none, deleted_mid_fetch
    await FeedCog.poll_loop.coro(stub)
    check(order.count("disable:9") == 1 and len(events.rows) == 1 and len(alerts.sent) == 1,
          "turned off once, one Log entry and one alert: %s, %d alerts" % (order, len(alerts.sent)))

    stub, order, events, alerts = channel_cog([row(9, "Giveaways", 5)],
                                      guilds={1: types.SimpleNamespace(id=1, unavailable=True)})
    await run_poll(stub)
    check(cached(stub, "Giveaways")["enabled"] is True
          and [r["kind"] for r in events.rows] == ["delivery_failed"]
          and "(1/%d)" % FAILURE_THRESHOLD in events.rows[0]["message"],
          "during an outage it's an ordinary failed delivery (1/%d), still on" % FAILURE_THRESHOLD)

    print("several feeds in the deleted channel: one alert names them all")
    stub, order, events, alerts = channel_cog([row(9, "Giveaways", 5), row(10, "Deals", 5), row(12, "Free", 5)])
    await FeedCog.on_guild_channel_delete(stub, deleted)
    check(sorted(o for o in order if o.startswith("disable")) == ["disable:10", "disable:12", "disable:9"]
          and [r["kind"] for r in events.rows] == ["feed_auto_disabled"] * 3,
          "each feed is turned off, with its own Log entry: %s" % order)
    check(len(alerts.sent) == 1 and alerts.sent[0][0].startswith("⛔ **Giveaways**, **Deals** and **Free** were turned off")
          and "#game\\_deals was deleted" in alerts.sent[0][0] and "Pick another channel for them" in alerts.sent[0][0],
          "one alert, not one per feed: %r" % [a[0] for a in alerts.sent])

    print("renamed in the panel since the last poll: the alert uses the current name")
    stub, order, events, alerts = channel_cog([row(9, "Old name", 5)], db_rows=[row(9, "New name", 5)])
    await FeedCog.on_guild_channel_delete(stub, deleted)
    check(events.rows[0]["feed_name"] == "New name" and alerts.sent[0][0].startswith("⛔ **New name**"),
          "the Log entry and alert name the feed as the database has it: %s" % events.rows[0]["feed_name"])
    check(cached(stub, "Old name")["enabled"] is False, "and the cached entry is off too, so this poll skips it")

    print("no feed alerts channel: the server owner gets a DM when a feed is turned off")
    stub, order, events, alerts = channel_cog([row(9, "Giveaways", 5)], monitor=None)
    await FeedCog.on_guild_channel_delete(stub, deleted)
    check(len(stub.owner.sent) == 1, "one DM to the owner: %r" % stub.owner.sent)
    dm, kw = stub.owner.sent[0]
    check(dm.startswith("⛔ **Giveaways** turned off") and "#game\\_deals was deleted" in dm
          and "Pick another channel" in dm, "the DM says what happened and what to do: " + dm)
    check("owner of **Test \\*server\\***" in dm and "Server Settings" in dm,
          "and why they get it (server name escaped), and how to get alerts in a channel instead")
    check(kw.get("allowed_mentions") is not None and not kw["allowed_mentions"].everyone
          and kw.get("suppress_embeds") is True, "it pings no one and unfurls nothing")

    cfg = {"id": 9, "name": "F", "channel_id": 6, "enabled": True}
    stub, order, events, alerts = channel_cog([row(9, "F", 6)], monitor=None)
    for _ in range(FAILURE_THRESHOLD):
        await FeedCog._record_delivery_failure(stub, 1, cfg, "nothing could be posted")
    check(len(stub.owner.sent) == 1 and "failed deliveries in a row" in stub.owner.sent[0][0],
          "turned off after failed deliveries: a DM too, but not for the warnings before it")

    stub, order, events, alerts = channel_cog([row(9, "Giveaways", 5)], monitor=None)
    await FeedCog._reset_delivery_failures(stub, 1, {"id": 9, "name": "Giveaways"})
    stub.stats = {1: {"Giveaways": {"delivery_failures": 2}}}
    await FeedCog._reset_delivery_failures(stub, 1, {"id": 9, "name": "Giveaways"})
    check(stub.owner.sent == [], "recoveries and warnings never DM the owner")

    closed = Owner(fail=True)
    stub, order, events, alerts = channel_cog([row(9, "Giveaways", 5)], monitor=None, owner=closed)
    rec = Records()
    log.addHandler(rec)
    try:
        await FeedCog.on_guild_channel_delete(stub, deleted)
    finally:
        log.removeHandler(rec)
    check("disable:9" in order and any("owner of guild 1" in r.getMessage() for r in rec.records
                                       if r.levelno == logging.WARNING),
          "DMs closed: still turned off, and a warning (no exception)")
    check(not any("42" in r.getMessage() for r in rec.records), "the log names the server, not the owner's ID")

    stub, order, events, alerts = channel_cog([row(9, "Giveaways", 5)], monitor=None)
    fetched = Owner()

    async def fetch_user(uid):
        return fetched if uid == 42 else None

    stub.bot.get_user, stub.bot.fetch_user = {}.get, fetch_user
    await FeedCog.on_guild_channel_delete(stub, deleted)
    check(len(fetched.sent) == 1, "an owner who isn't cached is fetched (no members intent)")

    print("the feed alerts channel itself is deleted")
    stub, order, events, alerts = channel_cog([row(9, "Giveaways", 5)], monitor=5)
    await FeedCog.on_guild_channel_delete(stub, deleted)
    check(order.index("clear_monitor:5") < order.index("disable:9"),
          "the setting is cleared first: %s" % order)
    check([(r["kind"], r["level"]) for r in events.rows] == [("settings_updated", "warning"),
                                                              ("feed_auto_disabled", "error")]
          and "#game_deals was deleted" in events.rows[0]["message"]
          and "Server Settings" in events.rows[0]["message"] and "DM" in events.rows[0]["message"],
          "the Log says the alerts channel is gone and what happens now: %s" % events.rows[0]["message"])
    check(len(stub.owner.sent) == 1 and stub.owner.sent[0][0].startswith("⛔ **Giveaways**"),
          "so the alert about the feed goes to the owner instead of nowhere")

    stub, order, events, alerts = channel_cog([], monitor=5)
    await FeedCog.on_guild_channel_delete(stub, deleted)
    check(order == ["clear_monitor:5", "db_read"] and [r["kind"] for r in events.rows] == ["settings_updated"]
          and stub.owner.sent == [], "with no feeds there: cleared and logged, no DM")

    print("the alerts channel was deleted while the bot was offline")
    stub, order, events, alerts = channel_cog([row(9, "Giveaways", 6)], monitor=99, channels={})
    sent = await FeedCog._notify_monitor(stub, 1, {"name": "Giveaways"}, "⛔", "turned off: x.",
                                         owner_fallback=True)
    check(sent and order == ["clear_monitor:99"] and [r["kind"] for r in events.rows] == ["settings_updated"]
          and "(ID 99) was deleted" in events.rows[0]["message"] and len(stub.owner.sent) == 1,
          "found at the next alert: cleared, logged, and the alert goes to the owner: %s" % order)
    stub, order, events, alerts = channel_cog([], monitor=99, channels={},
                                              guilds={1: types.SimpleNamespace(id=1, unavailable=True, owner_id=42,
                                                                               name="x")})
    await FeedCog._notify_monitor(stub, 1, {"name": "F"}, "⚠️", "y")
    check(order == [] and events.rows == [], "during an outage the setting is kept")

    print("monitor notices stay in the feed's own server")
    for label, monitor, chans in [
        ("no monitor channel set", None, {}),
        ("channel of another server", 88, {88: Channel(88, 2)}),
        ("channel the bot can't see", 99, {}),
    ]:
        events = Events()
        db = types.SimpleNamespace(events=events, feeds=Feeds([], monitor=monitor))
        stub = bind(types.SimpleNamespace(log=log, bot=types.SimpleNamespace(
            db=db, get_channel=chans.get, get_guild={}.get)))
        posted = await FeedCog._notify_monitor(stub, 1, {"name": "F"}, "!", "x")
        check(all(not c.sent for c in chans.values()) and posted is False, "nothing posted: " + label)
    rec = Records()
    log.addHandler(rec)
    try:
        locked = Channel(77, 1, fail=True)
        db = types.SimpleNamespace(feeds=Feeds([], monitor=77))
        stub = bind(types.SimpleNamespace(log=log, bot=types.SimpleNamespace(db=db, get_channel={77: locked}.get)))
        await FeedCog._notify_monitor(stub, 1, {"name": "F"}, "!", "x")
        slow = Channel(77, 1, fail="network")
        stub = bind(types.SimpleNamespace(log=log, bot=types.SimpleNamespace(db=db, get_channel={77: slow}.get)))
        await FeedCog._notify_monitor(stub, 1, {"name": "F"}, "!", "x")
        broken = types.SimpleNamespace(get_monitor_channel=None)

        async def boom(gid):
            raise RuntimeError("pool closed")

        broken.get_monitor_channel = boom
        stub = bind(types.SimpleNamespace(log=log, bot=types.SimpleNamespace(db=types.SimpleNamespace(feeds=broken))))
        await FeedCog._notify_monitor(stub, 1, {"name": "F"}, "!", "x")
    finally:
        log.removeHandler(rec)
    check(len([r for r in rec.records if r.levelno == logging.WARNING]) == 3,
          "a locked channel, a network timeout or a database error is a warning, never an exception")
    alerts = Channel(77, 1)
    db = types.SimpleNamespace(feeds=Feeds([], monitor=77))
    stub = bind(types.SimpleNamespace(log=log, bot=types.SimpleNamespace(db=db, get_channel={77: alerts}.get)))
    await FeedCog._notify_monitor(stub, 1, {"name": "*Bold* @everyone"}, "!", "y" * 3000)
    check(len(alerts.sent[0][0]) <= 2000 and "\\*Bold\\*" in alerts.sent[0][0],
          "the feed name is escaped and the notice fits one message")

    print("posting errors")
    events = Events()
    db = types.SimpleNamespace(events=events)

    async def _sess():
        return None

    async def _hook_boom(channel, name):
        raise discord.HTTPException(types.SimpleNamespace(status=403, reason="Forbidden"),
                                    "Missing Permissions")

    stub = types.SimpleNamespace(log=log, bot=types.SimpleNamespace(db=db),
                                 _get_session=_sess, get_or_create_webhook=_hook_boom,
                                 _entry_label=FeedCog._entry_label)
    entry = {"title": "Big News", "url": "https://example.com/a", "entry_link": "https://example.com/a",
             "guid": "g1", "description": "d", "is_update": False}
    p, u = await FeedCog._post_cv2(stub, 1, {"id": 3, "name": "N", "cv2": True}, types.SimpleNamespace(id=42), [entry])
    check((p, u) == (0, 0), "nothing posted")
    check([r["kind"] for r in events.rows] == ["post_failed"], "post_failed recorded")
    check('"Big News"' in events.rows[0]["message"] and "Missing Permissions" in events.rows[0]["message"]
          and events.rows[0]["level"] == "error", "names the entry and the error: %s" % events.rows[0]["message"])

    published = []

    class Msg:
        id = 77

        async def publish(self):
            published.append(self.id)

    class Hook:
        async def send(self, **kw):
            return Msg()

    async def _hook_ok(channel, name):
        return Hook()

    async def _video(*a, **kw):
        return None

    events = Events()
    posted = []

    async def mark(*a, **kw):
        posted.append(a[1])

    import core.feeds_rss as rss
    orig_mark, rss.mark_entry_posted = rss.mark_entry_posted, mark
    try:
        stub = types.SimpleNamespace(log=log,
                                     bot=types.SimpleNamespace(db=types.SimpleNamespace(events=events)),
                                     _get_session=_sess, get_or_create_webhook=_hook_ok,
                                     _post_video_followup=_video, _entry_label=FeedCog._entry_label)
        p, _ = await FeedCog._post_cv2(stub, 1, {"id": 3, "name": "N", "cv2": True, "crosspost": True},
                                       types.SimpleNamespace(id=42), [dict(entry)])
    finally:
        rss.mark_entry_posted = orig_mark
    check(p == 1 and posted == ["g1"], "the card is posted")
    check(published == [] and events.rows == [],
          "crosspost was removed: a leftover crosspost flag publishes nothing and logs nothing")

    print("admin changes via /feeds")
    secret = "https://discord.com/api/webhooks/1/SECRETTOKEN"
    old = {"name": "A", "feed_url": "https://a", "channel_id": 1, "webhook_url": secret,
           "avatar_url": None,
           "embed_template": {"cv2": True, "categories": ["Anime"], "color": 0x3498DB}}
    upd = {"name": "B", "feed_url": "https://b", "channel_id": 2, "webhook_url": secret + "2",
           "avatar_url": "https://img",
           "embed_template": {"cv2": True, "color": 0xFF0000}}
    names = {1: "channel 1", 2: "#feed-test"}
    ch = feed_events.describe_feed_changes(old, upd, lambda cid: names[cid])
    check(ch == ['renamed "A" → "B"', "URL → https://b", "channel → #feed-test (was channel 1)",
                 "avatar changed",
                 "categories Anime → all", "colour → #FF0000"], "every change described: %s" % ch)
    check(not any("SECRET" in c or "webhook" in c for c in ch),
          "a webhook URL in the update is never described or shown")
    rebuilt = {"name": "A", "feed_url": "https://a",
               "embed_template": {"cv2": True, "categories": ["Anime"], "color": 0x3498DB,
                                  "title": "{title}", "footer": {"text": "A"}}}
    check(feed_events.describe_feed_changes(old, rebuilt) == [],
          "the Edit modal rebuilding the template with the same values is no change")
    videos_off = {"embed_template": dict(old["embed_template"], video_followups=False)}
    check(feed_events.describe_feed_changes(old, videos_off) == ["video follow-ups off"], "Videos turned off")
    check(feed_events.describe_feed_changes(videos_off, {"embed_template": old["embed_template"]})
          == ["video follow-ups on"], "Videos turned on again")
    check(feed_events.describe_feed_changes(videos_off, {"embed_template": dict(videos_off["embed_template"])}) == [],
          "Videos left off is no change")
    filter_off = {"embed_template": dict(old["embed_template"], adult_filter=False)}
    check(feed_events.describe_feed_changes(old, filter_off) == ["adult filter off"], "adult filter turned off")
    check(feed_events.describe_feed_changes(dict(old, **filter_off), {"embed_template": old["embed_template"]})
          == ["adult filter on"], "adult filter turned on again")

    class Feed(types.SimpleNamespace):
        pass

    feed = Feed(id=4, name="ANN", feed_url="https://ann", channel_id=1, webhook_url=None,
                username=None, avatar_url=None, color=None, max_items=3, crosspost=False,
                embed_template={"cv2": True}, enabled=True)

    class FeedsRepo:
        async def get_feed_by_name(self, guild_id, name):
            return feed

        async def update_feed(self, feed_id, **updates):
            for k, v in updates.items():
                setattr(feed, k, v)
            return True

        async def get_guild_feeds(self, guild_id, enabled_only=True):
            # Like the real repository: disabled feeds only on request.
            return [f for f in [feed] if f.enabled or not enabled_only]

        async def create_feed(self, guild_id, data, max_feeds=None):
            self.created = data
            return Feed(id=11, name=data["name"], feed_url=data["feed_url"], channel_id=data["channel_id"],
                        webhook_url=None, username=None, avatar_url=None, color=data.get("color"), max_items=3,
                        crosspost=False, embed_template=data["embed_template"], enabled=True)

        async def delete_feed_by_name(self, guild_id, name):
            return True

    events = Events()
    bot = types.SimpleNamespace(db=types.SimpleNamespace(events=events, feeds=FeedsRepo()),
                                get_channel=lambda cid: types.SimpleNamespace(name="feed-test") if cid == 2 else None)
    stub = types.SimpleNamespace(log=log, bot=bot, _feeds_cache={1: [{"name": "ANN", "feed_url": "https://ann"}]},
                                 stats={})
    for meth in ("_feed_to_dict", "_record_feed_change", "_channel_label"):
        setattr(stub, meth, types.MethodType(getattr(FeedCog, meth), stub))
    admin = types.SimpleNamespace(id=557, display_name="yamisage", name="yami")

    await FeedCog.update_feed(stub, 1, "ANN", {"enabled": False}, actor=admin)
    r = events.rows[-1]
    check(r["kind"] == "feed_disabled" and r["source"] == "discord" and r["actor_id"] == 557
          and r["actor_name"] == "yamisage" and r["feed_id"] == 4, "disable recorded with who did it")
    listed = await FeedCog.get_guild_feeds(stub, 1)
    check([f["name"] for f in listed] == ["ANN"] and listed[0]["enabled"] is False,
          "a disabled feed stays in the /feeds list, marked disabled (so it can be enabled again)")
    n = len(events.rows)
    await FeedCog.update_feed(stub, 1, "ANN", {"enabled": False}, actor=admin)
    check(len(events.rows) == n, "no entry when nothing changes")
    await FeedCog.update_feed(stub, 1, "ANN", {"embed_template": {"cv2": True, "categories": ["Anime"]}}, actor=admin)
    check(events.rows[-1]["message"] == "Changed categories all → Anime.", "category change described")
    await FeedCog.update_feed(stub, 1, "ANN", {"channel_id": 2}, actor=admin)
    check(events.rows[-1]["message"] == "Changed channel → #feed-test (was channel 1).",
          "channel change uses the channel name: %s" % events.rows[-1]["message"])
    print("one colour, kept in sync")
    await FeedCog.update_feed(stub, 1, "ANN", {"embed_template": {"cv2": True, "categories": ["Anime"],
                                                                   "color": 0xD61921}}, actor=admin)
    check(feed.color == 0xD61921, "the Edit modal's colour also goes to the color column (CV2 cards)")
    check(events.rows[-1]["message"] == "Changed colour → #D61921.", "colour change logged once")
    await FeedCog.update_feed(stub, 1, "ANN", {"embed_template": {"cv2": True, "categories": ["Anime"],
                                                                   "color": 0xD61921, "video_followups": False}},
                              actor=admin)
    check(events.rows[-1]["message"] == "Changed video follow-ups off." and events.rows[-1]["actor_id"] == 557,
          "Videos setting change logged with who did it: %s" % events.rows[-1]["message"])
    legacy = Feed(id=5, name="L", feed_url="u", channel_id=1, webhook_url=None, username=None, avatar_url=None,
                  color=None, max_items=3, crosspost=False, embed_template={"color": 0x123456}, enabled=True)
    check(FeedCog._feed_to_dict(stub, legacy)["color"] == 0x123456,
          "a feed with only a template colour uses it (older /feeds writes)")
    from core.feeds_dashboard import _feed_color
    check(_feed_color({"color": None, "embed_template": {"color": 0x123456}}) == 0x123456
          and _feed_color({"color": 0xABCDEF, "embed_template": {"color": 0x123456}}) == 0xABCDEF
          and _feed_color({}) == 0x3498DB, "/feeds shows the column colour, else the template's, else blue")

    await FeedCog.add_feed(stub, 1, {"name": "New", "feed_url": "https://new", "channel_id": 2,
                                     "embed_template": {"categories": ["News"], "color": 0x00FF00}}, actor=admin)
    check(bot.db.feeds.created["color"] == 0x00FF00, "a new feed's template colour is stored in the column too")
    r = events.rows[-1]
    check(r["kind"] == "feed_added" and r["feed_id"] == 11 and "#feed-test" in r["message"]
          and "https://new" in r["message"] and "News" in r["message"], "add recorded: %s" % r["message"])
    await FeedCog.add_feed(stub, 1, {"name": "Open", "feed_url": "https://open", "channel_id": 2,
                                     "embed_template": {"categories": ["News"], "adult_filter": False}}, actor=admin)
    check(events.rows[-1]["message"].endswith("(only categories: News; adult filter off)"),
          "an add with the adult filter off says so: %s" % events.rows[-1]["message"])
    await FeedCog.remove_feed(stub, 1, "ANN", actor=admin)
    r = events.rows[-1]
    check(r["kind"] == "feed_deleted" and r["feed_name"] == "ANN" and r["feed_id"] is None
          and "https://ann" in r["message"] and r["actor_name"] == "yamisage", "delete recorded with the name only")

    print("an outage spanning a restart")
    restarted = types.SimpleNamespace(
        log=log, _feeds_cache={}, stats={},
        bot=types.SimpleNamespace(guilds=[types.SimpleNamespace(id=1)], db=types.SimpleNamespace(
            feeds=types.SimpleNamespace(get_guild_feeds=lambda gid, **kw: _feeds_of(gid)))))
    restarted._feed_to_dict = types.MethodType(FeedCog._feed_to_dict, restarted)

    async def _feeds_of(gid):
        return [Feed(id=4, name="ANN", feed_url="https://ann", channel_id=1, webhook_url=None, username=None,
                     avatar_url=None, color=None, max_items=3, crosspost=False, embed_template={},
                     enabled=True, failure_count=5)]

    await FeedCog._load_all_configs(restarted)
    check(restarted.stats[1]["ANN"]["failures"] == 5,
          "fetch failures continue from the database after a restart")

    print("webhooks the bot creates")
    events = Events()

    class CachedHook:
        _state = None

        def __init__(self, gone=False, error=None):
            self.gone, self.error = gone, error

        async def fetch(self):
            if self.gone:
                raise discord.NotFound(types.SimpleNamespace(status=404, reason="Not Found"), "Unknown Webhook")
            if self.error:
                raise self.error

    made = []  # webhooks create_webhook made

    async def create_webhook(name, reason):
        made.append(CachedHook())
        return made[-1]

    async def _noop(*a):
        return None

    channel = types.SimpleNamespace(id=2, name="feed-test", guild=types.SimpleNamespace(id=1),
                                    create_webhook=create_webhook)
    stub = types.SimpleNamespace(log=log, bot=types.SimpleNamespace(db=types.SimpleNamespace(events=events)),
                                 _webhook_cache={}, _webhook_denied=set(),
                                 _save_webhook=_noop, _delete_webhook_cache=_noop)
    await FeedCog.get_or_create_webhook(stub, channel, "ANN")
    check([r["kind"] for r in events.rows] == ["webhook_created"]
          and "Created a webhook in #feed-test" in events.rows[0]["message"], "new webhook recorded")
    await FeedCog.get_or_create_webhook(stub, channel, "ANN")
    check(len(events.rows) == 1, "reusing the webhook records nothing")
    stub._webhook_cache[2] = CachedHook(gone=True)
    await FeedCog.get_or_create_webhook(stub, channel, "ANN")
    check("was deleted" in events.rows[-1]["message"], "a deleted webhook being replaced is recorded")
    for error, what in ((discord.DiscordServerError(types.SimpleNamespace(status=503, reason="x"), "down"),
                         "a Discord 5xx"),
                        (aiohttp.ClientConnectionError("reset"), "a network error"),
                        (asyncio.TimeoutError(), "a timeout")):
        kept = CachedHook(error=error)
        stub._webhook_cache[2] = kept
        before, rows = len(made), len(events.rows)
        got = await FeedCog.get_or_create_webhook(stub, channel, "ANN")
        check(got is kept and len(made) == before and stub._webhook_cache[2] is kept and len(events.rows) == rows,
              f"{what} while checking it: the cached webhook is used, no new one left in the channel")
    refused = CachedHook(error=discord.HTTPException(types.SimpleNamespace(status=401, reason="x"),
                                                     "Invalid Webhook Token"))
    stub._webhook_cache[2] = refused
    before = len(made)
    got = await FeedCog.get_or_create_webhook(stub, channel, "ANN")
    check(got is made[-1] and len(made) == before + 1 and stub._webhook_cache[2] is got,
          "a webhook Discord refuses (401) is replaced")
    check(all(r["source"] == "bot" and r["actor_id"] is None for r in events.rows),
          "webhooks the bot makes while posting have no actor")
    admin = types.SimpleNamespace(id=7, display_name="Admin")
    preview_channel = types.SimpleNamespace(id=3, name="news", guild=types.SimpleNamespace(id=1),
                                            create_webhook=create_webhook)
    await FeedCog.get_or_create_webhook(stub, preview_channel, "ANN", actor=admin)
    check(events.rows[-1]["kind"] == "webhook_created" and events.rows[-1]["source"] == "discord"
          and events.rows[-1]["actor_id"] == 7 and events.rows[-1]["actor_name"] == "Admin",
          "a webhook made for an admin's /feeds preview names the admin")

    print("recording never raises")
    rec = Records()
    feed_events.log.addHandler(rec)
    feed_events.log.propagate = False
    missing = asyncpg.exceptions.UndefinedTableError("relation \"bot_events\" does not exist")
    db = types.SimpleNamespace(events=Events(fail=missing))
    await feed_events.record(db, 1, "error", "post_failed", "x", {"id": 1, "name": "F"})
    await feed_events.record(db, 1, "error", "post_failed", "y", {"id": 1, "name": "F"})
    check(db.events.calls == 1, "missing table: tried once, then stops trying")
    check(sum("002_bot_events.sql" in r.getMessage() for r in rec.records) == 1,
          "one warning pointing at the migration")
    feed_events._table_missing = False

    fk = asyncpg.exceptions.ForeignKeyViolationError("feed gone")
    db = types.SimpleNamespace(events=Events(fail=[fk, None]))
    await feed_events.record(db, 1, "error", "feed_deleted", "gone", {"id": 9, "name": "F"})
    check(db.events.calls == 2 and db.events.rows[0]["feed_id"] is None
          and db.events.rows[0]["feed_name"] == "F", "feed deleted meanwhile: kept with its name only")

    db = types.SimpleNamespace(events=Events(fail=RuntimeError("pool closed")))
    await feed_events.record(db, 1, "error", "post_failed", "z")
    check(True, "other errors are logged, not raised")
    await feed_events.record(None, 1, "error", "post_failed", "z")
    check(True, "no database: no-op")

    db = types.SimpleNamespace(events=Events())
    await feed_events.record(db, 1, "warning", "k", "m" * 900)
    check(len(db.events.rows[0]["message"]) == 500 and db.events.rows[0]["message"].endswith("…"),
          "long messages are cut to 500 characters")

    check(feed_events.short_error(ValueError("bad\nsecond line")) == "ValueError: bad", "short_error: first line")
    check(feed_events.short_error(TimeoutError()) == "TimeoutError", "short_error: no message")
    check(FeedCog._entry_label({"entry_link": "https://x"}) == "https://x", "entry label falls back to the link")
    check(len(FeedCog._entry_label({"title": "t" * 300})) == 120, "entry label is cut to 120")

    print("a user's DM answer marks the feedback unread")
    from cogs.feedback import FeedbackCog
    calls = []

    class FeedbackRepo:
        async def get_thread_for_dm(self, uid):
            return {"id": 12, "guild_id": 1, "via": "reply"} if uid == 7 else None

        async def add_message(self, **kw):
            calls.append(("add", kw["feedback_id"], kw["direction"], kw["content"]))

        async def mark_unread(self, fid):
            calls.append(("unread", fid))

    cog = FeedbackCog.__new__(FeedbackCog)
    cog.bot = types.SimpleNamespace(db=types.SimpleNamespace(is_connected=True, feedback=FeedbackRepo()))

    def dm(uid, text):
        return types.SimpleNamespace(guild=None, content=text, attachments=[],
                                     author=types.SimpleNamespace(id=uid, bot=False))

    await cog.on_message(dm(7, "still broken"))
    check(calls == [("add", 12, "in", "still broken"), ("unread", 12)],
          "stored in the thread, then the feedback is unread again: %s" % calls)
    calls.clear()
    await cog.on_message(dm(8, "hello?"))
    check(calls == [], "a DM from someone without feedback changes nothing")

    print(f"\nALL PASSED ({ok_count} checks)")


asyncio.run(main())
