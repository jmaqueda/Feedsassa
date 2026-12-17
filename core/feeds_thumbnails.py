# core/thumbnails.py
from html import unescape
from typing import Any, Optional
import json
import requests
import re
from urllib.parse import urljoin, urlparse

from core import net_guard
from core.feeds_video import is_x_status, remember_page_video

# Regex patterns for finding images in HTML
_IMG_REGEX = re.compile(r'<img[^>]+src=[\'"]([^\'"]+)[\'"]', re.IGNORECASE)
_OG_IMAGE_REGEX = re.compile(r'<meta[^>]+property=[\'"]og:image[\'"][^>]+content=[\'"]([^\'"]+)[\'"]', re.IGNORECASE)
_OG_IMAGE_REGEX_ALT = re.compile(r'<meta[^>]+content=[\'"]([^\'"]+)[\'"][^>]+property=[\'"]og:image[\'"]', re.IGNORECASE)

# Site-wide placeholder og:images (e.g. Crunchyroll News, a JS single-page app,
# serves its 96x96 favicon on every article until JS swaps in the real image).
# Rejecting them lets find_thumbnail fall through to the feed's own media tags.
_MIN_OG_DIMENSION = 200
_PLACEHOLDER_PATH_RE = re.compile(r'favicon|apple-touch-icon', re.IGNORECASE)


def _og_dimension(html: str, prop: str) -> Optional[int]:
    """Value of og:image:width / og:image:height if declared, else None."""
    for pattern in (
        rf'<meta[^>]+property=[\'"]{prop}[\'"][^>]+content=[\'"](\d+)[\'"]',
        rf'<meta[^>]+content=[\'"](\d+)[\'"][^>]+property=[\'"]{prop}[\'"]',
    ):
        m = re.search(pattern, html, re.IGNORECASE)
        if m:
            return int(m.group(1))
    return None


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

def get_image_urls(post_url: str) -> list[str]:
    """Extract image URLs from Bluesky post"""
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


def _fetch_html(url: str) -> Optional[str]:
    """The page's HTML, or None if it isn't HTML. Raises if the request fails."""
    # Set reasonable timeout and headers
    headers = {
        'User-Agent': 'Mozilla/5.0 (compatible; RSS Bot/1.0; +https://example.com/bot)'
    }
    response = _get_page(url, headers=headers, timeout=10)
    response.raise_for_status()

    # Only process HTML content
    content_type = response.headers.get('content-type', '').lower()
    if 'text/html' not in content_type:
        return None

    html = response.text
    # Same page, no extra request: note any embedded YouTube video for the post.
    remember_page_video(url, html)
    return html


def _fetch_og_image_from_url(url: str) -> Optional[str]:
    """
    Fetch the URL and try to extract OpenGraph image meta tag.
    Returns the first og:image URL found, or None.
    """
    try:
        html = _fetch_html(url)
        if html is None:
            return None

        # Try both variants of og:image meta tag
        match = _OG_IMAGE_REGEX.search(html)
        if not match:
            match = _OG_IMAGE_REGEX_ALT.search(html)
            
        if match:
            og_image_url = unescape(match.group(1))  # &amp; in query strings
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
            
    except Exception as e:
        # Log error but don't fail completely
        print(f"Warning: Failed to fetch OpenGraph image from {url}: {e}")
    
    return None


# Feeds whose entry pages all share one site-wide og:image, while the entry's
# own text links to a page with the item's picture. IsThereAnyDeal giveaways:
# every /giveaways/<id>/ page has the same "Giveaways" banner (1200x630, so it
# isn't caught as a placeholder), but the entry links the game's ITAD page,
# whose og:image is the game's banner.
# (entry link pattern, pattern of the linked page to take the og:image from)
_LINKED_IMAGE_PAGES = (
    (re.compile(r'https?://(?:www\.)?isthereanydeal\.com/giveaways/', re.IGNORECASE),
     re.compile(r'https?://(?:www\.)?isthereanydeal\.com/game/[^/\s"\'<>]+/(?:info/)?', re.IGNORECASE)),
)


def _linked_page_image(entry: Any, entry_url: str) -> Optional[str]:
    """og:image of the page the entry's text links to (_LINKED_IMAGE_PAGES feeds only)."""
    for link_re, page_re in _LINKED_IMAGE_PAGES:
        if not link_re.match(entry_url):
            continue
        texts = [entry.get('summary', ''), entry.get('description', '')]
        texts += [c.get('value', '') for c in (entry.get('content') or [])]
        for text in texts:
            m = page_re.search(str(text or ''))
            if m:
                return _fetch_og_image_from_url(m.group(0))
    return None


# IsThereAnyDeal bundles: every /bundles/<id>/ page has the same "Bundles"
# og:image too, but a bundle has many games, and the page's own data
# (`var page = ["Bundle", {...}];`) lists each one with its banners.
_ITAD_BUNDLE_RE = re.compile(r'https?://(?:www\.)?isthereanydeal\.com/bundles/\d+', re.IGNORECASE)
_ITAD_PAGE_DATA_RE = re.compile(r'\bvar page\s*=\s*')
_ITAD_BANNERS = ("banner600", "banner400", "banner300")  # best first; some games lack the largest


def _bundle_banners(html: str) -> list[str]:
    """The banner of each game on an ITAD bundle page, in the page's order.

    Adult games are left out, and an adult bundle gives none: the site hides
    those pictures itself, and the feed's channel may be open to everyone.
    Only an explicit "mature": false counts as safe.
    """
    start = _ITAD_PAGE_DATA_RE.search(html)
    if not start:
        return []
    page, _ = json.JSONDecoder().raw_decode(html, start.end())
    bundle = page[1]["liveData"]
    if bundle.get("mature") is not False:
        return []
    banners: list[str] = []
    for tier in bundle["tiers"]:
        for game in tier["games"]:
            if game.get("mature") is not False:
                continue
            assets = game.get("assets") or {}  # an empty list for a game without pictures
            url = next((assets[size] for size in _ITAD_BANNERS if size in assets), None)
            if url and url.startswith("https://") and url not in banners:
                banners.append(url)
    return banners


def find_gallery(entry: Any) -> list[str]:
    """Every picture for an entry that is about several things at once (ITAD
    bundles), else []. With [] the card shows find_thumbnail's single image."""
    entry_url = entry.get('link') or entry.get('url') or ""
    if not _ITAD_BUNDLE_RE.match(entry_url):
        return []
    try:
        return _bundle_banners(_fetch_html(entry_url) or "")
    except Exception as e:  # page down, or its data laid out differently
        print(f"Warning: No game banners from {entry_url}: {e!r}")
        return []


def find_thumbnail(entry: Any) -> Optional[str]:
    """
    Try to find a thumbnail image for an RSS entry.
    Order of precedence:
      1. OpenGraph image from the entry URL (for _LINKED_IMAGE_PAGES feeds,
         first from the page the entry's text links to)
      2. media_thumbnail
      3. media_content
      4. enclosures
      5. entry.links (type=image)
      6. content[...] HTML img
      7. summary HTML img
      8. Bluesky post images
    """
    # 1. OpenGraph image from entry URL (NEW - highest priority)
    # Skip OpenGraph for Bluesky posts to avoid getting profile pictures instead of post images
    entry_url = entry.get('link') or entry.get('url')
    # Also skip X posts: x.com pages are JS-only, and the post is shown via FxEmbed.
    if entry_url and "bsky.app/profile" not in entry_url and not is_x_status(entry_url):
        og_image = _linked_page_image(entry, entry_url) or _fetch_og_image_from_url(entry_url)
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
        m = _IMG_REGEX.search(html)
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
    m = _IMG_REGEX.search(summary)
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

    # 8. Bluesky post images
    bsky_link = entry.get("link")
    if bsky_link and "bsky.app/profile" in bsky_link:
        try:
            images = get_image_urls(bsky_link)
            if images:
                print(f"Debug: Found {len(images)} Bluesky images for post: {bsky_link}")
                return images[0]
            else:
                print(f"Debug: No images found in Bluesky post: {bsky_link}")
        except Exception as e:
            print(f"Warning: Failed to get Bluesky images from {bsky_link}: {e}")
    
    return None
