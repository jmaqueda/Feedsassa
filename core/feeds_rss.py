# core/feeds_rss.py
"""
Async RSS feed polling with database-backed state management.
"""
from __future__ import annotations
from datetime import datetime, timezone, timedelta
from typing import Dict, List, Any, Optional
from zoneinfo import ZoneInfo
import re
from urllib.parse import quote, urlsplit, urlunsplit
import hashlib
import json
import asyncio
import logging

import feedparser
import aiohttp

from core import feeds_adult, net_guard
from core.feeds_adult import AdultContent
from core.feeds_thumbnails import find_gallery, find_thumbnail
from core.feeds_video import FOLLOWUPS_KEY, find_entry_video, followups_on, is_youtube_feed
from core.config import config

log = logging.getLogger("tausendsassa.feeds_rss")

# Configuration constants
TZ = ZoneInfo("Europe/Berlin")
# Card and embed descriptions are cut to this many characters (at a word),
# here for posts and in feeds_cv2 for the /feeds preview.
DESCRIPTION_MAX_CHARS = 500

# A URL's own punctuation, and existing %XX escapes, stay as they are.
_URL_SAFE = ":/?#[]@!$&'()*+,;=%~"
_BARE_PERCENT = re.compile(r"%(?![0-9A-Fa-f]{2})")


def link_for_discord(url) -> str:
    """An entry URL Discord accepts as a link (a card's Open button, a classic
    embed's title link): spaces, quotes, angle brackets, non-ASCII letters and
    other characters a URL can't hold are percent-encoded in its path, query
    and fragment; the host is left alone. Discord refuses a whole message over
    one badly formed URL, so an entry linking "…/a b" was never posted. Running
    it twice changes nothing."""
    url = str(url or "").strip()
    parts = urlsplit(url)
    if not parts.scheme or not parts.netloc:
        return url
    rest = urlunsplit(("", "", parts.path, parts.query, parts.fragment))
    return f"{parts.scheme}://{parts.netloc}" + quote(_BARE_PERCENT.sub("%25", rest), safe=_URL_SAFE)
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


def _fmt_timestamp(dt: datetime) -> str:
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


def _character(code: re.Match) -> str:
    """The character of a "&#NNN;" code, or the code itself if there's none."""
    try:
        return chr(int(code.group(1)))
    except (ValueError, OverflowError):
        return code.group(0)


def _strip_html(text: str) -> str:
    """Strip HTML tags and decode HTML entities from text"""
    if not text:
        return text

    # No tag ends after the last ">", and looking for one from every "<" there
    # takes hours on a long text made for it (see core.html_tags).
    last = text.rfind('>') + 1
    text = _REMOVE_TAGS.sub('', text[:last]) + text[last:]

    for entity, replacement in _HTML_ENTITIES.items():
        text = text.replace(entity, replacement)

    text = re.sub(r'&#(\d+);', _character, text)

    return text.strip()

# Keys in embed_template that configure the feed rather than describe the post.
# They are skipped when the template is rendered into an embed.
_TEMPLATE_CONTROL_KEYS = {"categories", FOLLOWUPS_KEY, feeds_adult.FILTER_KEY}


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

            # At most FEED_MAX_BYTES: a huge response can't run the bot out of memory.
            content = await net_guard.read_capped(response, net_guard.FEED_MAX_BYTES)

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
        # A refused private address or an oversized response: the guard's own
        # words (the same whether anything answers at that address or not).
        return _fetch_error(url, net_guard.refusal(exc) or f"fetch failed: {exc!r}")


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


async def fetch_latest(url: str, session: aiohttp.ClientSession):
    """Fetch a feed in full right now, for posting its newest entry by hand
    (FeedCog.post_latest): no conditional GET, and the poller's cache and
    health counts are left alone. The parse, or None (why: last_fetch_error)."""
    result = await _fetch_feed(url, session, force=True)
    if result is NOT_MODIFIED:
        return _fetch_error(url, "304 Not Modified to an unconditional request")
    return result[0] if result else None


# A posted_entries row without a message, recorded less than this long ago, is
# an entry the poller is posting right now: it records entries before posting
# them, and posts only after every feed of the cycle is fetched. If the post
# fails, the poller forgets the row at once (FeedCog._retry_unsent), except
# for an entry it gave up on: that row stays, and is old after this long.
BEING_POSTED = timedelta(minutes=5)


async def latest_embed(parsed, feed_cfg: Dict[str, Any], guild_id: int, db) -> Optional[Dict[str, Any]]:
    """The embed for the feed's newest entry that passes its category filter,
    for posting it by hand: unlike extract_new_embeds, no max_items or age
    limit, and it's returned even if this server has posted it before (an admin
    checking a changed feed wants to see it). Recorded as posted, with its
    content hash, before it's posted, so the poller won't post it too;
    undo_latest_mark takes that back if the post fails.
    If the poller recorded that entry moments ago and hasn't posted it yet,
    {"being_posted": True, "title", "guid"} instead, and nothing is recorded.
    None if no entry matches the filter (or none has an ID or link)."""
    wanted = category_filter(feed_cfg)
    url = feed_cfg.get("feed_url", "")
    for entry in parsed.entries:
        if not _entry_matches_categories(entry, wanted):
            continue
        guid = entry.get("id") or entry.get("link") or entry.get("url")
        if not guid:
            continue
        guid = _normalize_guid(guid, url)
        entry_link = entry.get("link") or entry.get("url")
        stored = await db.feeds.get_entry(guild_id, guid)
        if (stored is not None and stored.message_id is None and stored.posted_at is not None
                and datetime.now(timezone.utc) - stored.posted_at < BEING_POSTED):
            return {"being_posted": True, "title": entry.get("title"), "entry_link": entry_link, "guid": guid}
        # find_thumbnail fetches pages with blocking requests: not on the event loop.
        embed = await asyncio.to_thread(_create_embed, entry, feed_cfg)
        content_hash = _create_content_hash(entry)
        embed.update(guid=guid, entry_link=entry_link, is_update=False,
                     _undo={"hash": content_hash,
                            "before": (stored.content_hash, stored.posted_at) if stored is not None else None})
        await db.feeds.mark_entry_posted(guild_id, guid, content_hash=content_hash, entry_link=entry_link)
        log.debug("%s (guild %s): latest entry for a manual post: %s",
                  feed_cfg.get("name"), guild_id, guid)
        return embed
    return None


async def undo_latest_mark(db, guild_id: int, embed: Dict[str, Any]) -> None:
    """Take back what latest_embed recorded, after the post failed: an entry
    this server never had is forgotten (so the poller still posts it), one it
    had gets its hash and time back (so the poller still sees an edit). Left
    alone if something posted or changed it meanwhile."""
    undo, guid = embed.get("_undo"), embed.get("guid")
    if not undo or not guid:
        return
    if undo["before"] is None:
        await db.feeds.forget_unposted_entry(guild_id, guid)
    else:
        old_hash, old_time = undo["before"]
        await db.feeds.restore_entry(guild_id, guid, old_hash, old_time, if_hash=undo["hash"])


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
                    # find_thumbnail fetches the article page (blocking): not on the event loop.
                    embed = await asyncio.to_thread(_create_embed, entry, feed_cfg)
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

        embed = await asyncio.to_thread(_create_embed, entry, feed_cfg)
        embed["guid"] = guid
        embed["entry_link"] = entry_link
        embed["is_update"] = False
        new_embeds.append(embed)

        # Mark as sent (message info is filled in after the post succeeds; if it
        # fails, FeedCog._retry_unsent forgets this so the next poll retries it)
        await db.feeds.mark_entry_posted(guild_id, guid, content_hash=current_hash, entry_link=entry_link)
        counts["new"] += 1

    log.debug(
        "%s (guild %s): %d entries, %d after category filter %s, checked %d (max_items): "
        "%d new, %d edits, %d already posted, %d older than %s, %d without id",
        feed_cfg.get("name"), guild_id, len(parsed.entries), len(entries),
        sorted(wanted) if wanted else "(none)", min(len(entries), max_items),
        counts["new"], counts["edits"], counts["posted"], counts["old"], MAX_AGE, counts["no_id"])
    return new_embeds


def _create_embed(entry, feed_cfg: Dict[str, Any]) -> Dict[str, Any]:
    """Create embed from entry and feed config"""
    published = _entry_published(entry) or datetime.now(timezone.utc)
    tpl = feed_cfg.get("embed_template", {})
    # The adult filter (on unless the feed turned it off): an entry marked as
    # adult gets a card without pictures, and no video below it.
    adult_filter = feeds_adult.filter_on(tpl)
    adult = False
    try:
        if adult_filter and (mark := feeds_adult.entry_mark(entry)):
            raise AdultContent(mark)
        gallery = find_gallery(entry, adult_filter)
        thumb = gallery[0] if gallery else find_thumbnail(entry, adult_filter)
    except AdultContent as mark:
        log.info("%s: marked as adult (%s), posted without pictures: %s",
                 feed_cfg.get("name"), mark, entry.get("link"))
        adult, gallery, thumb = True, [], None
    embed = _render_template(tpl, entry, thumb, published)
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
    if embed.get("url"):
        embed["url"] = link_for_discord(embed["url"])
    embed["_raw_description"] = raw_desc  # kept for video/GIF URL detection
    if adult:
        embed["_adult"] = True  # the cog posts no GIF or video for it either

    img = embed.get("image", {}) or {}
    if not img.get("url") and thumb:
        embed["image"] = {"url": thumb}

    # YouTube/X: posted as its own message so Discord shows a playable player
    # (find_thumbnail above already fetched the article page, filling the cache).
    # With the feed's Videos setting off: none, and the card keeps its image.
    video_url, link_is_video = find_entry_video(entry) if followups_on(tpl) and not adult else (None, False)
    if video_url and adult_filter and not link_is_video and (mark := feeds_adult.video_mark(video_url)):
        # An article with an adult video: only the video is left out. (An entry
        # that links the video itself was checked above.)
        log.info("%s: video marked as adult (%s), not posted: %s", feed_cfg.get("name"), mark, video_url)
        video_url = None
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

    # All the pictures for a CV2 card; a legacy embed shows the first. Not when
    # the feed's template sets an image of its own.
    if gallery and (embed.get("image") or {}).get("url") == thumb:
        embed["_gallery_images"] = gallery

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
    return await db.feeds.cleanup_old_entries(guild_id, days=7)


def _render_template(template: Dict[str, Any],
                     entry,
                     thumb_url: str | None,
                     published: datetime) -> Dict[str, Any]:
    """Render embed template with entry data"""
    from collections import defaultdict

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

            safe['published_custom'] = published.astimezone(TZ).strftime("%d.%m.%Y %H:%M")
            return value.format_map(safe)
        if isinstance(value, dict):
            return {k: _fmt(v) for k, v in value.items()}
        return value

    embed = _fmt({k: v for k, v in (template or {}).items() if k not in _TEMPLATE_CONTROL_KEYS})
    embed["timestamp"] = _fmt_timestamp(published)
    return embed
