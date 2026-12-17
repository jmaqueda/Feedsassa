"""Reading tags out of pages and feed texts: what's found, and that no text can
keep the bot busy (a feed's author writes the texts and picks the pages, and
while a pattern runs nothing else in the bot does). No network.

    python tests/test_html_tags.py <repo>
"""
import logging
import sys
import time
import types

sys.path.insert(0, sys.argv[1] if len(sys.argv) > 1 else ".")

import feedparser

from core import feeds_adult, feeds_cv2
from core import feeds_rss as rss
from core import feeds_thumbnails as th
from core import feeds_video as fv
from core import net_guard
from core.html_tags import TAG_MAX, attributes, tags

logging.disable(logging.CRITICAL)
n = 0


def check(cond, label):
    global n
    n += 1
    if not cond:
        print("FAIL:", label)
        sys.exit(1)
    print("  ok:", label)


def og_image(html, url="https://site.example/post", adult_filter=True):
    th._get_page = lambda u, headers=None, timeout=None: types.SimpleNamespace(
        text=html, raise_for_status=lambda: None, headers={"content-type": "text/html"})
    return th._fetch_og_image_from_url(url, adult_filter)


def picture(summary):
    return th.find_thumbnail(feedparser.FeedParserDict(summary=summary))


print("tags")
check(list(tags("<meta a=1><META b=2><metal c=3><p>", "meta")) == ["<meta a=1>", "<META b=2>"], "each one, in order")
check(list(tags("<img x><div y><img z", "img|div")) == ["<img x>", "<div y>", "<img z"], "several names; a last one may be cut off")
check([len(t) for t in tags("<img " + "x" * 50_000 + "><img y>", "img")] == [TAG_MAX, 7], "an endless one is read in part")
check(attributes("""<meta Name="a" content='b "c"' data-x=d empty="">""") == {"name": "a", "content": 'b "c"', "data-x": "d", "empty": ""},
      "attributes: any quotes, or none")

print("a page's picture")
P = "https://cdn.example.com/p.jpg"
for what, html in (("property first", f'<meta property="og:image" content="{P}">'),
                   ("content first", f"<META content='{P}' property='og:image' />"),
                   ("more attributes", f'<meta data-rh="true" property="og:image" id="x" content="{P}">'),
                   ("other og tags before it", f'<meta property="og:image:alt" content="x"><meta property="og:image" content="{P}">'),
                   ("declared large", f'<meta property="og:image" content="{P}"><meta property="og:image:width" content="1200">')):
    check(og_image(html) == P, what)
check(og_image('<meta property="og:image" content="/p.jpg?a=1&amp;b=2">') == "https://site.example/p.jpg?a=1&b=2", "a relative address, unescaped")
check(og_image(f'<meta property="og:image" content="{P}"><meta content="96" property="og:image:width">') is None, "declared small: a placeholder")
check(og_image(f'<meta name="twitter:image" content="{P}"><p>og:image</p>') is None, "none")

print("a picture in the feed's text")
check(picture(f'<p>Hi <img alt="x" src="{P}"> <img src="https://cdn.example.com/2.jpg">') == P, "the first one")
check(picture(f'<img src="https://cdn.example.com/blank.gif" data-src="{P}">') == P, "a lazy-loaded one")
check(picture(f'<img width="1"><img src="{P}"') == P, "one without a picture before it, and a text cut off in the tag")
check(picture("no picture, src='x'") is None, "none")

print("players on a page")
V, W = "abcdefghijk", "https://www.youtube.com/watch?v=abcdefghijk"
for what, html in (("iframe", f'<iframe width="1" src="https://www.youtube.com/embed/{V}"></iframe>'),
                   ("lazy iframe", f"<iframe data-lazy-src='//www.youtube-nocookie.com/embed/{V}?x=1'></iframe>"),
                   ("wrapped", f'<iframe src="/youtube-iframe-handler.html?yt_embed={V}"></iframe>'),
                   ("lite-youtube", f'<div class="x"><lite-youtube class="y" videoid="{V}"></lite-youtube>'),
                   ("WordPress", f'<div data-id="zzzzzzzzzzz"></div><div class="rll-youtube-player" data-src="x" data-id="{V}"></div>')):
    check(fv.youtube_in_iframes(html) == W, what)
for what, html in (("a plain link", f'<a href="{W}">'), ("another player's data-id", f'<div class="vimeo" data-id="{V}">'),
                   ("a playlist", '<iframe src="https://www.youtube.com/embed/videoseries?list=x">'),
                   ("an ID of the wrong length", f'<lite-youtube videoid="{V}x">')):
    check(fv.youtube_in_iframes(html) is None, f"{what}: none")
check(fv.youtube_in_text(f"https://www.youtube.com/watch?app=desktop&list=PL{'x' * 60}&v={V}") == W, "a link with more in front of v=")

print("feed text")
check(rss._strip_html("<p>a <b>b</b> &amp; 3 > 2</p>") == "a b & 3 > 2", "tags go")
check(rss._strip_html("<i>x</i> 1 < 2") == "x 1 < 2", "a lone < after the last tag stays")
check(rss._strip_html("&#8217;&#128512;") == "’\U0001F600", "character codes")
for code in ("&#99999999999;", "&#1114112;", "&#" + "9" * 5000 + ";"):
    check(rss._strip_html(f"a {code} &#8217;") == f"a {code} ’", f"{code[:16]}: no such character, left as it is")
bad = feedparser.parse("""<rss version="2.0"><channel><title>F</title><item><guid>g</guid>
<title><![CDATA[T &#99999999999;]]></title></item></channel></rss>""").entries[0]
check(rss._create_embed(bad, {"name": "F", "embed_template": {"cv2": True}})["title"] == "T &#99999999999;", "its entry gets a card")

print("YouTube's consent page (EU)")
sent = []
real_get_page = net_guard.get_page
net_guard.get_page = lambda url, headers=None, timeout=None, **kw: sent.append((url, headers)) or types.SimpleNamespace(
    text="", raise_for_status=lambda: None, headers={"content-type": "text/html"})
feeds_adult._answers.clear()
feeds_adult.video_mark(W)
th._get_page = lambda url, headers=None, timeout=None: net_guard.get_page(url, headers=headers, timeout=timeout)
th._fetch_html(W)
th._fetch_html("https://site.example/post")
net_guard.get_page = real_get_page
check([h.get("Cookie") for _, h in sent] == ["SOCS=CAE=", "SOCS=CAE=", None], "optional cookies declined on YouTube, nothing sent elsewhere")

print("texts made to be slow (2 MB, the most read of a page)")
SIZE = 2 * 1024 * 1024
readers = {
    "a page's picture and marks": og_image,
    "a page's players": fv.youtube_in_iframes,
    "a text's pictures": picture,
    "a text's players": fv.youtube_in_text,
    "GIF links": lambda text: feeds_cv2.find_raw_video_url({"description": text, "_raw_description": text}),
    "removing tags": rss._strip_html,
    "a title's mark": lambda text: feeds_adult.entry_mark({"title": text}),
}
th.remember_page_video = lambda url, html: None  # (checked on its own)
units = ("<", "<a ", "<meta ", '<meta property="og:image" ', '<meta content="x" ', "<iframe ", "<img ", '<img src="', "<div ",
         "<div rll-youtube-player ", "<lite-youtube ", "//youtube.com/watch?", "&#1", "[ ", " ", "a", "=", "a='", "<meta a=b>")
for what, read in readers.items():
    worst = (0.0, "")
    for unit in units:
        for start in ("", "<meta ", "<div rll-youtube-player ", "<img "):
            for end in ("", ">"):
                # Small first: a slow one shows there, without waiting hours.
                for size in (SIZE // 100, SIZE):
                    text = start + unit * (size // len(unit)) + end
                    began = time.perf_counter()
                    read(text)
                    took = time.perf_counter() - began
                    worst = max(worst, (took, f"{start}{unit}..."))
                    if took > (0.5 if size < SIZE else 10):
                        check(False, f"{what}: {took:.1f}s for {size} characters of {start}{unit}...{end}")
    check(True, f"{what}: at most {worst[0]:.1f}s")

print(f"\nALL PASSED ({n} checks)")
