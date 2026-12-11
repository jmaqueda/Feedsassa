"""/servers: how many servers the bot is in, for the bot owner only.

Discord can't hide a command from everyone but one person, so /servers is a
server command registered only in the owner's own server (OWNER_GUILD_ID),
nowhere else. There it's hidden from members without Administrator (the owner
can hide it from other admins in Server Settings → Integrations), and it only
answers BOT_OWNER_ID, privately. Without OWNER_GUILD_ID it isn't registered.

bot.py calls sync_owner_command() after the global sync: it registers /servers
in OWNER_GUILD_ID and removes it from a server it was registered in before
(the setting changed or was cleared), remembered in data/owner_guild.json.
"""

from __future__ import annotations

import json
import logging
import os

import discord
from discord import app_commands

from core.bot_servers import server_list, servers_text
from core.config import config
from core.feeds_dashboard import BLURPLE, RED, notice_view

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


async def setup(bot):
    guild_id = config.owner_guild_id
    if not guild_id:
        log.info("OWNER_GUILD_ID isn't set: the owner command /servers isn't registered")
        return
    bot.tree.add_command(servers, guild=discord.Object(id=guild_id), override=True)
    log.info("/servers is registered in the owner's server %s only", guild_id)
