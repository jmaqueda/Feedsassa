"""/servers: how many servers the bot is in, for the bot owner only.

Discord can't hide a command from everyone but one person, so /servers is a
server command registered only in the owner's own server (OWNER_GUILD_ID),
nowhere else. There it's hidden from members without Administrator (the owner
can hide it from other admins in Server Settings → Integrations), and it only
answers BOT_OWNER_ID, privately. Without OWNER_GUILD_ID it isn't registered.

bot.py calls sync_owner_command() after the global sync: it registers /servers
in OWNER_GUILD_ID and removes it from a server it was registered in before
(the setting changed or was cleared), remembered in data/owner_guild.json.

OwnerAlerts tells the owner when the bot joins or leaves a server, with one
message in OWNER_ALERT_CHANNEL_ID: a text channel in OWNER_GUILD_ID, never one
in another server. Unset, nothing is sent. When the bot leaves OWNER_GUILD_ID
itself, that channel is gone with it, so that alert goes to BOT_OWNER_ID by DM.
"""

from __future__ import annotations

import json
import logging
import os

import discord
from discord import app_commands
from discord.ext import commands

from core.bot_servers import alert_text, server_list, servers_text
from core.config import config
from core.feeds_dashboard import BLURPLE, GREEN, RED, notice_view

log = logging.getLogger("tausendsassa.owner")

# The servers /servers may be registered in, so a changed or cleared
# OWNER_GUILD_ID takes it out of the old one at the next start.
REGISTERED_FILE = os.path.join("data", "owner_guild.json")


def is_bot_owner(user_id: int) -> bool:
    """BOT_OWNER_ID only, as in the web panel (not discord.py's fallback to the
    Developer Portal's owner or team when it's unset)."""
    return config.owner_id is not None and user_id == config.owner_id


@app_commands.command(name="servers", description="Bot owner only: how many servers the bot is in")
@app_commands.default_permissions()  # hidden from members without Administrator
async def servers(interaction: discord.Interaction):
    bot = interaction.client
    if not is_bot_owner(interaction.user.id):
        log.info("/servers refused: user %s isn't the bot owner", interaction.user.id)
        await interaction.response.send_message(
            view=notice_view("❌ Only the bot's owner can use this command.", RED), ephemeral=True)
        return
    listed = server_list(bot)
    log.info("/servers: the bot owner checked the server list (%d servers)", len(listed))
    name = bot.user.name if getattr(bot, "user", None) else "The bot"
    await interaction.response.send_message(
        view=notice_view(servers_text(listed, name), BLURPLE), ephemeral=True,
        allowed_mentions=discord.AllowedMentions.none())


def _load_registered() -> set[int]:
    try:
        with open(REGISTERED_FILE, encoding="utf-8") as fh:
            return {int(g) for g in json.load(fh).get("guilds", [])}
    except FileNotFoundError:
        return set()
    except (OSError, ValueError, TypeError, AttributeError) as e:
        log.warning("Couldn't read %s (%s): a server /servers was in before may keep it", REGISTERED_FILE, e)
        return set()


def _save_registered(guilds: set[int]) -> None:
    try:
        os.makedirs(os.path.dirname(REGISTERED_FILE), exist_ok=True)
        tmp = REGISTERED_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump({"guilds": sorted(str(g) for g in guilds)}, fh)
        os.replace(tmp, REGISTERED_FILE)
    except OSError as e:
        log.warning("Couldn't write %s (%s): /servers may stay in an old server if OWNER_GUILD_ID changes",
                    REGISTERED_FILE, e)


async def sync_owner_command(bot) -> None:
    """Register /servers in OWNER_GUILD_ID, and remove it from any other
    server it was registered in before. Never raises."""
    current = config.owner_guild_id
    registered = _load_registered()
    for guild_id in sorted(registered - {current}):
        old = discord.Object(id=guild_id)
        try:
            bot.tree.clear_commands(guild=old)
            await bot.tree.sync(guild=old)
            log.info("✅ /servers removed from server %s (OWNER_GUILD_ID changed or was cleared)", guild_id)
        except discord.Forbidden:
            log.info("/servers: the bot isn't in server %s any more, nothing to remove", guild_id)
        except discord.HTTPException as e:
            log.warning("⚠️ Couldn't remove /servers from server %s (retried at the next start): %s", guild_id, e)
            continue
        registered.discard(guild_id)
    if current:
        try:
            await bot.tree.sync(guild=discord.Object(id=current))
            registered.add(current)
            log.info("✅ /servers synced to the owner's server")
        except discord.HTTPException as e:
            log.warning("⚠️ Couldn't register /servers in OWNER_GUILD_ID %s (is the bot in that server?): %s",
                        current, e)
    _save_registered(registered)


def alert_channel(bot):
    """(channel, None) for the text channel OWNER_ALERT_CHANNEL_ID names when
    it's in OWNER_GUILD_ID, else (None, why not). bot.get_channel() searches
    every server the bot is in, so a channel of another server is refused, as
    a feed posts only inside its own server."""
    channel_id = config.owner_alert_channel_id
    if not channel_id:
        return None, "OWNER_ALERT_CHANNEL_ID isn't set"
    owner_guild = config.owner_guild_id
    if not owner_guild:
        return None, "OWNER_ALERT_CHANNEL_ID needs OWNER_GUILD_ID, the server it's in"
    channel = bot.get_channel(channel_id)
    if channel is None:
        return None, (f"OWNER_ALERT_CHANNEL_ID {channel_id}: the bot can't see a channel with that ID "
                      f"(deleted, or the bot isn't in OWNER_GUILD_ID {owner_guild}?)")
    if getattr(getattr(channel, "guild", None), "id", None) != owner_guild:
        return None, (f"OWNER_ALERT_CHANNEL_ID {channel_id} refused: it's in another server, "
                      f"not OWNER_GUILD_ID {owner_guild}")
    if not isinstance(channel, discord.TextChannel):
        return None, f"OWNER_ALERT_CHANNEL_ID {channel_id} isn't a text channel"
    return channel, None


async def _dm_bot_owner(bot, view) -> None:
    """Send `view` to BOT_OWNER_ID by DM. Raises if that's impossible."""
    owner_id = config.owner_id
    if not owner_id:
        raise RuntimeError("BOT_OWNER_ID isn't set, so there's nobody to tell by DM")
    user = bot.get_user(owner_id) or await bot.fetch_user(owner_id)
    await user.send(view=view, allowed_mentions=discord.AllowedMentions.none())


async def alert_owner(bot, guild, joined: bool) -> None:
    """Tell the bot owner in OWNER_ALERT_CHANNEL_ID that the bot joined or left
    `guild`. Nothing without the setting. Leaving OWNER_GUILD_ID takes that
    channel away, so that alert goes by DM. Never raises: any problem (a
    refused channel, a failed send) is a warning."""
    what = "joined" if joined else "left"
    try:
        if not config.owner_alert_channel_id:
            return
        channel, problem = alert_channel(bot)
        if channel is None:
            if not joined and guild.id == config.owner_guild_id:
                text = (alert_text(guild, joined, len(bot.guilds))
                        + "\n-# By DM: the alerts channel was in that server. Alerts and /servers stop "
                          "until the bot is back there or OWNER_GUILD_ID names another server.")
                await _dm_bot_owner(bot, notice_view(text, RED))
                log.warning("⚠️ The bot left OWNER_GUILD_ID %s: the bot owner was told by DM", guild.id)
                return
            log.warning("⚠️ Owner alert not sent (%s server %s): %s", what, guild.id, problem)
            return
        await channel.send(view=notice_view(alert_text(guild, joined, len(bot.guilds)), GREEN if joined else RED),
                           allowed_mentions=discord.AllowedMentions.none())
        log.debug("Owner alert sent: %s server %s", what, guild.id)
    except Exception as e:
        log.warning("⚠️ Owner alert not sent (%s server %s): %s", what, getattr(guild, "id", "?"), e)


class OwnerAlerts(commands.Cog):
    """Joins and leaves, for the bot owner (see alert_owner). Both events are
    dispatched after discord.py has updated bot.guilds, so the count is the
    new one. Servers joined or left while the bot was offline aren't reported."""

    def __init__(self, bot):
        self.bot = bot
        self._checked = False

    @commands.Cog.listener()
    async def on_ready(self):
        # Once per start (on_ready repeats after a reconnect): say whether the
        # setting works, so a wrong one shows in the log before the next join.
        if self._checked or not config.owner_alert_channel_id:
            return
        self._checked = True
        channel, problem = alert_channel(self.bot)
        if channel is None:
            log.warning("⚠️ %s. The bot owner isn't told when the bot joins or leaves a server", problem)
        else:
            log.info("✅ The bot owner is told in #%s when the bot joins or leaves a server", channel.name)

    @commands.Cog.listener()
    async def on_guild_join(self, guild):
        await alert_owner(self.bot, guild, joined=True)

    @commands.Cog.listener()
    async def on_guild_remove(self, guild):
        await alert_owner(self.bot, guild, joined=False)


async def setup(bot):
    # Added even without OWNER_GUILD_ID, so a set OWNER_ALERT_CHANNEL_ID
    # without it is reported at startup.
    await bot.add_cog(OwnerAlerts(bot), override=True)
    guild_id = config.owner_guild_id
    if not guild_id:
        log.info("OWNER_GUILD_ID isn't set: the owner command /servers isn't registered")
        return
    bot.tree.add_command(servers, guild=discord.Object(id=guild_id), override=True)
    log.info("/servers is registered in the owner's server %s only", guild_id)
