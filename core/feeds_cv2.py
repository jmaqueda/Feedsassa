"""Components-V2 feed entry rendering for feed posts.

Each entry -> Container(accent=feed_color) inside LayoutView:
  ## [emoji-stripped title](url)
  description (cleaned, <= feeds_rss.DESCRIPTION_MAX_CHARS)
  MediaGallery (if images)
  ---------
  [timestamp (disabled)] [Open (link button)]

Sent via webhook with per-feed username/avatar.
"""
from __future__ import annotations

import logging
import re
from datetime import datetime
from io import BytesIO
from typing import Any
from urllib.parse import urlparse

import aiohttp
import discord

from core import net_guard
from zoneinfo import ZoneInfo

from core.feedback_menu import FeedCardFeedbackButton
from core.feeds_rss import DESCRIPTION_MAX_CHARS, _strip_html, link_for_discord

log = logging.getLogger("tausendsassa.feeds_cv2")
TZ = ZoneInfo("Europe/Berlin")
_EMOJI_RE = re.compile(r"[^\w\s@#\-.,!?(){}|&+/'\":;—–]")
_MD_LINK_RE = re.compile(r"\[([^\]]*)\]\([^)]+\)")
_SVG_RE = re.compile(r"\.svg(\?|#|$)", re.IGNORECASE)
# gifv before gif, or a .gifv link is cut to .gif
_IMGUR_GIF_RE = re.compile(r"https?://(?:i\.)?imgur\.com/[a-zA-Z0-9]+\.(?:gifv|gif|mp4)", re.IGNORECASE)
# Discord's MediaGallery caps at 10 items; exceeding it raises ValueError and
# fails the whole entry.
MAX_MEDIA_ITEMS = 10
_GFYCAT_RE = re.compile(r"https?://(?:www\.)?gfycat\.com/[a-z0-9]+", re.IGNORECASE)
_GIPHY_RE = re.compile(r"https?://(?:www\.)?giphy\.com/(?:gifs|embed)/[a-zA-Z0-9\-]+", re.IGNORECASE)
_TENOR_RE = re.compile(r"https?://(?:www\.)?tenor\.com/view/[^\s]+", re.IGNORECASE)
# Not RedGifs: its entries post as a normal card.
_VIDEO_HOSTS = [_IMGUR_GIF_RE, _GFYCAT_RE, _GIPHY_RE, _TENOR_RE]

# Image hosts that Discord's media proxy can't load (Cloudflare bot protection
# answers it with a challenge, so the MediaGallery shows a broken tile). For
# these the bot downloads the image itself and uploads it as an attachment.
ATTACH_IMAGE_HOSTS = ("animenewsnetwork.com",)
MAX_ATTACH_IMAGE_BYTES = 8 * 1024 * 1024
_IMAGE_EXT = {"image/jpeg": "jpg", "image/jpg": "jpg", "image/png": "png",
              "image/webp": "webp", "image/gif": "gif"}
# ANN's og:image is a 600x315 crop; the same path serves a 1200x630 crop.
_ANN_CROP_RE = re.compile(r"/thumbnails/crop600x315")


def needs_image_attachment(img_url: str) -> bool:
    """True if this image must be uploaded rather than linked."""
    host = (urlparse(img_url).hostname or "").lower()
    return any(host == h or host.endswith("." + h) for h in ATTACH_IMAGE_HOSTS)


def _image_candidates(img_url: str) -> list[str]:
    """URLs to try, best quality first, the original last."""
    if "animenewsnetwork.com" in img_url and _ANN_CROP_RE.search(img_url):
        return [_ANN_CROP_RE.sub("/thumbnails/crop1200x630", img_url), img_url]
    return [img_url]


async def fetch_image_attachment(
    img_url: str,
    session: aiohttp.ClientSession,
    referer: str | None = None,
    basename: str = "feed_image",
) -> tuple[str, BytesIO] | None:
    """Download an image for upload. Returns ("attachment://name.ext", data) or None."""
    headers = {
        # Same UA the og:image lookup already uses successfully against these hosts.
        "User-Agent": "Mozilla/5.0 (compatible; RSS Bot/1.0; +https://example.com/bot)",
        "Accept": "image/jpeg,image/png,image/gif,image/*;q=0.8",
    }
    if referer:
        headers["Referer"] = referer
    for candidate in _image_candidates(img_url):
        try:
            async with session.get(candidate, headers=headers,
                                   timeout=aiohttp.ClientTimeout(total=15)) as resp:
                ctype = resp.headers.get("content-type", "").split(";")[0].strip().lower()
                if resp.status != 200 or not ctype.startswith("image/"):
                    log.debug("Image %s -> HTTP %s %s", candidate, resp.status, ctype)
                    continue
                data = await net_guard.read_capped(resp, MAX_ATTACH_IMAGE_BYTES)
        except Exception as exc:
            log.debug("Image download failed for %s: %s", candidate, exc)
            continue
        if not data or len(data) > MAX_ATTACH_IMAGE_BYTES:
            continue
        ext = _IMAGE_EXT.get(ctype, "jpg")
        return f"attachment://{basename}.{ext}", BytesIO(data)
    log.warning("Could not download feed image %s", img_url)
    return None


def find_raw_video_url(entry_data: dict, entry_link: str = "") -> str | None:
    """Return an external video/GIF host URL for Discord auto-embed, or None.

    CV2 MediaGallery can't play video; posting a raw URL lets Discord's
    native auto-embed handle the player.

    Only returns URLs from known external hosts (Imgur GIFs, Giphy, Tenor, etc.).
    """
    # Check both the cleaned description and the raw (pre-HTML-stripped) description
    desc = entry_data.get("description", "") or entry_data.get("summary", "")
    raw = entry_data.get("_raw_description", "")
    search_texts = [desc]
    if raw and raw != desc:
        search_texts.append(raw)
    for text in search_texts:
        if not text:
            continue
        for pat in _VIDEO_HOSTS:
            m = pat.search(text)
            if m:
                return m.group(0)
    return None

def _strip_emoji(text: str) -> str:
    """`text` without emoji and other symbols. That includes [ ] < >, so a
    card title can't close its own link or start another one."""
    return _EMOJI_RE.sub("", text).strip()


# Percent-encoded in an entry URL that goes into a card's title link
# "[title](url)": each could end the link early or start another one.
_LINK_URL_ESCAPES = {c: f"%{ord(c):02X}" for c in "()[]<>\\\"'`"}
_LINK_TEXT_RE = re.compile(r"[\[\]<>]")


def _link_url(url) -> str:
    """An entry URL ready for "[title](url)": '' unless it's http(s), and with
    brackets, quotes, backslashes, spaces and control characters percent-encoded,
    so the feed can't end the link early and add one of its own."""
    url = str(url or "").strip()
    if not re.match(r"https?://", url, re.IGNORECASE):
        return ""
    url = link_for_discord(url)  # what Discord accepts, as for the Open button
    return "".join(_LINK_URL_ESCAPES.get(c) or (f"%{ord(c):02X}" if c.isspace() or ord(c) < 32 else c)
                   for c in url)


def _plain_line(text: str) -> str:
    """Feed text for one line of a card (the author): no [ ] < >, so it can't
    form a link, and no line breaks."""
    return re.sub(r"\s+", " ", _LINK_TEXT_RE.sub("", text)).strip()


def _clean_description(text: str, title: str = "") -> str:
    text = _strip_html(text).strip()
    text = _MD_LINK_RE.sub(r"\1", text)
    text = re.sub(r"\s+", " ", text).strip()
    if title and text:
        tlen = min(len(text), len(title))
        if text[:tlen].lower() == title[:tlen].lower():
            return ""
    return text if len(text) >= 1 else ""


def _fmt_timestamp(iso_str: str | None) -> str | None:
    """Convert ISO timestamp to Discord dynamic timestamp format (<t:unix:f>).
    Discord renders this in the user's local timezone automatically."""
    if not iso_str:
        return None
    try:
        s = iso_str.replace("Z", "+00:00")
        dt = datetime.fromisoformat(s)
        return f"<t:{int(dt.timestamp())}:f>"
    except (ValueError, TypeError):
        return None


def build_entry_view(
    entry_data: dict[str, Any],
    feed_name: str,
    feed_color: int = 0x3498DB,
    *,
    gallery_images: list[str] | None = None,
    guild_id: int | None = None,
) -> discord.ui.LayoutView:
    """Build a single-entry CV2 LayoutView from _create_embed output.

    gallery_images: Optional images. If provided, the MediaGallery shows all of
    them instead of the entry's single image.
    guild_id: If provided, a Feedback button is added next to the Open button.
    """
    view = discord.ui.LayoutView(timeout=None)
    container = discord.ui.Container(accent_colour=discord.Colour(feed_color))

    title = entry_data.get("title", feed_name)
    raw_url = str(entry_data.get("url") or entry_data.get("entry_link", "") or "").strip()
    url = _link_url(raw_url)  # for the title link; the Open button's is link_for_discord(raw_url)
    clean_title = _strip_emoji(title)
    container.add_item(discord.ui.TextDisplay(
        f"## [{clean_title}]({url})" if url and clean_title else f"## {clean_title or title}"
    ))

    # Timestamp + optional author ("Posted by name · 2h ago")
    ts = _fmt_timestamp(entry_data.get("timestamp"))
    author = _plain_line(entry_data.get("_author_name", ""))
    byline_parts = [f"Posted by {author}"] if author else []
    if ts:
        byline_parts.append(ts)
    if byline_parts:
        container.add_item(discord.ui.TextDisplay("-# " + " · ".join(byline_parts)))
    desc = _clean_description(entry_data.get("description", ""), title)
    if desc:
        # Posts arrive cut already; the /feeds preview passes the raw summary.
        if len(desc) > DESCRIPTION_MAX_CHARS:
            desc = desc[:DESCRIPTION_MAX_CHARS].rsplit(" ", 1)[0] + "[...]"
        container.add_item(discord.ui.TextDisplay(desc))

    # Collect images: the entry's gallery, else its single image
    images = []
    if gallery_images:
        images = gallery_images
    else:
        img = (entry_data.get("image") or {}).get("url", "")
        if img and not _SVG_RE.search(img):
            images = [img]

    if images:
        gallery = discord.ui.MediaGallery()
        for img in images[:MAX_MEDIA_ITEMS]:
            gallery.add_item(media=img)
        container.add_item(gallery)

    # Open + Feedback buttons

    if url:
        row = discord.ui.ActionRow()
        row.add_item(discord.ui.Button(
            label="Open", style=discord.ButtonStyle.link, url=link_for_discord(raw_url)))
        if guild_id:
            # Answered by the handler the feedback cog registers at startup, so
            # the button keeps working after restarts (see FeedCardFeedbackButton).
            row.add_item(FeedCardFeedbackButton(guild_id))
        container.add_item(row)

    view.add_item(container)
    return view
