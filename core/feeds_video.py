"""YouTube detection for feed entries.

CV2 messages can't show a video player (Discord doesn't unfurl links inside
TextDisplays), and a MediaGallery can't play YouTube. A player only appears
when the bare URL is a message's content, so:

  * YouTube's own channel feeds                -> post the URL alone (the player
    already shows title + channel)
  * any other entry with a YouTube video       -> card, then a follow-up message
    with the URL (new posts only). If the entry's link IS the video (e.g.
    LiveChart headlines) the card drops its image: the player shows it.
  * entry links to an X/Twitter post           -> same, with the link rewritten
    to FxEmbed (fixupx.com) so Discord shows full images / playable video,
    translated to English if the post isn't in English.

A feed's Videos setting (/feeds button, panel checkbox) turns all of this off:
cards only, keeping their image, and YouTube channel feeds post cards too.

Where the video is found, in order:
  1. the entry link itself
  2. the entry's own text (summary/description/content:encoded, media tags)
  3. a YouTube <iframe> on the article page — recorded while the page is
     already fetched for its og:image (feeds_thumbnails), so no extra request
  4. site resolvers for JS-only pages (Crunchyroll News: stories API)
"""
from __future__ import annotations

import logging
import re
from collections import OrderedDict
from html import unescape
from typing import Any, Optional
from urllib.parse import quote

import aiohttp

from core.html_tags import attributes, tags

log = logging.getLogger("tausendsassa.feeds_video")

_ID = r"[A-Za-z0-9_-]{11}"
# [M1] (?:https?:)?// also accepts protocol-relative embeds: src="//www.youtube.com/embed/ID"
_YT_RE = re.compile(
    r"(?:https?:)?//(?:(?:www|m|music)\.)?(?:youtube\.com|youtube-nocookie\.com)/"
    r"(?:watch\?(?:[^\s\"'<>#]{0,300}?&)?v=|embed/|shorts/|live/|v/)(" + _ID + r")(?![A-Za-z0-9_-])"
    r"|(?:https?:)?//youtu\.be/(" + _ID + r")(?![A-Za-z0-9_-])",
    re.IGNORECASE,
)
# Embedded players on article pages, in any site's markup:
#  <iframe src|data-src|data-lazy-src="…youtube…/embed/ID">  (standard + lazy-load plugins)
#  <iframe src="…youtube-iframe-handler.html?yt_embed=ID">     (wrappers, e.g. Anime Corner)
#  <lite-youtube videoid="ID">, <div class="rll-youtube-player" data-id="ID">  (WordPress)
_IFRAME_SRC_RE = re.compile(r"\b(?:data-(?:lazy-)?)?src=[\"']([^\"']+)[\"']", re.IGNORECASE)
_WRAPPED_ID_RE = re.compile(r"[?&](?:yt_embed|youtube_id|video_id|vid|v)=([A-Za-z0-9_-]{11})(?![A-Za-z0-9_-])")
# 11-char path words that are not video ids (embed/videoseries?list=... = playlist)
_NOT_IDS = {"videoseries"}
# For requests to YouTube's own pages: "no optional cookies" (its consent page's
# "Reject all"). Without it, visitors in the EU get that page, not the video's.
YOUTUBE_COOKIE = {"Cookie": "SOCS=CAE="}

# X/Twitter posts: Discord's own x.com previews are unreliable, so the link is
# posted through FxEmbed, which gives full images and playable video. Same
# domain swap as seriaati/embed-fixer's default X fix (x.com -> fixupx.com).
X_FIX_DOMAIN = "fixupx.com"
# FxEmbed translates the post when the link ends in a language code, and shows
# the original below. A post already in that language is shown unchanged.
X_FIX_LANG = "en"
_X_STATUS_RE = re.compile(
    r"^https?://(?:www\.|mobile\.)?(?:x|twitter)\.com/([A-Za-z0-9_]+)/status/(\d+)", re.IGNORECASE)

_CR_NEWS_RE = re.compile(r"^https?://(?:www\.)?crunchyroll\.com/news/([^?#]+?)/?(?:[?#].*)?$", re.IGNORECASE)
_CR_STORY_API = "https://cr-news-api-service.prd.crunchyrollsvc.com/v1/en-US/stories?slug="

# The feed's Videos setting, stored in its embed_template like the category
# filter. Absent means on; only an explicit false turns it off.
FOLLOWUPS_KEY = "video_followups"


def followups_on(template: Any) -> bool:
    """Whether a feed posts YouTube players and X (FxEmbed) links: below its
    cards, or alone for YouTube channel feeds. Off: cards only."""
    return not (isinstance(template, dict) and template.get(FOLLOWUPS_KEY) is False)


# page/article URL -> video URL (or None), filled from pages we already fetched
_PAGE_VIDEO: "OrderedDict[str, Optional[str]]" = OrderedDict()
_PAGE_VIDEO_MAX = 512


def watch_url(video_id: str) -> str:
    return f"https://www.youtube.com/watch?v={video_id}"


def _ids(text: str):
    for m in _YT_RE.finditer(unescape(text or "")):
        vid = m.group(1) or m.group(2)
        if vid and vid.lower() not in _NOT_IDS:
            yield vid


def youtube_in_text(text: str) -> Optional[str]:
    """First YouTube video referenced anywhere in text/HTML, as a watch URL."""
    return next((watch_url(v) for v in _ids(text)), None)


def youtube_in_iframes(html: str) -> Optional[str]:
    """First YouTube video *embedded as a player* on a page. Plain links are
    ignored: on article pages they are often references or sidebar/channel links."""
    html = html or ""
    for tag in tags(html, "iframe"):
        for src in _IFRAME_SRC_RE.findall(tag):
            src = unescape(src)
            url = youtube_in_text(src)
            if url:
                return url
            if "youtube" in src.lower():
                m = _WRAPPED_ID_RE.search(src)
                if m and m.group(1).lower() not in _NOT_IDS:
                    return watch_url(m.group(1))
    for tag in tags(html, "lite-youtube|div"):
        if tag[:5].lower() == "<lite":
            vid = attributes(tag).get("videoid")
        else:
            vid = attributes(tag).get("data-id") if "rll-youtube-player" in tag.lower() else None
        if vid and re.fullmatch(_ID, vid):
            return watch_url(vid)
    return None


def x_fix_url(link: str) -> Optional[str]:
    """FxEmbed URL for an X/Twitter post link, else None (profiles, search, ...)."""
    m = _X_STATUS_RE.match((link or "").strip())
    return f"https://{X_FIX_DOMAIN}/{m.group(1)}/status/{m.group(2)}/{X_FIX_LANG}" if m else None


def x_status(link: str) -> Optional[tuple[str, str]]:
    """(user, post id) of an X/Twitter post link, else None."""
    m = _X_STATUS_RE.match((link or "").strip())
    return (m.group(1), m.group(2)) if m else None


def is_x_status(link: str) -> bool:
    return x_status(link) is not None


def is_youtube_feed(feed_url: str) -> bool:
    """YouTube's own channel/playlist feeds (youtube.com/feeds/videos.xml?...)."""
    return bool(re.match(r"^https?://(?:www\.)?youtube\.com/feeds/", feed_url or "", re.IGNORECASE))


def link_video_id(link: str) -> Optional[str]:
    """Video id if the link itself points at a YouTube video."""
    m = _YT_RE.match((link or "").strip())
    if not m:
        return None
    vid = m.group(1) or m.group(2)
    return vid if vid.lower() not in _NOT_IDS else None


def _remember(page_url: str, video: Optional[str]) -> None:
    _PAGE_VIDEO[page_url] = video
    _PAGE_VIDEO.move_to_end(page_url)
    while len(_PAGE_VIDEO) > _PAGE_VIDEO_MAX:
        _PAGE_VIDEO.popitem(last=False)


def remember_page_video(page_url: str, html: str) -> None:
    """Called by the og:image fetch with the article HTML it already has."""
    if page_url:
        _remember(page_url, youtube_in_iframes(html))


def page_video(page_url: str) -> Optional[str]:
    return _PAGE_VIDEO.get(page_url) if page_url else None


def find_entry_video(entry: Any) -> tuple[Optional[str], bool]:
    """(video_url, link_is_video). link_is_video=True when the entry's own link
    is the video (YouTube channel feeds, aggregators like LiveChart)."""
    link = entry.get("link") or entry.get("url") or ""
    vid = link_video_id(link)
    if vid:
        return watch_url(vid), True
    fx = x_fix_url(link)
    if fx:
        return fx, True

    texts = [entry.get("summary", ""), entry.get("description", "")]
    texts += [c.get("value", "") for c in (entry.get("content") or [])]
    texts += [m.get("url", "") for m in (entry.get("media_content") or [])]
    player = entry.get("media_player") or {}
    if isinstance(player, dict):
        texts.append(player.get("url", ""))
    for text in texts:
        url = youtube_in_text(str(text or ""))
        if url:
            return url, False

    return page_video(link), False


async def resolve_site_video(link: str, session: aiohttp.ClientSession) -> Optional[str]:
    """Video for article pages whose HTML doesn't contain it (JS-rendered)."""
    m = _CR_NEWS_RE.match(link or "")
    if not m:
        return None
    # [H1] Own cache key: the og:image fetch already stored this article URL as
    # "no video" (its JS shell has no iframes), which used to short-circuit here.
    key = "site:" + link
    if key in _PAGE_VIDEO:
        return _PAGE_VIDEO[key]

    video = None
    try:
        async with session.get(_CR_STORY_API + quote(m.group(1), safe=""),
                               headers={"User-Agent": "RSS Bot/1.0 (compatible; +https://example.com/bot)"},
                               timeout=aiohttp.ClientTimeout(total=10)) as resp:
            if resp.status == 200:
                data = await resp.json(content_type=None)
                content = ((data or {}).get("story") or {}).get("content") or {}
                video = _find_youtube_block(content)
            else:
                log.debug("Crunchyroll story API %s -> HTTP %s", link, resp.status)
    except Exception as exc:
        log.debug("Crunchyroll story lookup failed for %s: %s", link, exc)
        return None  # don't cache transient failures
    _remember(key, video)  # [H1]
    return video


def _find_youtube_block(node: Any) -> Optional[str]:
    """First `youtubeembed` block in a Storyblok content tree."""
    if isinstance(node, dict):
        if node.get("component") == "youtubeembed":
            url = youtube_in_text(str(node.get("youtube", "")))
            if url:
                return url
        children = node.values()
    elif isinstance(node, list):
        children = node
    else:
        return None
    for child in children:
        url = _find_youtube_block(child)
        if url:
            return url
    return None
