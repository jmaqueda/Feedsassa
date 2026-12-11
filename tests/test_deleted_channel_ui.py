"""A feed whose channel was deleted, in /feeds: its Enable button refuses until
the feed has another channel, without Discord or a database. (The panel's side
is in test_panel_feeds.py.)

Run: python tests/test_deleted_channel_ui.py /path/to/Tausendsassa
"""
import asyncio
import sys
import types
from pathlib import Path

REPO = Path(sys.argv[1]).resolve()
sys.path.insert(0, str(REPO))

import discord

from cogs.feeds import FeedCog
from core import feeds_dashboard as fd

ok_count = 0


def check(cond, msg):
    global ok_count
    if not cond:
        raise AssertionError(msg)
    ok_count += 1
    print("  ok -", msg)


def feed(channel_id=5, enabled=False):
    return {"id": 9, "name": "News", "feed_url": "https://news.example.com/feed.xml", "channel_id": channel_id,
            "avatar_url": None, "color": 0x123456, "max_items": 3, "embed_template": {"cv2": True},
            "enabled": enabled, "cv2": True}


def make_cog(fresh, channels=None, unavailable=False, db_fails=False):
    """A FeedCog (not started): `fresh` is the feed as the database has it,
    `channels` the channels the bot can see, server 1 loaded."""
    cog = FeedCog.__new__(FeedCog)
    servers = {1: types.SimpleNamespace(id=1, unavailable=unavailable)}
    cog.bot = types.SimpleNamespace(get_channel=(channels or {}).get, get_guild=servers.get, db=None)
    cog.updates = []

    async def get_feed_fresh(guild_id, name):
        if db_fails:
            raise RuntimeError("pool closed")
        return fresh

    async def update_feed(guild_id, name, changes, actor=None):
        cog.updates.append(changes)
        return True

    async def get_guild_feeds(guild_id):
        on = bool(cog.updates and cog.updates[-1].get("enabled"))
        return [dict(fresh or feed(), enabled=on)]

    cog.get_feed_fresh, cog.update_feed, cog.get_guild_feeds = get_feed_fresh, update_feed, get_guild_feeds
    return cog


class Response:
    def __init__(self):
        self.sent, self.edited = [], []

    async def send_message(self, content=None, view=None, **kw):
        self.sent.append((view, kw))

    async def edit_message(self, view=None, **kw):
        self.edited.append(view)


def interaction(channels=None):
    user = types.SimpleNamespace(id=7, display_name="Admin",
                                 guild_permissions=types.SimpleNamespace(administrator=True))
    guild = types.SimpleNamespace(id=1, get_channel=(channels or {}).get)
    return types.SimpleNamespace(user=user, guild=guild, response=Response())


def texts(view):
    return " ".join(i.content for i in view.walk_children() if isinstance(i, discord.ui.TextDisplay))


async def main():
    print("/feeds Enable: refused while the feed's channel is deleted")
    here = types.SimpleNamespace(id=6, name="news", mention="<#6>", guild=types.SimpleNamespace(id=1))

    cog = make_cog(feed(5))
    it = interaction()
    await fd._ToggleButton(cog, feed(5)).callback(it)
    check(cog.updates == [] and not it.response.edited, "the feed stays off")
    view, kw = it.response.sent[-1]
    check("stays off: its channel was deleted" in texts(view) and "📢 Channel" in texts(view) and kw.get("ephemeral"),
          "says why and what to do, privately: " + texts(view))

    cog = make_cog(feed(6), channels={6: here})
    it = interaction({6: here})
    await fd._ToggleButton(cog, feed(5)).callback(it)
    check(cog.updates == [{"enabled": True}] and it.response.edited,
          "moved to another channel since (in the panel): the database's copy counts, it's enabled")
    it.response.edited[-1].to_components()  # the refreshed page still renders

    print("/feeds names a deleted channel as such")
    gone = texts(fd.FeedDetailLayout(make_cog(feed(5)), interaction().guild, feed(5)))
    check("⚠️ deleted channel (ID 5)" in gone, "instead of Discord's '#unknown': " + gone)
    there = texts(fd.FeedDetailLayout(make_cog(feed(6)), interaction({6: here}).guild, feed(6)))
    check("<#6>" in there and "deleted" not in there, "a channel it has is a normal #channel link")

    cog = make_cog(feed(5), unavailable=True)
    it = interaction()
    await fd._ToggleButton(cog, feed(5)).callback(it)
    check(cog.updates == [{"enabled": True}], "server unavailable (Discord outage): can't tell, enabled")

    cog = make_cog(feed(5), db_fails=True)
    it = interaction()
    await fd._ToggleButton(cog, feed(5)).callback(it)
    check(cog.updates == [{"enabled": True}], "database can't be read: enabled as before")

    cog = make_cog(feed(5, enabled=True))
    it = interaction()
    await fd._ToggleButton(cog, feed(5, enabled=True)).callback(it)
    check(cog.updates == [{"enabled": False}], "disabling is never refused")

    print(f"\nALL PASSED ({ok_count} checks)")


asyncio.run(main())
