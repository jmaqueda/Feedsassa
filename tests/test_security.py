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
from core.feeds_add import bare_name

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
    rss.find_thumbnail = lambda entry: None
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

    print("subreddit and handle prefixes")
    for given, want in [("rust", "rust"), ("r/rust", "rust"), ("/r/rust", "rust"), ("R/Rust", "Rust"),
                        ("user123", "user123"), ("u/user123", "user123"), ("/u/user123", "user123"),
                        ("@rustlang.bsky.social", "rustlang.bsky.social"), ("  r/python  ", "python")]:
        check(bare_name(given) == want, "%r -> %r" % (given, bare_name(given)))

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
        stub = types.SimpleNamespace(log=log, media_downloader=None, _get_session=_sess,
                                     bot=types.SimpleNamespace(db=None), _entry_label=FeedCog._entry_label)
        await FeedCog._post_cv2(stub, 1, {"id": 1, "name": "F", "color": 0, "cv2": True},
                                types.SimpleNamespace(id=10), [{"title": "t", "url": "https://x/a",
                                                                "entry_link": "https://x/a", "guid": "g"}])
    finally:
        feeds_cv2.build_entry_view = orig
    check(seen.get("color") == 0, "colour 0 reaches the card (was replaced by blue): %r" % seen.get("color"))

    print("TEST_GUILD_ID")
    from core.config import config
    from core.validation import run_full_validation
    os.environ["TEST_GUILD_ID"] = "your_test_server_id_here"
    check(config.test_guild_id is None, "a placeholder doesn't crash the config")
    res = run_full_validation()
    check(any("Test Guild ID" in err for err in res["errors"]), "and startup validation names it")
    os.environ["TEST_GUILD_ID"] = "123456789012345678"
    check(config.test_guild_id == 123456789012345678, "a real ID is used")
    os.environ["TEST_GUILD_ID"] = ""
    check(config.test_guild_id is None and not any("Test Guild" in e for e in run_full_validation()["errors"]),
          "empty is fine")

    print("RSS_MAX_POST_AGE_SECONDS")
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

    print(f"\nALL PASSED ({ok_count} checks)")


asyncio.run(main())
