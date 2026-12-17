"""Crunchyroll placeholder og:image -> fall back to feed <media:thumbnail>.
IsThereAnyDeal bundles and giveaways -> the banner of every game on the page.
IsThereAnyDeal bundles, giveaways and deals -> never an adult game's banner.

Run: DISCORD_TOKEN=x DB_PASSWORD=x python3 test_cr.py /path/to/Tausendsassa
"""
import json
import sys
import types
from pathlib import Path

sys.path.insert(0, str(Path(sys.argv[1]).resolve()))
import feedparser
from core import feeds_rss as rss, feeds_thumbnails as th

n = 0


def check(cond, msg):
    global n
    if not cond:
        raise AssertionError(msg)
    n += 1
    print("  ok -", msg)


# Server HTML meta tags exactly as crunchyroll.com/news returns them (pre-JS).
CR_HTML = '''<html><head><title>Anime News, Top Stories &amp; In-Depth Anime Insights - Crunchyroll News</title>
<meta property="og:title" content="Anime News, Top Stories &amp; In-Depth Anime Insights - Crunchyroll News"/>
<meta property="og:url" content="https://www.crunchyroll.com/news"/>
<meta property="og:image" content="https://www.crunchyroll.com/news/img/favicons/favicon-v2-96x96.png"/>
<meta property="og:image:width" content="96"/>
<meta property="og:image:height" content="96"/>
<meta name="twitter:image" content="https://www.crunchyroll.com/news/img/favicons/favicon-v2-96x96.png"/>
</head><body><div id="root"></div></body></html>'''

ANN_HTML = '''<head><meta property="og:image" content="https://www.animenewsnetwork.com/thumbnails/crop600x315gEJ/cms/news.10/244311/04-1.png.jpg">
<meta property="og:image:width" content="600"><meta property="og:image:height" content="315"></head>'''

PLAIN_HTML = '<meta content="https://cdn.example.com/a.jpg?w=1200&amp;h=630" property="og:image">'
LOGO_NO_DIMS = '<meta property="og:image" content="https://example.com/static/apple-touch-icon.png">'
SMALL_ALT_ORDER = ('<meta property="og:image" content="https://ex.com/x.png">'
                   '<meta content="120" property="og:image:width">')

CR_FEED = b'''<?xml version="1.0"?>
<rss xmlns:content="http://purl.org/rss/1.0/modules/content/" xmlns:media="http://search.yahoo.com/mrss/" version="2.0"><channel>
<title>Latest Anime News</title><link>https://crunchyroll.com/news</link>
<item>
  <title>Golden Kamuy Live-Action Drama Karafuto Pursuit Arc Releases New Teaser Trailer Featuring B&#039;z Theme Song</title>
  <author>Mikikazu Komatsu</author>
  <category>Latest News</category>
  <description>The 7-episode series will premiere on January 24, 2027</description>
  <content:encoded><![CDATA[The official website for the Golden Kamuy live-action series announced today...]]></content:encoded>
  <media:thumbnail url="https://a.storyblok.com/f/178900/960x540/d6a359d85e/golden-kamuy-karafuto-arc-teaser-trailer.png"/>
  <pubDate>Mon, 30 Nov 2026 04:32:00 GMT</pubDate>
  <link>https://crunchyroll.com/news/latest/2026/11/30/golden-kamuy-live-action-drama-karafuto-pursuit-arc-new-teaser-trailer-bz-theme-song</link>
  <guid>https://crunchyroll.com/news/latest/2026/11/30/golden-kamuy-live-action-drama-karafuto-pursuit-arc-new-teaser-trailer-bz-theme-song</guid>
</item></channel></rss>'''


def serve(html):
    def fake_get(url, headers=None, timeout=None):
        return types.SimpleNamespace(text=html, headers={"content-type": "text/html; charset=utf-8"},
                                     raise_for_status=lambda: None)
    th._get_page = fake_get


print("og:image placeholder detection")
serve(CR_HTML)
check(th._fetch_og_image_from_url("https://crunchyroll.com/news/x") is None, "Crunchyroll 96x96 favicon rejected")
serve(ANN_HTML)
check(th._fetch_og_image_from_url("https://ann/x").endswith("crop600x315gEJ/cms/news.10/244311/04-1.png.jpg"),
      "ANN 600x315 og:image still accepted")
serve(PLAIN_HTML)
check(th._fetch_og_image_from_url("https://ex/x") == "https://cdn.example.com/a.jpg?w=1200&h=630",
      "og:image without dimensions accepted, &amp; unescaped")
serve(LOGO_NO_DIMS)
check(th._fetch_og_image_from_url("https://ex/x") is None, "apple-touch-icon rejected even without dimensions")
serve(SMALL_ALT_ORDER)
check(th._fetch_og_image_from_url("https://ex/x") is None, "small width detected with content-first attribute order")

print("find_thumbnail on the real Crunchyroll item")
entry = feedparser.parse(CR_FEED).entries[0]
check(entry.media_thumbnail[0]["url"].startswith("https://a.storyblok.com/"), "feedparser exposes media:thumbnail")
serve(CR_HTML)
thumb = th.find_thumbnail(entry)
check(thumb == "https://a.storyblok.com/f/178900/960x540/d6a359d85e/golden-kamuy-karafuto-arc-teaser-trailer.png",
      f"falls back to the article image: {thumb}")

# Real items, as isthereanydeal.com/feeds/US/giveaways.rss and
# /feeds/US/USD/deals.rss return them.
ITAD_FEED = b'''<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0"><channel><title>IsThereAnyDeal.com: Giveaways</title>
<link>https://isthereanydeal.com/giveaways/</link>
<item>
    <guid>https://isthereanydeal.com/giveaways/16897/</guid>
    <title>Wondering Heart free on EGS on Epic Game Store</title>
    <link>https://isthereanydeal.com/giveaways/16897/</link>
    <pubDate>Fri, 11 Dec 2026 00:33:00 +0100</pubDate>
    <description><![CDATA[
        <a href="https://isthereanydeal.com/game/wondering-heart/info/">Wondering Heart</a>
        <br />
        <br />
        expires on Sat, 09 Jan 2027 02:27:00 +0100
        | <a href=https://store.epicgames.com/p/wondering-heart-5c1d2e>go to giveaway</a>
    ]]>
    </description>
</item>
<item>
    <guid isPermaLink="false">wondering-heart@1796962530</guid>
    <title>Wondering Heart</title>
    <link>https://isthereanydeal.com/game/wondering-heart/info/</link>
    <description><![CDATA[<b>$0.00</b> (<i>-100%</i>) on <a href="https://itad.link/x/" target="_blank">Epic Game Store</a><br />]]></description>
</item>
<item>
    <title>Review roundup</title>
    <link>https://news.example.com/roundup</link>
    <description><![CDATA[See <a href="https://isthereanydeal.com/game/wondering-heart/info/">the deal</a>.]]></description>
</item>
</channel></rss>'''

requested = []


def serve_pages(pages):
    """Serve HTML by URL; a URL not in `pages` fails like an HTTP error."""
    def fake_get(url, headers=None, timeout=None):
        requested.append(url)
        if url not in pages:
            raise RuntimeError(f"HTTP 503 for {url}")
        return types.SimpleNamespace(text=pages[url], headers={"content-type": "text/html; charset=utf-8"},
                                     raise_for_status=lambda: None)
    requested.clear()
    th._get_page = fake_get


giveaway, deal, other_site = feedparser.parse(ITAD_FEED).entries

# IsThereAnyDeal: every bundle page has the same site-wide og:image, and every
# giveaway page another. The games' pictures are in the page's data, laid out
# like this.
BUNDLE = "https://isthereanydeal.com/bundles/16938/"
ITAD_BUNDLE_OG = "https://isthereanydeal.com/public/assets/socials/og/og_bundles.jpg"
GIVEAWAY = "https://isthereanydeal.com/giveaways/16897/"
ITAD_GIVEAWAY_OG = "https://isthereanydeal.com/public/assets/socials/og/og_giveaways.jpg"
GAME_PAGE = "https://isthereanydeal.com/game/wondering-heart/info/"
ALL_SIZES = ("boxart", "banner145", "banner300", "banner400", "banner600")


def banner(game_id, size="banner600"):
    return f"https://assets.isthereanydeal.com/{game_id}/{size}.jpg?t=1797261979"


def game(game_id, mature=False, sizes=ALL_SIZES):
    # A game without pictures has "assets": [] rather than {}.
    return {"id": game_id, "slug": game_id, "title": game_id, "type": 1, "mature": mature,
            "assets": {size: banner(game_id, size) for size in sizes} or []}


def itad_html(kind, data, og):
    return (f'<meta property="og:image" content="{og}">'
            '<meta property="og:image:width" content="1200"><meta property="og:image:height" content="630">'
            '<script>\nvar g = {"country":"US","page":1};\nvar page = '
            + json.dumps([kind, data]).replace("/", "\\/") + ';\n</script><script>start(page);</script>')


def bundle_html(*tiers, mature=False):
    tiers = [{"note": None, "addon": False, "games": list(t)} for t in tiers]
    return itad_html("Bundle", {"liveData": {"title": "B", "mature": mature, "byob": [], "tiers": tiers},
                                "revision": None}, ITAD_BUNDLE_OG)


def giveaway_html(*games, mature=False):
    return itad_html("Giveaway", {"liveData": {"title": "G", "mature": mature, "games": list(games)},
                                  "revision": None}, ITAD_GIVEAWAY_OG)


def game_html(mature=False):
    return itad_html("Game", {"game": game("one", mature), "detail": {"mature": mature}}, banner("one"))


def bundle_entry(link=BUNDLE):
    feed = f"""<?xml version="1.0"?><rss version="2.0"><channel><title>Bundle feed</title><item>
<guid>{link}</guid><title>Automated Triumph: Auto Battlers Bundle by Humble Bundle</title><link>{link}</link>
<pubDate>Wed, 16 Dec 2026 20:49:18 +0100</pubDate>
<description><![CDATA[<b>Tier 1</b><br /><a href="https://isthereanydeal.com/game/one/info/">One</a>]]></description>
</item></channel></rss>"""
    return feedparser.parse(feed).entries[0]


def card(html, template=None, entry=None):
    entry = entry or bundle_entry()
    serve_pages({entry.link: html} if html else {})
    return rss._create_embed(entry, {
        "name": "Bundles", "embed_template": template or {"cv2": True, "title": "{title}", "url": "{link}",
                                                          "image": {"url": "{thumbnail}"}}})


def picture(e):
    return (e.get("image") or {}).get("url")


print("IsThereAnyDeal bundles take every game's banner")
e = card(bundle_html([game("one"), game("two")], [game("three")]))
check(e["_gallery_images"] == [banner("one"), banner("two"), banner("three")],
      f"all tiers, in the page's order: {e.get('_gallery_images')}")
check(e["image"] == {"url": banner("one")}, "a legacy embed gets the first game's banner")
check(requested == [BUNDLE], f"one request: {requested}")

e = card(bundle_html([game("one", sizes=ALL_SIZES[:4]), game("two", sizes=()), game("three"), game("three")]))
check(e["_gallery_images"] == [banner("one", "banner400"), banner("three")],
      f"next size down if there's no banner600, no picture skipped, no repeats: {e.get('_gallery_images')}")

e = card(bundle_html([game("one"), game("adult", mature=True)]))
check(e["_gallery_images"] == [banner("one")], "an adult game in a normal bundle is left out")
e = card(bundle_html([game("one"), game("adult", mature=True)], mature=True))
check("_gallery_images" not in e and e["image"] == {"url": ITAD_BUNDLE_OG},
      "an adult bundle shows none of its games, only the site's picture")
unflagged = game("one")
del unflagged["mature"]
e = card(bundle_html([unflagged]))
check("_gallery_images" not in e, "a game that isn't marked either way is left out")

for what, html in (("no page data", bundle_html([game("one")]).replace("var page", "var other")),
                   ("cut-off data", bundle_html([game("one")]).split('"banner600"')[0]),
                   ("another layout", bundle_html([game("one")]).replace("liveData", "data"))):
    e = card(html)
    check("_gallery_images" not in e and e["image"] == {"url": ITAD_BUNDLE_OG}, f"{what}: the site's picture, as before")
e = card(None)
check("_gallery_images" not in e and not (e.get("image") or {}).get("url"), "page down: a card without a picture")

e = card(bundle_html([game("one"), game("two")]),
         {"cv2": True, "title": "{title}", "image": {"url": "https://example.com/mine.png"}})
check("_gallery_images" not in e and e["image"] == {"url": "https://example.com/mine.png"},
      "a feed with its own image in the template keeps it")

print("IsThereAnyDeal giveaways")
e = card(giveaway_html(game("one")), entry=giveaway)
check(picture(e) == banner("one") and e["_gallery_images"] == [banner("one")], "the game's banner")
check(requested == [GIVEAWAY], f"one request: {requested}")
e = card(giveaway_html(game("one"), game("two")), entry=giveaway)
check(e["_gallery_images"] == [banner("one"), banner("two")], "several games: each one's banner")
for what, html in (("an adult game", giveaway_html(game("one", mature=True))),
                   ("a giveaway marked adult", giveaway_html(game("one"), mature=True)),
                   ("a game that isn't marked either way", giveaway_html(unflagged)),
                   ("a game without pictures", giveaway_html(game("one", sizes=()))),
                   ("no page data", giveaway_html(game("one")).replace("var page", "var other"))):
    e = card(html, entry=giveaway)
    check("_gallery_images" not in e and picture(e) == ITAD_GIVEAWAY_OG, f"{what}: the site's picture")

print("IsThereAnyDeal deals")
e = card(game_html(), entry=deal)
check(picture(e) == banner("one") and "_gallery_images" not in e, "the game's banner, from the game's page")
check(requested == [GAME_PAGE], f"one request: {requested}")
e = card(game_html(mature=True), entry=deal)
check(e["title"] == "Wondering Heart" and not picture(e), "an adult game: a card without a picture")
for what, html in (("not marked either way", game_html().replace('"mature"', '"other"')),
                   ("no page data", game_html().replace("var page", "var other"))):
    check(not picture(card(html, entry=deal)), f"{what}: a card without a picture")

print("IsThereAnyDeal with the adult filter off")
OFF = {"cv2": True, "title": "{title}", "url": "{link}", "image": {"url": "{thumbnail}"}, "adult_filter": False}
e = card(bundle_html([game("one"), game("adult", mature=True)], mature=True), OFF)
check(e["_gallery_images"] == [banner("one"), banner("adult")], "a bundle shows every game's banner")
e = card(giveaway_html(game("one", mature=True)), OFF, giveaway)
check(picture(e) == banner("one"), "a giveaway shows the adult game's banner")
e = card(game_html(mature=True), OFF, deal)
check(picture(e) == banner("one") and "adult_filter" not in e, "a deal too; the setting isn't rendered into the card")

print("Other sites")
e = card(PLAIN_HTML, entry=other_site)
check(picture(e) == "https://cdn.example.com/a.jpg?w=1200&h=630" and requested == ["https://news.example.com/roundup"],
      f"a page that links an ITAD game keeps its own image: {requested}")
serve_pages({})
check(th.find_gallery(deal) == [] and th.find_gallery(other_site) == []
      and th.find_gallery(bundle_entry("https://example.com/bundles/1/")) == [] and requested == [],
      "only ITAD bundles and giveaways get a gallery; nothing else is fetched for one")
print(f"\nALL PASSED ({n} checks)")
