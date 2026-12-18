"""YouTube detection + posting for the user's feeds (markup copied from live pages, 2026-11-29).

Run: DISCORD_TOKEN=x DB_PASSWORD=x python3 test_video.py /path/to/Tausendsassa
"""
import asyncio
import email.utils
import logging
import sys
import types
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(sys.argv[1]).resolve()))
import aiohttp
import discord
import feedparser
from aiohttp import web

from core import feeds_adult
from core import feeds_rss as rss
from core import feeds_thumbnails as th
from core import feeds_video as fv

n = 0


def check(cond, msg):
    global n
    if not cond:
        raise AssertionError(msg)
    n += 1
    print("  ok -", msg)


W = fv.watch_url
NOW = email.utils.format_datetime(datetime.now(timezone.utc))

# ── Article-page markup (trimmed, tags verbatim) ───────────────────
ANN = ('<meta property="og:image" content="https://www.animenewsnetwork.com/thumbnails/crop600x315gEJ/cms/news.10/244289/x.jpg">'
       '<meta property="og:image:width" content="600"><meta property="og:image:height" content="315">'
       '<iframe src="/show.aframe?t=B&amp;js=no" scrolling="no"></iframe>'
       '<div class="KonaBody"><iframe width="640" height="360" src="https://www.youtube.com/embed/VV5vRL8wtfE?&amp;wmode=opaque&amp;rel=0" '
       'frameborder="0" allowfullscreen=""></iframe></div><iframe src="/show.aframe?t=R&amp;js=no" scrolling="no"></iframe>')
ANN_NOVIDEO = ('<meta property="og:image" content="https://www.animenewsnetwork.com/thumbnails/crop600x315gEJ/a.jpg">'
               '<iframe src="/show.aframe?t=B&amp;js=no" scrolling="no"></iframe>')
ANIMECORNER = ('<meta property="og:image" content="https://static.animecorner.me/2026/11/1795945652-152dec46bd00efcf3c1519bf0aa8721e.jpg" />'
               '<iframe loading="lazy" src="https://animecorner.me/acwp-direct/youtube-iframe-handler.html?yt_embed=F-Koz2-ciZI" '
               'width="1200" height="675"></iframe>')
ANIMECORNER_TWO = ('<iframe src="https://animecorner.me/acwp-direct/youtube-iframe-handler.html?yt_embed=M2V-XWp49WM"></iframe>'
                   '<iframe src="https://animecorner.me/acwp-direct/youtube-iframe-handler.html?yt_embed=TC_BqJdg03E"></iframe>')
MAL = ('<meta property="og:image" content="https://cdn.myanimelist.net/s/common/uploaded_files/1795878610-296fb40614df20ebb9bc09c18c798d08.jpeg">'
       '<p>Previous PV: <a href="https://www.youtube.com/watch?v=FAbB-XgUBP8">link</a></p>'
       '<iframe width="560" height="315" src="https://www.youtube-nocookie.com/embed/RH5bgRARNiY?rel=1" frameborder="0"></iframe>'
       '<iframe src="https://www.googletagmanager.com/ns.html?id=GTM-WL4QW3G" height="0" width="0"></iframe>')
MAL_LINK_ONLY = ('<meta property="og:image" content="https://cdn.myanimelist.net/s/common/uploaded_files/x.jpeg">'
                 '<p>Source: <a href="https://www.youtube.com/watch?v=-g1I8zbfZI4">YouTube</a></p>'
                 '<iframe src="https://www.googletagmanager.com/ns.html?id=GTM-WL4QW3G"></iframe>')

CR_STORY = {"story": {"content": {"component": "article", "body": [
    {"component": "richtext", "text": "The official website for the Golden Kamuy live-action series..."},
    {"component": "image", "filename": "https://a.storyblok.com/f/178900/1200x675/x/a.jpg"},
    {"component": "youtubeembed", "youtube": '<iframe width="640" height="360" src="https://www.youtube-nocookie.com/embed/Vduh5CfNYGA?si=6GR2U4VGIlsp0t4s" title="YouTube video player" frameborder="0"></iframe>'},
]}}, "rels": [], "adv": {}}


def unit_tests():
    print("detection")
    check(fv.youtube_in_iframes(ANN) == W("VV5vRL8wtfE"), "ANN: youtube.com/embed iframe")
    check(fv.youtube_in_iframes(ANN_NOVIDEO) is None, "ANN: ad iframes only -> no video")
    check(fv.youtube_in_iframes(ANIMECORNER) == W("F-Koz2-ciZI"), "Anime Corner: yt_embed wrapper iframe")
    check(fv.youtube_in_iframes(ANIMECORNER_TWO) == W("M2V-XWp49WM"), "two embeds -> first one")
    check(fv.youtube_in_iframes(MAL) == W("RH5bgRARNiY"), "MAL: nocookie iframe wins over an earlier plain link")
    check(fv.youtube_in_iframes(MAL_LINK_ONLY) is None, "MAL: plain link only -> no video (not the article's player)")
    check(fv.youtube_in_iframes('<iframe data-src="https://www.youtube.com/embed/abcdefghijk"></iframe>') == W("abcdefghijk"),
          "lazy-loaded data-src iframe")
    check(fv.youtube_in_iframes('<lite-youtube videoid="abcdefghijk"></lite-youtube>') == W("abcdefghijk"), "lite-youtube")
    check(fv.youtube_in_iframes('<div class="rll-youtube-player" data-src="x" data-id="abcdefghijk"></div>') == W("abcdefghijk"),
          "WP Rocket lazy player")
    check(fv.youtube_in_iframes('<iframe src="https://www.youtube.com/embed/videoseries?list=PL123"></iframe>') is None,
          "playlist embed ignored")
    check(fv.youtube_in_text("https://youtu.be/F-Koz2-ciZI?si=abc") == W("F-Koz2-ciZI"), "youtu.be short link")
    check(fv.youtube_in_text('<a href="https://www.youtube.com/watch?feature=share&amp;v=y1rbze4vCI0">') == W("y1rbze4vCI0"),
          "watch URL with v= not first, &amp; escaped")
    check(fv.youtube_in_text("https://www.youtube.com/shorts/abcdefghijk") == W("abcdefghijk"), "shorts")
    check(fv.youtube_in_text("https://www.youtube.com/@AniplexUSA") is None, "channel link is not a video")
    # [M1] protocol-relative embeds
    check(fv.youtube_in_iframes('<iframe src="//www.youtube.com/embed/abcdefghijk?rel=0"></iframe>') == W("abcdefghijk"),
          "[M1] protocol-relative iframe src")
    check(fv.youtube_in_iframes('<iframe data-src="//www.youtube-nocookie.com/embed/abcdefghijk"></iframe>') == W("abcdefghijk"),
          "[M1] protocol-relative nocookie data-src")
    check(fv.youtube_in_text('<a href="//youtu.be/abcdefghijk">') == W("abcdefghijk"), "[M1] protocol-relative youtu.be")
    check(fv.link_video_id("//www.youtube.com/watch?v=abcdefghijk") == "abcdefghijk", "[M1] protocol-relative entry link")
    check(fv.youtube_in_iframes('<iframe src="//notyoutube.com/embed/abcdefghijk"></iframe>') is None,
          "[M1] lookalike host still ignored")
    check(fv.youtube_in_iframes('<iframe src="//www.youtube.com.evil.example/embed/abcdefghijk"></iframe>') is None,
          "[M1] youtube.com as a subdomain of another host ignored")
    print("GIF hosts")
    from core.feeds_cv2 import find_raw_video_url
    check(find_raw_video_url({"description": "see https://i.imgur.com/abc123.gifv"}) ==
          "https://i.imgur.com/abc123.gifv", "an Imgur GIF posts as a bare URL")
    check(find_raw_video_url({"description": "see https://www.redgifs.com/watch/somegif"}) is None,
          "a RedGifs link isn't a bare-URL host: the entry posts as a card")
    check(find_raw_video_url({"description": "https://www.redgifs.com/watch/a https://media.giphy.com/x",
                              "_raw_description": "https://giphy.com/gifs/funny-cat-abc"}) ==
          "https://giphy.com/gifs/funny-cat-abc", "the raw description is searched too")
    print("X / FxEmbed")
    check(fv.x_fix_url("https://x.com/i/status/2127039627433541911") == "https://fixupx.com/i/status/2127039627433541911/en",
          "x.com/i/status (LiveChart form)")
    check(fv.x_fix_url("https://x.com/07th_official/status/2126986366311616909?s=20") ==
          "https://fixupx.com/07th_official/status/2126986366311616909/en", "query string dropped")
    check(fv.x_fix_url("https://twitter.com/bclover_PR/status/123/photo/1") == "https://fixupx.com/bclover_PR/status/123/en",
          "twitter.com + /photo/1 suffix")
    check(fv.x_fix_url("https://mobile.twitter.com/a/status/1") == "https://fixupx.com/a/status/1/en", "mobile.twitter.com")
    check(fv.x_fix_url("https://x.com/LONA_animation") is None, "profile link is not a post")
    check(fv.x_fix_url("https://notx.com/a/status/1") is None, "lookalike domain ignored")
    check(fv.is_youtube_feed("https://www.youtube.com/feeds/videos.xml?channel_id=UC1"), "YouTube channel feed detected")
    check(not fv.is_youtube_feed("https://www.livechart.me/feeds/headlines"), "LiveChart is not a YouTube feed")
    check(fv.followups_on(None) and fv.followups_on({}) and fv.followups_on({"video_followups": True}),
          "Videos setting: on unless set to false")
    check(not fv.followups_on({"cv2": True, "video_followups": False}), "Videos setting: false turns it off")


# ── Feeds (structure verbatim from the live feeds) ──────────────────
LIVECHART = f'''<?xml version="1.0" encoding="UTF-8"?><rss version="2.0"><channel><title>LiveChart.me Headlines</title>
<item><guid>https://www.livechart.me/headlines/16664</guid><link>https://www.youtube.com/watch?v=VV5vRL8wtfE</link>
<title>"Oblivion Battery" Season 2 reveals teaser PV &amp; April 2027 debut</title>
<enclosure url="https://u.livechart.me/headline/16664/thumbnail/a.jpg/large.jpg" length="0" type="image/jpeg"/>
<media:thumbnail xmlns:media="http://search.yahoo.com/mrss/" url="https://u.livechart.me/headline/16664/thumbnail/a.jpg/large.jpg" width="300" height="300"/>
<pubDate>{NOW}</pubDate></item>
<item><guid>https://www.livechart.me/headlines/16666</guid><link>https://x.com/i/status/2127039627433541911</link>
<title>"Magical Sisters LuluttoLilly" unveils cour 2 climax visual</title>
<media:thumbnail xmlns:media="http://search.yahoo.com/mrss/" url="https://u.livechart.me/headline/16666/thumbnail/b.jpg/large.jpg" width="300" height="300"/>
<pubDate>{NOW}</pubDate></item></channel></rss>'''.encode()

ANIMECORNER_FEED = f'''<?xml version="1.0" encoding="UTF-8"?><rss version="2.0" xmlns:dc="http://purl.org/dc/elements/1.1/"><channel><title>Anime Corner</title>
<item><title>Dengeki Daisy Anime Reveals New Trailer, Theme Songs, Additional Cast</title>
<link>https://animecorner.me/dengeki-daisy-anime-reveals-new-trailer/</link><dc:creator>Anime Corner News</dc:creator>
<pubDate>{NOW}</pubDate><category>News</category><guid isPermaLink="false">https://animecorner.me/?p=1</guid>
<description>The anime premieres January 9</description></item></channel></rss>'''.encode()

YT_FEED = f'''<?xml version="1.0" encoding="UTF-8"?>
<feed xmlns:yt="http://www.youtube.com/xml/schemas/2015" xmlns:media="http://search.yahoo.com/mrss/" xmlns="http://www.w3.org/2005/Atom">
 <title>Aniplex USA</title>
 <entry><id>yt:video:abcdefghijk</id><yt:videoId>abcdefghijk</yt:videoId><title>Official Trailer</title>
  <link rel="alternate" href="https://www.youtube.com/watch?v=abcdefghijk"/><published>{datetime.now(timezone.utc).isoformat()}</published>
  <media:group><media:title>Official Trailer</media:title>
   <media:content url="https://www.youtube.com/v/abcdefghijk?version=3" type="application/x-shockwave-flash" width="640" height="390"/>
   <media:thumbnail url="https://i1.ytimg.com/vi/abcdefghijk/hqdefault.jpg" width="480" height="360"/>
   <media:description>Watch the trailer</media:description></media:group></entry></feed>'''.encode()


class Repo:
    async def get_entry(self, *a):
        return None

    async def mark_entry_posted(self, *a, **k):
        pass


DB = types.SimpleNamespace(feeds=Repo())


fetched = []


def serve_pages(pages):
    def fake_get(url, headers=None, timeout=None):
        fetched.append(url)
        html = pages.get(url, "<html></html>")
        return types.SimpleNamespace(text=html, headers={"content-type": "text/html"}, raise_for_status=lambda: None)
    th._get_page = fake_get
    # The adult filter's own lookups (X, a video's page): nothing is marked here.
    feeds_adult._get_page = fake_get
    feeds_adult._get_json = lambda url, params=None: {}


def tpl():
    from core.feeds_config import create_standard_embed_template
    t = create_standard_embed_template("Feed", 0x3498DB)
    t["cv2"] = True
    return t


async def feed_tests():
    print("feed entries -> embed fields")
    serve_pages({"https://animecorner.me/dengeki-daisy-anime-reveals-new-trailer/": ANIMECORNER,
                 "https://www.youtube.com/watch?v=VV5vRL8wtfE": '<meta property="og:image" content="https://i.ytimg.com/vi/VV5vRL8wtfE/maxresdefault.jpg">'})

    out = await rss.extract_new_embeds(feedparser.parse(ANIMECORNER_FEED),
                                       {"feed_url": "https://animecorner.me/feed/", "embed_template": tpl()}, 1, DB)
    e = out[0]
    check(e["_video_url"] == W("F-Koz2-ciZI") and not e.get("_video_only"), "Anime Corner: video from the article page")
    check(e["image"]["url"].startswith("https://static.animecorner.me/"), "Anime Corner: card keeps its og:image")

    out = await rss.extract_new_embeds(feedparser.parse(LIVECHART),
                                       {"feed_url": "https://www.livechart.me/feeds/headlines", "embed_template": tpl()}, 1, DB)
    yt_item, x_item = out
    check(yt_item["_video_url"] == W("VV5vRL8wtfE") and not yt_item.get("_video_only"),
          "LiveChart YouTube headline -> card + player (keeps the English headline)")
    check(not (yt_item.get("image") or {}).get("url"), "LiveChart: card image dropped, the player shows it")
    check(yt_item["title"].startswith('"Oblivion Battery" Season 2'), "LiveChart headline is the card title")
    check(x_item["_video_url"] == "https://fixupx.com/i/status/2127039627433541911/en" and not x_item.get("_video_only"),
          "LiveChart X headline -> card + FxEmbed link")
    check(not (x_item.get("image") or {}).get("url"), "LiveChart X: card image dropped, FxEmbed shows full art")
    check(not any("x.com" in u for u in fetched), "no page fetch to x.com for the thumbnail")
    # [M2] legacy-embed feeds: the dict goes through Embed.from_dict -> API payload as-is
    from discord.http import handle_message_parameters
    for item, label in ((yt_item, "YouTube"), (x_item, "X")):
        payload = handle_message_parameters(embed=discord.Embed.from_dict(item)).payload["embeds"][0]
        check("image" not in payload, f"[M2] legacy LiveChart {label} item: no empty image object sent")

    serve_pages({})
    out = await rss.extract_new_embeds(feedparser.parse(YT_FEED),
                                       {"feed_url": "https://www.youtube.com/feeds/videos.xml?channel_id=UC1", "embed_template": tpl()}, 1, DB)
    check(out[0]["_video_url"] == W("abcdefghijk") and out[0]["_video_only"], "YouTube channel feed -> player only")

    print("Videos setting off: cards only")
    off = dict(tpl(), video_followups=False)
    serve_pages({"https://animecorner.me/dengeki-daisy-anime-reveals-new-trailer/": ANIMECORNER})
    e = (await rss.extract_new_embeds(feedparser.parse(ANIMECORNER_FEED),
                                      {"feed_url": "https://animecorner.me/feed/", "embed_template": off}, 1, DB))[0]
    check("_video_url" not in e and e["image"]["url"].startswith("https://static.animecorner.me/"),
          "Anime Corner: card with its image, no video")
    check("video_followups" not in e, "the setting isn't rendered into the card")
    yt_item, x_item = await rss.extract_new_embeds(
        feedparser.parse(LIVECHART), {"feed_url": "https://www.livechart.me/feeds/headlines", "embed_template": off}, 1, DB)
    check("_video_url" not in yt_item and (yt_item.get("image") or {}).get("url"),
          "LiveChart YouTube headline: card keeps its image, no player")
    check("_video_url" not in x_item and (x_item.get("image") or {}).get("url"),
          "LiveChart X headline: card keeps its image, no FxEmbed link")
    serve_pages({})
    yt = (await rss.extract_new_embeds(feedparser.parse(YT_FEED),
                                       {"feed_url": "https://www.youtube.com/feeds/videos.xml?channel_id=UC1",
                                        "embed_template": off}, 1, DB))[0]
    check(not yt.get("_video_only") and "_video_url" not in yt and yt["title"] == "Official Trailer"
          and "ytimg.com" in (yt.get("image") or {}).get("url", ""),
          "YouTube channel feed: a card with the video's thumbnail instead of the player")


# ── Posting (stub webhook) ──────────────────────────────────────────
class Hook:
    def __init__(self):
        self.calls = []

    async def send(self, **kw):
        self.calls.append(("send", kw))
        return types.SimpleNamespace(id=len(self.calls), publish=self._publish)

    async def edit_message(self, mid, **kw):
        self.calls.append(("edit", kw))

    async def delete_message(self, mid):
        self.calls.append(("delete", mid))

    async def _publish(self):
        self.calls.append(("publish", None))


def kinds(hook):
    out = []
    for k, kw in hook.calls:
        if k == "send":
            out.append("player:" + kw["content"] if kw.get("content") else ("card" if (kw.get("view") or kw.get("embed")) else "?"))
        else:
            out.append(k)
    return out


async def post_tests():
    print("posting")
    from cogs.feeds import FeedCog

    app = web.Application()
    app.router.add_get("/stories", lambda r: web.json_response(CR_STORY))
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]
    fv._CR_STORY_API = f"http://127.0.0.1:{port}/stories?slug="
    session = aiohttp.ClientSession()

    hook = Hook()

    async def _sess():
        return session

    async def _hook(ch, name):
        return hook

    stub = types.SimpleNamespace(log=logging.getLogger("t"),
                                 bot=types.SimpleNamespace(db=DB), _get_session=_sess, get_or_create_webhook=_hook)
    stub._post_video_followup = types.MethodType(FeedCog._post_video_followup, stub)
    stub._post_raw_video_url = types.MethodType(FeedCog._post_raw_video_url, stub)
    stub._entry_label = FeedCog._entry_label  # names the entry in a post_failed Log entry
    ch = types.SimpleNamespace(id=42)

    def entry(**kw):
        d = {"title": "T", "url": "https://animecorner.me/a/", "description": "d", "timestamp": "2026-11-29T00:00:00Z",
             "image": {"url": "https://static.animecorner.me/a.jpg"}, "guid": "g", "entry_link": "https://animecorner.me/a/",
             "is_update": False, "color": 0x3498DB}
        d.update(kw)
        return d

    cfg = {"name": "Feed", "id": 1, "color": 0x3498DB}
    await FeedCog._post_cv2(stub, 1, cfg, ch, [entry(_video_url=W("F-Koz2-ciZI"))])
    check(kinds(hook) == ["card", "player:" + W("F-Koz2-ciZI")], "CV2: card, then the video link right below")

    hook.calls.clear()
    await FeedCog._post_cv2(stub, 1, cfg, ch, [entry(_video_url=W("F-Koz2-ciZI"), is_update=True, message_info=(5, 42))])
    check(kinds(hook) == ["edit"], "CV2 edit: card updated, video not re-posted")

    hook.calls.clear()
    await FeedCog._post_cv2(stub, 1, cfg, ch, [entry(_video_url=W("abcdefghijk"), _video_only=True)])
    check(kinds(hook) == ["player:" + W("abcdefghijk")], "YouTube channel item: player only")

    hook.calls.clear()
    p_u = await FeedCog._post_cv2(stub, 1, cfg, ch, [entry(_video_url=W("abcdefghijk"), _video_only=True, is_update=True, message_info=(5, 42))])
    check(kinds(hook) == [], "YouTube channel item edit: nothing re-posted")
    check(p_u == (0, 1), "[C1] CV2: edit counted as an update, so auto-delete doesn't see a failed cycle")
    hook.calls.clear()
    p_u = await FeedCog._post_embeds(stub, 1, cfg, ch, [entry(_video_url=W("abcdefghijk"), _video_only=True, is_update=True, message_info=(5, 42))])
    check(kinds(hook) == [] and p_u == (0, 1), "[C1] legacy: same")

    hook.calls.clear()
    cr_link = "https://crunchyroll.com/news/latest/2026/11/30/golden-kamuy-live-action-drama-karafuto-pursuit-arc-new-teaser-trailer-bz-theme-song"
    # [H1] production order: _create_embed's og:image fetch of the JS shell runs first
    serve_pages({cr_link: '<meta property="og:image" content="https://www.crunchyroll.com/news/img/favicons/favicon-v2-96x96.png"/>'
                          '<meta property="og:image:width" content="96"/><div id="root"></div>'})
    th.find_thumbnail({"link": cr_link})
    check(fv.page_video(cr_link) is None, "[H1] og fetch cached the JS shell as 'no video'")
    await FeedCog._post_cv2(stub, 1, cfg, ch, [entry(url=cr_link, entry_link=cr_link)])
    check(kinds(hook) == ["card", "player:" + W("Vduh5CfNYGA")], "[H1] Crunchyroll: video still found via the stories API")

    hook.calls.clear()
    await FeedCog._post_cv2(stub, 1, cfg, ch, [entry()])
    check(kinds(hook) == ["card"], "article without video: card only")

    hook.calls.clear()
    fx = "https://fixupx.com/i/status/2127039627433541911/en"
    await FeedCog._post_cv2(stub, 1, cfg, ch, [entry(url="https://x.com/i/status/2127039627433541911",
                                                     entry_link="https://x.com/i/status/2127039627433541911",
                                                     image={}, _video_url=fx)])
    _, card_kw = hook.calls[0]
    open_btn = [i for i in card_kw["view"].walk_children() if isinstance(i, discord.ui.Button) and i.label == "Open"]
    check(kinds(hook) == ["card", "player:" + fx], "X headline: card, then the FxEmbed link")
    none = discord.AllowedMentions.none().to_dict()
    check(all(kw["allowed_mentions"].to_dict() == none for k, kw in hook.calls if k == "send"),
          "card and follow-up are sent with mentions off")
    check(open_btn and open_btn[0].url == "https://x.com/i/status/2127039627433541911", "card's Open button keeps the real x.com link")

    hook.calls.clear()
    await FeedCog._post_cv2(stub, 1, dict(cfg, crosspost=True), ch, [entry(_video_url=W("F-Koz2-ciZI"))])
    check(kinds(hook) == ["card", "player:" + W("F-Koz2-ciZI")],
          "crosspost was removed: a leftover crosspost flag publishes nothing")

    hook.calls.clear()
    legacy = entry(_video_url=W("F-Koz2-ciZI"), title="T", footer={"text": "Feed"})
    await FeedCog._post_embeds(stub, 1, cfg, ch, [legacy])
    check(kinds(hook) == ["card", "player:" + W("F-Koz2-ciZI")], "legacy embed feeds: embed, then video")

    hook.calls.clear()
    await FeedCog._post_embeds(stub, 1, cfg, ch, [entry(_video_url=W("abcdefghijk"), _video_only=True)])
    check(kinds(hook) == ["player:" + W("abcdefghijk")], "legacy YouTube channel feed: player only")

    class BadHook(Hook):
        async def send(self, **kw):
            if kw.get("content"):
                raise discord.HTTPException(types.SimpleNamespace(status=500, reason="x"), "boom")
            return await super().send(**kw)

    print("posting with the Videos setting off")
    off = dict(cfg, embed_template={"cv2": True, "video_followups": False})
    hook.calls.clear()
    await FeedCog._post_cv2(stub, 1, off, ch, [entry(url=cr_link, entry_link=cr_link)])
    check(kinds(hook) == ["card"], "Crunchyroll article: card only, the stories API isn't asked")
    hook.calls.clear()
    await FeedCog._post_cv2(stub, 1, off, ch, [entry(_video_url=W("F-Koz2-ciZI"))])
    check(kinds(hook) == ["card"], "an entry that still carries a video: card only")
    hook.calls.clear()
    await FeedCog._post_embeds(stub, 1, off, ch, [entry(_video_url=W("F-Koz2-ciZI"), title="T", footer={"text": "Feed"})])
    check(kinds(hook) == ["card"], "legacy embed feeds: embed only")

    hook = BadHook()
    posts, _ = await FeedCog._post_cv2(stub, 1, cfg, ch, [entry(_video_url=W("F-Koz2-ciZI"))])
    check(posts == 1 and kinds(hook) == ["card"], "video post failure doesn't undo the card")

    print("replacing a message whose edit failed")
    gif = "https://i.imgur.com/abc123.gifv"
    hook = Hook()
    p_u = await FeedCog._post_cv2(stub, 1, cfg, ch, [entry(description="see " + gif, is_update=True, message_info=(5, 42))])
    check(kinds(hook) == ["player:" + gif, "delete"] and hook.calls[1] == ("delete", 5) and p_u == (1, 0),
          "a card that became a GIF link: the link first, then the old card is deleted")
    hook = BadHook()
    p_u = await FeedCog._post_cv2(stub, 1, cfg, ch, [entry(description="see " + gif, is_update=True, message_info=(5, 42))])
    check(kinds(hook) == [] and p_u == (0, 0), "the GIF link is refused: the old card stays")

    class EditFails(Hook):
        async def edit_message(self, mid, **kw):
            self.calls.append(("edit", kw))
            raise discord.HTTPException(types.SimpleNamespace(status=503, reason="x"), "boom")

    hook = EditFails()
    legacy = entry(title="T", footer={"text": "Feed"}, is_update=True, message_info=(5, 42))
    p_u = await FeedCog._post_embeds(stub, 1, cfg, ch, [legacy])
    check(kinds(hook) == ["edit", "card", "delete"] and hook.calls[2] == ("delete", 5) and p_u == (1, 0),
          "legacy embed whose edit failed: posted again and the old one deleted, not shown twice")

    class EditAndSendFail(EditFails):
        async def send(self, **kw):
            raise discord.HTTPException(types.SimpleNamespace(status=400, reason="x"), "refused")

    hook = EditAndSendFail()
    p_u = await FeedCog._post_embeds(stub, 1, cfg, ch, [legacy])
    check(kinds(hook) == ["edit"] and p_u == (0, 0), "legacy embed refused too: the old one stays")

    await session.close()
    await runner.cleanup()


# ── /feeds: Videos button, Edit modal ──────────────────────────────
class Resp:
    def __init__(self):
        self.view = self.refused = None

    async def edit_message(self, view=None, **kw):
        self.view = view

    async def send_message(self, text, **kw):
        self.refused = text


class Followup:
    def __init__(self):
        self.views = []

    async def send(self, view=None, **kw):
        self.views.append(view)


def interaction(admin=True):
    return types.SimpleNamespace(
        user=types.SimpleNamespace(id=7, display_name="Admin",
                                   guild_permissions=types.SimpleNamespace(administrator=admin)),
        guild=types.SimpleNamespace(id=1, get_channel=lambda cid: None),
        response=Resp(), followup=Followup())


class DashCog:
    """self.feed is the feed as the database holds it."""
    def __init__(self, feed):
        self.feed, self.updates, self.stats = feed, [], {}

    async def update_feed(self, guild_id, name, updates, actor=None):
        self.updates.append(updates)
        self.feed = {**self.feed, **updates}
        return True

    async def get_guild_feeds(self, guild_id):
        return [self.feed]

    async def get_feed_fresh(self, guild_id, name):
        return self.feed if self.feed["name"] == name else None


def texts(view):
    return " ".join(i.content for i in view.walk_children() if isinstance(i, discord.ui.TextDisplay))


def buttons(view):
    return [i.label for i in view.walk_children() if isinstance(i, discord.ui.Button)]


async def dashboard_tests():
    print("/feeds Videos button")
    from core import feeds_dashboard as fd
    feed = {"name": "LC", "feed_url": "https://www.livechart.me/feeds/headlines", "channel_id": 5,
            "color": 0x3498DB, "embed_template": {"cv2": True, "categories": ["Anime"]}}
    view = fd.FeedDetailLayout(None, None, feed)
    check("Videos: on" in texts(view) and "🎬 Turn videos off" in buttons(view), "detail view: on, button turns it off")
    view.to_components()  # raises if layout limits are violated

    cog = DashCog(feed)
    it = interaction()
    await fd._VideosButton(cog, feed).callback(it)
    check(cog.updates[-1] == {"embed_template": {"cv2": True, "categories": ["Anime"], "video_followups": False}},
          "turned off, the rest of the template kept: %s" % cog.updates[-1])
    check(feed["embed_template"] == {"cv2": True, "categories": ["Anime"]}, "the cached feed isn't changed in place")
    check("Videos: off" in texts(it.response.view) and "🎬 Turn videos on" in buttons(it.response.view),
          "detail view updated: off, button turns it on")
    check("cards only" in texts(it.followup.views[-1]), "notice says what off means")

    it = interaction()
    await fd._VideosButton(cog, cog.feed).callback(it)
    check(cog.updates[-1] == {"embed_template": {"cv2": True, "categories": ["Anime"]}}, "turned on again: key removed")
    check("below its cards again" in texts(it.followup.views[-1]), "notice says it's on again")

    n = len(cog.updates)
    it = interaction(admin=False)
    await fd._VideosButton(cog, cog.feed).callback(it)
    check(len(cog.updates) == n and "administrator" in (it.response.refused or ""), "only admins can change it")

    print("/feeds Edit modal keeps the setting")
    off = dict(feed, embed_template={"cv2": True, "categories": ["Anime"], "video_followups": False, "color": 0x3498DB})
    cog = DashCog(off)
    await fd._EditModal(cog, off).on_submit(interaction())
    tpl_saved = cog.updates[-1]["embed_template"]
    check(tpl_saved.get("video_followups") is False and tpl_saved.get("categories") == ["Anime"]
          and tpl_saved.get("cv2") is True, "rebuilt template keeps cv2, categories and Videos off: %s" % tpl_saved)

    print("/feeds edits start from the stored template, not the view's copy")
    # The view was drawn before the web panel changed the feed: categories
    # Anime -> Manga, colour, Videos off. Each /feeds edit must keep those.
    stale = {"name": "LC", "feed_url": "https://www.livechart.me/feeds/headlines", "channel_id": 5,
             "color": 0x3498DB, "embed_template": {"cv2": True, "categories": ["Anime"], "color": 0x3498DB}}
    stored = dict(stale, color=0xFF0000,
                  embed_template={"cv2": True, "categories": ["Manga"], "color": 0xFF0000})
    cog = DashCog(dict(stored))
    await fd._VideosButton(cog, stale).callback(interaction())
    check(cog.updates[-1]["embed_template"] == dict(stored["embed_template"], video_followups=False),
          "Videos button keeps the panel's categories and colour: %s" % cog.updates[-1])

    cog = DashCog(dict(stored, embed_template=dict(stored["embed_template"], video_followups=False)))
    m = fd._CategoriesModal(cog, stale)
    m.cats_field._value = "News"
    await m.on_submit(interaction())
    check(cog.updates[-1]["embed_template"] == {"cv2": True, "categories": ["News"], "color": 0xFF0000,
                                                "video_followups": False},
          "Categories modal keeps the panel's Videos off and colour: %s" % cog.updates[-1])

    cog = DashCog(dict(stored, embed_template=dict(stored["embed_template"], video_followups=False)))
    await fd._EditModal(cog, stale).on_submit(interaction())
    t = cog.updates[-1]["embed_template"]
    check(t.get("categories") == ["Manga"] and t.get("video_followups") is False,
          "Edit modal keeps the panel's categories and Videos off: %s" % t)

    cog = DashCog(dict(stored, name="Renamed"))
    it = interaction()
    await fd._VideosButton(cog, stale).callback(it)
    check(cog.updates[-1]["embed_template"] == dict(stale["embed_template"], video_followups=False),
          "feed renamed meanwhile: falls back to the view's copy (update_feed then finds no such feed)")


async def main():
    unit_tests()
    await feed_tests()
    await post_tests()
    await dashboard_tests()
    print(f"\nALL PASSED ({n} checks)")


logging.basicConfig(level=logging.ERROR)
asyncio.run(main())
