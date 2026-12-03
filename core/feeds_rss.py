# core/feeds_rss.py
"""
Async RSS feed polling with database-backed state management.
"""
from __future__ import annotations
from datetime import datetime, timezone, timedelta
from typing import Dict, List, Any, Optional, Tuple
from zoneinfo import ZoneInfo
import re
import hashlib
import json
import asyncio
import logging

import feedparser
import aiohttp

from core.feeds_thumbnails import find_thumbnail
from core.feeds_video import find_entry_video, is_youtube_feed
from core.config import config

log = logging.getLogger("tausendsassa.feeds_rss")

# Configuration constants
TZ = ZoneInfo("Europe/Berlin")
# Card and embed descriptions are cut to this many characters (at a word),
# here for posts and in feeds_cv2 for the /feeds preview.
DESCRIPTION_MAX_CHARS = 500
# New entries older than this are skipped (RSS_MAX_POST_AGE_SECONDS, default 1 day).
MAX_AGE = timedelta(seconds=config.max_post_age_seconds)

# Fetch-once/fan-out state: each feed URL is fetched a single time per poll cycle
# and the parsed result is handed to every guild that uses that URL. NOT_MODIFIED
# distinguishes an HTTP 304 (reuse the last parse) from a fetch error (None); the
# last successful parse per URL is kept so a 304 can still fan out to guilds that
# haven't posted the current entries yet (e.g. a freshly added feed).
NOT_MODIFIED = object()
_last_parsed: Dict[str, "feedparser.FeedParserDict"] = {}
# Why the last fetch of a URL produced nothing ("HTTP 404", ...); cleared on
# success. The poll loop counts such a fetch as a failure and shows the reason.
last_fetch_error: Dict[str, str] = {}


def _fetch_error(url: str, reason: str) -> None:
    """Record why a fetch produced nothing; returns None for the caller."""
    log.debug("%s: %s", url, reason)
    last_fetch_error[url] = reason
    return None


def _fmt_timestamp(dt: datetime, guild_id: int = None) -> str:
    """Format datetime as ISO timestamp for Discord embed"""
    return dt.astimezone(timezone.utc).isoformat().replace('+00:00', 'Z')


def _entry_published(entry) -> datetime | None:
    """Extract published datetime from feed entry"""
    if "published_parsed" in entry and entry.published_parsed:
        return datetime(*entry.published_parsed[:6], tzinfo=timezone.utc)
    if "updated_parsed" in entry and entry.updated_parsed:
        return datetime(*entry.updated_parsed[:6], tzinfo=timezone.utc)
    return None


def _create_content_hash(entry) -> str:
    """Create a hash of the entry content for change detection"""
    content_parts = [
        str(entry.get("title", "")),
        str(entry.get("summary", "")),
        str(entry.get("description", "")),
        str(entry.get("link", "")),
        str([c.get("value", "") for c in entry.get("content", [])]),
    ]
    content_string = "|".join(content_parts)
    return hashlib.md5(content_string.encode('utf-8')).hexdigest()


def _get_feed_timeout(url: str) -> int:
    """Get appropriate timeout for a feed URL based on known slow feeds"""
    feed_timeouts = config.feed_specific_timeouts
    url_lower = url.lower()

    for pattern, timeout in feed_timeouts.items():
        if pattern in url_lower:
            return timeout

    return config.http_timeout


def _create_feed_hash(parsed_feed) -> str:
    """Create hash of entire feed for change detection"""
    entries_data = []
    for entry in parsed_feed.entries:
        entry_data = {
            'title': entry.get('title', ''),
            'summary': entry.get('summary', ''),
            'link': entry.get('link', ''),
            'published': str(entry.get('published_parsed', '')),
            'updated': str(entry.get('updated_parsed', ''))
        }
        entries_data.append(entry_data)

    feed_string = json.dumps(entries_data, sort_keys=True)
    return hashlib.md5(feed_string.encode('utf-8')).hexdigest()


# Remove HTML tags from text
_REMOVE_TAGS = re.compile(r'<[^>]+>')
_HTML_ENTITIES = {
    '&quot;': '"',
    '&amp;': '&',
    '&lt;': '<',
    '&gt;': '>',
    '&apos;': "'",
    '&nbsp;': ' ',
    '&#39;': "'",
    '&#34;': '"',
    '&#38;': '&',
    '&#60;': '<',
    '&#62;': '>',
}


def _strip_html(text: str) -> str:
    """Strip HTML tags and decode HTML entities from text"""
    if not text:
        return text

    text = _REMOVE_TAGS.sub('', text)

    for entity, replacement in _HTML_ENTITIES.items():
        text = text.replace(entity, replacement)

    text = re.sub(r'&#(\d+);', lambda m: chr(int(m.group(1))), text)

    return text.strip()

# Keys in embed_template that configure the feed rather than describe the post.
# They are skipped when the template is rendered into an embed.
_TEMPLATE_CONTROL_KEYS = {"categories"}


def category_filter(feed_cfg: Dict[str, Any]) -> set[str]:
    """Return the feed's category whitelist (lower-cased), or an empty set.

    Stored as embed_template["categories"], either a list (["Anime", "Manga"])
    or a comma-separated string ("Anime, Manga"). Empty = no filtering.
    """
    tpl = feed_cfg.get("embed_template") or {}
    raw = tpl.get("categories") if isinstance(tpl, dict) else None
    if not raw:
        return set()
    if isinstance(raw, str):
        raw = raw.split(",")
    return {str(c).strip().lower() for c in raw if str(c).strip()}


def _entry_categories(entry) -> set[str]:
    """Lower-cased <category> values of an entry (feedparser exposes them as tags)."""
    cats = set()
    for tag in entry.get("tags", None) or []:
        term = (tag.get("term") or tag.get("label") or "").strip().lower()
        if term:
            cats.add(term)
    return cats


def _entry_matches_categories(entry, wanted: set[str]) -> bool:
    """True if no filter is set, or the entry has at least one wanted category."""
    return not wanted or bool(_entry_categories(entry) & wanted)


def _normalize_guid(guid: str, feed_url: str) -> str:
    """
    Normalize GUID to ensure stable deduplication.

    isthereanydeal.com uses GUIDs like 'game-name@1769911251' where the
    timestamp part changes on every feed update, causing false duplicates.
    We strip the timestamp to get a stable identifier.
    """
    if not guid:
        return guid

    # For isthereanydeal.com feeds, strip the @timestamp suffix
    if 'isthereanydeal.com' in feed_url:
        # Pattern: game-slug@timestamp (timestamp is a Unix epoch)
        match = re.match(r'^(.+)@\d{10}$', guid)
        if match:
            return match.group(1)

    return guid


async def _fetch_feed(url: str, session: aiohttp.ClientSession,
                      cache_data: Optional[Dict] = None, force: bool = False):
    """
    Fetch and parse a feed, using conditional GET (ETag/Last-Modified) for politeness.

    Returns one of:
      - NOT_MODIFIED  — server answered 304 (caller reuses the last parse)
      - None          — error / non-200 / unparseable
      - (parsed_feed, new_cache_data) — a fresh 200 parse

    With force=True the conditional headers are skipped, forcing a full 200 (used
    after a restart when there is no cached parse to reuse on a 304).
    """
    headers = {
        'User-Agent': 'RSS Bot/1.0 (compatible; +https://example.com/bot)'
    }

    if cache_data and not force:
        if cache_data.get('etag'):
            headers['If-None-Match'] = cache_data['etag']
        if cache_data.get('last_modified'):
            headers['If-Modified-Since'] = cache_data['last_modified']

    try:
        timeout = aiohttp.ClientTimeout(total=_get_feed_timeout(url))
        async with session.get(url, headers=headers, timeout=timeout) as response:
            if response.status == 304:
                log.debug("%s: 304 Not Modified", url)
                return NOT_MODIFIED

            if response.status != 200:
                return _fetch_error(url, f"HTTP {response.status}")

            content = await response.read()

            # Parse feed in thread pool (feedparser is sync)
            parsed = await asyncio.to_thread(feedparser.parse, content)
            if parsed.bozo:
                return _fetch_error(url, f"unparseable feed ({len(content)} bytes): "
                                         f"{parsed.get('bozo_exception')!r}")

            if not hasattr(parsed, 'entries') or parsed.entries is None:
                return _fetch_error(url, "parsed, but no entries list")

            new_cache_data = {
                'content_hash': _create_feed_hash(parsed),
                'etag': response.headers.get('etag'),
                'last_modified': response.headers.get('last-modified'),
            }

            return parsed, new_cache_data

    except Exception as exc:
        return _fetch_error(url, f"fetch failed: {exc!r}")


async def fetch_parsed(url: str, session: aiohttp.ClientSession, db):
    """Fetch a feed URL once and return its parsed form (or None on error).

    Fetched a single time per poll cycle regardless of how many guilds use the
    URL; the per-guild "already posted?" check lives in extract_new_embeds(). The
    global feed_cache (ETag/Last-Modified/hash) only saves bandwidth here — it no
    longer gates whether a guild posts, which is what previously made a shared
    feed land in only one server.
    """
    cache_data = await db.cache.get_feed_cache_dict(url)
    result = await _fetch_feed(url, session, cache_data)

    if result is NOT_MODIFIED:
        cached = _last_parsed.get(url)
        if cached is not None:
            log.debug("%s: reusing last parse (%d entries)", url, len(cached.entries))
            last_fetch_error.pop(url, None)
            return cached
        # No in-memory parse to reuse (e.g. right after a restart): force a full
        # fetch so guilds still receive the current entries.
        log.debug("%s: 304 but no parse in memory, refetching in full", url)
        result = await _fetch_feed(url, session, cache_data, force=True)

    if result is NOT_MODIFIED:
        return _fetch_error(url, "304 Not Modified to an unconditional request")
    if result is None:
        return None

    parsed, new_cache_data = result
    log.debug("%s: fetched, %d entries", url, len(parsed.entries))
    last_fetch_error.pop(url, None)
    await db.cache.set_feed_cache(
        url,
        etag=new_cache_data.get('etag'),
        last_modified=new_cache_data.get('last_modified'),
        content_hash=new_cache_data.get('content_hash'),
    )
    _last_parsed[url] = parsed
    return parsed


async def extract_new_embeds(parsed, feed_cfg: Dict[str, Any], guild_id: int, db) -> List[Dict[str, Any]]:
    """Per-guild posting decision against an already-parsed feed.

    Runs once per (guild, feed) using the guild's own posted_entries as the sole
    dedup — so the same URL in several guilds posts independently. Handles both
    new entries (within MAX_AGE, up to max_items) and edits to entries this guild
    has already posted. Fetching happens once per URL in fetch_parsed().
    """
    new_embeds: List[Dict[str, Any]] = []
    max_items = feed_cfg.get("max_items", 3)
    url = feed_cfg.get("feed_url", "")

    # Filter BEFORE slicing to max_items, otherwise a burst of off-topic items at
    # the top of the feed would push matching items out of the window unseen.
    wanted = category_filter(feed_cfg)
    entries = [e for e in parsed.entries if _entry_matches_categories(e, wanted)]
    counts = {"new": 0, "edits": 0, "posted": 0, "old": 0, "no_id": 0}

    for entry in entries[:max_items]:
        guid = entry.get("id") or entry.get("link") or entry.get("url")
        if not guid:
            counts["no_id"] += 1
            continue
        guid = _normalize_guid(guid, url)
        entry_link = entry.get("link") or entry.get("url")

        current_hash = _create_content_hash(entry)

        # Already posted in THIS guild? Then only re-emit if the content changed.
        stored_entry = await db.feeds.get_entry(guild_id, guid)
        if stored_entry:
            stored_hash = stored_entry.content_hash
            if stored_hash and stored_hash != current_hash:
                message_info = await db.feeds.get_message_info(guild_id, guid)
                if message_info:
                    embed = _create_embed(entry, feed_cfg, guild_id)
                    embed["is_update"] = True
                    embed["message_info"] = message_info
                    embed["guid"] = guid
                    embed["entry_link"] = entry_link
                    new_embeds.append(embed)
                    await db.feeds.mark_entry_posted(guild_id, guid, content_hash=current_hash, entry_link=entry_link)
                    counts["edits"] += 1
                    continue
            counts["posted"] += 1
            continue

        # New entry for this guild — skip anything older than MAX_AGE so a freshly
        # added feed posts only recent items, not the whole backlog.
        published = _entry_published(entry) or datetime.now(timezone.utc)
        if datetime.now(timezone.utc) - published > MAX_AGE:
            counts["old"] += 1
            continue

        embed = _create_embed(entry, feed_cfg, guild_id)
        embed["guid"] = guid
        embed["entry_link"] = entry_link
        embed["is_update"] = False
        new_embeds.append(embed)

        # Mark as sent (message info is filled in after the post succeeds)
        await db.feeds.mark_entry_posted(guild_id, guid, content_hash=current_hash, entry_link=entry_link)
        counts["new"] += 1

    log.debug(
        "%s (guild %s): %d entries, %d after category filter %s, checked %d (max_items): "
        "%d new, %d edits, %d already posted, %d older than %s, %d without id",
        feed_cfg.get("name"), guild_id, len(parsed.entries), len(entries),
        sorted(wanted) if wanted else "(none)", min(len(entries), max_items),
        counts["new"], counts["edits"], counts["posted"], counts["old"], MAX_AGE, counts["no_id"])
    return new_embeds


def _create_embed(entry, feed_cfg: Dict[str, Any], guild_id: int = None) -> Dict[str, Any]:
    """Create embed from entry and feed config"""
    published = _entry_published(entry) or datetime.now(timezone.utc)
    thumb = find_thumbnail(entry)
    tpl = feed_cfg.get("embed_template", {})
    embed = _render_template(tpl, entry, thumb, published, guild_id)
    if not embed.get("title"):
        # Templates without a title (feeds created in older web panel versions
        # stored only {"cv2": ...}) would otherwise show the feed's name on
        # every card: use the entry's own title, when it has one.
        entry_title = _strip_html(str(entry.get("title") or "")).strip()
        if entry_title:
            embed["title"] = entry_title

    raw_desc = entry.get("summary", "") or entry.get("description", "")
    desc = embed.get("description", "").strip()
    if not desc:
        desc = raw_desc

    desc = _strip_html(desc)

    if len(desc) > DESCRIPTION_MAX_CHARS:
        desc = desc[:DESCRIPTION_MAX_CHARS].rsplit(' ', 1)[0] + "[...]"

    embed["description"] = desc
    embed["_raw_description"] = raw_desc  # kept for video/GIF URL detection

    img = embed.get("image", {}) or {}
    if not img.get("url") and thumb:
        embed["image"] = {"url": thumb}

    # YouTube: posted as its own message so Discord shows a playable player
    # (find_thumbnail above already fetched the article page, filling the cache).
    video_url, link_is_video = find_entry_video(entry)
    if video_url:
        embed["_video_url"] = video_url
        if link_is_video:
            if is_youtube_feed(feed_cfg.get("feed_url", "")):
                embed["_video_only"] = True  # player alone; it carries title + channel
            else:
                # e.g. LiveChart: the player below shows the thumbnail.
                # [M2] Drop the key rather than leave "image": {}. Legacy-embed feeds
                # send the dict as-is via Embed.from_dict; Discord accepts and ignores
                # an empty image (verified live), so this only keeps the payload clean.
                embed.pop("image", None)

    # Propagate author for "Posted by u/..." display. Kept under a private
    # key: a bare string in embed["author"] is serialized as-is on the legacy
    # webhook path, which Discord rejects (400/50035 "Expected an
    # object/dictionary").
    author = entry.get("author", "").strip()
    if author:
        embed["_author_name"] = author
    return embed


async def mark_entry_posted(guild_id: int, guid: str, message_id: int,
                            channel_id: int, db, feed_id: int = None,
                            entry_link: str = None, media_count: int = None) -> None:
    """Mark an entry as posted with message information"""
    await db.feeds.mark_entry_posted(guild_id, guid, message_id, channel_id, feed_id=feed_id, entry_link=entry_link, media_count=media_count)


async def cleanup_old_entries(guild_id: int, db) -> int:
    """Clean up old entries for a specific guild (older than 1 week)"""
    deleted = await db.feeds.cleanup_old_entries(guild_id, days=7)

    # Also cleanup old entry hashes
    await db.cache.cleanup_old_hashes(days=30)

    return deleted


def _render_template(template: Dict[str, Any],
                     entry,
                     thumb_url: str | None,
                     published: datetime,
                     guild_id: int = None) -> Dict[str, Any]:
    """Render embed template with entry data"""
    from collections import defaultdict
    from core.timezone_util import to_guild_timezone

    def _fmt(value: Any) -> Any:
        if isinstance(value, str):
            safe = defaultdict(str)
            for k, v in entry.items():
                if v is not None:
                    if k == 'title':
                        safe[k] = _strip_html(str(v))
                    else:
                        safe[k] = str(v)
                else:
                    safe[k] = ""
            safe['link'] = entry.get('link', '')
            safe['thumbnail'] = thumb_url or ''

            if guild_id:
                guild_published = to_guild_timezone(published, guild_id)
                safe['published_custom'] = guild_published.strftime("%d.%m.%Y %H:%M")
            else:
                safe['published_custom'] = published.astimezone(TZ).strftime("%d.%m.%Y %H:%M")
            return value.format_map(safe)
        if isinstance(value, dict):
            return {k: _fmt(v) for k, v in value.items()}
        return value

    embed = _fmt({k: v for k, v in (template or {}).items() if k not in _TEMPLATE_CONTROL_KEYS})
    embed["timestamp"] = _fmt_timestamp(published, guild_id)
    return embed
