"""The bot owner's join/leave alert, without Discord: one message in
OWNER_ALERT_CHANNEL_ID (a text channel in OWNER_GUILD_ID, never one in
another server) when the bot joins or leaves a server, with the server's
name (no formatting), ID and members and the new server count; no mentions,
and any problem is a warning, never an error. Unset, nothing is sent.
Leaving OWNER_GUILD_ID itself (the alerts channel goes with it): told by DM.

Run: python tests/test_owner_alerts.py /path/to/Tausendsassa
"""
import asyncio
import logging
import os
import sys
import tempfile
import types
from pathlib import Path

REPO = Path(sys.argv[1]).resolve()
sys.path.insert(0, str(REPO))
# bot.py opens logs/tausendsassa.log in the working directory on import.
os.chdir(tempfile.mkdtemp())
os.makedirs("logs")
os.environ["BOT_OWNER_ID"] = "42"

import discord  # noqa: E402

import bot  # noqa: E402
from cogs import owner  # noqa: E402
from core.feeds_dashboard import GREEN, RED  # noqa: E402

OWNER_GUILD = 9001
ALERTS = 555
ok_count = 0


def check(cond, msg):
    global ok_count
    if not cond:
        raise AssertionError(msg)
    ok_count += 1
    print("  ok -", msg)


class Channel(discord.TextChannel):
    """A text channel that records what's sent, or raises `fail`."""

    def __init__(self, cid, guild_id, fail=None):
        self.id, self.name = cid, "owner-alerts"
        self.guild = types.SimpleNamespace(id=guild_id)
        self.sent, self.fail = [], fail

    async def send(self, content=None, **kw):
        if self.fail:
            raise self.fail
        self.sent.append(kw)


class VoiceChannel:
    """Not a text channel (voice channels have a chat, but alerts don't go there)."""

    def __init__(self, cid, guild_id):
        self.id, self.name, self.guild, self.sent = cid, "voice", types.SimpleNamespace(id=guild_id), []

    async def send(self, content=None, **kw):
        self.sent.append(kw)


def server(gid, name, members):
    return types.SimpleNamespace(id=gid, name=name, member_count=members)


def fake_bot(guilds, *channels):
    by_id = {c.id: c for c in channels}
    return types.SimpleNamespace(guilds=list(guilds), get_channel=lambda cid: by_id.get(cid))


class Captured(logging.Handler):
    def __init__(self):
        super().__init__(logging.DEBUG)
        self.records = []

    def emit(self, record):
        self.records.append(record)

    def take(self, level=logging.WARNING):
        found = [r.getMessage() for r in self.records if r.levelno >= level]
        self.records.clear()
        return found


logs = Captured()
for name in ("tausendsassa.owner", "tausendsassa.config"):
    logging.getLogger(name).addHandler(logs)


def settings(alerts=ALERTS, owner_guild=OWNER_GUILD):
    os.environ["OWNER_ALERT_CHANNEL_ID"] = str(alerts or "")
    os.environ["OWNER_GUILD_ID"] = str(owner_guild or "")


def texts(view):
    return " ".join(i.content for i in view.walk_children() if isinstance(i, discord.ui.TextDisplay))


def colour(view):
    return next(i.accent_colour.value for i in view.walk_children() if isinstance(i, discord.ui.Container))


async def main():
    print("loaded with the owner command, listening for joins and leaves")
    for guild_setting in (str(OWNER_GUILD), ""):
        os.environ["OWNER_GUILD_ID"] = guild_setting
        b = bot.Tausendsassa()
        await owner.setup(b)
        await owner.setup(b)
        cog = b.get_cog("OwnerAlerts")
        for event in ("on_guild_join", "on_guild_remove", "on_ready"):
            mine = [f for f in b.extra_events.get(event, []) if getattr(f, "__self__", None) is cog]
            check(cog is not None and len(mine) == 1,
                  f"OWNER_GUILD_ID {'set' if guild_setting else 'unset'}: {event} heard once (loaded twice)")

    print("joined and left")
    settings()
    small = server(5, "Small *club* @everyone", 12)
    alerts = Channel(ALERTS, OWNER_GUILD)
    others = [server(1, "Owner's server", 3), server(2, "Big", 5000)]
    cog = owner.OwnerAlerts(fake_bot(others + [small], alerts))
    await cog.on_guild_join(small)
    check(len(alerts.sent) == 1, "one message on a join")
    kw = alerts.sent[-1]
    text = texts(kw["view"])
    print("    " + text.replace("\n", "\n    "))
    check(text.startswith("📥 Joined **") and "ID 5 · 12 members · now in 3 servers" in text,
          "joined: the server, its ID and members, and the new count")
    check(r"Small \*club\* @everyone" in text, "the server's name can't add formatting")
    am = kw.get("allowed_mentions")
    check(am is not None and not (am.everyone or am.users or am.roles or am.replied_user),
          "AllowedMentions.none(): a name with @everyone pings nobody")
    check(colour(kw["view"]) == GREEN, "green for a join")
    check(not logs.take(), "no warning")

    cog.bot.guilds.remove(small)
    await cog.on_guild_remove(small)
    kw = alerts.sent[-1]
    text = texts(kw["view"])
    print("    " + text.replace("\n", "\n    "))
    check(len(alerts.sent) == 2 and text.startswith("📤 Left **") and "now in 2 servers" in text,
          "left: one more message, the count without it")
    check(colour(kw["view"]) == RED and kw["allowed_mentions"].everyone is False, "red for a leave, no mentions")

    one = owner.OwnerAlerts(fake_bot([server(1, "x", 1)], alerts))
    await one.on_guild_join(server(7, None, None))
    check(texts(alerts.sent[-1]["view"]) == "📥 Joined a server\nID 7 · now in 1 server",
          "no name or member count: still sent, without them")

    print("the setting unset or unusable: nothing sent")
    for value, why, warned in (("", "unset", None), ("owner-alerts", "not a number", "isn't a channel ID")):
        os.environ["OWNER_ALERT_CHANNEL_ID"] = value
        before = len(alerts.sent)
        await cog.on_guild_join(small)
        await cog.on_ready()
        found = logs.take()
        check(len(alerts.sent) == before and (not found if warned is None else any(warned in m for m in found)),
              f"OWNER_ALERT_CHANNEL_ID {why}: nothing sent, " + ("no warning" if warned is None else "a warning"))

    async def refused(bot_, why, expect):
        before = [len(c.sent) for c in channels]
        await owner.OwnerAlerts(bot_).on_guild_join(small)
        await owner.OwnerAlerts(bot_).on_guild_remove(small)
        found = logs.take()
        check([len(c.sent) for c in channels] == before and len(found) == 2
              and all("Owner alert not sent" in m and expect in m for m in found),
              f"{why}: refused, nothing sent, a warning each time ({found[0]!r})")

    elsewhere = Channel(ALERTS, 777)
    voice = VoiceChannel(ALERTS, OWNER_GUILD)
    channels = [alerts, elsewhere, voice]
    settings()
    await refused(fake_bot([small], elsewhere), "a channel in another server", "refused: it's in another server")
    await refused(fake_bot([small], voice), "a voice channel in the owner's server", "isn't a text channel")
    await refused(fake_bot([small]), "a channel the bot can't see", "can't see a channel")
    settings(owner_guild=None)
    await refused(fake_bot([small], alerts), "OWNER_GUILD_ID unset", "needs OWNER_GUILD_ID")
    settings()

    print("leaving the owner's own server: the alert comes by DM")
    dms = []

    class Owner:
        def __init__(self, fail=None):
            self.fail = fail

        async def send(self, content=None, **kw):
            if self.fail:
                raise self.fail
            dms.append(kw)

    home = server(OWNER_GUILD, "Owner's server", 3)
    gone = fake_bot([server(2, "Big", 5000)])  # the alerts channel left with the server
    gone.get_user = lambda uid: Owner() if uid == 42 else None
    await owner.OwnerAlerts(gone).on_guild_remove(home)
    found = logs.take()
    text = texts(dms[-1]["view"]) if dms else ""
    print("    " + text.replace("\n", "\n    "))
    check(len(dms) == 1 and text.startswith("📤 Left **Owner") and "now in 1 server" in text
          and "By DM: the alerts channel was in that server" in text and colour(dms[-1]["view"]) == RED,
          "the owner (BOT_OWNER_ID) gets the leave by DM, with why")
    check(dms[-1]["allowed_mentions"].everyone is False, "no mentions in the DM either")
    check(len(found) == 1 and "told by DM" in found[0], "and the log says so")

    async def fetch_user(uid):
        return Owner()
    uncached = fake_bot([])
    uncached.get_user, uncached.fetch_user = (lambda uid: None), fetch_user
    await owner.OwnerAlerts(uncached).on_guild_remove(home)
    logs.take()
    check(len(dms) == 2, "the owner isn't cached: fetched, then told")

    await owner.OwnerAlerts(gone).on_guild_join(home)
    await owner.OwnerAlerts(gone).on_guild_remove(small)
    found = logs.take()
    check(len(dms) == 2 and len(found) == 2 and all("Owner alert not sent" in m for m in found),
          "joining it, or leaving another server while the channel is unusable: no DM, a warning")

    closed = fake_bot([])
    closed.get_user = lambda uid: Owner(fail=RuntimeError("Cannot send messages to this user"))
    os.environ["BOT_OWNER_ID"] = ""
    try:
        await owner.OwnerAlerts(gone).on_guild_remove(home)
        unset = logs.take()
    finally:
        os.environ["BOT_OWNER_ID"] = "42"
    await owner.OwnerAlerts(closed).on_guild_remove(home)
    blocked = logs.take()
    check(len(dms) == 2 and len(unset) == 1 and "BOT_OWNER_ID isn't set" in unset[0]
          and len(blocked) == 1 and "Cannot send messages" in blocked[0],
          "BOT_OWNER_ID unset, or the owner's DMs closed: a warning, no exception")

    print("a failed send is a warning, never an error")
    for error in (discord.Forbidden(types.SimpleNamespace(status=403, reason="Forbidden"),
                                    {"code": 50013, "message": "Missing Permissions"}),
                  RuntimeError("connection reset")):
        broken = Channel(ALERTS, OWNER_GUILD, fail=error)
        await owner.OwnerAlerts(fake_bot([small], broken)).on_guild_remove(small)
        found = logs.take()
        check(len(found) == 1 and "Owner alert not sent (left server 5)" in found[0] and str(error) in found[0],
              f"{type(error).__name__}: no exception, one warning ({found[0]!r})")
    await owner.alert_owner(fake_bot([], alerts), object(), joined=True)
    check(len(logs.take()) == 1, "even a server object without an ID: a warning, not an error")

    print("at startup: whether the setting works, once")
    ready = owner.OwnerAlerts(fake_bot([small], alerts))
    await ready.on_ready()
    found = [r.getMessage() for r in logs.records]
    logs.take()
    check(found == ["✅ The bot owner is told in #owner-alerts when the bot joins or leaves a server"], repr(found))
    await ready.on_ready()
    check(not logs.records, "not again after a reconnect")
    await owner.OwnerAlerts(fake_bot([small], elsewhere)).on_ready()
    found = logs.take()
    check(len(found) == 1 and "in another server" in found[0], "a refused channel: a warning at startup")

    print("through discord.py's gateway handling (GUILD_CREATE / GUILD_DELETE)")
    b = bot.Tausendsassa()
    await b._async_setup_hook()  # the event loop, as login does
    await owner.setup(b)
    b.get_channel = lambda cid: alerts if cid == ALERTS else None
    alerts.sent.clear()
    state = b._connection
    for gid, name, members in ((OWNER_GUILD, "Owner's server", 3), (6, "Other", 40)):
        state.parse_guild_create({"id": str(gid), "name": name, "member_count": members})
        await asyncio.sleep(0.05)
    check([texts(k["view"]) for k in alerts.sent] == [
        "📥 Joined **Owner's server**\nID 9001 · 3 members · now in 1 server",
        "📥 Joined **Other**\nID 6 · 40 members · now in 2 servers"],
        "a join counts the new server (it's in bot.guilds when the event comes)")
    state.parse_guild_delete({"id": "6", "unavailable": True})
    await asyncio.sleep(0.05)
    check(len(alerts.sent) == 2, "a server Discord can't reach (outage): no alert, the bot is still in it")
    state.parse_guild_create({"id": "6", "name": "Other", "member_count": 40, "unavailable": False})
    await asyncio.sleep(0.05)
    check(len(alerts.sent) == 2, "the same server reachable again: no alert either")
    state.parse_guild_delete({"id": "6"})
    await asyncio.sleep(0.05)
    check(texts(alerts.sent[-1]["view"]) == "📤 Left **Other**\nID 6 · 40 members · now in 1 server",
          "a leave counts without it (removed from bot.guilds first)")
    check(not logs.take(), "no warnings")

    print(f"\nALL PASSED ({ok_count} checks)")


asyncio.run(main())
