"""Components-V2 dashboard for RSS/Bluesky feed management.

Consolidates the former /feeds_add, /feeds_remove, /feeds_list and
/feeds_configure commands into a single /feeds dashboard: one section per feed
(Manage button → edit/toggle/remove detail view) plus an Add button whose screen
gathers the text fields (modal) and the target channel (select) on one CV2
message. Feed *posts* stay embeds (webhook + embed_template); only this
management UI is CV2.
"""

import discord
from typing import List, Optional

from core.feeds_adult import FILTER_KEY, filter_on, set_filter
from core.feeds_config import ended_feed_text
from core.feeds_video import FOLLOWUPS_KEY, followups_on

BLURPLE = 0x5865F2
GREEN = 0x57F287
RED = 0xED4245


def notice_view(text: str, color: int = GREEN) -> discord.ui.LayoutView:
    view = discord.ui.LayoutView(timeout=None)
    container = discord.ui.Container(accent_colour=discord.Colour(color))
    container.add_item(discord.ui.TextDisplay(text))
    view.add_item(container)
    return view


def _is_bluesky(url: str) -> bool:
    from core.feeds_config import is_bluesky_feed_url
    return is_bluesky_feed_url(url)


def _normalize_feed_url(url: str) -> str:
    """Prepend https:// when a scheme is missing.

    A scheme-less URL (e.g. 'bsky.app/profile/…/rss') makes aiohttp raise
    InvalidUrlClientError, which the poller swallows — the feed then silently
    never posts. Normalizing on input prevents that.
    """
    url = (url or "").strip()
    if url and not url.lower().startswith(("http://", "https://")):
        url = "https://" + url
    return url


async def build_feeds_dashboard(cog, guild_id: int) -> "FeedsDashboardLayout":
    feeds = await cog.get_guild_feeds(guild_id)
    guild = cog.bot.get_guild(guild_id)
    return FeedsDashboardLayout(cog, guild, feeds)


def _channel_name(guild: Optional[discord.Guild], channel_id: int) -> str:
    # Return a channel mention (<#id>) — Discord renders it as a clickable
    # #channel link in CV2 TextDisplays. A channel the server no longer has
    # says so (Discord would show "#unknown"); without the server, the raw id.
    if not channel_id:
        return "—"
    ch = guild.get_channel(channel_id) if guild else None
    if ch:
        return ch.mention
    return f"⚠️ deleted channel (ID {channel_id})" if guild else f"<#{channel_id}>"


# ── Dashboard ───────────────────────────────────────────────────────

# One feed per Section costs ~3 of the 40 components a CV2 message allows, so the
# list is paginated: 8 rows/page keeps a comfortable margin under the limit.
FEEDS_PER_PAGE = 8


class FeedsDashboardLayout(discord.ui.LayoutView):
    def __init__(self, cog, guild: Optional[discord.Guild], feeds: List[dict], page: int = 0):
        super().__init__(timeout=300)
        total = len(feeds)
        pages = max(1, (total + FEEDS_PER_PAGE - 1) // FEEDS_PER_PAGE)
        page = max(0, min(page, pages - 1))
        start = page * FEEDS_PER_PAGE
        shown = feeds[start:start + FEEDS_PER_PAGE]

        container = discord.ui.Container(accent_colour=discord.Colour(BLURPLE))
        header = f"## 📰 Feeds Dashboard\n-# {total} feed(s) configured"
        if pages > 1:
            header += f" · page {page + 1}/{pages}"
        container.add_item(discord.ui.TextDisplay(header))
        container.add_item(discord.ui.Separator())

        if not feeds:
            container.add_item(discord.ui.TextDisplay("-# No feeds configured yet. Use **Add Feed** below."))
        else:
            for feed in shown:
                kind = "Bluesky" if _is_bluesky(feed["feed_url"]) else "RSS"
                state = "" if feed.get("enabled", True) else " · ⏸ disabled"
                text = (f"**{feed['name']}** · {kind}{state}\n"
                        f"-# → {_channel_name(guild, feed.get('channel_id'))}")
                container.add_item(discord.ui.Section(
                    discord.ui.TextDisplay(text),
                    accessory=_EditRowButton(cog, feed["name"]),
                ))

        row = discord.ui.ActionRow()
        if pages > 1:
            row.add_item(_PageButton(cog, page - 1, "◀", page == 0))
            row.add_item(_PageButton(cog, page + 1, "▶", page >= pages - 1))
        row.add_item(_AddButton(cog))
        container.add_item(row)
        self.add_item(container)


class _EditRowButton(discord.ui.Button):
    def __init__(self, cog, feed_name: str):
        super().__init__(label="Edit", style=discord.ButtonStyle.secondary)
        self.cog = cog
        self.feed_name = feed_name

    async def callback(self, interaction: discord.Interaction):
        if not interaction.user.guild_permissions.administrator:
            await interaction.response.send_message("❌ You need administrator permissions.", ephemeral=True)
            return
        feeds = await self.cog.get_guild_feeds(interaction.guild.id)
        feed = next((f for f in feeds if f["name"] == self.feed_name), None)
        if not feed:
            await interaction.response.edit_message(view=await build_feeds_dashboard(self.cog, interaction.guild.id))
            return
        await interaction.response.edit_message(view=FeedDetailLayout(self.cog, interaction.guild, feed))


class _PageButton(discord.ui.Button):
    def __init__(self, cog, page: int, label: str, disabled: bool):
        super().__init__(label=label, style=discord.ButtonStyle.secondary, disabled=disabled)
        self.cog = cog
        self.page = page

    async def callback(self, interaction: discord.Interaction):
        feeds = await self.cog.get_guild_feeds(interaction.guild.id)
        await interaction.response.edit_message(
            view=FeedsDashboardLayout(self.cog, interaction.guild, feeds, self.page))


class _AddButton(discord.ui.Button):
    def __init__(self, cog):
        super().__init__(label="➕ Add Feed", style=discord.ButtonStyle.green)
        self.cog = cog

    async def callback(self, interaction: discord.Interaction):
        if not interaction.user.guild_permissions.administrator:
            await interaction.response.send_message("❌ You need administrator permissions.", ephemeral=True)
            return
        if problem := await self.cog.feed_limit_problem(interaction.guild.id):
            await interaction.response.send_message(view=notice_view(f"❌ {problem}", RED), ephemeral=True)
            return
        from core.feeds_add import FeedTypeSelect
        await interaction.response.edit_message(view=FeedTypeSelect(self.cog))


# ── Per-feed detail (edit / toggle / remove) ────────────────────────

class FeedDetailLayout(discord.ui.LayoutView):
    def __init__(self, cog, guild: Optional[discord.Guild], feed: dict):
        super().__init__(timeout=300)
        kind = "Bluesky" if _is_bluesky(feed["feed_url"]) else "RSS"
        enabled = feed.get("enabled", True)
        color = _feed_color(feed)
        cats = _feed_categories(feed)
        tpl = feed.get("embed_template")
        container = discord.ui.Container(accent_colour=discord.Colour(BLURPLE))
        lines = [
            f"## 📰 {feed['name']}",
            f"-# {kind} · {_channel_name(guild, feed.get('channel_id'))} · {'✅ enabled' if enabled else '⏸ disabled'}",
            f"-# URL: {feed['feed_url']}",
            f"-# Color: #{color:06X} · Videos: {'on' if followups_on(tpl) else 'off'}"
            f" · Adult filter: {'on' if filter_on(tpl) else 'off'}",
            f"-# Categories: {', '.join(cats) if cats else 'all'}",
        ]
        container.add_item(discord.ui.TextDisplay("\n".join(lines)))
        row = discord.ui.ActionRow()
        row.add_item(_EditButton(cog, feed))
        row.add_item(_ChannelButton(cog, feed))
        row.add_item(_ToggleButton(cog, feed))
        row.add_item(_RemoveButton(cog, feed["name"]))
        row.add_item(_BackButton(cog))
        container.add_item(row)
        row2 = discord.ui.ActionRow()
        row2.add_item(_CategoriesButton(cog, feed))
        row2.add_item(_VideosButton(cog, feed))
        row2.add_item(_AdultFilterButton(cog, feed))
        row2.add_item(_PostLatestButton(cog, feed["name"]))
        container.add_item(row2)
        self.add_item(container)


class _PostLatestButton(discord.ui.Button):
    """Post the feed's newest entry in its channel now (FeedCog.post_latest),
    to see a changed feed without waiting for a new entry."""

    def __init__(self, cog, feed_name: str):
        super().__init__(label="📨 Post latest", style=discord.ButtonStyle.secondary)
        self.cog = cog
        self.feed_name = feed_name

    async def callback(self, interaction: discord.Interaction):
        if not interaction.user.guild_permissions.administrator:
            await interaction.response.send_message("❌ You need administrator permissions.", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        # The database's copy: the panel may have changed the feed meanwhile.
        try:
            feed = await self.cog.get_feed_fresh(interaction.guild.id, self.feed_name)
        except Exception:
            self.cog.log.warning("Post latest: couldn't read feed '%s' of guild %s",
                                 self.feed_name, interaction.guild.id, exc_info=True)
            await interaction.followup.send(
                view=notice_view("❌ **The database can't be read right now.** Nothing was posted; "
                                 "try again in a minute.", RED), ephemeral=True)
            return
        if feed is None:
            await interaction.followup.send(
                view=notice_view(f"❌ **`{self.feed_name}` doesn't exist any more** (renamed or removed?). "
                                 "Open /feeds again.", RED), ephemeral=True)
            return
        result = await self.cog.post_latest(interaction.guild.id, feed, actor=interaction.user)
        text = discord.utils.escape_markdown(result["message"])
        head = "✅ **Posted the latest entry**" if result["ok"] else "❌ **The latest entry wasn't posted**"
        await interaction.followup.send(view=notice_view(f"{head}\n{text}", GREEN if result["ok"] else RED),
                                        ephemeral=True)


def _feed_color(feed: dict) -> int:
    """The colour CV2 cards use: the feed's color (column), else the template's,
    else the default blue. Same value the web panel shows and edits."""
    color = feed.get("color")
    if color is None:
        color = (feed.get("embed_template") or {}).get("color")
    return 0x3498DB if color is None else int(color)


def _feed_categories(feed: dict) -> List[str]:
    """Category filter as stored on the feed (original casing), [] if unset."""
    raw = (feed.get("embed_template") or {}).get("categories") or []
    if isinstance(raw, str):
        raw = raw.split(",")
    return [str(c).strip() for c in raw if str(c).strip()]


async def _stored_template(cog, guild_id: int, feed: dict) -> dict:
    """A copy of the feed's embed_template as stored now, to change and write
    back whole. The feed dict a /feeds view holds can be older (the view keeps
    the dict it was drawn with, and the cog's cache refreshes once per poll):
    starting from it would undo a change made in the web panel meanwhile."""
    fresh = await cog.get_feed_fresh(guild_id, feed["name"])
    tpl = (fresh or feed).get("embed_template")
    return dict(tpl) if isinstance(tpl, dict) else {}


class _CategoriesModal(discord.ui.Modal):
    def __init__(self, cog, feed: dict):
        super().__init__(title=f"Categories: {feed['name']}"[:45])
        self.cog = cog
        self.feed = feed
        self.cats_field = discord.ui.TextInput(
            label="Only post these categories (comma-separated)",
            placeholder="e.g. Anime, Manga — leave blank to post everything",
            default=", ".join(_feed_categories(feed)),
            required=False, max_length=300)
        self.add_item(self.cats_field)

    async def on_submit(self, interaction: discord.Interaction):
        if not interaction.user.guild_permissions.administrator:
            await interaction.response.send_message("❌ You need administrator permissions.", ephemeral=True)
            return
        cats = [c.strip() for c in self.cats_field.value.split(",") if c.strip()]
        tpl = await _stored_template(self.cog, interaction.guild.id, self.feed)
        if cats:
            tpl["categories"] = cats
        else:
            tpl.pop("categories", None)
        ok = await self.cog.update_feed(interaction.guild.id, self.feed["name"], {"embed_template": tpl},
                                         actor=interaction.user)
        feeds = await self.cog.get_guild_feeds(interaction.guild.id)
        feed = next((f for f in feeds if f["name"] == self.feed["name"]), self.feed)
        await interaction.response.edit_message(view=FeedDetailLayout(self.cog, interaction.guild, feed))
        msg = (f"✅ **`{self.feed['name']}` now posts only: {', '.join(cats)}**" if cats
               else f"✅ **`{self.feed['name']}` posts all categories**")
        await interaction.followup.send(
            view=notice_view(msg if ok else "❌ **Update failed**", GREEN if ok else RED),
            ephemeral=True)


class _CategoriesButton(discord.ui.Button):
    def __init__(self, cog, feed: dict):
        super().__init__(label="🏷️ Categories", style=discord.ButtonStyle.secondary)
        self.cog = cog
        self.feed = feed

    async def callback(self, interaction: discord.Interaction):
        await interaction.response.send_modal(_CategoriesModal(self.cog, self.feed))


class _VideosButton(discord.ui.Button):
    """The feed's Videos setting: YouTube players and X (FxEmbed) links below
    its cards (core.feeds_video.followups_on). Kept in embed_template."""

    def __init__(self, cog, feed: dict):
        on = followups_on(feed.get("embed_template"))
        super().__init__(label="🎬 Turn videos off" if on else "🎬 Turn videos on",
                         style=discord.ButtonStyle.secondary)
        self.cog = cog
        self.feed = feed

    async def callback(self, interaction: discord.Interaction):
        if not interaction.user.guild_permissions.administrator:
            await interaction.response.send_message("❌ You need administrator permissions.", ephemeral=True)
            return
        turn_on = not followups_on(self.feed.get("embed_template"))  # what the button offered
        tpl = await _stored_template(self.cog, interaction.guild.id, self.feed)
        if turn_on:
            tpl.pop(FOLLOWUPS_KEY, None)
        else:
            tpl[FOLLOWUPS_KEY] = False
        ok = await self.cog.update_feed(interaction.guild.id, self.feed["name"], {"embed_template": tpl},
                                         actor=interaction.user)
        feeds = await self.cog.get_guild_feeds(interaction.guild.id)
        feed = next((f for f in feeds if f["name"] == self.feed["name"]), self.feed)
        await interaction.response.edit_message(view=FeedDetailLayout(self.cog, interaction.guild, feed))
        name = self.feed["name"]
        msg = (f"✅ **`{name}` posts YouTube videos and X posts below its cards again**" if turn_on
               else f"✅ **`{name}` now posts cards only**, without YouTube videos or X posts below them")
        await interaction.followup.send(
            view=notice_view(msg if ok else "❌ **Update failed**", GREEN if ok else RED),
            ephemeral=True)


# What turning the filter off means for the server, said wherever it can be.
ADULT_OFF_HINT = "Use an age-restricted channel for it: Discord allows adult content only there."


class _AdultFilterButton(discord.ui.Button):
    """The feed's adult filter: no pictures or videos for entries their site
    marks as adult (core.feeds_adult). Kept in embed_template."""

    def __init__(self, cog, feed: dict):
        on = filter_on(feed.get("embed_template"))
        super().__init__(label="🔞 Turn adult filter off" if on else "🔞 Turn adult filter on",
                         style=discord.ButtonStyle.secondary)
        self.cog = cog
        self.feed = feed

    async def callback(self, interaction: discord.Interaction):
        if not interaction.user.guild_permissions.administrator:
            await interaction.response.send_message("❌ You need administrator permissions.", ephemeral=True)
            return
        turn_on = not filter_on(self.feed.get("embed_template"))  # what the button offered
        tpl = await _stored_template(self.cog, interaction.guild.id, self.feed)
        set_filter(tpl, turn_on)
        ok = await self.cog.update_feed(interaction.guild.id, self.feed["name"], {"embed_template": tpl},
                                         actor=interaction.user)
        feeds = await self.cog.get_guild_feeds(interaction.guild.id)
        feed = next((f for f in feeds if f["name"] == self.feed["name"]), self.feed)
        await interaction.response.edit_message(view=FeedDetailLayout(self.cog, interaction.guild, feed))
        name = self.feed["name"]
        msg = (f"✅ **`{name}` leaves out pictures and videos marked as adult again**" if turn_on
               else f"✅ **`{name}` now shows pictures and videos marked as adult**\n{ADULT_OFF_HINT}")
        await interaction.followup.send(
            view=notice_view(msg if ok else "❌ **Update failed**", GREEN if ok else RED),
            ephemeral=True)


class _ToggleButton(discord.ui.Button):
    def __init__(self, cog, feed: dict):
        enabled = feed.get("enabled", True)
        super().__init__(label="Disable" if enabled else "Enable",
                         style=discord.ButtonStyle.secondary)
        self.cog = cog
        self.feed = feed

    async def callback(self, interaction: discord.Interaction):
        new_enabled = not self.feed.get("enabled", True)
        if new_enabled:
            # The database's copy: the panel may have moved it to another channel since.
            try:
                fresh = await self.cog.get_feed_fresh(interaction.guild.id, self.feed["name"])
            except Exception:
                fresh = None  # can't tell: enable it as before
            if fresh is not None and self.cog._channel_deleted(interaction.guild.id, fresh):
                await interaction.response.send_message(view=notice_view(
                    f"❌ **`{self.feed['name']}` stays off: its channel was deleted.** "
                    "Pick another channel with 📢 Channel, then enable it.", RED), ephemeral=True)
                return
        await self.cog.update_feed(interaction.guild.id, self.feed["name"], {"enabled": new_enabled},
                                   actor=interaction.user)
        feeds = await self.cog.get_guild_feeds(interaction.guild.id)
        feed = next((f for f in feeds if f["name"] == self.feed["name"]), self.feed)
        await interaction.response.edit_message(view=FeedDetailLayout(self.cog, interaction.guild, feed))


class _ChannelButton(discord.ui.Button):
    def __init__(self, cog, feed: dict):
        super().__init__(label="📢 Channel", style=discord.ButtonStyle.secondary)
        self.cog = cog
        self.feed = feed

    async def callback(self, interaction: discord.Interaction):
        await interaction.response.edit_message(view=FeedChannelSelectLayout(self.cog, self.feed))


class FeedChannelSelectLayout(discord.ui.LayoutView):
    def __init__(self, cog, feed: dict):
        super().__init__(timeout=300)
        container = discord.ui.Container(accent_colour=discord.Colour(BLURPLE))
        container.add_item(discord.ui.TextDisplay(
            f"## 📢 Post channel for `{feed['name']}`\n-# Pick where new items are posted. Already-posted messages stay put."))
        row = discord.ui.ActionRow()
        row.add_item(_FeedChannelSelect(cog, feed))
        container.add_item(row)
        row2 = discord.ui.ActionRow()
        row2.add_item(_DetailBackButton(cog, feed["name"]))
        container.add_item(row2)
        self.add_item(container)


class _FeedChannelSelect(discord.ui.ChannelSelect):
    def __init__(self, cog, feed: dict):
        super().__init__(placeholder="Pick the channel to post into...", min_values=1, max_values=1,
                         channel_types=[discord.ChannelType.text, discord.ChannelType.news])
        self.cog = cog
        self.feed = feed

    async def callback(self, interaction: discord.Interaction):
        if not interaction.user.guild_permissions.administrator:
            await interaction.response.send_message("❌ You need administrator permissions.", ephemeral=True)
            return
        new_channel_id = self.values[0].id
        await self.cog.update_feed(interaction.guild.id, self.feed["name"], {"channel_id": new_channel_id},
                                   actor=interaction.user)
        feeds = await self.cog.get_guild_feeds(interaction.guild.id)
        feed = next((f for f in feeds if f["name"] == self.feed["name"]), self.feed)
        await interaction.response.edit_message(view=FeedDetailLayout(self.cog, interaction.guild, feed))
        await interaction.followup.send(
            view=notice_view(f"📢 **`{feed['name']}` now posts to {_channel_name(interaction.guild, new_channel_id)}**"),
            ephemeral=True)


class _DetailBackButton(discord.ui.Button):
    def __init__(self, cog, feed_name: str):
        super().__init__(label="← Back", style=discord.ButtonStyle.secondary)
        self.cog = cog
        self.feed_name = feed_name

    async def callback(self, interaction: discord.Interaction):
        feeds = await self.cog.get_guild_feeds(interaction.guild.id)
        feed = next((f for f in feeds if f["name"] == self.feed_name), None)
        if not feed:
            await interaction.response.edit_message(view=await build_feeds_dashboard(self.cog, interaction.guild.id))
            return
        await interaction.response.edit_message(view=FeedDetailLayout(self.cog, interaction.guild, feed))


class _RemoveButton(discord.ui.Button):
    def __init__(self, cog, feed_name: str):
        super().__init__(label="🗑️ Remove", style=discord.ButtonStyle.danger)
        self.cog = cog
        self.feed_name = feed_name

    async def callback(self, interaction: discord.Interaction):
        await interaction.response.edit_message(view=FeedRemoveConfirmLayout(self.cog, self.feed_name))


class _BackButton(discord.ui.Button):
    def __init__(self, cog):
        super().__init__(label="← Back", style=discord.ButtonStyle.secondary)
        self.cog = cog

    async def callback(self, interaction: discord.Interaction):
        await interaction.response.edit_message(view=await build_feeds_dashboard(self.cog, interaction.guild.id))


class FeedRemoveConfirmLayout(discord.ui.LayoutView):
    def __init__(self, cog, feed_name: str):
        super().__init__(timeout=300)
        container = discord.ui.Container(accent_colour=discord.Colour(RED))
        container.add_item(discord.ui.TextDisplay(
            f"## ⚠️ Remove feed `{feed_name}`?\n-# The feed stops posting; already-posted messages stay."))
        row = discord.ui.ActionRow()
        row.add_item(_ConfirmRemoveButton(cog, feed_name))
        row.add_item(_BackButton(cog))
        container.add_item(row)
        self.add_item(container)


class _ConfirmRemoveButton(discord.ui.Button):
    def __init__(self, cog, feed_name: str):
        super().__init__(label="Confirm remove", style=discord.ButtonStyle.danger)
        self.cog = cog
        self.feed_name = feed_name

    async def callback(self, interaction: discord.Interaction):
        if not interaction.user.guild_permissions.administrator:
            await interaction.response.send_message("❌ You need administrator permissions.", ephemeral=True)
            return
        ok = await self.cog.remove_feed(interaction.guild.id, self.feed_name, actor=interaction.user)
        await interaction.response.edit_message(view=await build_feeds_dashboard(self.cog, interaction.guild.id))
        await interaction.followup.send(
            view=notice_view(f"🗑️ **Removed `{self.feed_name}`**" if ok else f"❌ **Failed to remove `{self.feed_name}`**", RED),
            ephemeral=True)


def _build_embed_template(name: str, url: str, color_hex: int) -> dict:
    from core.feeds_config import embed_template_for
    return embed_template_for(name, url, color_hex)


# ── Edit existing feed ──────────────────────────────────────────────

class _EditModal(discord.ui.Modal):
    def __init__(self, cog, feed: dict):
        super().__init__(title=f"Edit feed: {feed['name']}"[:45])
        self.cog = cog
        self.feed = feed
        current_color = _feed_color(feed)
        self.name_field = discord.ui.TextInput(label="Feed Name", default=feed.get("name", ""), max_length=100, required=True)
        self.url_field = discord.ui.TextInput(label="Feed URL", default=feed.get("feed_url", ""), max_length=500,
                                             required=True, style=discord.TextStyle.paragraph)
        self.avatar_field = discord.ui.TextInput(label="Avatar URL (optional)", default=feed.get("avatar_url") or "",
                                                required=False, max_length=500)
        self.color_field = discord.ui.TextInput(label="Color (name/RGB/hex)", default=f"{current_color:06X}",
                                               max_length=50, required=True)
        for f in (self.name_field, self.url_field, self.avatar_field, self.color_field):
            self.add_item(f)

    async def on_submit(self, interaction: discord.Interaction):
        from core.colors import get_discord_embed_color
        color_hex = get_discord_embed_color(self.color_field.value)
        if color_hex is None:
            await interaction.response.send_message(f"❌ Invalid color: `{self.color_field.value}`", ephemeral=True)
            return

        feed_url = _normalize_feed_url(self.url_field.value)
        # Only for a new address: a feed that has one already can still be edited.
        if feed_url != self.feed.get("feed_url") and (problem := ended_feed_text(feed_url)):
            await interaction.response.send_message(f"❌ {problem}", ephemeral=True)
            return

        tpl = _build_embed_template(self.name_field.value, feed_url, color_hex)
        # Rebuilding the template must not drop settings stored alongside it
        # (CV2 posting flag, category filter, Videos setting, adult filter), as
        # stored now.
        old_tpl = await _stored_template(self.cog, interaction.guild.id, self.feed)
        for key in ("cv2", "categories", FOLLOWUPS_KEY, FILTER_KEY):
            if key in old_tpl:
                tpl[key] = old_tpl[key]

        updates = {
            "name": self.name_field.value,
            "feed_url": feed_url,
            "avatar_url": self.avatar_field.value or None,
            "embed_template": tpl,
        }
        old_name = self.feed.get("name")
        ok = await self.cog.update_feed(interaction.guild.id, old_name, updates, actor=interaction.user)
        if ok and old_name != self.name_field.value and interaction.guild.id in getattr(self.cog, "stats", {}):
            if old_name in self.cog.stats[interaction.guild.id]:
                self.cog.stats[interaction.guild.id][self.name_field.value] = self.cog.stats[interaction.guild.id].pop(old_name)

        feeds = await self.cog.get_guild_feeds(interaction.guild.id)
        feed = next((f for f in feeds if f["name"] == self.name_field.value), self.feed)
        await interaction.response.edit_message(view=FeedDetailLayout(self.cog, interaction.guild, feed))
        await interaction.followup.send(
            view=notice_view(f"✅ **Feed `{self.name_field.value}` updated**" if ok else "❌ **Update failed**",
                             GREEN if ok else RED),
            ephemeral=True)


class _EditButton(discord.ui.Button):
    def __init__(self, cog, feed: dict):
        super().__init__(label="✏️ Edit", style=discord.ButtonStyle.primary)
        self.cog = cog
        self.feed = feed

    async def callback(self, interaction: discord.Interaction):
        await interaction.response.send_modal(_EditModal(self.cog, self.feed))


# ── Add flow (single screen: modal for text + channel select) ───────

class AddAdultFilterButton(discord.ui.Button):
    """The adult filter of the feed being added: shows the choice, a press flips
    it. For the RSS screen below and the Bluesky preview (feeds_add);
    their layouts keep it in `adult_filter`, saved when the feed is created."""

    def __init__(self, layout, channel_select: discord.ui.ChannelSelect):
        super().__init__(style=discord.ButtonStyle.secondary)
        self.layout = layout
        self.channel_select = channel_select
        self._show()

    def _show(self):
        self.label = f"🔞 Adult filter: {'on' if self.layout.adult_filter else 'off'}"

    async def callback(self, interaction: discord.Interaction):
        self.layout.adult_filter = not self.layout.adult_filter
        self._show()
        if self.layout.channel_id:
            # Drawing the message again would empty the channel picker.
            self.channel_select.default_values = [discord.SelectDefaultValue(
                id=self.layout.channel_id, type=discord.SelectDefaultValueType.channel)]
        await interaction.response.edit_message(view=self.layout)


ADULT_FILTER_LINE = ("-# 🔞 The adult filter leaves out pictures and videos that their site marks as adult. "
                     f"If you turn it off: {ADULT_OFF_HINT[0].lower()}{ADULT_OFF_HINT[1:]}")


class FeedAddLayout(discord.ui.LayoutView):
    def __init__(self, cog):
        super().__init__(timeout=300)
        self.cog = cog
        self.name: Optional[str] = None
        self.feed_url: Optional[str] = None
        self.avatar_url: Optional[str] = None
        self.color_hex: int = 0x3498DB
        self.channel_id: Optional[int] = None
        self.adult_filter: bool = True

        container = discord.ui.Container(accent_colour=discord.Colour(BLURPLE))
        container.add_item(discord.ui.TextDisplay(
            "## 📰 Add Feed\n-# 1) **Set details** (button)  2) pick a channel  3) **Create**\n"
            + ADULT_FILTER_LINE))
        channel_select = _AddChannelSelect(self)
        row_c = discord.ui.ActionRow()
        row_c.add_item(channel_select)
        container.add_item(row_c)
        row_b = discord.ui.ActionRow()
        row_b.add_item(_AddDetailsButton(self))
        row_b.add_item(AddAdultFilterButton(self, channel_select))
        row_b.add_item(_AddCreateButton(self))
        row_b.add_item(_BackButton(cog))
        container.add_item(row_b)
        self.add_item(container)


class _AddDetailsModal(discord.ui.Modal):
    def __init__(self, layout: "FeedAddLayout"):
        super().__init__(title="Feed name, URL, avatar & color")
        self.layout = layout
        self.name_field = discord.ui.TextInput(label="Feed Name", required=True, max_length=100, default=layout.name or "")
        self.url_field = discord.ui.TextInput(label="Feed URL (RSS/Atom/Bluesky)", required=True, max_length=500,
                                             style=discord.TextStyle.paragraph, default=layout.feed_url or "")
        self.avatar_field = discord.ui.TextInput(label="Avatar URL (optional)", required=False, max_length=500,
                                                default=layout.avatar_url or "")
        self.color_field = discord.ui.TextInput(label="Color (name/RGB/hex)", required=True, max_length=50,
                                               default=f"{layout.color_hex:06X}")
        for f in (self.name_field, self.url_field, self.avatar_field, self.color_field):
            self.add_item(f)

    async def on_submit(self, interaction: discord.Interaction):
        from core.colors import get_discord_embed_color
        color_hex = get_discord_embed_color(self.color_field.value)
        if color_hex is None:
            await interaction.response.send_message(f"❌ Invalid color: `{self.color_field.value}`", ephemeral=True)
            return
        feed_url = _normalize_feed_url(self.url_field.value)
        if problem := ended_feed_text(feed_url):
            await interaction.response.send_message(f"❌ {problem}", ephemeral=True)
            return
        self.layout.name = self.name_field.value.strip()
        self.layout.feed_url = feed_url
        self.layout.avatar_url = self.avatar_field.value.strip() or None
        self.layout.color_hex = color_hex
        await interaction.response.defer()  # silent ack; channel selection stays visible


class _AddDetailsButton(discord.ui.Button):
    def __init__(self, layout: "FeedAddLayout"):
        super().__init__(label="📝 Set details", style=discord.ButtonStyle.primary)
        self.layout = layout

    async def callback(self, interaction: discord.Interaction):
        await interaction.response.send_modal(_AddDetailsModal(self.layout))


class _AddChannelSelect(discord.ui.ChannelSelect):
    def __init__(self, layout: "FeedAddLayout"):
        super().__init__(placeholder="Select the channel to post into...", min_values=1, max_values=1,
                         channel_types=[discord.ChannelType.text, discord.ChannelType.news])
        self.layout = layout

    async def callback(self, interaction: discord.Interaction):
        self.layout.channel_id = self.values[0].id
        await interaction.response.defer()


class _AddCreateButton(discord.ui.Button):
    def __init__(self, layout: "FeedAddLayout"):
        super().__init__(label="✅ Create", style=discord.ButtonStyle.green)
        self.layout = layout

    async def callback(self, interaction: discord.Interaction):
        L = self.layout
        if not interaction.user.guild_permissions.administrator:
            await interaction.response.send_message("❌ You need administrator permissions.", ephemeral=True)
            return
        missing = []
        if not L.name or not L.feed_url:
            missing.append("name & URL (use **Set details**)")
        if not L.channel_id:
            missing.append("channel")
        if missing:
            await interaction.response.send_message("❌ Still missing: " + ", ".join(missing), ephemeral=True)
            return
        if problem := await L.cog.feed_limit_problem(interaction.guild.id):
            await interaction.response.send_message(view=notice_view(f"❌ {problem}", RED), ephemeral=True)
            return

        tpl = _build_embed_template(L.name, L.feed_url, L.color_hex)
        set_filter(tpl, L.adult_filter)
        new_feed = {
            "name": L.name,
            "feed_url": L.feed_url,
            "channel_id": L.channel_id,
            "max_items": 3,
            "avatar_url": L.avatar_url,
            "embed_template": tpl,
        }
        await interaction.response.defer()
        ok = await L.cog.add_feed(interaction.guild.id, new_feed, actor=interaction.user)
        await interaction.edit_original_response(view=await build_feeds_dashboard(L.cog, interaction.guild.id))
        kind = "Bluesky feed" if _is_bluesky(L.feed_url) else "RSS feed"
        await interaction.followup.send(
            view=notice_view(f"✅ **{kind} `{L.name}` added**" if ok else f"❌ **Failed to add `{L.name}`**",
                             GREEN if ok else RED),
            ephemeral=True)
