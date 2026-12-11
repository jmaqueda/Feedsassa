# core/config.py
import os
from typing import Dict, Optional
import logging

from core import support_link

log = logging.getLogger("tausendsassa.config")

# Invalid SUPPORT_SERVER_URL values already warned about.
_warned_support_urls = set()

class BotConfig:
    """Centralized configuration management for the bot"""
    
    def __init__(self):
        self._validate_required_env_vars()
    
    # Discord Configuration
    @property
    def discord_token(self) -> str:
        return os.getenv("DISCORD_TOKEN", "")
    
    @property
    def webapp_url(self) -> Optional[str]:
        """Base URL of the web panel, used to generate Explore button links."""
        url = os.getenv("WEBAPP_URL", "")
        return url.rstrip("/") if url else None

    @property
    def support_server_url(self) -> Optional[str]:
        """Invite to the bot's support server, for the "Support server" button
        in /help. Only https Discord invites (discord.gg/... or
        discord.com/invite/...); anything else is ignored with a warning (once
        per value, since /help reads it on every use)."""
        value = os.getenv("SUPPORT_SERVER_URL", "")
        if support_link.is_invalid(value):
            if value not in _warned_support_urls:
                _warned_support_urls.add(value)
                log.warning(support_link.WARNING + ": no Support server button in /help")
            return None
        return support_link.checked_invite(value)

    @property
    def discord_client_id(self) -> Optional[str]:
        """Discord application client ID, used for Activity launch URL."""
        return os.getenv("DISCORD_CLIENT_ID") or None
    
    @property
    def owner_id(self) -> Optional[int]:
        """Bot owner's Discord user ID. Unset -> None, and discord.py treats the
        application's owner (Developer Portal) as the bot owner."""
        value = os.getenv("BOT_OWNER_ID", "").strip()
        return int(value) if value else None

    @property
    def owner_guild_id(self) -> Optional[int]:
        """The bot owner's own server, the only one where the owner command
        /servers is registered (cogs/owner.py). Unset or not a number -> None,
        and /servers isn't registered anywhere."""
        value = os.getenv("OWNER_GUILD_ID", "").strip()
        if not value:
            return None
        if not value.isdigit():
            log.warning("OWNER_GUILD_ID isn't a server ID (digits only): /servers isn't registered")
            return None
        return int(value)

    @property
    def owner_alert_channel_id(self) -> Optional[int]:
        """A text channel in OWNER_GUILD_ID where the bot tells its owner that it
        joined or left a server (cogs/owner.py; a channel of another server is
        refused there). Unset or not a number -> None, and no such alert is sent."""
        value = os.getenv("OWNER_ALERT_CHANNEL_ID", "").strip()
        if not value:
            return None
        if not value.isdigit():
            log.warning("OWNER_ALERT_CHANNEL_ID isn't a channel ID (digits only): "
                        "the bot owner isn't told about joins and leaves")
            return None
        return int(value)

    @property
    def bot_api_secret(self) -> str:
        """Shared secret the web panel sends to the internal API
        (core/api_server.py). Empty when unset: the API then refuses every
        request."""
        return os.getenv("BOT_API_SECRET", "").strip()

    # Logging Configuration
    @property
    def log_level(self) -> str:
        return os.getenv("LOG_LEVEL", "INFO").upper()
    
    # RSS Feed Configuration
    @property
    def poll_interval_minutes(self) -> float:
        return float(os.getenv("RSS_POLL_INTERVAL_MINUTES", "1.0"))
    
    @property
    def max_post_age_seconds(self) -> int:
        return int(os.getenv("RSS_MAX_POST_AGE_SECONDS", "86400"))
    
    @property
    def failure_threshold(self) -> int:
        return int(os.getenv("RSS_FAILURE_THRESHOLD", "3"))
    
    @property
    def feed_specific_timeouts(self) -> Dict[str, int]:
        """Feed-specific timeout overrides for slow feeds"""
        return {
            # Problematic feeds from logs that need longer timeouts
            'bluesky': 90,  # Bluesky feed had 22 consecutive failures
            'bbc': 90,      # BBC News had multiple failures
            'postillon': 90,  # Der Postillon had multiple failures
        }
    
    # HTTP Configuration
    @property
    def http_timeout(self) -> int:
        return int(os.getenv("HTTP_TIMEOUT", "60"))
    
    # Database Configuration
    @property
    def db_host(self) -> str:
        return os.getenv("DB_HOST", "localhost")

    @property
    def db_port(self) -> int:
        return int(os.getenv("DB_PORT", "5432"))

    @property
    def db_name(self) -> str:
        return os.getenv("DB_NAME", "tausendsassa")

    @property
    def db_user(self) -> str:
        return os.getenv("DB_USER", "tausendsassa")

    @property
    def db_password(self) -> str:
        return os.getenv("DB_PASSWORD", "")

    @property
    def db_url(self) -> str:
        """Get full database URL for connection."""
        return f"postgresql://{self.db_user}:{self.db_password}@{self.db_host}:{self.db_port}/{self.db_name}"

    def _validate_required_env_vars(self):
        """Validate that required environment variables are set"""
        required_vars = ["DISCORD_TOKEN"]
        missing_vars = []
        
        for var in required_vars:
            if not os.getenv(var):
                missing_vars.append(var)
        
        if missing_vars:
            error_msg = f"Missing required environment variables: {', '.join(missing_vars)}"
            log.error(error_msg)
            raise ValueError(error_msg)
    
    def log_configuration(self):
        """Log current configuration (excluding sensitive data)"""
        log.info("Bot Configuration:")
        log.info(f"  Owner ID: {self.owner_id}")
        log.info(f"  Owner server (/servers): {self.owner_guild_id or 'not set'}")
        log.info(f"  Owner alerts channel (joins, leaves): {self.owner_alert_channel_id or 'not set'}")
        log.info(f"  Bot API secret: {'set' if self.bot_api_secret else 'NOT SET (the web panel is refused)'}")
        log.info(f"  Support server (/help): {self.support_server_url or 'not set'}")
        log.info(f"  Log Level: {self.log_level}")
        log.info(f"  RSS Poll Interval: {self.poll_interval_minutes} minutes")
        log.info(f"  RSS Max Post Age: {self.max_post_age_seconds} seconds")
        log.info(f"  RSS Failure Threshold: {self.failure_threshold}")
        log.info(f"  HTTP Timeout: {self.http_timeout} seconds")
        log.info(f"  Database: {self.db_host}:{self.db_port}/{self.db_name}")

# Global configuration instance
config = BotConfig()
