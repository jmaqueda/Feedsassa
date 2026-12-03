# core/feeds_config.py

from core.config import config

# Configuration constants (now using centralized config)
POLL_INTERVAL_MINUTES = config.poll_interval_minutes
FAILURE_THRESHOLD = config.failure_threshold

def is_bluesky_feed_url(url: str) -> bool:
    """Check if the given URL is a Bluesky profile feed"""
    return "bsky.app/profile/" in url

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
