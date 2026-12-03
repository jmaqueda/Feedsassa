"""Ephemeral CV2 menu for selecting feedback subject + anonymity before opening the
modal, and the persistent Feedback button on feed cards that opens it."""

from __future__ import annotations

import logging
import re

import discord

log = logging.getLogger("tausendsassa.feedback")


SUBJECT_OPTIONS = [
    discord.SelectOption(label="📰 Feeds", value="feeds"),
    discord.SelectOption(label="💡 Proposals", value="proposals"),
    discord.SelectOption(label="💬 Other", value="other"),
]


def build_feedback_menu(
    cog,
    guild_id: int,
    user_id: int,
) -> discord.ui.LayoutView:
    """Build an ephemeral CV2 view with subject select + anonymous toggle + submit."""

    view = discord.ui.LayoutView(timeout=300)
    container = discord.ui.Container(accent_colour=discord.Colour(0x5865F2))

    container.add_item(discord.ui.TextDisplay(
        "## 💬 Feedback\n-# Pick subject and anonymity, then write your message."))
    container.add_item(discord.ui.Separator())
    view.add_item(container)

    # Select must be in a top-level ActionRow — CV2 containers do not accept selects
    subject_select = discord.ui.Select(
        custom_id="feedback_menu:subject",
        placeholder="Subject…",
        options=SUBJECT_OPTIONS,
        min_values=1, max_values=1,
    )
    select_row = discord.ui.ActionRow()
    select_row.add_item(subject_select)
    view.add_item(select_row)

    # Anonymity toggle
    state: dict[str, str | bool] = {"subject": "other", "anonymous": False}
    toggle_row = discord.ui.ActionRow()
    anon_btn = discord.ui.Button(
        label="Anonymous: No", emoji="👤",
        style=discord.ButtonStyle.secondary,
        custom_id="feedback_menu:anon",
    )
    toggle_row.add_item(anon_btn)
    view.add_item(toggle_row)

    # Submit button
    submit_row = discord.ui.ActionRow()
    submit_btn = discord.ui.Button(
        label="Write Message", emoji="✏️",
        style=discord.ButtonStyle.primary,
        custom_id="feedback_menu:submit",
    )
    submit_row.add_item(submit_btn)
    view.add_item(submit_row)

    async def on_subject(interaction: discord.Interaction) -> None:
        state["subject"] = subject_select.values[0]
        # No user IDs in these logs: feedback can be anonymous (privacy policy).
        log.debug("Feedback menu: guild=%s picked subject=%s", guild_id, state["subject"])
        await interaction.response.defer()

    async def on_anon(interaction: discord.Interaction) -> None:
        state["anonymous"] = not state["anonymous"]
        log.debug("Feedback menu: guild=%s set anonymous=%s", guild_id, state["anonymous"])
        anon_btn.label = f"Anonymous: {'Yes' if state['anonymous'] else 'No'}"
        anon_btn.emoji = "🕶️" if state["anonymous"] else "👤"
        await interaction.response.edit_message(view=view)

    async def on_submit(interaction: discord.Interaction) -> None:
        fb_cog = cog.bot.get_cog("FeedbackCog") if hasattr(cog, "bot") else cog
        log.debug("Feedback menu: opening modal, guild=%s subject=%s anonymous=%s",
                  guild_id, state["subject"], state["anonymous"])
        modal = fb_cog.FeedbackModal(
            fb_cog, guild_id, user_id,
            subject=state["subject"],
            anonymous=state["anonymous"],
        )
        await interaction.response.send_modal(modal)

    subject_select.callback = on_subject
    anon_btn.callback = on_anon
    submit_btn.callback = on_submit

    return view


class FeedCardFeedbackButton(
    discord.ui.DynamicItem[discord.ui.Button],
    template=r"feed_cv2_feedback:(?P<guild_id>[0-9]+)",
):
    """The Feedback button on feed cards (core.feeds_cv2.build_entry_view).

    The feedback cog registers this class once with bot.add_dynamic_items(), so
    the button answers on every card by its custom_id: cards posted before the
    last restart included, and no card keeps a view in memory. The custom_id
    format is the one cards always had, so existing cards are covered too.
    """

    def __init__(self, guild_id: int) -> None:
        super().__init__(discord.ui.Button(
            label="Feedback", style=discord.ButtonStyle.secondary,
            custom_id=f"feed_cv2_feedback:{guild_id}"))
        self.guild_id = guild_id

    @classmethod
    async def from_custom_id(cls, interaction: discord.Interaction,
                             item: discord.ui.Button, match: re.Match[str]):
        return cls(int(match["guild_id"]))

    async def callback(self, interaction: discord.Interaction) -> None:
        message_id = interaction.message.id if interaction.message else None
        log.debug("Feed card Feedback clicked: guild=%s message=%s",
                  interaction.guild_id, message_id)
        try:
            await interaction.response.defer(ephemeral=True)
            fb_cog = interaction.client.get_cog("FeedbackCog")
            if not fb_cog:
                log.warning("Feed card Feedback clicked, but the feedback cog isn't loaded")
                await interaction.followup.send("Feedback system unavailable.", ephemeral=True)
                return
            view = build_feedback_menu(
                fb_cog, interaction.guild_id or self.guild_id, interaction.user.id)
            await interaction.followup.send(view=view, ephemeral=True)
        except Exception:
            log.exception("Feed card Feedback button failed (message=%s)", message_id)
            try:
                await interaction.followup.send(
                    "Something went wrong. Try `/feedback` instead.", ephemeral=True)
            except Exception:
                pass
