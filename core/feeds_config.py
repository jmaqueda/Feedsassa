# core/feeds_config.py

from typing import Optional
from urllib.parse import urlsplit

from core.config import config

# Configuration constants (now using centralized config)
POLL_INTERVAL_MINUTES = config.poll_interval_minutes
FAILURE_THRESHOLD = config.failure_threshold
# A new entry that a poll couldn't post is offered again at the next poll, at
# most this many times (FeedCog._retry_unsent). Every poll that posts nothing
# counts toward turning the feed off (FAILURE_THRESHOLD in a row), so this
# stays below that: an entry that can never be posted fails at most
# FAILURE_THRESHOLD - 1 polls, and can't turn its feed off by itself.
POST_RETRIES = max(0, FAILURE_THRESHOLD - 2)
# The most feeds one server can have, enabled or not (FeedCog.add_feed, the
# /feeds Add buttons). The bot is public and polls every feed each minute, so
# one server can't make it fetch an unbounded number of URLs. The web panel
# keeps a copy (webapp.feed_rules.MAX_FEEDS_PER_GUILD); tests/test_panel_template.py
# checks the two match.
MAX_FEEDS_PER_GUILD = 50


def feed_limit_text(count: int) -> str:
    """What an admin sees when their server has no room for another feed."""
    return (f"This server has {count} feeds, and {MAX_FEEDS_PER_GUILD} is the most a server "
            "can have. Delete one to add another.")


def ended_feed_text(url: str) -> Optional[str]:
    """Why a feed at this URL could never post, or None. Reddit ended its RSS
    feeds on 13 November 2026, with no replacement: their addresses only answer
    errors now. The web panel keeps a copy (webapp.feed_rules.ended_feed_text);
    tests/test_panel_template.py checks the two match."""
    try:
        host = (urlsplit(url.strip()).hostname or "").rstrip(".")
    except ValueError:  # not a URL; refused elsewhere
        return None
    if host == "reddit.com" or host.endswith(".reddit.com"):
        return "Reddit ended its RSS feeds in November 2026, so a Reddit feed can't post anything."
    return None


def is_bluesky_feed_url(url: str) -> bool:
    """Check if the given URL is a Bluesky profile feed"""
    return "bsky.app/profile/" in url


def embed_template_for(name: str, feed_url: str, color: int) -> dict:
    """A feed's card template: Bluesky profiles get a fixed title and the post
    text, every other feed the entry's title and description."""
    if is_bluesky_feed_url(feed_url):
        return create_bluesky_embed_template(name, color)
    return create_standard_embed_template(name, color)


def new_feed_template(name: str, feed_url: str, color: int) -> dict:
    """What /feeds gives a new feed: its card template, as a Components V2 card.
    The web panel keeps a copy (webapp.feed_rules._new_feed_template), since its image
    has no bot code; tests/test_panel_template.py checks the two match."""
    return {**embed_template_for(name, feed_url, color), "cv2": True}

def create_bluesky_embed_template(name: str, default_color: int) -> dict:
    """Create a specialized embed template for Bluesky feeds"""
    return {
        "title": f"{name} just posted on Bluesky",  # Static title for all Bluesky posts
        "description": "{summary}",  # Show post content in description
        "url": "{link}",
        "color": default_color,
        "timestamp": "{published_custom}",
        "footer": {"text": name},
        "image": {"url": "{thumbnail}"}
    }

def create_standard_embed_template(name: str, default_color: int) -> dict:
    """Create a standard embed template for RSS feeds"""
    return {
        "title": "{title}",
        "description": "{description}",
        "url": "{link}",
        "color": default_color,
        "timestamp": "{published_custom}",
        "footer": {"text": name},
        "image": {"url": "{thumbnail}"}
    }
