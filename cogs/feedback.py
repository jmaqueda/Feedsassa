"""Feedback cog — /feedback slash command, modal, DB storage."""

from __future__ import annotations

import logging
from typing import Optional

import discord
from discord.ext import commands

from core.feedback_menu import FeedCardFeedbackButton, build_feedback_menu

log = logging.getLogger("tausendsassa.feedback")




FEEDBACK_MODAL_ID = "feedback:modal"


class FeedbackModal(discord.ui.Modal, title="Feedback"):
    """Message-only modal. Subject and anonymity set by the CV2 menu."""

    message = discord.ui.TextInput(
        label="Your message",
        style=discord.TextStyle.long,
        placeholder="What would you like to tell the bot owner?",
        required=True,
        max_length=2000,
    )

    def __init__(self, cog: FeedbackCog, guild_id: int, user_id: int,
                 subject: str = "other", anonymous: bool = False):
        super().__init__()
        self.cog = cog
        self.guild_id = guild_id
        self.user_id = user_id
        self._subject = subject
        self._anonymous = anonymous

    async def on_submit(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True)
        try:
            if hasattr(self.cog.bot, "db") and self.cog.bot.db:
                await self.cog.bot.db.feedback.submit(
                    guild_id=self.guild_id,
                    user_id=0 if self._anonymous else self.user_id,
                    is_anonymous=self._anonymous,
                    subject=self._subject,
                    message=self.message.value,
                )
                log.info("Feedback: guild=%s user=%s subj=%s anon=%s",
                         self.guild_id, "anon" if self._anonymous else self.user_id,
                         self._subject, self._anonymous)
                await interaction.followup.send("✅ Feedback sent! Thank you.", ephemeral=True)
            else:
                log.warning("Feedback storage unavailable")
                await interaction.followup.send("⚠️ Feedback storage unavailable.", ephemeral=True)
        except Exception:
            log.exception("Failed to store feedback")
            await interaction.followup.send("❌ Failed to store feedback.", ephemeral=True)
        await interaction.delete_original_response()

class FeedbackCog(commands.Cog):
    """Feedback submission via /feedback command."""

    FeedbackModal = FeedbackModal  # expose for cross-cog access

    def __init__(self, bot: commands.Bot):
        self.bot = bot

    async def cog_load(self) -> None:
        # One handler for the Feedback button on every feed card, including
        # cards posted before this start.
        self.bot.add_dynamic_items(FeedCardFeedbackButton)

    async def cog_unload(self) -> None:
        self.bot.remove_dynamic_items(FeedCardFeedbackButton)

    @discord.app_commands.command(
        name="feedback", description="Send feedback to the bot owner"
    )
    async def feedback_cmd(self, interaction: discord.Interaction):
        """Open the feedback menu."""
        if not interaction.guild:
            await interaction.response.send_message(
                "Feedback is only available in servers.", ephemeral=True)
            return
        view = build_feedback_menu(self, interaction.guild_id, interaction.user.id)
        await interaction.response.send_message(view=view, ephemeral=True)

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message):
        """Log user DM replies to the bot so admins see the full conversation
        in the dashboard chat. Only messages from users with an existing
        feedback entry are recorded (privacy boundary). Supports image-only
        DMs: the first image attachment is downloaded and stored."""
        if message.guild is not None:
            return  # guild messages are not part of a feedback DM conversation
        if message.author.bot:
            return
        db = getattr(self.bot, "db", None)
        if not db or not db.is_connected:
            log.warning("DM from user=%s not recorded: database unavailable", message.author.id)
            return
        content = message.content or ""
        image: bytes | None = None
        image_mime: str | None = None
        for att in message.attachments:
            ct = (att.content_type or "").lower()
            if ct.startswith("image/"):
                try:
                    if att.size and att.size <= 5 * 1024 * 1024:  # 5 MB cap
                        image = await att.read()
                        image_mime = ct
                    else:
                        log.debug("DM from user=%s: image %s skipped (%s bytes, over 5 MB)",
                                  message.author.id, att.filename, att.size)
                except Exception:
                    log.exception("Failed to download attachment from user=%s", message.author.id)
                break
        if not content and not image:
            log.debug("DM from user=%s ignored: no text or image (%d attachments)",
                      message.author.id, len(message.attachments))
            return
        try:
            # The conversation the user is answering: the feedback an admin last
            # replied to, not just their newest feedback (which can be from
            # another server, whose admins would then read this answer).
            latest = await db.feedback.get_thread_for_dm(message.author.id)
            if not latest:
                log.debug("DM from user=%s not recorded: no feedback entry from this user",
                          message.author.id)
            else:
                log.debug("DM from user=%s filed under feedback #%s of guild %s (%s)",
                          message.author.id, latest["id"], latest["guild_id"],
                          "the thread an admin last replied in" if latest["via"] == "reply"
                          else "the user's newest feedback")
                await db.feedback.add_message(
                    feedback_id=latest["id"],
                    guild_id=latest["guild_id"],
                    user_id=message.author.id,
                    direction="in",
                    content=content,
                    image=image,
                    image_mime=image_mime,
                )
                # So the panel's Feedback card shows it as unread again.
                await db.feedback.mark_unread(latest["id"])
                log.info("Recorded incoming DM from user=%s into feedback thread=%s (image=%s)",
                         message.author.id, latest["id"], bool(image))
        except Exception:
            log.exception("Failed to record incoming DM from user=%s", message.author.id)


async def setup(bot: commands.Bot):
    await bot.add_cog(FeedbackCog(bot))
