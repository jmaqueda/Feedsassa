"""A feed's adult filter: is an entry marked as adult by the site it comes from?

On by default. With it on, a marked entry is still posted, but its card shows no
picture and no video follows it: the feed's channel may be open to everyone.
Only marks the site (or the feed) sets itself count. Most sites set none on any
page, so "no mark" has to mean "fine", or nearly every card would lose its
picture. Sites mark adult content in different ways:

  the feed entry    <media:rating> (DeviantArt, Mastodon, ...), <media:adult>,
                    a category such as NSFW, "[NSFW]" in the title
  the linked page   a "rating" meta tag or header (adult sites, RTA),
                    isFamilyFriendly (YouTube, LiveChart), og:restrictions:age,
                    itch.io's 18+ notice
  the site's API    X (asked through FxEmbed), Steam and Bluesky: their pages
                    don't say

IsThereAnyDeal marks every game, so feeds_thumbnails filters it game by game.
"""
from __future__ import annotations

import logging
import re
import threading
import time
from collections import OrderedDict
from typing import Any, Callable, Mapping, Optional
from urllib.parse import urlsplit

import requests

from core import net_guard
from core.feeds_video import YOUTUBE_COOKIE, x_status
from core.html_tags import attributes, tags

log = logging.getLogger("tausendsassa.feeds_adult")

# The setting, stored in the feed's embed_template like the category filter and
# the Videos setting. Absent means on; only an explicit false turns it off.
FILTER_KEY = "adult_filter"


def filter_on(template: Any) -> bool:
    """Whether a feed leaves out pictures and videos marked as adult."""
    return not (isinstance(template, dict) and template.get(FILTER_KEY) is False)


def set_filter(template: dict, on: bool) -> None:
    if on:
        template.pop(FILTER_KEY, None)
    else:
        template[FILTER_KEY] = False


class AdultContent(Exception):
    """The entry is marked as adult; the message says where (for the bot's log)."""


# ── The feed entry ───────────────────────────────────────────────────

# Whole category names only: "Adult Swim" isn't a mark, and neither is a bare
# "Adult", which libraries and bookshops use for an audience (Children, Teen).
_ADULT_CATEGORIES = {
    "nsfw", "adults only", "adult only", "adult content", "18+", "+18",
    "r18", "r-18", "r18+", "hentai", "porn", "pornography", "xxx", "erotica",
}
# In brackets only: a headline about NSFW content isn't a mark.
_ADULT_TITLE_RE = re.compile(r"[\[(【]\s*(?:nsfw|18\+|\+18|r-?18\+?|adults? only)\s*[\])】]", re.IGNORECASE)


def entry_mark(entry: Any) -> Optional[str]:
    """The feed's own adult mark on an entry, or None."""
    rating = entry.get("media_rating")
    if isinstance(rating, dict):
        rating = rating.get("content")
    if str(rating or "").strip().lower() in ("adult", "nc-17"):
        return f"media:rating {rating}"
    if str(entry.get("media_adult") or "").strip().lower() == "true":
        return "media:adult"
    for tag in entry.get("tags") or []:
        name = str(tag.get("term") or tag.get("label") or "").strip()
        if name.lower() in _ADULT_CATEGORIES:
            return f"category {name}"
    if _ADULT_TITLE_RE.search(str(entry.get("title") or "")):
        return "the title"
    return None


# ── The linked page ──────────────────────────────────────────────────

_JSON_NOT_FAMILY_RE = re.compile(
    r'"isFamilyFriendly"\s*:\s*"?(?:https?:\\?/\\?/schema\.org\\?/)?false\b', re.IGNORECASE)
_ITCH_GATE = 'class="content_warning_widget'
_RTA = "rta-5042-1996-1400-1577-rta"  # "Restricted To Adults", the adult industry's own label


def _adult_rating(value: Optional[str]) -> bool:
    value = (value or "").strip().lower()
    return value in ("adult", "mature", "restricted") or _RTA in value


def page_mark(url: str, html: str, headers: Optional[Mapping[str, str]] = None) -> Optional[str]:
    """The adult mark on a web page, or None."""
    if _adult_rating((headers or {}).get("rating")):
        return "the page's rating header"
    for attrs in map(attributes, tags(html or "", "meta")):
        content = (attrs.get("content") or "").strip()
        for name in (attrs.get("name"), attrs.get("property"), attrs.get("itemprop"), attrs.get("http-equiv")):
            name = (name or "").lower()
            if (name == "rating" and _adult_rating(content)
                    or name == "isfamilyfriendly" and content.lower() == "false"
                    or name == "og:restrictions:age" and content.startswith("18")):
                return f"the page's {name} {content}"
    if _JSON_NOT_FAMILY_RE.search(html or ""):
        return "the page's isFamilyFriendly false"
    if (urlsplit(url).hostname or "").lower().endswith(".itch.io") and _ITCH_GATE in (html or ""):
        return "itch.io's 18+ notice"
    return None


# ── Sites that only say it in their API ──────────────────────────────

_HEADERS = {"User-Agent": "Mozilla/5.0 (compatible; RSS Bot/1.0; +https://example.com/bot)"}
_STEAM_APP_RE = re.compile(r"^https?://store\.steampowered\.com/(?:news/|agecheck/)?app/(\d+)", re.IGNORECASE)
# Steam's content codes: "Adult Only Sexual Content" and "Frequent Nudity or
# Sexual Content". Not 1 ("Some Nudity") and 5 ("General Mature"), which many
# ordinary big games have.
_STEAM_ADULT = {3, 4}
_BLUESKY_ADULT = {"porn", "sexual", "nudity", "sexual-figurative", "graphic-media"}


def _get_json(url: str, params: Optional[dict] = None) -> Any:
    """JSON from one of the fixed hosts below. Tests replace this."""
    response = requests.get(url, params=params, headers=_HEADERS, timeout=10)
    response.raise_for_status()
    return response.json()


def _get_page(url: str):
    """A YouTube video's page. Tests replace this."""
    return net_guard.get_page(url, headers={**_HEADERS, **YOUTUBE_COOKIE}, timeout=10)


# Answers are kept for an hour: an entry is checked once per server with that
# feed, and again when it's edited, and a site asked too often stops answering
# (YouTube's HTTP 429), which would let the next ones through.
_ANSWER_KEPT_FOR = 60 * 60  # seconds
_ANSWERS_MAX = 512
_answers: "OrderedDict[str, tuple[float, Optional[str]]]" = OrderedDict()  # url -> (when, mark)
_answers_lock = threading.Lock()  # entries are read in worker threads


def _ask(url: str, site: Callable[[str], Optional[str]]) -> Optional[str]:
    """site(url), or its answer from the last hour. None if the site can't be
    asked (not kept): the link then counts as not marked."""
    now = time.monotonic()
    with _answers_lock:
        when, mark = _answers.get(url, (None, None))
    if when is not None and now - when < _ANSWER_KEPT_FOR:
        return mark
    try:
        mark = site(url)
    except Exception as exc:
        log.debug("No adult mark for %s: %r", url, exc)
        return None
    with _answers_lock:
        _answers[url] = (now, mark)
        _answers.move_to_end(url)
        while len(_answers) > _ANSWERS_MAX:
            _answers.popitem(last=False)
    return mark


def _x_mark(url: str) -> Optional[str]:
    user, post_id = x_status(url)
    tweet = _get_json(f"https://api.fxtwitter.com/{user}/status/{post_id}").get("tweet") or {}
    return "X's sensitive media mark" if tweet.get("possibly_sensitive") is True else None


def _steam_mark(url: str) -> Optional[str]:
    app_id = _STEAM_APP_RE.match(url).group(1)
    answer = _get_json("https://store.steampowered.com/api/appdetails",
                       {"appids": app_id, "filters": "content_descriptors"}) or {}
    data = (answer.get(app_id) or {}).get("data") or {}  # [] for some games
    codes = (data.get("content_descriptors") or {}).get("ids") or []
    return "Steam's content codes" if _STEAM_ADULT & set(codes) else None


def _video_page_mark(url: str) -> Optional[str]:
    page = _get_page(url)
    page.raise_for_status()
    return page_mark(url, page.text, page.headers)


def link_mark(url: str) -> Optional[str]:
    """The adult mark of an X post or a Steam game an entry links, or None. Also
    None if the site can't be asked: the entry then counts as not marked."""
    if x_status(url):
        return _ask(url, _x_mark)
    if _STEAM_APP_RE.match(url or ""):
        return _ask(url, _steam_mark)
    return None


def video_mark(url: str) -> Optional[str]:
    """The adult mark of a YouTube video found in an article, or None (also if
    its page can't be read)."""
    return _ask(url, _video_page_mark)


def bluesky_mark(post: dict) -> Optional[str]:
    """The adult label on a Bluesky post (as its API returns it) or on the
    account that posted it, or None."""
    labels = list(post.get("labels") or []) + list((post.get("author") or {}).get("labels") or [])
    return next((f"Bluesky's label {label['val']}" for label in labels
                 if label.get("val") in _BLUESKY_ADULT and not label.get("neg")), None)
