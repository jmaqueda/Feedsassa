"""Feed health bookkeeping in FeedCog._poll_url, without Discord or a database.

A fetch that returns nothing (HTTP error, unparseable body, network error)
counts as a failure, with the reason kept for the log; a fresh parse or a 304
that reuses the last parse resets the count.

Run: python tests/test_health.py /path/to/Tausendsassa
"""
import asyncio
import logging
import socket
import sys
import types
from pathlib import Path

REPO = Path(sys.argv[1]).resolve()
sys.path.insert(0, str(REPO))

import aiohttp
from aiohttp import web

from cogs.feeds import FeedCog
from core import feeds_rss as rss
from core.feeds_config import FAILURE_THRESHOLD

ok_count = 0


def check(cond, msg):
    global ok_count
    if not cond:
        raise AssertionError(msg)
    ok_count += 1
    print("  ok -", msg)


RSS = (b'<?xml version="1.0"?><rss version="2.0"><channel><title>T</title>'
       b'<link>http://example.com</link><description>d</description>'
       b'<item><title>A</title><link>http://example.com/a</link><guid>a</guid></item>'
       b'</channel></rss>')


class Cache:
    def __init__(self):
        self.store = {}
        self.broken = False

    async def get_feed_cache_dict(self, url):
        if self.broken:
            raise RuntimeError("db down")
        return self.store.get(url)

    async def set_feed_cache(self, url, etag=None, last_modified=None, content_hash=None):
        self.store[url] = {"etag": etag, "last_modified": last_modified}


class Feeds:
    def __init__(self):
        self.resets = 0
        self.increments = 0

    async def reset_failure_count(self, feed_id):
        self.resets += 1

    async def increment_failure_count(self, feed_id):
        self.increments += 1
        return self.increments

    async def get_entry(self, guild_id, guid):
        # Already posted, no stored hash: no embed is built (no network).
        return types.SimpleNamespace(content_hash=None)

    async def mark_entry_posted(self, *a, **kw):
        pass


class Events:
    """Stands in for db.events (the web panel Log)."""

    def __init__(self):
        self.rows = []

    async def add(self, guild_id, level, kind, message, feed_id=None, feed_name=None, **who):
        self.rows.append({"guild_id": guild_id, "level": level, "kind": kind,
                          "message": message, "feed_id": feed_id, "feed_name": feed_name, **who})

    def kinds(self):
        return [r["kind"] for r in self.rows]


class Records(logging.Handler):
    def __init__(self):
        super().__init__()
        self.records = []

    def emit(self, record):
        self.records.append(record)

    def at(self, level, text):
        return [r for r in self.records if r.levelno == level and text in r.getMessage()]


async def main():
    state = {"mode": "404", "hits": []}

    async def handler(request):
        state["hits"].append((state["mode"], request.headers.get("If-None-Match")))
        mode = state["mode"]
        if mode == "404":
            return web.Response(status=404)
        if mode == "garbage":
            return web.Response(body=b"this is not a feed <<<", content_type="text/plain")
        if mode == "always304":
            return web.Response(status=304)
        if request.headers.get("If-None-Match") == '"v1"':
            return web.Response(status=304)
        return web.Response(body=RSS, content_type="application/rss+xml", headers={"ETag": '"v1"'})

    app = web.Application()
    app.router.add_get("/feed", handler)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]
    url = f"http://127.0.0.1:{port}/feed"

    with socket.socket() as s:  # a port nothing listens on
        s.bind(("127.0.0.1", 0))
        dead_url = f"http://127.0.0.1:{s.getsockname()[1]}/feed"

    db = types.SimpleNamespace(cache=Cache(), feeds=Feeds(), events=Events())
    log = logging.getLogger("test.health")
    log.setLevel(logging.DEBUG)
    log.propagate = False
    rec = Records()
    log.addHandler(rec)
    notices = []

    async def notify(guild_id, feed_cfg, icon, text):
        notices.append((guild_id, feed_cfg.get("name"), icon, text))

    stub = types.SimpleNamespace(log=log, bot=types.SimpleNamespace(db=db), _notify_monitor=notify)
    session = aiohttp.ClientSession()

    stats = {}

    async def poll(u=url):
        cfg = {"name": "T", "id": 7, "feed_url": u, "max_items": 3}
        await FeedCog._poll_url(stub, u, [(1, cfg, stats)], session)
        return stats["T"]

    print(f"HTTP errors count as failures (threshold {FAILURE_THRESHOLD})")
    st = await poll()
    check(st["failures"] == 1, "HTTP 404 counts as a failed poll")
    check(db.feeds.increments == 1 and db.feeds.resets == 0,
          "failure_count incremented, not reset")
    check(st["last_success"] is None, "no last_success for a failed poll")
    check(rss.last_fetch_error.get(url) == "HTTP 404", "reason kept: HTTP 404")
    for _ in range(FAILURE_THRESHOLD - 1):
        st = await poll()
    warned = rec.at(logging.WARNING, "failed")
    check(st["failures"] == FAILURE_THRESHOLD and len(warned) == 1,
          "one warning when the threshold is reached")
    check("HTTP 404" in warned[0].getMessage(), "the warning names the reason")
    await poll()
    check(len(rec.at(logging.WARNING, "failed")) == 1, "no repeat warning on later failures")
    ev = db.events.rows
    check(db.events.kinds() == ["fetch_failing"], "one Log event for the outage: %s" % db.events.kinds())
    check(ev[0]["level"] == "warning" and "HTTP 404" in ev[0]["message"]
          and ev[0]["feed_id"] == 7 and ev[0]["feed_name"] == "T" and ev[0]["guild_id"] == 1,
          "the Log event names the reason, feed and guild")
    check(len(notices) == 1 and notices[0][:2] == (1, "T") and "HTTP 404" in notices[0][3],
          "one monitor notice for the outage, with the reason: %s" % notices)

    print("recovery")
    state["mode"] = "ok"
    st = await poll()
    check(st["failures"] == 0 and st["last_success"] is not None, "a fresh parse resets the count")
    check(db.feeds.resets == 1, "failure_count reset in the database")
    check(len(rec.at(logging.INFO, "fetching again")) == 1, "recovery logged once")
    check(db.events.kinds() == ["fetch_failing", "fetch_recovered"]
          and db.events.rows[-1]["level"] == "info", "recovery recorded in the Log")
    check(len(notices) == 2 and "fetching again" in notices[1][3], "and one monitor notice for it")
    check(url not in rss.last_fetch_error, "reason cleared on success")

    print("304 Not Modified")
    st = await poll()
    check(state["hits"][-1] == ("ok", '"v1"'), "conditional request sent with the ETag")
    check(st["failures"] == 0 and db.feeds.resets == 2, "304 reusing the last parse is a success")
    rss._last_parsed.pop(url)  # as after a restart
    n = len(state["hits"])
    st = await poll()
    check([h[1] for h in state["hits"][n:]] == ['"v1"', None],
          "304 without a parse in memory refetches unconditionally")
    check(st["failures"] == 0 and db.feeds.resets == 3, "and that refetch is a success")

    state["mode"] = "always304"
    rss._last_parsed.pop(url)
    st = await poll()
    check(st["failures"] == 1, "304 to an unconditional request is a failure")
    check("unconditional" in rss.last_fetch_error.get(url, ""), "reason kept for it")

    print("other failures")
    state["mode"] = "garbage"
    st = await poll()
    check(st["failures"] == 2, "unparseable body is a failure")
    check(rss.last_fetch_error.get(url, "").startswith("unparseable feed"), "reason: unparseable feed")

    stats.clear()
    st = await poll(dead_url)
    check(st["failures"] == 1, "connection refused is a failure")
    check(rss.last_fetch_error.get(dead_url, "").startswith("fetch failed"), "reason: fetch failed")

    stats.clear()
    db.cache.broken = True
    st = await poll()
    check(st["failures"] == 1, "an exception raised by fetch_parsed is still a failure")
    db.cache.broken = False

    await session.close()
    await runner.cleanup()
    print(f"\nALL PASSED ({ok_count} checks)")


asyncio.run(main())
