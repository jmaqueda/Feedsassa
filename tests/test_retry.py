"""The poller retries a new entry it couldn't post (FeedCog._retry_unsent),
without Discord or a database: the real poll loop, fetch, posting decision and
CV2 poster, with a fake feed server, webhook and posted_entries table.

Run: python tests/test_retry.py /path/to/Tausendsassa
"""
import asyncio
import sys
import time
import types
from datetime import datetime, timezone
from pathlib import Path

REPO = Path(sys.argv[1]).resolve()
sys.path.insert(0, str(REPO))

import discord
import feedparser

from cogs.feeds import FeedCog
from core import feeds_rss as rss
from core import feeds_thumbnails as th
from core.feeds_config import FAILURE_THRESHOLD, POST_RETRIES
from db.models import PostedEntry

ok_count = 0


def check(cond, msg):
    global ok_count
    if not cond:
        raise AssertionError(msg)
    ok_count += 1
    print("  ok -", msg)


FEED_URL = "https://news.example.com/feed.xml"


def feed_xml(*items):
    """A feed of (guid, title) items, newest first. No dates: always new enough."""
    body = "".join(f"<item><title>{title}</title><link>https://news.example.com/{guid}</link>"
                   f"<guid>{guid}</guid><description>About {title}.</description></item>"
                   for guid, title in items)
    return (f'<?xml version="1.0"?><rss version="2.0"><channel><title>News</title>{body}'
            f'</channel></rss>').encode()



class _Body:
    """response.content for net_guard.read_capped: the body in one chunk."""
    def __init__(self, body):
        self.body = body if isinstance(body, bytes) else str(body).encode()

    async def iter_chunked(self, n):
        yield self.body


class FakeResponse:
    def __init__(self, body):
        self.status, self.body, self.headers = 200, body, {}
        self.content_length, self.content = None, _Body(body)

    async def read(self):
        return self.body

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class FakeSession:
    """Serves `body` for every request."""
    def __init__(self):
        self.body = feed_xml()

    def get(self, url, headers=None, timeout=None):
        return FakeResponse(self.body)


def fake_page(url, headers=None, timeout=None):  # find_thumbnail's article page
    return types.SimpleNamespace(text='<meta property="og:image" content="https://cdn.example.com/c.jpg">',
                                 headers={"content-type": "text/html"}, raise_for_status=lambda: None)


th._get_page = fake_page


def card_text(kw):
    """What a webhook post shows: the CV2 card's text, or a bare URL."""
    view = kw.get("view")
    if view is None:
        return kw.get("content") or ""
    return " ".join(i.content for i in view.walk_children() if isinstance(i, discord.ui.TextDisplay))


class Msg:
    _n = 100

    def __init__(self):
        Msg._n += 1
        self.id = Msg._n


def unavailable():
    return discord.HTTPException(types.SimpleNamespace(status=503, reason="x"), "Service Unavailable")


class Hook:
    """The feed's webhook: `refuse(kwargs)` says whether Discord refuses a post."""
    def __init__(self):
        self.refuse = lambda kw: False
        self.edit_fails = False
        self.tries, self.sent, self.edited, self.deleted = 0, [], [], []

    async def send(self, **kw):
        self.tries += 1
        if self.refuse(kw):
            raise unavailable()
        self.sent.append(kw)
        return Msg()

    async def edit_message(self, message_id, **kw):
        if self.edit_fails:
            raise unavailable()
        self.edited.append(message_id)

    async def delete_message(self, message_id):
        self.deleted.append((message_id, len(self.sent)))  # with how many posts were out by then


class Repo:
    """posted_entries in `entries` ((guild_id, guid) -> PostedEntry)."""
    def __init__(self):
        self.entries, self.forgot = {}, []
        self.store_fails = self.forget_fails = False

    async def get_entry(self, guild_id, guid):
        return self.entries.get((guild_id, guid))

    async def get_message_info(self, guild_id, guid):
        row = self.entries.get((guild_id, guid))
        return (row.message_id, row.channel_id) if row and row.message_id and row.channel_id else None

    async def mark_entry_posted(self, guild_id, guid, message_id=None, channel_id=None, content_hash=None,
                                feed_id=None, entry_link=None, media_count=None):
        if message_id and self.store_fails:
            raise RuntimeError("connection reset")
        row = self.entries.setdefault((guild_id, guid), PostedEntry(guild_id=guild_id, guid=guid))
        row.message_id = message_id or row.message_id
        row.channel_id = channel_id or row.channel_id
        row.content_hash = content_hash or row.content_hash
        row.posted_at = datetime.now(timezone.utc)

    async def forget_unposted_entry(self, guild_id, guid):
        self.forgot.append(guid)
        if self.forget_fails:
            raise RuntimeError("pool closed")
        row = self.entries.get((guild_id, guid))
        if row is not None and row.message_id is None:
            del self.entries[(guild_id, guid)]

    async def reset_failure_count(self, feed_id):
        pass

    async def increment_failure_count(self, feed_id):
        pass

    async def get_monitor_channel(self, guild_id):
        return None

    async def disable_feed(self, feed_id):
        pass


class Cache:
    async def get_feed_cache_dict(self, url):
        return None

    async def set_feed_cache(self, url, **kw):
        pass


class Events:
    def __init__(self):
        self.rows = []

    async def add(self, guild_id, level, kind, message, feed_id=None, feed_name=None, **who):
        self.rows.append(dict(guild_id=guild_id, level=level, kind=kind, message=message, feed_id=feed_id))

    def kinds(self):
        return [r["kind"] for r in self.rows]


class Channel:
    def __init__(self, cid, guild_id):
        self.id, self.name, self.guild = cid, "feed-test", types.SimpleNamespace(id=guild_id)


def make_cog():
    """A real FeedCog (not started) polling one CV2 feed of server 1 into channel 5."""
    hook, repo, events, sess = Hook(), Repo(), Events(), FakeSession()
    channel = Channel(5, 1)
    channels = {5: channel}
    guilds = {1: types.SimpleNamespace(id=1, unavailable=False, owner_id=None)}
    cfg = {"id": 9, "name": "News", "feed_url": FEED_URL, "channel_id": 5, "avatar_url": None,
           "color": 0x123456, "max_items": 3, "embed_template": {"cv2": True, "title": "{title}"},
           "enabled": True, "cv2": True}
    cog = FeedCog.__new__(FeedCog)
    cog.bot = types.SimpleNamespace(db=types.SimpleNamespace(events=events, feeds=repo, cache=Cache()),
                                    get_channel=channels.get, get_guild=guilds.get, user=None)
    cog.log = types.SimpleNamespace(debug=lambda *a, **k: None, info=lambda *a, **k: None,
                                    warning=lambda *a, **k: None, error=lambda *a, **k: None,
                                    exception=lambda *a, **k: None)
    cog._feeds_cache = {1: [cfg]}
    cog.stats = {1: {"News": {"last_run": None, "last_success": None, "failures": 0, "delivery_failures": 0}}}
    cog._webhook_cache, cog._webhook_denied, cog._posting_latest, cog._post_retries = {}, set(), set(), {}

    async def no_refresh():
        return None

    async def get_session():
        return sess

    async def get_or_create_webhook(channel, name, actor=None):
        return hook

    cog._refresh_configs_from_db = no_refresh
    cog._get_session = get_session
    cog.get_or_create_webhook = get_or_create_webhook
    return types.SimpleNamespace(cog=cog, hook=hook, repo=repo, events=events, session=sess, cfg=cfg,
                                 channel=channel, channels=channels, guilds=guilds)


async def poll(t):
    await FeedCog.poll_loop.coro(t.cog)


def streak(t):
    return t.cog.stats[1]["News"]["delivery_failures"]


async def main():
    check(POST_RETRIES == FAILURE_THRESHOLD - 2 and POST_RETRIES >= 1,
          "with the default threshold (%d), a failed entry is offered again %d time(s)"
          % (FAILURE_THRESHOLD, POST_RETRIES))

    print("a post that fails once is posted at the next poll")
    t = make_cog()
    t.session.body = feed_xml(("n1", "First news"))
    t.hook.refuse = lambda kw: True
    await poll(t)
    check(t.hook.tries == 1 and not t.hook.sent and t.events.kinds() == ["post_failed", "delivery_failed"],
          "the post fails, and the Log says so: %s" % t.events.kinds())
    check((1, "n1") not in t.repo.entries and t.repo.forgot == ["n1"],
          "its record is forgotten, so the next poll offers it again")
    check(t.cog._post_retries[(1, "n1")][0] == 1, "the retry is counted")
    emb = await rss.latest_embed(feedparser.parse(t.session.body), t.cfg, 1, t.cog.bot.db)
    check(emb is not None and not emb.get("being_posted"),
          "Post latest isn't refused as 'being posted' meanwhile (rss.BEING_POSTED)")
    t.repo.entries.clear()  # (what latest_embed recorded: this test posts through the poller)
    t.hook.refuse = lambda kw: False
    await poll(t)
    check(len(t.hook.sent) == 1 and "First news" in card_text(t.hook.sent[0]), "posted at the next poll")
    check(t.repo.entries[(1, "n1")].message_id is not None, "with its message stored, for later edits")
    check(t.cog._post_retries == {}, "its retry count is dropped")
    check(streak(t) == 0 and t.events.kinds()[-1] == "delivery_recovered",
          "the failed-delivery streak ends as before: %s" % t.events.kinds())
    await poll(t)
    check(len(t.hook.sent) == 1, "and it's never posted twice")

    print("an entry that can never be posted stops being retried")
    t = make_cog()
    t.session.body = feed_xml(("bad", "Broken card"))
    t.hook.refuse = lambda kw: True
    for _ in range(POST_RETRIES + 3):
        await poll(t)
    check(t.hook.tries == POST_RETRIES + 1,
          "tried %d times (once, then %d retries), not at every poll" % (t.hook.tries, POST_RETRIES))
    check(t.repo.entries[(1, "bad")].message_id is None and t.repo.forgot == ["bad"] * POST_RETRIES,
          "then its record stays, so later polls count it as posted")
    check(t.cfg["enabled"] is True and streak(t) == POST_RETRIES + 1 < FAILURE_THRESHOLD,
          "each failed poll counts toward turning the feed off, but one entry alone can't (%d/%d)"
          % (streak(t), FAILURE_THRESHOLD))
    gave_up = [r for r in t.events.rows if "Gave up" in r["message"]]
    check(len(gave_up) == 1 and gave_up[0]["kind"] == "post_failed" and gave_up[0]["level"] == "warning"
          and '"Broken card"' in gave_up[0]["message"] and gave_up[0]["feed_id"] == 9,
          "the Log says it was given up: %s" % [r["message"] for r in gave_up])
    check(t.events.kinds().count("post_failed") == POST_RETRIES + 2, "next to each failed post's reason")
    check(t.cog._post_retries == {}, "nothing is kept in memory for it")
    emb = await rss.latest_embed(feedparser.parse(t.session.body), t.cfg, 1, t.cog.bot.db)
    check(emb.get("being_posted"),
          "Post latest within rss.BEING_POSTED of the last try: refused, as for any failed post before")

    print("only the entries that failed are offered again")
    t = make_cog()
    t.session.body = feed_xml(("n2", "Good one"), ("n1", "Bad one"))
    t.hook.refuse = lambda kw: "Bad one" in card_text(kw)
    await poll(t)
    check(len(t.hook.sent) == 1 and t.repo.forgot == ["n1"] and (1, "n2") in t.repo.entries,
          "the posted entry keeps its record; the failed one is forgotten")
    check(streak(t) == 0 and "delivery_failed" not in t.events.kinds(),
          "something was posted: not a failed delivery (unchanged)")
    t.hook.refuse = lambda kw: False
    await poll(t)
    check(len(t.hook.sent) == 2 and "Bad one" in card_text(t.hook.sent[1]),
          "the next poll posts the one that failed, and only that one")

    print("posted, but storing its message failed: not posted again")
    t = make_cog()
    t.session.body = feed_xml(("n1", "Stored late"))
    t.repo.store_fails = True
    await poll(t)
    check(len(t.hook.sent) == 1 and t.repo.forgot == [] and "post_failed" in t.events.kinds(),
          "the card is out, so its record is kept (forgetting it would post it twice)")
    t.repo.store_fails = False
    await poll(t)
    check(len(t.hook.sent) == 1, "the next poll doesn't post it again")

    print("edits aren't retried")
    t = make_cog()
    t.repo.entries[(1, "n1")] = PostedEntry(guild_id=1, guid="n1", message_id=55, channel_id=5,
                                            content_hash="old")
    t.session.body = feed_xml(("n1", "Edited news"))
    t.hook.edit_fails = True
    t.hook.refuse = lambda kw: True
    await poll(t)
    check(t.hook.tries == 1 and t.repo.forgot == [] and t.repo.entries[(1, "n1")].message_id == 55,
          "a failed edit isn't offered again: its record and message stay")
    check(t.hook.deleted == [], "the new card was refused, so the old one isn't deleted")

    print("a card whose edit fails is replaced, and only then deleted")
    t = make_cog()
    t.repo.entries[(1, "n1")] = PostedEntry(guild_id=1, guid="n1", message_id=55, channel_id=5,
                                            content_hash="old")
    t.session.body = feed_xml(("n1", "Edited news"))
    t.hook.edit_fails = True
    await poll(t)
    check(len(t.hook.sent) == 1 and t.hook.deleted == [(55, 1)],
          "the new card is posted first, then the old one deleted: %s" % t.hook.deleted)
    check(t.repo.entries[(1, "n1")].message_id not in (None, 55) and streak(t) == 0,
          "the record points at the new card, and it counts as delivered")

    print("a video-only entry (YouTube channel feeds) is retried if its post failed")
    t = make_cog()
    video = {"guid": "v1", "is_update": False, "title": "Clip", "entry_link": "https://youtube.com/watch?v=abcdefghijk",
             "_video_url": "https://www.youtube.com/watch?v=abcdefghijk", "_video_only": True}
    t.hook.refuse = lambda kw: True
    failed = dict(video)
    await t.cog._post_cv2(1, t.cfg, t.channel, [failed])
    await t.cog._retry_unsent(1, t.cfg, [failed])
    check(t.repo.forgot == ["v1"], "refused: offered again")
    t.hook.refuse = lambda kw: False
    posted = dict(video)
    p, u = await t.cog._post_cv2(1, t.cfg, t.channel, [posted])
    await t.cog._retry_unsent(1, t.cfg, [posted])
    check((p, u) == (1, 0) and posted.get("_sent") and t.repo.forgot == ["v1"] and t.cog._post_retries == {},
          "posted (the bare URL): marked as out, and its retry count is dropped")

    print("the channel is missing during an outage: offered again when it's back")
    t = make_cog()
    t.session.body = feed_xml(("n1", "During the outage"))
    t.guilds[1].unavailable = True
    del t.channels[5]
    await poll(t)
    check(t.events.kinds() == ["delivery_failed"] and t.cfg["enabled"] is True and t.repo.forgot == ["n1"],
          "a failed delivery (unchanged), and the entry is forgotten: %s" % t.events.kinds())
    t.guilds[1].unavailable = False
    t.channels[5] = t.channel
    await poll(t)
    check(len(t.hook.sent) == 1 and "During the outage" in card_text(t.hook.sent[0]),
          "posted once the channel is back")

    print("bookkeeping")
    t = make_cog()
    t.session.body = feed_xml(("n1", "News"))
    t.hook.refuse = lambda kw: True
    t.repo.forget_fails = True
    await poll(t)
    check((1, "n1") in t.repo.entries and t.cog._post_retries == {},
          "the database can't forget it: its record stays (lost, as before), and no exception")
    t = make_cog()
    t.cog._post_retries = {(1, "gone"): (1, time.monotonic() - 2 * 24 * 3600), (1, "recent"): (1, time.monotonic())}
    await poll(t)
    check(set(t.cog._post_retries) == {(1, "recent")},
          "an entry not offered again for a day (gone from the feed) is no longer remembered")

    print(f"\nALL PASSED ({ok_count} checks)")


asyncio.run(main())
