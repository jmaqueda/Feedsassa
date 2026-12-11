"""Posting a feed's latest entry by hand: the /feeds "Post latest" button and
the panel's button (through the bot API), without Discord or a database.

Run: python tests/test_post_latest.py /path/to/Tausendsassa
"""
import asyncio
import json
import sys
import types
from datetime import datetime, timedelta, timezone
from pathlib import Path

REPO = Path(sys.argv[1]).resolve()
sys.path.insert(0, str(REPO))

import discord

from cogs.feeds import FeedCog
from core import api_server
from core import feeds_dashboard as fd
from core import feeds_rss as rss
from core import feeds_thumbnails as th
from db.models import Feed as FeedRow
from db.models import PostedEntry

ok_count = 0


def check(cond, msg):
    global ok_count
    if not cond:
        raise AssertionError(msg)
    ok_count += 1
    print("  ok -", msg)


FEED_URL = "https://news.example.com/feed.xml"
FEED = b"""<?xml version="1.0"?><rss version="2.0"><channel><title>News</title>
<item><title>Manga news</title><link>https://news.example.com/manga</link><guid>m1</guid>
  <category>Manga</category><description>Newest, about manga.</description>
  <pubDate>Thu, 10 Dec 2026 10:00:00 GMT</pubDate></item>
<item><title>Anime news</title><link>https://news.example.com/anime</link><guid>a1</guid>
  <category>Anime</category><description>About anime.</description>
  <pubDate>Mon, 01 Jan 2024 10:00:00 GMT</pubDate></item>
<item><title>Untagged</title><link>https://news.example.com/other</link><guid>o1</guid></item>
</channel></rss>"""
EMPTY = b'<?xml version="1.0"?><rss version="2.0"><channel><title>News</title></channel></rss>'
OG = "https://cdn.example.com/card.jpg"



class _Body:
    """response.content for net_guard.read_capped: the body in one chunk."""
    def __init__(self, body):
        self.body = body if isinstance(body, bytes) else str(body).encode()

    async def iter_chunked(self, n):
        yield self.body


class FakeResponse:
    def __init__(self, status, body):
        self.status, self.body, self.headers = status, body, {}
        self.content_length, self.content = None, _Body(body)

    async def read(self):
        return self.body

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class FakeSession:
    """Serves the feed; `gate` (an Event) holds the request until it's set."""
    def __init__(self, status=200, body=FEED, gate=None):
        self.status, self.body, self.gate, self.requests = status, body, gate, []

    def get(self, url, headers=None, timeout=None):
        self.requests.append((url, dict(headers or {})))
        session = self

        class _Ctx:
            async def __aenter__(self):
                if session.gate is not None:
                    await session.gate.wait()
                return FakeResponse(session.status, session.body)

            async def __aexit__(self, *exc):
                return False
        return _Ctx()


def fake_page(url, headers=None, timeout=None):  # find_thumbnail's article page
    return types.SimpleNamespace(text=f'<meta property="og:image" content="{OG}">',
                                 headers={"content-type": "text/html"}, raise_for_status=lambda: None)


th._get_page = fake_page


class Events:
    def __init__(self):
        self.rows = []

    async def add(self, guild_id, level, kind, message, feed_id=None, feed_name=None, **who):
        self.rows.append(dict(guild_id=guild_id, level=level, kind=kind, message=message,
                              feed_id=feed_id, feed_name=feed_name, **who))


class FeedsRepo:
    """posted_entries in `entries` (guid -> PostedEntry), feeds in `rows`."""
    def __init__(self, order, rows=()):
        self.order, self.marked, self.rows = order, [], {r.id: r for r in rows}
        self.entries = {}

    async def mark_entry_posted(self, guild_id, guid, message_id=None, channel_id=None, content_hash=None,
                                feed_id=None, entry_link=None, media_count=None):
        self.order.append("mark:%s:%s" % (guid, "msg" if message_id else "hash"))
        self.marked.append(dict(guild_id=guild_id, guid=guid, message_id=message_id,
                                channel_id=channel_id, content_hash=content_hash))
        row = self.entries.setdefault(guid, PostedEntry(guild_id=guild_id, guid=guid))
        row.message_id = message_id or row.message_id
        row.content_hash = content_hash or row.content_hash
        row.posted_at = datetime.now(timezone.utc)

    async def get_entry(self, guild_id, guid):
        return self.entries.get(guid)

    async def forget_unposted_entry(self, guild_id, guid):
        self.order.append("forget:%s" % guid)
        if guid in self.entries and self.entries[guid].message_id is None:
            del self.entries[guid]

    async def restore_entry(self, guild_id, guid, content_hash, posted_at, if_hash):
        self.order.append("restore:%s" % guid)
        row = self.entries.get(guid)
        if row is not None and row.content_hash == if_hash:
            row.content_hash, row.posted_at = content_hash, posted_at

    async def get_feed(self, feed_id):
        return self.rows.get(feed_id)

    async def get_feed_by_name(self, guild_id, name):
        return next((r for r in self.rows.values() if r.guild_id == guild_id and r.name == name), None)

    async def get_monitor_channel(self, guild_id):
        return None


class Msg:
    _n = 100

    def __init__(self):
        Msg._n += 1
        self.id = Msg._n


class Hook:
    def __init__(self, order, fail=False):
        self.order, self.fail, self.sent = order, fail, []

    async def send(self, **kw):
        if self.fail:
            raise discord.HTTPException(types.SimpleNamespace(status=500, reason="x"), "Discord is down")
        self.order.append("send")
        self.sent.append(kw)
        return Msg()


class Channel:
    """`send`: posting as the bot (no webhook); `fail` = Discord refuses it."""
    def __init__(self, cid, guild_id, name="feed-test", fail=False):
        self.id, self.name, self.guild = cid, name, types.SimpleNamespace(id=guild_id)
        self.mention, self.fail, self.sent = f"<#{cid}>", fail, []

    async def send(self, **kw):
        if self.fail:
            raise discord.Forbidden(types.SimpleNamespace(status=403, reason="Forbidden"), "Missing Permissions")
        self.sent.append(kw)
        return Msg()


ADMIN = types.SimpleNamespace(id=7, display_name="Admin", name="admin",
                              guild_permissions=types.SimpleNamespace(administrator=True))


def feed_row(fid=9):
    return FeedRow(id=fid, guild_id=1, name="News", feed_url=FEED_URL, channel_id=5,
                   embed_template={"cv2": True, "title": "{title}"}, enabled=True)


def make_cog(channels=None, session=None, hook_fail=False, rows=(feed_row(),), guilds=None, no_webhook=False):
    """A real FeedCog (not started) with fake Discord, HTTP and database.
    `no_webhook`: the bot can't create webhooks in the channel (it posts as itself)."""
    order = []
    events, repo = Events(), FeedsRepo(order, rows)
    hook = Hook(order, fail=hook_fail)
    chans = {5: Channel(5, 1)} if channels is None else channels
    servers = {1: types.SimpleNamespace(id=1, unavailable=False)} if guilds is None else guilds
    cog = FeedCog.__new__(FeedCog)
    cog.bot = types.SimpleNamespace(db=types.SimpleNamespace(events=events, feeds=repo),
                                    get_channel=chans.get, get_guild=servers.get, user=None)
    cog.log = types.SimpleNamespace(debug=lambda *a, **k: None, info=lambda *a, **k: None,
                                    warning=lambda *a, **k: None, exception=lambda *a, **k: None)
    cog._feeds_cache, cog._webhook_cache, cog._webhook_denied = {}, {}, set()
    cog._posting_latest, cog.stats = set(), {}
    sess = session or FakeSession()

    async def get_session():
        return sess

    async def get_or_create_webhook(channel, name, actor=None):
        if no_webhook:
            cog._webhook_denied.add(channel.id)
            return None
        return hook

    cog._get_session = get_session
    cog.get_or_create_webhook = get_or_create_webhook
    return types.SimpleNamespace(cog=cog, order=order, events=events, repo=repo, hook=hook, session=sess)


def feed(categories=None, enabled=True, channel_id=5, cv2=True):
    tpl = {"cv2": cv2, "title": "{title}", "color": 0x123456}
    if categories is not None:
        tpl["categories"] = categories
    return {"id": 9, "name": "News", "feed_url": FEED_URL, "channel_id": channel_id, "avatar_url": "https://a/x.png",
            "color": 0x123456, "max_items": 3, "embed_template": tpl, "enabled": enabled, "cv2": cv2}


def texts(view):
    return " ".join(i.content for i in view.walk_children() if isinstance(i, discord.ui.TextDisplay))


async def main():
    print("fetch_latest: always a full fetch")
    t = make_cog()
    parsed = await rss.fetch_latest(FEED_URL, t.session)
    check(len(parsed.entries) == 3, "the feed is parsed")
    check(not any(k in t.session.requests[0][1] for k in ("If-None-Match", "If-Modified-Since")),
          "no conditional headers (a 304 would leave nothing to post)")
    check(await rss.fetch_latest(FEED_URL, FakeSession(status=304)) is None
          and "304" in rss.last_fetch_error[FEED_URL], "a 304 anyway: nothing, with the reason")

    print("latest_embed: the newest entry the category filter lets through")
    t = make_cog()
    emb = await rss.latest_embed(parsed, feed(), 1, t.cog.bot.db)
    check(emb["title"] == "Manga news" and emb["guid"] == "m1" and emb["is_update"] is False,
          "no filter: the newest entry (%s)" % emb.get("title"))
    check((emb.get("image") or {}).get("url") == OG, "with its image, found like the poller does")
    emb = await rss.latest_embed(parsed, feed(categories=["Anime"]), 1, t.cog.bot.db)
    check(emb["title"] == "Anime news", "with a filter: the newest matching entry, however old")
    check(t.repo.marked[-1]["guid"] == "a1" and t.repo.marked[-1]["content_hash"]
          and t.repo.marked[-1]["message_id"] is None,
          "recorded as posted with its content hash, so the poller won't post it too")
    check(await rss.latest_embed(parsed, feed(categories="Sports, Tech"), 1, t.cog.bot.db) is None,
          "no entry in the categories: None")

    print("post_latest: posts it in the feed's channel")
    t = make_cog()
    res = await t.cog.post_latest(1, feed(categories=["Anime"]), actor=ADMIN)
    check(res["ok"] is True and res["title"] == "Anime news", "posted: %s" % res)
    check(res["message"] == "Posted “Anime news” in #feed-test.", "says what and where: " + res["message"])
    check(len(t.hook.sent) == 1 and isinstance(t.hook.sent[0].get("view"), discord.ui.LayoutView)
          and t.hook.sent[0]["username"] == "News" and t.hook.sent[0]["avatar_url"] == "https://a/x.png",
          "a CV2 card through the feed's webhook, with its name and avatar")
    card = texts(t.hook.sent[0]["view"])
    check("Anime news" in card and "About anime." in card, "the card is the entry's")
    check(t.order == ["mark:a1:hash", "send", "mark:a1:msg"],
          "recorded before posting, then the message is stored for later edits: %s" % t.order)
    check([(e["kind"], e["level"], e["source"], e["actor_id"], e["feed_id"]) for e in t.events.rows]
          == [("latest_posted", "info", "discord", 7, 9)], "a Log entry with the admin: %s" % t.events.rows)
    check("“Anime news”" in t.events.rows[0]["message"], "naming the entry: " + t.events.rows[0]["message"])

    res = await t.cog.post_latest(1, feed(categories=["Anime"]), actor=ADMIN)
    check(res["ok"] and len(t.hook.sent) == 2, "posted again on a second click (it was posted before)")

    print("legacy embed feeds, disabled feeds, the panel's call")
    t = make_cog()
    res = await t.cog.post_latest(1, feed(cv2=False), actor=ADMIN)
    check(res["ok"] and "embed" in t.hook.sent[0] and t.hook.sent[0]["embed"].title == "Manga news",
          "a feed without CV2 posts its embed")
    t = make_cog()
    off = feed(enabled=False)
    panel_user = types.SimpleNamespace(id=1, name="yamisage")
    res = await t.cog.post_latest(1, off, actor=panel_user, source="panel")
    check(res["ok"] and off["enabled"] is False, "a disabled feed posts too, and stays disabled")
    check([(e["kind"], e["source"], e["actor_id"], e["actor_name"]) for e in t.events.rows]
          == [("latest_posted", "panel", 1, "yamisage")],
          "the panel's request: the bot logs it as the panel user, source panel: %s" % t.events.rows)

    print("a successful manual post ends a failed-delivery streak")
    t = make_cog()
    t.cog.stats = {1: {"News": {"delivery_failures": 2}}}
    await t.cog.post_latest(1, feed(), actor=ADMIN)
    check(t.cog.stats[1]["News"]["delivery_failures"] == 0
          and [e["kind"] for e in t.events.rows] == ["delivery_recovered", "latest_posted"],
          "streak cleared and recorded: %s" % [e["kind"] for e in t.events.rows])

    print("posting as the bot because webhooks are denied doesn't end a failed-delivery streak")
    t = make_cog(no_webhook=True)
    t.cog.stats = {1: {"News": {"delivery_failures": 2}}}
    res = await t.cog.post_latest(1, feed(), actor=ADMIN)
    chan = t.cog.bot.get_channel(5)
    check(res["ok"] and len(chan.sent) == 1 and "as the bot" in res["message"],
          "posted as the bot, and says so: " + res["message"])
    check(t.cog.stats[1]["News"]["delivery_failures"] == 2
          and [e["kind"] for e in t.events.rows] == ["latest_posted"],
          "the poller still counts it as failing: no 'posting again' entry or alert: %s"
          % [e["kind"] for e in t.events.rows])

    print("the poller is posting that entry right now: not posted twice")
    t = make_cog()
    t.repo.entries["m1"] = PostedEntry(guild_id=1, guid="m1", content_hash="h",
                                       posted_at=datetime.now(timezone.utc) - timedelta(minutes=1))
    res = await t.cog.post_latest(1, feed(), actor=ADMIN)
    check(not res["ok"] and "being posted by the regular check" in res["message"] and res["title"] == "Manga news",
          "says so: " + res["message"])
    check(not t.hook.sent and t.repo.marked == [] and t.events.rows == [], "nothing posted, recorded or logged")
    t.repo.entries["m1"].posted_at = datetime.now(timezone.utc) - timedelta(hours=1)
    res = await t.cog.post_latest(1, feed(), actor=ADMIN)
    check(res["ok"] and len(t.hook.sent) == 1,
          "an old record without a message (a post that failed long ago): posted")
    t = make_cog()
    t.repo.entries["m1"] = PostedEntry(guild_id=1, guid="m1", message_id=55, content_hash="h",
                                       posted_at=datetime.now(timezone.utc))
    res = await t.cog.post_latest(1, feed(), actor=ADMIN)
    check(res["ok"] and len(t.hook.sent) == 1, "posted moments ago (it has its message): posted again")

    print("a failed post takes back the record, so the poller still posts the entry")
    t = make_cog(hook_fail=True)
    res = await t.cog.post_latest(1, feed(), actor=ADMIN)
    check("m1" not in t.repo.entries and t.order[-1] == "forget:m1",
          "an entry this server never had is forgotten again: %s" % t.order)
    t = make_cog(hook_fail=True)
    then = datetime(2026, 12, 1, tzinfo=timezone.utc)
    t.repo.entries["m1"] = PostedEntry(guild_id=1, guid="m1", message_id=55, content_hash="old", posted_at=then)
    res = await t.cog.post_latest(1, feed(), actor=ADMIN)
    row = t.repo.entries["m1"]
    check(not res["ok"] and (row.message_id, row.content_hash, row.posted_at) == (55, "old", then),
          "one it had gets its hash and time back (an edit still shows up): %s" % row)

    print("legacy embed feeds posting as the bot: a refusal is in the Log")
    t = make_cog(channels={5: Channel(5, 1, fail=True)}, no_webhook=True)
    res = await t.cog.post_latest(1, feed(cv2=False), actor=ADMIN)
    check(not res["ok"] and res["message"] == "Couldn't post “Manga news”. The reason is in the Log."
          and [e["kind"] for e in t.events.rows] == ["post_failed"]
          and "Missing Permissions" in t.events.rows[0]["message"],
          "the message points at the Log, and the reason is there: %s" % t.events.rows)

    print("the feed is deleted while posting")
    t = make_cog(hook_fail=True, rows=())
    res = await t.cog.post_latest(1, feed(), actor=ADMIN)
    check(not res["ok"] and "deleted meanwhile" in res["message"], "says so: " + res["message"])

    print("nothing posted: the admin is told why")
    t = make_cog(channels={})
    res = await t.cog.post_latest(1, feed(), actor=ADMIN)
    check(not res["ok"] and "deleted" in res["message"] and "pick another channel" in res["message"],
          "deleted channel: " + res["message"])
    check(t.session.requests == [] and t.repo.marked == [] and t.events.rows == [],
          "nothing fetched, recorded or logged")
    t = make_cog(channels={5: Channel(5, 2)})
    res = await t.cog.post_latest(1, feed(), actor=ADMIN)
    check(not res["ok"] and "another server" in res["message"] and not t.hook.sent,
          "a channel of another server is refused: " + res["message"])
    t = make_cog(session=FakeSession(status=503))
    res = await t.cog.post_latest(1, feed(), actor=ADMIN)
    check(not res["ok"] and "Couldn't fetch the feed (HTTP 503)" in res["message"] and t.repo.marked == [],
          "fetch fails: " + res["message"])
    t = make_cog(session=FakeSession(body=EMPTY))
    res = await t.cog.post_latest(1, feed(), actor=ADMIN)
    check(not res["ok"] and "no entries" in res["message"], "empty feed: " + res["message"])
    t = make_cog()
    res = await t.cog.post_latest(1, feed(categories=["Sports"]), actor=ADMIN)
    check(not res["ok"] and "none of its 3 entries is in its categories (sports)" in res["message"]
          and not t.hook.sent, "no entry in its categories: " + res["message"])
    t = make_cog(hook_fail=True)
    res = await t.cog.post_latest(1, feed(), actor=ADMIN)
    check(not res["ok"] and res["message"] == "Couldn't post “Manga news”. The reason is in the Log.",
          "posting fails: " + res["message"])
    check([e["kind"] for e in t.events.rows] == ["post_failed"] and "Discord is down" in t.events.rows[0]["message"],
          "the reason is in the Log, and no 'posted' entry")

    print("a double click posts once")
    gate = asyncio.Event()
    t = make_cog(session=FakeSession(gate=gate))
    first = asyncio.ensure_future(t.cog.post_latest(1, feed(), actor=ADMIN))
    await asyncio.sleep(0)
    second = await t.cog.post_latest(1, feed(), actor=ADMIN)
    gate.set()
    first = await first
    check(first["ok"] and not second["ok"] and "Already posting" in second["message"] and len(t.hook.sent) == 1,
          "the second click waits for the first: " + second["message"])
    check(t.cog._posting_latest == set(), "and the feed can be posted again afterwards")

    print("an unexpected error is a message, never an exception")
    t = make_cog()

    def boom(*a):
        raise RuntimeError("cache broken")

    t.cog._delivery_channel = boom
    res = await t.cog.post_latest(1, feed(), actor=ADMIN)
    check(not res["ok"] and "cache broken" in res["message"] and t.cog._posting_latest == set(),
          "says what went wrong, and the feed isn't stuck as 'posting': " + res["message"])

    print("bot API: the panel's button")
    row = feed_row()
    t = make_cog(rows=[row])
    check(FeedCog.__cog_name__ == "FeedCog", "the API finds the cog by its name")
    bot = types.SimpleNamespace(get_cog=lambda name: t.cog if name == "FeedCog" else None, db=t.cog.bot.db)

    async def call(gid, fid, bot=bot, body=None):
        async def read_json():
            if body == "not json":
                raise json.JSONDecodeError("Expecting value", "x", 0)
            return body

        req = types.SimpleNamespace(app={"bot": bot}, match_info={"guild_id": str(gid), "feed_id": str(fid)},
                                    can_read_body=body is not None, json=read_json)
        resp = await api_server.handle_post_latest(req)
        return resp.status, json.loads(resp.text)

    status, body = await call(1, 9, body={"actor_id": "1", "actor_name": "yamisage"})
    check(status == 200 and body["ok"] and body["title"] == "Manga news" and "#feed-test" in body["message"],
          "posts and answers with the message and title: %s" % body)
    check([(e["kind"], e["source"], e["actor_id"], e["actor_name"]) for e in t.events.rows]
          == [("latest_posted", "panel", 1, "yamisage")],
          "the bot writes the Log entry as the panel user (there even if the panel stops waiting): %s"
          % t.events.rows)
    for odd in (None, "not json", ["x"], {"actor_id": "1; drop"}):
        t.events.rows.clear()
        status, body = await call(1, 9, body=odd)
        check(status == 200 and body["ok"] and t.events.rows[0]["actor_id"] is None
              and t.events.rows[0]["source"] == "panel", "no usable user (%r): posted, logged without one" % (odd,))
    sent = len(t.hook.sent)
    status, body = await call(2, 9)
    check(status == 404 and len(t.hook.sent) == sent, "another server's feed: 404, nothing posted")
    status, _ = await call(1, 99)
    check(status == 404, "unknown feed: 404")
    status, _ = await call("x", 9)
    check(status == 400, "a bad id: 400")
    status, _ = await call(1, 9, bot=types.SimpleNamespace(get_cog=lambda name: None, db=None))
    check(status == 503, "bot not ready: 503")
    check(any(r.method == "POST" and "post-latest" in r.resource.canonical
              for r in api_server.create_app(bot).router.routes()), "the route is registered")

    print("/feeds: the Post latest button")
    t = make_cog(rows=[row])
    labels = [i.label for i in fd.FeedDetailLayout(t.cog, None, feed()).walk_children()
              if isinstance(i, discord.ui.Button)]
    check("📨 Post latest" in labels, "on the feed's page: %s" % labels)

    class Resp:
        def __init__(self):
            self.deferred, self.refused = None, None

        async def defer(self, **kw):
            self.deferred = kw

        async def send_message(self, text, **kw):
            self.refused = text

    class Followup:
        def __init__(self):
            self.sent = []

        async def send(self, view=None, **kw):
            self.sent.append((view, kw))

    def interaction(admin=True):
        user = types.SimpleNamespace(id=7, display_name="Admin",
                                     guild_permissions=types.SimpleNamespace(administrator=admin))
        return types.SimpleNamespace(user=user, guild=types.SimpleNamespace(id=1), response=Resp(),
                                     followup=Followup())

    it = interaction(admin=False)
    await fd._PostLatestButton(t.cog, "News").callback(it)
    check("administrator" in (it.response.refused or "") and not t.hook.sent, "admins only")
    it = interaction()
    await fd._PostLatestButton(t.cog, "News").callback(it)
    view, kw = it.followup.sent[-1]
    check(it.response.deferred == {"ephemeral": True, "thinking": True} and kw.get("ephemeral"),
          "answers privately, after 'thinking' (fetching can take a while)")
    check("Posted the latest entry" in texts(view) and "Manga news" in texts(view) and len(t.hook.sent) == 1,
          "posted, and says so: " + texts(view))
    check([(e["kind"], e["actor_id"]) for e in t.events.rows] == [("latest_posted", 7)], "logged with the admin")
    it = interaction()
    await fd._PostLatestButton(t.cog, "Renamed meanwhile").callback(it)
    check("doesn't exist any more" in texts(it.followup.sent[-1][0]) and len(t.hook.sent) == 1,
          "a feed renamed or removed meanwhile: says so, posts nothing")
    t = make_cog(rows=[row])

    async def db_down(gid, name):
        raise RuntimeError("pool closed")

    t.repo.get_feed_by_name = db_down
    it = interaction()
    await fd._PostLatestButton(t.cog, "News").callback(it)
    check("can't be read" in texts(it.followup.sent[-1][0]) and not t.hook.sent,
          "database down: says so instead of 'thinking' forever")
    t = make_cog(rows=[row], channels={})
    it = interaction()
    await fd._PostLatestButton(t.cog, "News").callback(it)
    check("wasn't posted" in texts(it.followup.sent[-1][0]) and "deleted" in texts(it.followup.sent[-1][0]),
          "a failure says why: " + texts(it.followup.sent[-1][0]))

    print(f"\nALL PASSED ({ok_count} checks)")


asyncio.run(main())
