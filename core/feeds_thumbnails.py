# core/thumbnails.py
from html import unescape
from typing import Any, Optional
import json
import requests
import re
from urllib.parse import urljoin, urlparse

from core import feeds_adult, net_guard
from core.feeds_adult import AdultContent
from core.feeds_video import YOUTUBE_COOKIE, is_x_status, link_video_id, remember_page_video
from core.html_tags import attributes, tags

# Regex patterns for finding images in HTML
_IMG_REGEX = re.compile(r'<img[^>]+src=[\'"]([^\'"]+)[\'"]', re.IGNORECASE)


def _first_img(html: str) -> Optional[re.Match]:
    """_IMG_REGEX's match in the first <img> tag with a picture (one tag at a
    time: see core.html_tags)."""
    return next(filter(None, map(_IMG_REGEX.match, tags(html, "img"))), None)


def _og_content(html: str, prop: str) -> Optional[str]:
    """What the page's first <meta property="prop"> with a content says."""
    for attrs in map(attributes, tags(html, "meta")):
        if (attrs.get("property") or "").lower() == prop and attrs.get("content"):
            return attrs["content"]
    return None


# Site-wide placeholder og:images (e.g. Crunchyroll News, a JS single-page app,
# serves its 96x96 favicon on every article until JS swaps in the real image).
# Rejecting them lets find_thumbnail fall through to the feed's own media tags.
_MIN_OG_DIMENSION = 200
_PLACEHOLDER_PATH_RE = re.compile(r'favicon|apple-touch-icon', re.IGNORECASE)


def _og_dimension(html: str, prop: str) -> Optional[int]:
    """Value of og:image:width / og:image:height if declared, else None."""
    value = _og_content(html, prop)
    return int(value) if value and re.fullmatch(r"\d{1,9}", value) else None


def _is_placeholder_og_image(html: str, img_url: str) -> bool:
    """True for favicons/app icons or images declared smaller than 200px."""
    if _PLACEHOLDER_PATH_RE.search(urlparse(img_url).path):
        return True
    for prop in ("og:image:width", "og:image:height"):
        dim = _og_dimension(html, prop)
        if dim is not None and dim < _MIN_OG_DIMENSION:
            return True
    return False

APPVIEW = "https://public.api.bsky.app/xrpc"

def _resolve_handle_to_did(handle: str) -> str:
    """Turn a handle (e.g. `alice.bsky.social`) into a DID."""
    r = requests.get(
        f"{APPVIEW}/com.atproto.identity.resolveHandle",
        params={"handle": handle},
        timeout=10,
    )
    r.raise_for_status()
    return r.json()["did"]

def _parse_post_url(post_url: str):
    """
    Extract the user's handle / DID and the post rkey
    from URLs like:
        https://bsky.app/profile/<handle-or-did>/post/<rkey>
    """
    m = re.match(
        r"https?://bsky\.app/profile/([^/]+)/post/([^/?#]+)", post_url
    )
    if not m:
        raise ValueError("Unrecognised Bluesky post URL format")
    return m.group(1), m.group(2)  # (handle_or_did, rkey)

def get_image_urls(post_url: str, adult_filter: bool = False) -> list[str]:
    """Extract image URLs from Bluesky post. With adult_filter, raises
    AdultContent if the post or its account has an adult label."""
    handle_or_did, rkey = _parse_post_url(post_url)

    # Resolve the handle to a DID if necessary
    did = (
        handle_or_did
        if handle_or_did.startswith("did:")
        else _resolve_handle_to_did(handle_or_did)
    )

    at_uri = f"at://{did}/app.bsky.feed.post/{rkey}"

    # Depth 0 → only the target post, no replies
    r = requests.get(
        f"{APPVIEW}/app.bsky.feed.getPostThread",
        params={"uri": at_uri, "depth": 0},
        timeout=10,
    )
    r.raise_for_status()
    thread = r.json().get("thread", {})
    if adult_filter and (mark := feeds_adult.bluesky_mark(thread.get("post") or {})):
        raise AdultContent(mark)

    # Helper to pull full-size (or thumb) image URLs
    def extract(node):
        images = []
        post = node.get("post") if "post" in node else node
        embed = post.get("embed", {})
        if embed.get("$type") == "app.bsky.embed.images#view":
            for img in embed.get("images", []):
                img_url = img.get("fullsize") or img.get("thumb")
                if img_url:
                    images.append(img_url)
        return images

    return extract(thread)

def _get_page(url: str, headers: Optional[dict] = None, timeout: Optional[float] = None):
    """An article page: public internet addresses only, redirects checked
    again, at most net_guard.PAGE_MAX_BYTES read (entry links come from the
    feed's author). Tests replace this."""
    return net_guard.get_page(url, headers=headers, timeout=timeout or 10)


def _fetch_html(url: str, adult_filter: bool = False) -> Optional[str]:
    """The page's HTML, or None if it isn't HTML. Raises if the request fails,
    and with adult_filter AdultContent if the page is marked as adult."""
    # Set reasonable timeout and headers
    headers = {
        'User-Agent': 'Mozilla/5.0 (compatible; RSS Bot/1.0; +https://example.com/bot)'
    }
    if link_video_id(url):
        headers.update(YOUTUBE_COOKIE)
    response = _get_page(url, headers=headers, timeout=10)
    response.raise_for_status()

    # Only process HTML content
    content_type = response.headers.get('content-type', '').lower()
    if 'text/html' not in content_type:
        return None

    html = response.text
    if adult_filter and (mark := feeds_adult.page_mark(url, html, response.headers)):
        raise AdultContent(mark)
    # Same page, no extra request: note any embedded YouTube video for the post.
    remember_page_video(url, html)
    return html


# IsThereAnyDeal. Every bundle page has the same site-wide "Bundles" og:image,
# every giveaway page the same "Giveaways" one (1200x630, so they aren't caught
# as placeholders), but the page's own data (`var page = ["Bundle", {...}];`)
# lists each game with its banners. Deals link the game's page, whose og:image
# is the game's banner.
_ITAD_LISTING_RE = re.compile(r'https?://(?:www\.)?isthereanydeal\.com/(?:bundles|giveaways)/\d+', re.IGNORECASE)
_ITAD_GAME_RE = re.compile(r'https?://(?:www\.)?isthereanydeal\.com/game/', re.IGNORECASE)
_ITAD_PAGE_DATA_RE = re.compile(r'\bvar page\s*=\s*')
_ITAD_BANNERS = ("banner600", "banner400", "banner300")  # best first; some games lack the largest


def _itad_page_data(html: str) -> dict:
    """The data an ITAD page is built from. Raises if it isn't there."""
    start = _ITAD_PAGE_DATA_RE.search(html)
    if not start:
        raise ValueError("no page data")
    page, _ = json.JSONDecoder().raw_decode(html, start.end())
    return page[1]


def _itad_safe(item: dict) -> bool:
    """Whether the adult filter lets a game, bundle or giveaway show its
    picture. This site marks every one, so only an explicit "mature": false
    counts."""
    return item.get("mature") is False


def _fetch_og_image_from_url(url: str, adult_filter: bool = False) -> Optional[str]:
    """
    Fetch the URL and try to extract OpenGraph image meta tag.
    Returns the first og:image URL found, or None. With adult_filter, raises
    AdultContent if the page is marked as adult.
    """
    try:
        html = _fetch_html(url, adult_filter)
        if html is None:
            return None
        if adult_filter and _ITAD_GAME_RE.match(url) and not _itad_safe(_itad_page_data(html)["game"]):
            raise AdultContent("IsThereAnyDeal's mature mark")

        og_image_url = _og_content(html, "og:image")
        if og_image_url:
            og_image_url = unescape(og_image_url)  # &amp; in query strings
            if _is_placeholder_og_image(html, og_image_url):
                return None
            # Handle relative URLs
            if og_image_url.startswith('//'):
                og_image_url = 'https:' + og_image_url
            elif og_image_url.startswith('/'):
                parsed = urlparse(url)
                og_image_url = f"{parsed.scheme}://{parsed.netloc}{og_image_url}"
            elif not og_image_url.startswith(('http://', 'https://')):
                og_image_url = urljoin(url, og_image_url)
                
            return og_image_url
            
    except AdultContent:
        raise
    except Exception as e:
        # Log error but don't fail completely
        print(f"Warning: Failed to fetch OpenGraph image from {url}: {e}")
    
    return None


def _itad_banners(html: str, adult_filter: bool) -> list[str]:
    """The banner of each game on an ITAD bundle or giveaway page, in the
    page's order. With adult_filter, adult games are left out, and a page that
    is adult as a whole gives none."""
    listing = _itad_page_data(html)["liveData"]
    if adult_filter and not _itad_safe(listing):
        return []
    # A giveaway lists its games directly, a bundle in price tiers.
    games = listing["games"] if "games" in listing else [g for tier in listing["tiers"] for g in tier["games"]]
    banners: list[str] = []
    for game in games:
        if adult_filter and not _itad_safe(game):
            continue
        assets = game.get("assets") or {}  # an empty list for a game without pictures
        url = next((assets[size] for size in _ITAD_BANNERS if size in assets), None)
        if url and url.startswith("https://") and url not in banners:
            banners.append(url)
    return banners


def find_gallery(entry: Any, adult_filter: bool = False) -> list[str]:
    """Every picture for an entry that can have several (ITAD bundles and
    giveaways, Bluesky posts), else []. With [] the card shows
    find_thumbnail's single image. adult_filter: see find_thumbnail."""
    entry_url = entry.get('link') or entry.get('url') or ""
    if "bsky.app/profile" in entry_url:
        try:
            return get_image_urls(entry_url, adult_filter)
        except AdultContent:
            raise
        except Exception as e:
            print(f"Warning: Failed to get Bluesky images from {entry_url}: {e}")
            return []
    if not _ITAD_LISTING_RE.match(entry_url):
        return []
    try:
        return _itad_banners(_fetch_html(entry_url, adult_filter) or "", adult_filter)
    except AdultContent:
        raise
    except Exception as e:  # page down, or its data laid out differently
        print(f"Warning: No game banners from {entry_url}: {e!r}")
        return []


def find_thumbnail(entry: Any, adult_filter: bool = False) -> Optional[str]:
    """
    Try to find a thumbnail image for an RSS entry. With adult_filter, raises
    AdultContent if the entry's link is marked as adult (the feed's own marks
    are feeds_adult.entry_mark).
    Order of precedence:
      1. OpenGraph image from the entry URL
      2. media_thumbnail
      3. media_content
      4. enclosures
      5. entry.links (type=image)
      6. content[...] HTML img
      7. summary HTML img
    Bluesky post images come from find_gallery.
    """
    # 1. OpenGraph image from entry URL (NEW - highest priority)
    # Skip OpenGraph for Bluesky posts to avoid getting profile pictures instead of post images
    entry_url = entry.get('link') or entry.get('url')
    if adult_filter and entry_url and (mark := feeds_adult.link_mark(entry_url)):
        raise AdultContent(mark)
    # Also skip X posts: x.com pages are JS-only, and the post is shown via FxEmbed.
    if entry_url and "bsky.app/profile" not in entry_url and not is_x_status(entry_url):
        og_image = _fetch_og_image_from_url(entry_url, adult_filter)
        if og_image:
            return og_image
    
    # 2. media_thumbnail
    if getattr(entry, 'media_thumbnail', None):
        url = entry.media_thumbnail[0].get('url')
        if url:
            return url

    # 3. media_content
    if getattr(entry, 'media_content', None):
        url = entry.media_content[0].get('url')
        if url:
            return url

    # 4. enclosures
    if getattr(entry, 'enclosures', None):
        for enc in entry.enclosures:
            href = enc.get('href') or enc.get('url')
            if href and enc.get('type', '').startswith('image/'):
                return href

    # 5. entry.links (RSS <link> tags)
    for link in getattr(entry, 'links', []):
        href = link.get('href')
        if href and link.get('type', '').startswith('image/'):
            return href

    # 6. HTML <img> in content[]
    for c in entry.get('content', []):
        html = c.get('value', '')
        m = _first_img(html)
        if m:
            img_url = m.group(1)
            # Handle relative URLs
            if img_url and entry_url:
                if img_url.startswith('//'):
                    img_url = 'https:' + img_url
                elif img_url.startswith('/'):
                    parsed = urlparse(entry_url)
                    img_url = f"{parsed.scheme}://{parsed.netloc}{img_url}"
                elif not img_url.startswith(('http://', 'https://')):
                    img_url = urljoin(entry_url, img_url)
            return img_url

    # 7. HTML <img> in summary
    summary = entry.get('summary', '')
    m = _first_img(summary)
    if m:
        img_url = m.group(1)
        # Handle relative URLs
        if img_url and entry_url:
            if img_url.startswith('//'):
                img_url = 'https:' + img_url
            elif img_url.startswith('/'):
                parsed = urlparse(entry_url)
                img_url = f"{parsed.scheme}://{parsed.netloc}{img_url}"
            elif not img_url.startswith(('http://', 'https://')):
                img_url = urljoin(entry_url, img_url)
        return img_url

    return None
