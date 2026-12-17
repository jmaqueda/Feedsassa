"""The bot only downloads from public internet addresses, and never past a size
limit (core/net_guard.py): feed URLs, entry links and image URLs come from
server admins and feed authors, while the bot runs next to the database, the
panel and the host's home network. Also: feed cards can't ping anyone or hide
a different link in their title.

Local test servers listen on 127.0.0.1, which the guard refuses; tests that
need to reach one count 127.0.0.1 alone as public (allow_loopback).

Run: python tests/test_net_guard.py /path/to/Tausendsassa
"""
import asyncio
import gzip
import socket
import sys
import threading
import time
import types
from pathlib import Path

REPO = Path(sys.argv[1]).resolve()
sys.path.insert(0, str(REPO))

import aiohttp
import discord
import feedparser
from aiohttp import web

from core import net_guard
from core import feeds_rss as rss
from core import feeds_thumbnails as th
from core import feeds_cv2

ok_count = 0


def check(cond, msg):
    global ok_count
    if not cond:
        raise AssertionError(msg)
    ok_count += 1
    print(f"  ok - {msg}")


REAL_IS_PUBLIC = net_guard.is_public


class allow_loopback:
    """Within: 127.0.0.1 counts as public (127.0.0.2 and the rest don't)."""
    def __enter__(self):
        net_guard.is_public = lambda a: a == "127.0.0.1" or REAL_IS_PUBLIC(a)

    def __exit__(self, *exc):
        net_guard.is_public = REAL_IS_PUBLIC


def raises(fn, kind):
    try:
        fn()
    except kind as exc:
        return exc
    return None


async def araises(coro, kind=Exception):
    try:
        await coro
    except kind as exc:
        return exc
    return None


print("which addresses are public")
for address, public in [
    ("8.8.8.8", True), ("2606:4700:4700::1111", True),
    ("192.168.1.254", False), ("192.168.1.1", False), ("10.0.0.5", False), ("172.18.0.2", False),
    ("127.0.0.1", False), ("0.0.0.0", False), ("169.254.169.254", False), ("100.64.0.1", False),
    ("::1", False), ("fc00::1", False), ("fe80::1", False), ("::ffff:192.168.1.1", False),
    ("224.0.0.1", False), ("not an address", False),
]:
    check(net_guard.is_public(address) is public, f"{address}: {'public' if public else 'refused'}")

print("URLs checked before any request")
check(raises(lambda: net_guard.check_url("https://example.com/feed"), Exception) is None, "a public name passes")
for url in ["ftp://example.com/feed", "file:///etc/passwd", "gopher://x/", "http:///nohost",
            "http://192.168.1.254:11325/", "http://[::1]:8090/api", "http://169.254.169.254/latest/"]:
    check(isinstance(raises(lambda: net_guard.check_url(url), Exception), net_guard.BlockedAddress),
          f"refused: {url}")


async def start(handlers, host="127.0.0.1"):
    app = web.Application()
    hits = []

    def wrap(fn):
        async def handler(request):
            hits.append((request.path, request.headers.get("Host")))
            return await fn(request)
        return handler
    for path, fn in handlers.items():
        app.router.add_get(path, wrap(fn))
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, host, 0)
    await site.start()
    return runner, site._server.sockets[0].getsockname()[1], hits


BIG = b"x" * (2 * 1024 * 1024)
FEED = b"""<?xml version="1.0"?><rss version="2.0"><channel><title>T</title>
<item><title>One</title><link>https://example.com/1</link><guid>1</guid></item></channel></rss>"""
PAGE = '<html><head><meta property="og:image" content="https://cdn.example.com/og.jpg"></head></html>'


async def chunked_big(request):
    resp = web.StreamResponse()
    resp.enable_chunked_encoding()
    await resp.prepare(request)
    for _ in range(32):
        await resp.write(b"y" * 65536)
    await resp.write_eof()
    return resp


async def gzip_bomb(request):  # 30 KB on the wire, 30 MB unpacked
    return web.Response(body=gzip.compress(b"\0" * (30 * 1024 * 1024)),
                        headers={"Content-Encoding": "gzip", "Content-Type": "application/rss+xml"})


async def slow_body(request):
    # The page's head at once, then a byte every 0.2 s for a minute.
    resp = web.StreamResponse(headers={"Content-Type": "text/html"})
    await resp.prepare(request)
    await resp.write(PAGE.encode())
    try:
        for _ in range(300):
            await asyncio.sleep(0.2)
            await resp.write(b" ")
    except Exception:
        pass
    return resp


async def trickle_headers(reader, writer):
    # A status line and headers a byte at a time, 0.2 s apart: no single read
    # waits long, so only a limit on the whole request ends it.
    try:
        for b in b"HTTP/1.1 200 OK\r\nContent-Type: text/html\r\nX-Slow: " + b"y" * 1000:
            writer.write(bytes([b]))
            await writer.drain()
            await asyncio.sleep(0.2)
    except Exception:
        pass
    finally:
        writer.close()


async def main():
    trickler = await asyncio.start_server(trickle_headers, "127.0.0.1", 0)
    slow_port = trickler.sockets[0].getsockname()[1]
    runner, port, hits = await start({
        "/slow": slow_body,
        "/feed": lambda r: asyncio.sleep(0, web.Response(body=FEED, content_type="application/rss+xml")),
        "/big": lambda r: asyncio.sleep(0, web.Response(body=BIG)),
        "/chunked": chunked_big,
        "/bomb": gzip_bomb,
        "/page": lambda r: asyncio.sleep(0, web.Response(text=PAGE, content_type="text/html")),
        "/bigpage": lambda r: asyncio.sleep(0, web.Response(text=PAGE + "z" * (3 * 1024 * 1024),
                                                             content_type="text/html")),
        "/to-private": lambda r: asyncio.sleep(0, web.HTTPFound(f"http://127.0.0.2:{r.url.port}/secret")),
        "/to-page": lambda r: asyncio.sleep(0, web.HTTPFound("/page")),
        "/loop": lambda r: asyncio.sleep(0, web.HTTPFound("/loop")),
        "/secret": lambda r: asyncio.sleep(0, web.Response(text="internal")),
    }, host="0.0.0.0")
    base = f"http://127.0.0.1:{port}"
    try:
        print("public_session refuses private addresses, redirects included")
        async with net_guard.public_session() as s:
            exc = await araises(s.get(f"{base}/feed"))
            check(isinstance(exc, net_guard.BlockedAddress), f"an IP address on this machine: refused ({exc!r})")
            exc = await araises(s.get(f"http://localhost:{port}/feed"))
            check(net_guard.refusal(exc) and "localhost isn't a public internet address" in net_guard.refusal(exc),
                  f"a name resolving to this machine: refused ({exc!r})")
            check(hits == [], "nothing reached the server")
            with allow_loopback():
                async with s.get(f"{base}/feed") as r:
                    check(r.status == 200, "an allowed address works")
                hits.clear()
                exc = await araises(s.get(f"{base}/to-private"))
                check(isinstance(exc, net_guard.BlockedAddress) and "127.0.0.2" in str(exc),
                      "a redirect to a private address is refused")
                check([h[0] for h in hits] == ["/to-private"], "the private address was never contacted")

        print("_fetch_feed: the same refusal whether anything listens there or not")
        async with net_guard.public_session() as s:
            closed = socket.socket()
            closed.bind(("127.0.0.1", 0))
            closed_url = f"http://127.0.0.1:{closed.getsockname()[1]}/feed"
            closed.close()
            reasons = []
            for url in (f"{base}/feed", closed_url):
                check(await rss._fetch_feed(url, s, force=True) is None, f"not fetched: {url}")
                reasons.append(rss.last_fetch_error[url].replace(url, "URL"))
            check("isn't a public internet address" in reasons[0], f"says why: {reasons[0]}")
            check(reasons[0].split(":")[-1] == reasons[1].split(":")[-1],
                  "an open and a closed port give the same answer")

        print("size limits")
        with allow_loopback():
            async with net_guard.public_session() as s:
                for path, why in [("/big", "Content-Length over the limit"), ("/chunked", "no length, streamed"),
                                  ("/bomb", "gzip that unpacks past the limit")]:
                    async with s.get(base + path) as r:
                        exc = await araises(net_guard.read_capped(r, 1024 * 1024), net_guard.TooLarge)
                    check(exc is not None, f"refused: {why}")
                async with s.get(f"{base}/feed") as r:
                    check(await net_guard.read_capped(r, 1024 * 1024) == FEED, "a small body is read whole")
                saved = net_guard.FEED_MAX_BYTES
                net_guard.FEED_MAX_BYTES = 1024 * 1024
                try:
                    check(await rss._fetch_feed(f"{base}/big", s, force=True) is None, "_fetch_feed: too large")
                    check("larger than the 1 MB limit" in rss.last_fetch_error[f"{base}/big"],
                          f"says why: {rss.last_fetch_error[f'{base}/big']}")
                    result = await rss._fetch_feed(f"{base}/feed", s, force=True)
                    check(result and result[0].entries[0].title == "One", "_fetch_feed parses a normal feed")
                finally:
                    net_guard.FEED_MAX_BYTES = saved

        print("get_page (article pages, blocking, in a thread)")
        exc = await asyncio.to_thread(raises, lambda: net_guard.get_page(f"{base}/page"), Exception)
        check(isinstance(exc, net_guard.BlockedAddress), "a private address is refused")
        check(await asyncio.to_thread(th._fetch_og_image_from_url, f"{base}/page") is None,
              "the og:image lookup gets nothing from it")
        with allow_loopback():
            hits.clear()
            page = await asyncio.to_thread(net_guard.get_page, f"{base}/page", {"User-Agent": "t"})
            check(page.status == 200 and "og:image" in page.text, "a page is fetched")
            check(page.headers.get("Content-Type", "").startswith("text/html"), "headers ignore case")
            check(hits[-1][1] == f"127.0.0.1:{port}", f"Host header names the URL's host: {hits[-1][1]}")
            page = await asyncio.to_thread(net_guard.get_page, f"{base}/to-page")
            check(page.url.endswith("/page") and "og:image" in page.text, "a redirect to an allowed page is followed")
            hits.clear()
            exc = await asyncio.to_thread(raises, lambda: net_guard.get_page(f"{base}/to-private"), Exception)
            check(isinstance(exc, net_guard.BlockedAddress), "a redirect to a private address is refused")
            check([h[0] for h in hits] == ["/to-private"], "the private address was never contacted")
            exc = await asyncio.to_thread(raises, lambda: net_guard.get_page(f"{base}/loop"), Exception)
            check(isinstance(exc, OSError) and "redirects" in str(exc), "endless redirects stop")
            page = await asyncio.to_thread(net_guard.get_page, f"{base}/bigpage", None, 10, 1024 * 1024)
            check(len(page.text) <= 1024 * 1024 and "og:image" in page.text,
                  "a big page is read up to the limit only")
            og = await asyncio.to_thread(th._fetch_og_image_from_url, f"{base}/page")
            check(og == "https://cdn.example.com/og.jpg", "the og:image lookup works through it")
            began = time.monotonic()
            page = await asyncio.to_thread(net_guard.get_page, f"{base}/slow", None, 1.5)
            took = time.monotonic() - began
            check(took < 3 and "og:image" in page.text,
                  f"a page sent a byte at a time stops at the time limit, with what came: {took:.1f} s")
            began = time.monotonic()
            exc = await asyncio.to_thread(raises, lambda: net_guard.get_page(
                f"http://127.0.0.1:{slow_port}/", timeout=1.5), Exception)
            took = time.monotonic() - began
            check(isinstance(exc, TimeoutError) and took < 3,
                  f"headers sent a byte at a time stop at the time limit too: {type(exc).__name__}, {took:.1f} s")
            await asyncio.sleep(0.2)
            timers = [t for t in threading.enumerate() if isinstance(t, threading.Timer)]
            check(not timers, f"no deadline timers are left running: {timers}")
        check(isinstance(raises(lambda: net_guard.get_page("ftp://example.com/x"), Exception),
                         net_guard.BlockedAddress), "only http(s)")
    finally:
        await runner.cleanup()
        trickler.close()


asyncio.run(main())

print("feed cards: no pings, no hidden links")
from cogs.feeds import NO_MENTIONS
check(not NO_MENTIONS.everyone and NO_MENTIONS.users is False and NO_MENTIONS.roles is False,
      "feed posts allow no mentions (@everyone, users, roles)")
view = feeds_cv2.build_entry_view({"title": "Free](https://evil.example) [x", "url": "https://real.example/a",
                                   "description": ""}, "Feed")
first = next(item for item in view.walk_children() if isinstance(item, discord.ui.TextDisplay))
check(first.content == "## [Free(https://evil.example) x](https://real.example/a)",
      f"a title's brackets are dropped, so it can't link elsewhere: {first.content}")


def card_parts(entry):
    view = feeds_cv2.build_entry_view(dict({"description": ""}, **entry), "Feed")
    texts = [i.content for i in view.walk_children() if isinstance(i, discord.ui.TextDisplay)]
    opens = [i.url for i in view.walk_children() if isinstance(i, discord.ui.Button) and i.label == "Open"]
    return texts, opens


sneaky = "https://good.example/a)[Login](https://evil.example/x"
texts, opens = card_parts({"title": "News", "url": sneaky})
check(texts[0] == "## [News](https://good.example/a%29%5BLogin%5D%28https://evil.example/x)",
      f"a URL can't close the title link and add its own: {texts[0]}")
check(opens == [sneaky], "the Open button keeps a URL Discord accepts as the feed gave it")
texts, _ = card_parts({"title": "News", "url": "https://en.wikipedia.org/wiki/Foo_(bar) x<y>" + chr(92) + "\"'`"})
check(texts[0] == "## [News](https://en.wikipedia.org/wiki/Foo_%28bar%29%20x%3Cy%3E%5C%22%27%60)",
      f"parentheses, spaces, angle brackets, quotes and backslashes are encoded: {texts[0]}")
texts, _ = card_parts({"title": "News", "url": "https://example.com/plain?a=1&b=2#top"})
check(texts[0] == "## [News](https://example.com/plain?a=1&b=2#top)", "an ordinary URL is unchanged")
texts, opens = card_parts({"title": "News", "url": "javascript:alert(1)"})
check(texts[0] == "## News" and opens == [], "a URL that isn't http(s) gets no link and no Open button")
texts, _ = card_parts({"title": "News", "url": "https://real.example/a",
                       "_author_name": "[Official notice](https://evil.example)\n## Big"})
byline = next(t for t in texts if t.startswith("-# "))
check(byline == "-# Posted by Official notice(https://evil.example) ## Big",
      f"an author can't add a link or a new line: {byline}")

print("entry links Discord accepts (a URL it can't parse fails the whole message)")
odd = "https://example.com/news/a b/\u00fcn\u00ef?q=x y&p=100%off#sec two"
fixed = "https://example.com/news/a%20b/%C3%BCn%C3%AF?q=x%20y&p=100%25off#sec%20two"
check(rss.link_for_discord(odd) == fixed, f"spaces, letters like \u00fc and a bare % are encoded: {rss.link_for_discord(odd)}")
check(rss.link_for_discord(fixed) == fixed, "encoding twice changes nothing")
check(rss.link_for_discord(sneaky) == sneaky, "a URL's own punctuation stays")
check(rss.link_for_discord("https://b\u00fccher.example/a b") == "https://b\u00fccher.example/a%20b",
      "the host is left alone")
texts, opens = card_parts({"title": "News", "url": odd})
check(opens == [fixed] and texts[0] == f"## [News]({fixed})",
      f"the card's Open button and title link get the encoded URL: {opens}")
saved_thumb = rss.find_thumbnail
rss.find_thumbnail = lambda entry, adult_filter: None  # no article-page lookup in this test
try:
    parsed = feedparser.parse("""<?xml version="1.0"?><rss version="2.0"><channel><title>T</title>
<item><title>Spaced</title><link>https://example.com/a b</link><guid>s1</guid></item></channel></rss>""")
    embed = rss._create_embed(parsed.entries[0], {"embed_template": {"title": "{title}", "url": "{link}",
                                                                      "video_followups": False}})
finally:
    rss.find_thumbnail = saved_thumb
check(embed["url"] == "https://example.com/a%20b",
      f"a classic embed's link is encoded too: {embed['url']}")

print(f"\nAll {ok_count} checks passed.")
