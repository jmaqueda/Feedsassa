# cogs/feeds_webhooks.py
"""Webhooks for FeedCog (cogs/feeds.py): each channel's feed webhook,
created when needed and cached in memory and in the database."""

import asyncio
from typing import Any, Optional

import aiohttp
import discord

from core import feed_events
from discord.webhook.async_ import _WebhookState
from cogs.feeds_health import _guild_id_of

# Errors that say nothing about the webhook itself (Discord or the network
# had a moment): the cached webhook is kept, not replaced by a new one.
_PASSING_ERRORS = (discord.DiscordServerError, aiohttp.ClientError, asyncio.TimeoutError, OSError)


class FeedWebhooks:
    """Part of FeedCog, which inherits it: its methods use FeedCog's state
    (self.bot, self.log, self._webhook_cache, self._webhook_denied) and its
    _get_session."""

    async def _load_webhook_cache(self):
        """Load webhook cache from database"""
        if not self.bot.db:
            return

        try:
            webhooks = await self.bot.db.cache.get_all_webhooks()
            for channel_id_str, data in webhooks.items():
                try:
                    channel_id = int(channel_id_str)
                    webhook = discord.Webhook.partial(
                        id=data["id"],
                        token=data["token"],
                        session=await self._get_session()
                    )
                    self._webhook_cache[channel_id] = webhook
                except (ValueError, KeyError) as e:
                    self.log.warning(f"Error loading webhook for channel {channel_id_str}: {e}")

            self.log.info(f"Loaded {len(self._webhook_cache)} webhooks from database")
        except Exception as e:
            self.log.warning(f"Error loading webhook cache: {e}")

    async def _save_webhook(self, channel_id: int, webhook: discord.Webhook):
        """Save webhook to database cache"""
        if not self.bot.db or not webhook.token:
            return

        try:
            await self.bot.db.cache.set_webhook(
                channel_id,
                webhook.id,
                webhook.token,
                webhook.name
            )
        except Exception as e:
            self.log.warning(f"Error saving webhook: {e}")

    async def _delete_webhook_cache(self, channel_id: int):
        """Delete webhook from database cache"""
        if self.bot.db:
            await self.bot.db.cache.delete_webhook(channel_id)

    async def get_or_create_webhook(self, channel: discord.TextChannel, feed_name: str,
                                    actor: Any = None) -> Optional[discord.Webhook]:
        """The channel's feed webhook, from the cache or newly created; None if the
        bot can't create one. actor: the admin behind it (the /feeds preview), for
        the Log entry; None when the bot posts on its own."""
        webhook = None

        replaced = False
        if channel.id in self._webhook_cache:
            webhook = self._webhook_cache[channel.id]
            try:
                await webhook.fetch()
                self._webhook_denied.discard(channel.id)
            except discord.NotFound:
                del self._webhook_cache[channel.id]
                await self._delete_webhook_cache(channel.id)
                webhook = None
                replaced = True
            except _PASSING_ERRORS as exc:
                # Keep it: a new webhook would leave this one behind in the
                # channel, and Discord allows 15 per channel. If it's really
                # unusable, the post fails and the entry is offered again.
                self.log.info("Couldn't check the webhook of #%s (%s), using it anyway",
                              getattr(channel, "name", channel.id), type(exc).__name__)
            except Exception:
                webhook = None

        if webhook is None:
            # Create new webhook
            try:
                webhook = await channel.create_webhook(
                    name=f"RSS Bot - {feed_name}",
                    reason="Auto-created webhook for RSS feed"
                )
                self._webhook_cache[channel.id] = webhook
                self._webhook_denied.discard(channel.id)
                await self._save_webhook(channel.id, webhook)
                self.log.info(f"Created new webhook for channel #{channel.name}")
                guild_id = _guild_id_of(channel)
                if guild_id:
                    await feed_events.record(
                        self.bot.db, guild_id, "info", "webhook_created",
                        (f"The feed webhook in #{channel.name} was deleted, so the bot created a new one."
                         if replaced else
                         f"Created a webhook in #{channel.name} so feeds there post with their own "
                         f"name and avatar (listed under the channel's Integrations)."),
                        {"name": feed_name}, actor=actor)
            except discord.Forbidden:
                self._webhook_denied.add(channel.id)
                self.log.error(f"No permission to create webhook in #{channel.name}")
                return None
            except Exception:
                self.log.exception(f"Error creating webhook in #{channel.name}")
                return None

        # discord.py requires real ConnectionState (not _WebhookState)
        # for views with interactive components like the Feedback button
        if isinstance(webhook._state, _WebhookState):
            webhook._state = self.bot._connection

        return webhook
