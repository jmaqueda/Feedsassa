"""Bot-side fixes from the whole-code-base review, without Discord or a database.

Run: python tests/test_security.py /path/to/Tausendsassa
"""
import asyncio
import json
import logging
import os
import re
import sys
import types
from pathlib import Path

REPO = Path(sys.argv[1]).resolve()
sys.path.insert(0, str(REPO))

import discord
import feedparser

from cogs.feeds import FeedCog
from core import api_server
from core import feeds_cv2
from core import feeds_rss as rss
from core.feeds_add import bare_handle

ok_count = 0


def check(cond, msg):
    global ok_count
    if not cond:
        raise AssertionError(msg)
    ok_count += 1
    print("  ok -", msg)


async def main():
    log = logging.getLogger("test.security")
    log.addHandler(logging.NullHandler())
    log.propagate = False

    print("a feed only posts inside its own server")
    channels = {10: types.SimpleNamespace(id=10, name="news", guild=types.SimpleNamespace(id=1)),
                20: types.SimpleNamespace(id=20, name="other", guild=types.SimpleNamespace(id=2))}
    stub = types.SimpleNamespace(bot=types.SimpleNamespace(get_channel=channels.get))
    ch, why = FeedCog._delivery_channel(stub, 1, {"channel_id": 10})
    check(ch is channels[10] and why is None, "channel of the feed's own server is used")
    ch, why = FeedCog._delivery_channel(stub, 1, {"channel_id": 20})
    check(ch is None and "another server" in why, "channel of another server is refused: %s" % why)
    ch, why = FeedCog._delivery_channel(stub, 1, {"channel_id": 99})
    check(ch is None and "doesn't exist" in why, "missing channel is refused")

    print("cards use the entry's title when the template has none")
    rss.find_thumbnail = lambda entry, adult_filter: None
    rss.find_entry_video = lambda entry: (None, False)
    entry = feedparser.parse(
        "<rss><channel><item><title>Big &amp; <b>News</b></title><link>https://x/a</link>"
        "<description>d</description></item></channel></rss>").entries[0]
    e = rss._create_embed(entry, {"name": "My Feed", "embed_template": {"cv2": True}})
    check(e["title"] == "Big & News", "panel-made feed without a title template: %r" % e.get("title"))
    e = rss._create_embed(entry, {"name": "B", "embed_template": {"cv2": True, "title": "B just posted"}})
    check(e["title"] == "B just posted", "a template title is kept")
    untitled = feedparser.parse("<rss><channel><item><link>https://x/b</link></item></channel></rss>").entries[0]
    e = rss._create_embed(untitled, {"name": "My Feed", "embed_template": {"cv2": True}})
    check(not e.get("title"), "no entry title: nothing set, so the card falls back to the feed name")

    print("Bluesky handles")
    for given in ("rustlang.bsky.social", "@rustlang.bsky.social", "  @rustlang.bsky.social  "):
        check(bare_handle(given) == "rustlang.bsky.social", "%r -> %r" % (given, bare_handle(given)))

    print("legacy embed fallback through the bot user")

    class Channel:
        def __init__(self):
            self.sent = None

        async def send(self, **kw):
            self.sent = kw
            return types.SimpleNamespace(id=5)

    chan = Channel()
    stub = types.SimpleNamespace(log=log)
    embed = discord.Embed(title="T", url="https://x/a")
    msg = await FeedCog._post_via_bot_single(stub, chan, embed, {"avatar_url": None}, "My Feed")
    check(msg is not None and chan.sent["embed"].author.name == "My Feed",
          "posts (no more discord.Embed.Empty AttributeError)")

    class Locked:
        async def send(self, **kw):
            raise discord.Forbidden(types.SimpleNamespace(status=403, reason="Forbidden"), "Missing Permissions")

    try:
        await FeedCog._post_via_bot_single(stub, Locked(), discord.Embed(title="T"), {"avatar_url": None}, "F")
        raised = False
    except discord.Forbidden:
        raised = True
    check(raised, "a refusal is raised, so _post_embeds puts the reason in the Log (post_failed)")

    print("black stays black")
    seen = {}
    orig = feeds_cv2.build_entry_view

    def capture(e, name, color, **kw):
        seen["color"] = color
        raise RuntimeError("stop after capturing")

    feeds_cv2.build_entry_view = capture
    try:
        async def _sess():
            return None
        stub = types.SimpleNamespace(log=log, _get_session=_sess,
                                     bot=types.SimpleNamespace(db=None), _entry_label=FeedCog._entry_label)
        await FeedCog._post_cv2(stub, 1, {"id": 1, "name": "F", "color": 0, "cv2": True},
                                types.SimpleNamespace(id=10), [{"title": "t", "url": "https://x/a",
                                                                "entry_link": "https://x/a", "guid": "g"}])
    finally:
        feeds_cv2.build_entry_view = orig
    check(seen.get("color") == 0, "colour 0 reaches the card (was replaced by blue): %r" % seen.get("color"))

    print("RSS_MAX_POST_AGE_SECONDS")
    from core.config import config
    from core.validation import run_full_validation
    for bad in ("abc", "30"):
        os.environ["RSS_MAX_POST_AGE_SECONDS"] = bad
        check(any("RSS_MAX_POST_AGE_SECONDS" in e for e in run_full_validation()["errors"]),
              "%r stops the bot at startup, with the setting's name" % bad)
    os.environ["RSS_MAX_POST_AGE_SECONDS"] = "3600"
    check(not any("POST_AGE" in e for e in run_full_validation()["errors"]) and config.max_post_age_seconds == 3600,
          "a valid value is used")
    os.environ.pop("RSS_MAX_POST_AGE_SECONDS")
    from core import feeds_rss
    check(feeds_rss.MAX_AGE.total_seconds() == config.max_post_age_seconds == 86400,
          "the feed reader's cut-off comes from the setting (default 1 day)")

    print("anonymous feedback: no user IDs in debug logs")
    for path in ("core/feedback_menu.py", "bot.py"):
        src = (REPO / path).read_text(encoding="utf-8")
        debug_calls = re.findall(r"log\.debug\((.*?)\)\n", src, re.S)
        leaks = [c for c in debug_calls if "user=" in c or "interaction.user" in c or "user_id" in c]
        check(not leaks, "%s debug lines carry no user ID" % path)

    print("bot API: is this user still an admin?")

    class Perms:
        def __init__(self, admin):
            self.administrator = admin

    class Guild:
        owner_id = 900

        def __init__(self, members):
            self.members = members

        def get_member(self, uid):
            return self.members.get(uid)

        async def fetch_member(self, uid):
            raise discord.NotFound(types.SimpleNamespace(status=404, reason="Not Found"), "Unknown Member")

    guild = Guild({1: types.SimpleNamespace(guild_permissions=Perms(True)),
                   2: types.SimpleNamespace(guild_permissions=Perms(False)),
                   900: types.SimpleNamespace(guild_permissions=Perms(False))})
    bot = types.SimpleNamespace(get_guild=lambda gid: guild if gid == 77 else None)

    async def ask(gid, uid):
        api_server._guild_cache.clear()
        req = types.SimpleNamespace(app={"bot": bot}, match_info={"guild_id": str(gid), "user_id": str(uid)})
        resp = await api_server.handle_guild_admin(req)
        return resp.status, json.loads(resp.body)

    check(await ask(77, 1) == (200, {"admin": True}), "administrator -> admin")
    check(await ask(77, 2) == (200, {"admin": False}), "member without the permission -> not admin")
    check(await ask(77, 900) == (200, {"admin": True}), "server owner -> admin")
    check(await ask(77, 3) == (200, {"admin": False}), "not a member (REST says unknown) -> not admin")
    check((await ask(78, 1))[0] == 404, "bot not in that server -> 404")

    print("at most MAX_FEEDS_PER_GUILD feeds per server")
    from core import feeds_add, feeds_dashboard
    from core.feeds_config import MAX_FEEDS_PER_GUILD
    from db.repositories.feed_repository import FeedLimitReached

    class LimitFeeds:
        def __init__(self, n):
            self.n, self.created = n, []

        async def count_guild_feeds(self, gid):
            return self.n

        async def create_feed(self, gid, data, max_feeds=None):
            if max_feeds is not None and self.n >= max_feeds:
                raise FeedLimitReached(self.n)
            self.created.append(data)
            self.n += 1
            return types.SimpleNamespace(id=self.n, name=data["name"], channel_id=data["channel_id"],
                                         feed_url=data["feed_url"])

    class LimitEvents:
        async def add(self, *a, **kw):
            pass

    def limit_cog(n):
        cog = types.SimpleNamespace(bot=types.SimpleNamespace(db=types.SimpleNamespace(
            feeds=LimitFeeds(n), events=LimitEvents())), log=log, _feeds_cache={}, stats={},
            _channel_label=lambda cid: "#news", _feed_to_dict=lambda f: {"name": f.name})
        cog.feed_limit_problem = types.MethodType(FeedCog.feed_limit_problem, cog)
        cog.add_feed = types.MethodType(FeedCog.add_feed, cog)
        return cog

    def new_feed(name):
        return {"name": name, "feed_url": "https://example.com/f", "channel_id": 10, "max_items": 3,
                "embed_template": {"cv2": True}}

    cog = limit_cog(MAX_FEEDS_PER_GUILD - 1)
    check(await cog.feed_limit_problem(5) is None, "49 feeds: room for one more")
    check(await cog.add_feed(5, new_feed("Fifty")) is True and len(cog.bot.db.feeds.created) == 1,
          "the 50th is added")
    problem = await cog.feed_limit_problem(5)
    check(problem and "50 feeds" in problem and "Delete one" in problem, "50 feeds: says why: %s" % problem)
    check(await cog.add_feed(5, new_feed("Fifty-one")) is False and len(cog.bot.db.feeds.created) == 1,
          "the 51st is refused by add_feed itself")

    class Resp:
        def __init__(self):
            self.sent, self.edited, self.deferred = [], None, False

        async def send_message(self, content=None, **kw):
            self.sent.append(kw.get("view") or content)

        async def edit_message(self, **kw):
            self.edited = kw

        async def defer(self, **kw):
            self.deferred = True

    def admin_interaction():
        return types.SimpleNamespace(
            user=types.SimpleNamespace(guild_permissions=types.SimpleNamespace(administrator=True)),
            guild=types.SimpleNamespace(id=5), response=Resp())

    def says(view):
        return " ".join(i.content for i in view.walk_children() if isinstance(i, discord.ui.TextDisplay))

    full = limit_cog(MAX_FEEDS_PER_GUILD)
    it = admin_interaction()
    await feeds_dashboard._AddButton(full).callback(it)
    check(it.response.edited is None and len(it.response.sent) == 1 and "Delete one" in says(it.response.sent[0]),
          "/feeds Add: the add flow doesn't open, it says why")
    it = admin_interaction()
    await feeds_dashboard._AddButton(limit_cog(3)).callback(it)
    check(it.response.edited is not None and not it.response.sent, "/feeds Add with room: the add flow opens")
    for label, button in (
            ("RSS form's Create", feeds_dashboard._AddCreateButton(types.SimpleNamespace(
                cog=full, name="X", feed_url="https://example.com/f", channel_id=10, avatar_url=None,
                color_hex="#3498DB"))),
            ("Bluesky preview's Confirm", feeds_add._PreviewConfirmButton(types.SimpleNamespace(
                cog=full, channel_id=10, feed_name="X", feed_url="https://example.com/f", avatar_url=None,
                preview_msg=None)))):
        it = admin_interaction()
        await button.callback(it)
        check(not it.response.deferred and "Delete one" in says(it.response.sent[0])
              and full.bot.db.feeds.created == [], "%s: refused before anything is added" % label)

    print("/feeds: adding a Bluesky account")
    steps = []

    async def slow_avatar(handle):
        steps.append(f"looking up {handle}")
        return "https://cdn.example.com/a.jpg"

    async def defer(**kw):
        steps.append("answered")

    async def show(view=None, **kw):
        steps.append(view)
    real_avatar, feeds_add._fetch_avatar = feeds_add._fetch_avatar, slow_avatar
    modal = feeds_add._BlueskyModal(limit_cog(3))
    modal.name_field._value = "@name.bsky.social"
    await modal.on_submit(types.SimpleNamespace(response=types.SimpleNamespace(defer=defer), edit_original_response=show))
    feeds_add._fetch_avatar = real_avatar
    check(steps[:2] == ["answered", "looking up name.bsky.social"],
          "Discord gets its answer before the avatar lookup, which can take longer than it waits")
    check(steps[2].feed_url == "https://bsky.app/profile/name.bsky.social/rss" and steps[2].feed_name == "@name.bsky.social"
          and steps[2].avatar_url == "https://cdn.example.com/a.jpg", "then the preview screen")

    print("/feeds: Reddit (its RSS feeds ended)")
    from core.feeds_config import ended_feed_text
    for url in ("https://www.reddit.com/r/anime/new.rss", "https://reddit.com/user/x/.rss", "http://OLD.Reddit.com/r/a.rss",
                "https://www.reddit.com:443/r/a.rss", "https://reddit.com./r/a.rss"):
        check("Reddit ended its RSS feeds" in (ended_feed_text(url) or ""), "ended: %s" % url)
    for url in ("https://www.redditstatus.com/history.rss", "https://notreddit.com/feed", "https://example.com/reddit.com/feed",
                "https://news.example/feed?site=reddit.com", "https://[broken/feed", "", "reddit"):
        check(ended_feed_text(url) is None, "not refused: %r" % url)
    buttons = [i.label for i in feeds_add.FeedTypeSelect(full).walk_children() if isinstance(i, discord.ui.Button)]
    check(len(buttons) == 3 and "RSS" in buttons[0] and "Bluesky" in buttons[1] and "Back" in buttons[2],
          "Add Feed offers RSS and Bluesky only: %s" % buttons)

    def filled(modal, **values):
        for field, value in values.items():
            getattr(modal, field)._value = value
        return modal

    async def submit(modal):
        it = admin_interaction()
        it.followup = types.SimpleNamespace(send=it.response.send_message)
        it.guild.get_channel = lambda cid: None
        await modal.on_submit(it)
        return it.response

    form = feeds_dashboard.FeedAddLayout(limit_cog(3))
    fields = {"name_field": "Anime", "avatar_field": "", "color_field": "3498DB"}
    got = await submit(filled(feeds_dashboard._AddDetailsModal(form), url_field="reddit.com/r/anime/new.rss", **fields))
    check("Reddit ended" in got.sent[0] and not form.feed_url and not got.deferred,
          "the RSS form refuses a Reddit address, also without https://")
    got = await submit(filled(feeds_dashboard._AddDetailsModal(form), url_field="example.com/feed", **fields))
    check(form.feed_url == "https://example.com/feed" and not got.sent, "and takes any other")

    class EditCog:
        def __init__(self, url):
            self.feed, self.saved, self.stats = {"name": "Old", "feed_url": url, "channel_id": 10, "embed_template": {"cv2": True}}, [], {}
            self.bot = types.SimpleNamespace(get_guild=lambda gid: None)

        async def update_feed(self, guild_id, name, updates, actor=None):
            self.saved.append(updates)
            return True

        async def get_guild_feeds(self, guild_id):
            return [self.feed]

        async def get_feed_fresh(self, guild_id, name):
            return self.feed

    reddit = "https://www.reddit.com/r/anime/new.rss"
    cog = EditCog("https://example.com/feed")
    got = await submit(filled(feeds_dashboard._EditModal(cog, cog.feed), url_field=reddit, **fields))
    check("Reddit ended" in got.sent[0] and cog.saved == [], "Edit refuses a change to a Reddit address")
    cog = EditCog(reddit)
    await submit(filled(feeds_dashboard._EditModal(cog, cog.feed), url_field=reddit, **fields))
    check(len(cog.saved) == 1 and cog.saved[0]["name"] == "Anime", "a Reddit feed from before can still be renamed")
    await submit(filled(feeds_dashboard._EditModal(cog, cog.feed), url_field="https://example.com/feed", **fields))
    check(cog.saved[-1]["feed_url"] == "https://example.com/feed", "and moved to another address")

    print(f"\nALL PASSED ({ok_count} checks)")


asyncio.run(main())
