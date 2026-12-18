"""Exercise the ANN category filter + image attachment changes without Discord/DB.

Run: python3 /home/claude/tests/test_ann.py /path/to/Tausendsassa
"""
import asyncio
import email.utils
import sys
import types
from datetime import datetime, timezone
from pathlib import Path

REPO = Path(sys.argv[1]).resolve()
sys.path.insert(0, str(REPO))
HERE = Path(__file__).resolve().parent

import feedparser
from aiohttp import web
import aiohttp
import discord

from core import feeds_rss as rss
from core import feeds_cv2

ok_count = 0


def check(cond, msg):
    global ok_count
    if not cond:
        raise AssertionError(msg)
    ok_count += 1
    print("  ok -", msg)


# ── Fixture ────────────────────────────────────────────────────────
now_rfc = email.utils.format_datetime(datetime.now(timezone.utc))
xml = (HERE / "ann_fixture.xml").read_text().replace("PUBDATE", now_rfc)
parsed = feedparser.parse(xml.encode())
check(not parsed.bozo, "fixture parses without bozo")
check([t.term for t in parsed.entries[2].tags] == ["Korean", "Animation", "AI"],
      "feedparser exposes multiple <category> as entry.tags")

OG = "https://www.animenewsnetwork.com/thumbnails/crop600x315gEJ/cms/news.10/244311/04-1.png.jpg"
rss.find_thumbnail = lambda entry, adult_filter: OG  # no network: pretend og:image lookup succeeded


class FakeFeedsRepo:
    def __init__(self):
        self.marked = []

    async def get_entry(self, guild_id, guid):
        return None

    async def mark_entry_posted(self, guild_id, guid, *a, **kw):
        self.marked.append(guid)


def fake_db():
    return types.SimpleNamespace(feeds=FakeFeedsRepo())


def ids(embeds):
    return [e["guid"].rsplit(".", 1)[-1] for e in embeds]


async def test_filter():
    print("category filter")
    from core.feeds_config import create_standard_embed_template
    base = create_standard_embed_template("ANN", 0x2E51A2)
    base["cv2"] = True

    cfg = {"feed_url": "https://www.animenewsnetwork.com/news/rss.xml?ann-edition=us",
           "max_items": 3, "embed_template": dict(base)}
    out = await rss.extract_new_embeds(parsed, cfg, 1, fake_db())
    check(ids(out) == ["244307", "244293", "244244"], f"no filter -> first 3 items {ids(out)}")

    cfg["embed_template"] = dict(base, categories=["Anime", "Manga"])
    db = fake_db()
    out = await rss.extract_new_embeds(parsed, cfg, 1, db)
    check(ids(out) == ["244311", "244281", "244083"],
          f"Anime/Manga filter applied before max_items slice {ids(out)}")
    check(db.feeds.marked == ["https://www.animenewsnetwork.com/cms/.244311",
                              "https://www.animenewsnetwork.com/cms/.244281",
                              "https://www.animenewsnetwork.com/cms/.244083"],
          "filtered-out items are not marked as posted (stay eligible if filter changes)")
    check(all("categories" not in e for e in out), "categories key not leaked into embed dict")
    check(out[0]["image"]["url"] == OG, "og:image still flows into embed image")

    cfg["embed_template"] = dict(base, categories=" anime ,MANGA")
    out = await rss.extract_new_embeds(parsed, cfg, 1, fake_db())
    check(ids(out) == ["244311", "244281", "244083"], "comma string + case-insensitive works")

    cfg["embed_template"] = dict(base, categories=["Anime"], )
    cfg["max_items"] = 10
    out = await rss.extract_new_embeds(parsed, cfg, 1, fake_db())
    check(ids(out) == ["244311", "244281"], "multi-category item matches if any category matches")


# ── Local image server standing in for ANN ─────────────────────────
JPEG = b"\xff\xd8\xff\xe0" + b"x" * 2000


async def start_server():
    hits = []

    async def handler(request):
        p = request.path
        hits.append((p, request.headers.get("Referer"), request.headers.get("User-Agent")))
        if "/missing1200/" in p and "crop1200x630" in p:
            return web.Response(status=404)
        if "/challenge/" in p:
            return web.Response(status=403, text="<html>Just a moment...</html>", content_type="text/html")
        if "/png/" in p:
            return web.Response(body=b"\x89PNG....", content_type="image/png")
        return web.Response(body=JPEG, content_type="image/jpeg")

    app = web.Application()
    app.router.add_get("/{tail:.*}", handler)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]
    return runner, f"http://127.0.0.1:{port}", hits


async def test_download():
    print("image download")
    check(feeds_cv2.needs_image_attachment(OG), "www.animenewsnetwork.com needs attachment")
    check(feeds_cv2.needs_image_attachment("https://cdn.animenewsnetwork.com/x.jpg"), "cdn subdomain too")
    check(not feeds_cv2.needs_image_attachment("https://i.redd.it/abc.jpg"), "other hosts untouched")
    check(not feeds_cv2.needs_image_attachment("https://evil-animenewsnetwork.com/x.jpg"), "no suffix spoofing")
    check(feeds_cv2._image_candidates(OG)[0].endswith("/thumbnails/crop1200x630gEJ/cms/news.10/244311/04-1.png.jpg"),
          "og crop600x315 upgraded to crop1200x630 first")

    runner, base, hits = await start_server()
    try:
        async with aiohttp.ClientSession() as s:
            u = f"{base}/animenewsnetwork.com/thumbnails/crop600x315gEJ/a.jpg"
            att = await feeds_cv2.fetch_image_attachment(u, s, referer="https://ann/article")
            check(att and att[0] == "attachment://feed_image.jpg" and att[1].getvalue() == JPEG,
                  "downloads JPEG as attachment://feed_image.jpg")
            check("crop1200x630" in hits[-1][0] and hits[-1][1] == "https://ann/article",
                  "fetched the 1200x630 variant with Referer")

            hits.clear()
            u = f"{base}/missing1200/animenewsnetwork.com/thumbnails/crop600x315gEJ/a.jpg"
            att = await feeds_cv2.fetch_image_attachment(u, s)
            check(att is not None and "crop600x315" in hits[-1][0] and len(hits) == 2,
                  "falls back to original og:image when 1200 variant 404s")

            att = await feeds_cv2.fetch_image_attachment(f"{base}/challenge/x.jpg", s)
            check(att is None, "HTML challenge page -> None (no broken tile)")

            att = await feeds_cv2.fetch_image_attachment(f"{base}/png/x.png", s)
            check(att[0] == "attachment://feed_image.png", "extension follows content-type")
    finally:
        await runner.cleanup()


def gallery_media(view):
    out = []
    for item in view.walk_children():
        if isinstance(item, discord.ui.MediaGallery):
            out += [i.media.url for i in item.items]
    return out


async def test_post_cv2():
    print("_post_cv2 end to end (stub webhook)")
    from cogs.feeds import FeedCog as FeedsCog

    runner, base, hits = await start_server()
    feeds_cv2.ATTACH_IMAGE_HOSTS = ("animenewsnetwork.com", "127.0.0.1")
    try:
        session = aiohttp.ClientSession()

        class Hook:
            def __init__(self, fail_edit=False, fail_send=False):
                self.calls = []
                self.fail_edit, self.fail_send = fail_edit, fail_send

            async def send(self, **kw):
                files = kw.get("files") or []
                self.calls.append(("send", kw, [(f.filename, f.fp.read()) for f in files]))
                if self.fail_send:
                    raise discord.HTTPException(types.SimpleNamespace(status=400, reason="x"), "refused")
                return types.SimpleNamespace(id=999, publish=None)

            async def delete_message(self, message_id):
                self.calls.append(("delete", message_id, []))

            async def edit_message(self, message_id, **kw):
                files = kw.get("attachments") or []
                self.calls.append(("edit", kw, [(f.filename, f.fp.read()) for f in files]))
                if self.fail_edit:
                    raise discord.HTTPException(types.SimpleNamespace(status=400, reason="x"), "boom")

        hook = Hook()
        stub = types.SimpleNamespace(
            log=__import__("logging").getLogger("t"),
            bot=types.SimpleNamespace(db=fake_db()),
        )

        async def get_session():
            return session

        async def get_hook(channel, name):
            return stub.hook

        stub._get_session = get_session
        stub.get_or_create_webhook = get_hook
        stub._post_raw_video_url = None
        stub._entry_label = FeedsCog._entry_label  # names the entry in a post_failed Log entry
        stub._post_video_followup = types.MethodType(FeedsCog._post_video_followup, stub)
        stub.hook = hook

        cfg = {"name": "ANN", "color": 0x2E51A2, "id": 1}
        channel = types.SimpleNamespace(id=42)
        img = f"{base}/animenewsnetwork.com/thumbnails/crop600x315gEJ/a.jpg"

        def entry(**extra):
            d = {"title": "Witch Anime Casts Takahashi", "url": "https://www.animenewsnetwork.com/news/x/.1",
                 "description": "desc", "timestamp": "2026-11-29T00:00:00Z",
                 "image": {"url": img}, "guid": "g1", "entry_link": "https://www.animenewsnetwork.com/news/x/.1",
                 "is_update": False}
            d.update(extra)
            return d

        posts, _ = await FeedsCog._post_cv2(stub, 1, cfg, channel, [entry()])
        kind, kw, files = hook.calls[-1]
        check(posts == 1 and kind == "send", "new post sent")
        check(files == [("feed_image.jpg", JPEG)], "image uploaded as feed_image.jpg")
        check(gallery_media(kw["view"]) == ["attachment://feed_image.jpg"], "MediaGallery references the attachment")
        none = discord.AllowedMentions.none()
        check(kw.get("allowed_mentions") is not None and kw["allowed_mentions"].to_dict() == none.to_dict(),
              "the card is sent with mentions off (entry text can't ping)")

        hook.calls.clear()
        e = entry(image={"url": f"{base}/challenge/x.jpg"})
        await FeedsCog._post_cv2(stub, 1, cfg, channel, [e])
        kind, kw, files = hook.calls[-1]
        check(files == [] and gallery_media(kw["view"]) == [], "download failure -> post without image, not a broken tile")

        hook.calls.clear()
        e = entry(image={"url": "https://i.redd.it/abc.jpg"})
        await FeedsCog._post_cv2(stub, 1, cfg, channel, [e])
        kind, kw, files = hook.calls[-1]
        check(files == [] and gallery_media(kw["view"]) == ["https://i.redd.it/abc.jpg"], "other feeds still hotlink")

        hook.calls.clear()
        banners = [f"https://assets.isthereanydeal.com/{i}/banner600.jpg?t=1" for i in range(12)]
        e = entry(image={"url": banners[0]}, _gallery_images=banners[:7])
        await FeedsCog._post_cv2(stub, 1, cfg, channel, [e])
        kind, kw, files = hook.calls[-1]
        check(files == [] and gallery_media(kw["view"]) == banners[:7], "a bundle's banners all go in the card")
        e = entry(image={"url": banners[0]}, _gallery_images=banners)
        posts, _ = await FeedsCog._post_cv2(stub, 1, cfg, channel, [e])
        kind, kw, files = hook.calls[-1]
        check(posts == 1 and gallery_media(kw["view"]) == banners[:10], "the first 10, Discord's limit for one gallery")

        hook.calls.clear()
        await FeedsCog._post_cv2(stub, 1, cfg, channel, [entry(is_update=True, message_info=(555, 42))])
        kind, kw, files = hook.calls[-1]
        check(kind == "edit" and files == [("feed_image.jpg", JPEG)], "edits re-attach the image")
        check(kw.get("allowed_mentions") is not None and kw["allowed_mentions"].to_dict() == none.to_dict(),
              "edits too")

        stub.hook = Hook(fail_edit=True)
        await FeedsCog._post_cv2(stub, 1, cfg, channel, [entry(is_update=True, message_info=(555, 42))])
        kinds = [c[0] for c in stub.hook.calls]
        check(kinds[:2] == ["edit", "send"] and stub.hook.calls[1][2] == [("feed_image.jpg", JPEG)],
              "failed edit -> fresh send still carries the full image")
        check(kinds == ["edit", "send", "delete"] and stub.hook.calls[2][1] == 555,
              "the old card is deleted after the new one is out, not before")

        stub.hook = Hook(fail_edit=True, fail_send=True)
        posts, updates = await FeedsCog._post_cv2(stub, 1, cfg, channel, [entry(is_update=True, message_info=(555, 42))])
        kinds = [c[0] for c in stub.hook.calls]
        check(kinds == ["edit", "send"] and (posts, updates) == (0, 0),
              "Discord refuses the edit and the new card: the old card stays (nothing deleted)")
        await session.close()
    finally:
        await runner.cleanup()


def test_dashboard():
    print("dashboard UI")
    from core import feeds_dashboard as fd
    feed = {"name": "ANN", "feed_url": "https://www.animenewsnetwork.com/news/rss.xml?ann-edition=us",
            "channel_id": 1, "embed_template": {"cv2": True, "color": 0x2E51A2, "categories": ["Anime", "Manga"]}}
    m = fd._CategoriesModal(cog=None, feed=feed)
    check(m.cats_field.default == "Anime, Manga", "modal pre-fills current filter")
    check(len(m.cats_field.label) <= 45, f"TextInput label within 45 chars ({len(m.cats_field.label)})")
    view = fd.FeedDetailLayout(cog=None, guild=None, feed=feed)
    texts = [i.content for i in view.walk_children() if isinstance(i, discord.ui.TextDisplay)]
    check(any("Categories: Anime, Manga" in t for t in texts), "detail view shows the filter")
    labels = [i.label for i in view.walk_children() if isinstance(i, discord.ui.Button)]
    check("🏷️ Categories" in labels, "Categories button present")
    view.to_components()  # raises if layout limits are violated


async def main():
    await test_filter()
    await test_download()
    await test_post_cv2()
    test_dashboard()
    print(f"\nALL PASSED ({ok_count} checks)")


asyncio.run(main())
