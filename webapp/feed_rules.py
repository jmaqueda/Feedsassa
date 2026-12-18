"""The bot's feed rules, copied for the panel.

The webapp image has no bot code (Dockerfile.webapp copies webapp/ and two
core files), so the panel keeps its own copies of how the bot reads a feed's
settings, the template /feeds gives a new feed, the feeds-per-server limit and
the sites that no longer have feeds. Each copy names the bot function it
mirrors; change both together. tests/test_panel_template.py reads this file's
source (it runs in the bot image, which has no FastAPI) and checks that the
template, the limit, its text, its lock and the refused sites match the bot's.

No imports from the rest of the panel: webapp.common registers some of these
as template globals.
"""

from __future__ import annotations

import json
from typing import Optional
from urllib.parse import urlsplit

DEFAULT_FEED_COLOR = 0x3498DB  # the bot's default card colour


def _template_of(feed: dict) -> dict:
    """A feed row's embed_template as a dict (asyncpg returns jsonb as text).
    Read like the bot reads it (db.models.Feed + FeedCog._feed_to_dict): a
    template stored as a JSON string holding the object is decoded too, and
    anything that isn't an object counts as no template."""
    tpl = feed.get("embed_template")
    for _ in range(2):
        if not isinstance(tpl, str):
            break
        try:
            tpl = json.loads(tpl)
        except ValueError:
            tpl = None
    return tpl if isinstance(tpl, dict) else {}


def feed_color(feed: dict) -> int:
    """The colour CV2 cards use: the color column, else the template's colour
    (older /feeds writes only set that), else the default. Same value /feeds
    shows and edits (core.feeds_dashboard._feed_color)."""
    color = feed.get("color")
    if color is None:
        color = _template_of(feed).get("color")
    return DEFAULT_FEED_COLOR if color is None else int(color)


def feed_color_hex(feed: dict) -> str:
    return f"{feed_color(feed):06X}"


def feed_categories(feed: dict) -> list[str]:
    """A feed's category filter as stored by the bot: embed_template["categories"],
    a list (or a comma-separated string), original casing. [] = posts everything.
    Mirrors core.feeds_dashboard._feed_categories, which the webapp can't import."""
    raw = _template_of(feed).get("categories")
    if not raw:
        return []
    if isinstance(raw, str):
        raw = raw.split(",")
    return [str(c).strip() for c in raw if str(c).strip()]


def feed_videos_on(feed: dict) -> bool:
    """The feed's Videos setting (YouTube players and X links below its cards):
    embed_template["video_followups"], absent = on. Mirrors
    core.feeds_video.followups_on, which the webapp can't import."""
    return _template_of(feed).get("video_followups") is not False


def feed_adult_filter_on(feed: dict) -> bool:
    """The feed's adult filter (no pictures or videos their site marks as
    adult): embed_template["adult_filter"], absent = on. Mirrors
    core.feeds_adult.filter_on, which the webapp can't import."""
    return _template_of(feed).get("adult_filter") is not False


# The most feeds one server can have, enabled or not. A copy of
# core.feeds_config.MAX_FEEDS_PER_GUILD (this image has no bot code);
# tests/test_panel_template.py checks the two match.
MAX_FEEDS_PER_GUILD = 50
# Held while counting a server's feeds and adding one. The bot takes the same
# lock (db.repositories.feed_repository.LOCK_GUILD_ROW), so adds at the same
# moment, here or in /feeds, can't pass the limit together.
LOCK_GUILD_ROW = "SELECT 1 FROM guilds WHERE id = $1 FOR NO KEY UPDATE"


def feed_limit_text(count: int) -> str:
    """What an admin sees when their server has no room for another feed
    (the bot's copy: core.feeds_config.feed_limit_text)."""
    return (f"This server has {count} feeds, and {MAX_FEEDS_PER_GUILD} is the most a server "
            "can have. Delete one to add another.")


def ended_feed_text(url: str) -> Optional[str]:
    """Why a feed at this URL could never post, or None: Reddit ended its RSS
    feeds. A copy of core.feeds_config.ended_feed_text (this image has no bot
    code); tests/test_panel_template.py checks they match."""
    try:
        host = (urlsplit(url.strip()).hostname or "").rstrip(".")
    except ValueError:  # not a URL; refused elsewhere
        return None
    if host == "reddit.com" or host.endswith(".reddit.com"):
        return "Reddit ended its RSS feeds in November 2026, so a Reddit feed can't post anything."
    return None


def _new_feed_template(name: str, feed_url: str, color: int) -> dict:
    """The template /feeds gives a new feed, as a CV2 card whose title comes from
    the entry: a copy of core.feeds_config.new_feed_template, which the webapp
    image can't import. tests/test_panel_template.py checks they match."""
    template = {
        "title": "{title}",
        "description": "{description}",
        "url": "{link}",
        "color": color,
        "timestamp": "{published_custom}",
        "footer": {"text": name},
        "image": {"url": "{thumbnail}"},
        "cv2": True,
    }
    if "bsky.app/profile/" in feed_url:
        template.update(title=f"{name} just posted on Bluesky", description="{summary}")
    return template


def _describe_feed_changes(old: dict, new: dict, labels: dict[str, str]) -> list[str]:
    """What a panel save changes, mirroring core.feed_events.describe_feed_changes
    (the webapp image doesn't include the bot code)."""
    def label(cid):
        return labels.get(str(cid), f"channel {cid}")

    changes = []
    if new["name"] != old["name"]:
        changes.append(f'renamed "{old["name"]}" → "{new["name"]}"')
    if new["feed_url"] != old["feed_url"]:
        changes.append(f"URL → {new['feed_url']}")
    if new["channel_id"] != old["channel_id"]:
        changes.append(f"channel → {label(new['channel_id'])} (was {label(old['channel_id'])})")
    if new["avatar_url"] != old["avatar_url"]:
        changes.append("avatar removed" if not new["avatar_url"] else "avatar changed")
    if new["color"] is not None and new["color"] != feed_color(dict(old)):
        changes.append(f"colour → #{new['color']:06X}")
    if new.get("categories") is not None:
        before = feed_categories(dict(old))
        if new["categories"] != before:
            changes.append(f"categories {', '.join(before) or 'all'} → "
                           f"{', '.join(new['categories']) or 'all'}")
    if new.get("videos") is not None and new["videos"] != feed_videos_on(dict(old)):
        changes.append("video follow-ups " + ("on" if new["videos"] else "off"))
    if new.get("adult_filter") is not None and new["adult_filter"] != feed_adult_filter_on(dict(old)):
        changes.append("adult filter " + ("on" if new["adult_filter"] else "off"))
    return changes
