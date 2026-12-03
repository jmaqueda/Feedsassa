"""Crunchyroll placeholder og:image -> fall back to feed <media:thumbnail>.

Run: DISCORD_TOKEN=x DB_PASSWORD=x python3 test_cr.py /path/to/Tausendsassa
"""
import sys
import types
from pathlib import Path

sys.path.insert(0, str(Path(sys.argv[1]).resolve()))
import feedparser
from core import feeds_thumbnails as th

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
    th.requests.get = fake_get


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
print(f"\nALL PASSED ({n} checks)")
