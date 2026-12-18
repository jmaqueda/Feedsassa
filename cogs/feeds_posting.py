# cogs/feeds_posting.py
"""Posting for FeedCog (cogs/feeds.py): one poll's entries in their channel
(CV2 cards or classic embeds), YouTube and X follow-ups, GIF links, Post
latest, and offering entries that failed again at the next poll."""

import asyncio
import io
import time
from typing import Optional

import discord
import asyncpg

from core import feeds_rss as rss
from core.feeds_config import POST_RETRIES
from core import feed_events
from core import feeds_adult
from core import feeds_cv2
from core import feeds_video
from cogs.feeds_health import _guild_id_of


# Feed posts never ping: their text comes from the feed (a title can say
# @everyone), and webhooks may always mention everyone. Passed on every send
# and edit, since webhooks made from the cache don't use the bot's default.
NO_MENTIONS = discord.AllowedMentions.none()


async def _delete_replaced(log, webhook, channel, message_id, name) -> None:
    """Delete an entry's old message once the message replacing it is out
    (its edit failed, or a card became a bare link), so the entry isn't shown
    twice. Only after the new one is sent: if Discord refuses that, the old
    one stays. Through the channel's webhook, else as the bot (which can't
    delete a webhook's message without Manage Messages). Never raises."""
    try:
        if webhook:
            await webhook.delete_message(message_id)
        else:
            old = await channel.fetch_message(message_id)
            await old.delete()
    except Exception as exc:
        log.info("%s: couldn't delete the replaced message %s: %s", name, message_id, exc)


class FeedPosting:
    """Part of FeedCog, which inherits it: its methods use FeedCog's state
    (self.bot, self.log, self.stats, self._webhook_denied, self._posting_latest,
    self._post_retries), its own methods (_get_session, _evict_feed) and its
    other parts (webhooks, health)."""

    @staticmethod
    def _entry_label(entry: dict) -> str:
        """Short name of an entry for the web panel Log: its title, else its link."""
        label = str(entry.get("title") or entry.get("entry_link") or "an entry").strip()
        return label if len(label) <= 120 else label[:119] + "…"

    async def post_latest(self, guild_id: int, feed_cfg: dict, actor=None,
                          source: Optional[str] = None) -> dict:
        """Post the feed's newest entry in its channel now, the way the poller
        would (category filter, image lookup, colour, Videos setting), so an
        admin can see a changed feed without waiting for a new entry. It's
        posted even if it was posted before, and for a disabled feed too (which
        stays disabled). The /feeds "Post latest" button and the panel's button
        (through the bot API) call this with a fresh copy of the feed.

        Returns {"ok": bool, "message": str for the admin, "title": str or None}.
        A post goes to the Log as latest_posted with `actor` (the /feeds user,
        or the panel user with source "panel"), even if the panel stopped
        waiting for the answer. Never raises."""
        name = feed_cfg.get("name") or "the feed"
        key = (int(guild_id), feed_cfg.get("name"))
        if key in self._posting_latest:
            return {"ok": False, "title": None,
                    "message": "Already posting its latest entry. Wait a moment, then check the channel."}
        self._posting_latest.add(key)
        try:
            return await self._post_latest(guild_id, feed_cfg, actor, source)
        except Exception as exc:
            self.log.exception("Manual post of the latest entry of '%s' (guild %s) failed", name, guild_id)
            return {"ok": False, "title": None,
                    "message": f"Something went wrong: {feed_events.short_error(exc)}"}
        finally:
            self._posting_latest.discard(key)

    async def _post_latest(self, guild_id: int, feed_cfg: dict, actor, source) -> dict:
        name, url = feed_cfg.get("name"), feed_cfg.get("feed_url")
        channel, problem = self._delivery_channel(guild_id, feed_cfg)
        if channel is None:
            if self._channel_deleted(guild_id, feed_cfg):
                problem = "its channel was deleted, so pick another channel for it first"
            self.log.info("Latest entry of '%s' (guild %s) not posted: %s", name, guild_id, problem)
            return {"ok": False, "title": None, "message": f"Nothing was posted: {problem}."}

        parsed = await rss.fetch_latest(url, await self._get_session())
        if parsed is None:
            reason = rss.last_fetch_error.get(url, "no usable response")
            self.log.info("Latest entry of '%s' (guild %s) not posted: fetch failed: %s",
                          name, guild_id, reason)
            return {"ok": False, "title": None,
                    "message": f"Couldn't fetch the feed ({reason}), so nothing was posted."}
        if not parsed.entries:
            return {"ok": False, "title": None,
                    "message": "The feed has no entries right now, so nothing was posted."}

        embed = await rss.latest_embed(parsed, feed_cfg, guild_id, self.bot.db)
        if embed is None:
            cats = rss.category_filter(feed_cfg)
            why = (f"none of its {len(parsed.entries)} entries is in its categories "
                   f"({', '.join(sorted(cats))})" if cats else "none of its entries has a link or ID")
            return {"ok": False, "title": None, "message": f"Nothing was posted: {why}."}
        title = self._entry_label(embed)
        if embed.get("being_posted"):  # posting it here too would make two cards
            self.log.info("Latest entry of '%s' (guild %s) not posted: the poller is posting it", name, guild_id)
            return {"ok": False, "title": title,
                    "message": f"“{title}” is being posted by the regular check right now. Look in the "
                               f"channel in a minute; if it isn't there, try again."}

        poster = self._post_cv2 if feed_cfg.get("cv2") else self._post_embeds
        posts, updates = await poster(guild_id, feed_cfg, channel, [embed])
        if posts + updates == 0:
            try:  # so the poller still posts it (or still sees an edit of it)
                await rss.undo_latest_mark(self.bot.db, guild_id, embed)
            except Exception:
                self.log.warning("Couldn't take back the record of '%s' after a failed manual post",
                                 embed.get("guid"), exc_info=True)
            try:
                gone = feed_cfg.get("id") is not None and await self.bot.db.feeds.get_feed(feed_cfg["id"]) is None
            except Exception:
                gone = False
            if gone:  # the card may be out: the database refused to store it for a deleted feed
                return {"ok": False, "title": title,
                        "message": f"The feed was deleted meanwhile, so “{title}” may or may not have been posted."}
            return {"ok": False, "title": title,  # every other failure is in the Log (post_failed)
                    "message": f"Couldn't post “{title}”. The reason is in the Log."}

        self.log.info("Posted the latest entry of '%s' (guild %s) by hand: %s", name, guild_id, title)
        if channel.id not in self._webhook_denied:
            # Posting as the bot because webhooks are denied stays a failed
            # delivery for the poller: don't end its streak (or say it's fixed).
            await self._reset_delivery_failures(guild_id, feed_cfg)
        await feed_events.record(self.bot.db, guild_id, "info", "latest_posted",
                                 f"Posted the latest entry by hand: “{title}”.", feed_cfg,
                                 actor=actor, source=source)
        how = (" as the bot: it can't create a webhook there (it needs Manage Webhooks)"
               if channel.id in self._webhook_denied else "")
        return {"ok": True, "title": title, "message": f"Posted “{title}” in #{channel.name}{how}."}

    async def _post_embeds(self, guild_id: int, feed_cfg: dict, channel, embeds: list) -> tuple:
        """Post/update a guild's embeds for one feed. Returns (posts, updates).
        An entry whose message went out gets `_sent` in its dict, even if
        storing the message failed after that (the poller's _retry_unsent
        offers the others again)."""
        posts_made = 0
        updates_made = 0
        name = feed_cfg.get("name")

        for e in embeds:
            try:
                embed = discord.Embed.from_dict(e)
                is_update = e.get("is_update", False)
                message_info = e.get("message_info")
                guid = e.get("guid")
                entry_link = e.get("entry_link")

                # The entry IS a YouTube video: bare URL -> Discord's native player.
                if e.get("_video_url") and e.get("_video_only"):
                    if not is_update:
                        await self._post_raw_video_url(channel, feed_cfg, e, guild_id, guid,
                                                       e["_video_url"], False, None)
                        posts_made += 1
                    else:
                        # [C1] Nothing to edit on a bare-URL post, but it isn't a failure:
                        # p+u == 0 would count as a failed delivery in _deliver (3 in a
                        # row turn the feed off).
                        updates_made += 1
                    continue

                self.log.debug("%s: guid=%s %s (embed)", name, guid,
                               "edit" if is_update else "new post")
                replaced_id = None  # an old message whose edit failed (see below)
                if is_update and message_info:
                    message_id, old_channel_id = message_info
                    if old_channel_id == channel.id:
                        try:
                            webhook = await self.get_or_create_webhook(channel, name)
                            if webhook:
                                await webhook.edit_message(message_id, embed=embed, allowed_mentions=NO_MENTIONS)
                                self.log.info("Updated existing embed for %s", name)
                                await rss.mark_entry_posted(guild_id, guid, message_id, channel.id, self.bot.db, feed_id=feed_cfg.get("id"), entry_link=entry_link)
                                updates_made += 1
                                continue
                        except Exception as ex:
                            self.log.warning("Failed to update message for %s: %s", name, ex)
                            # A new message replaces it; the old one is deleted
                            # once that's out, so the entry isn't shown twice.
                            replaced_id = message_id

                # Post new message
                webhook = await self.get_or_create_webhook(channel, name)
                if webhook:
                    msg = await webhook.send(
                        embed=embed,
                        username=name,
                        avatar_url=feed_cfg.get("avatar_url"),
                        allowed_mentions=NO_MENTIONS,
                        wait=True
                    )
                    self.log.info("Posted embed for %s", name)
                else:
                    msg = await self._post_via_bot_single(channel, embed, feed_cfg, name)

                if msg:
                    e["_sent"] = True  # out: never offered again, even if the next line fails
                    if replaced_id:
                        await _delete_replaced(self.log, webhook, channel, replaced_id, name)
                    await rss.mark_entry_posted(guild_id, guid, msg.id, channel.id, self.bot.db, feed_id=feed_cfg.get("id"), entry_link=entry_link)
                    posts_made += 1

                    if not is_update:
                        await self._post_video_followup(channel, feed_cfg, e, entry_link)

            except asyncpg.exceptions.ForeignKeyViolationError:
                # The feed was deleted out-of-band (e.g. via the webapp dashboard)
                # while still in our cache. The message above is already posted;
                # evict the feed so it stops polling and re-posting.
                self.log.warning("Feed %s no longer exists in database - removing from cache", name)
                self._evict_feed(guild_id, name)
            except Exception as ex:
                self.log.exception("Failed to process embed for %s: %s", name, ex)
                await feed_events.record(
                    self.bot.db, guild_id, "error", "post_failed",
                    f"Couldn't post \"{self._entry_label(e)}\": {feed_events.short_error(ex)}",
                    feed_cfg)

        return posts_made, updates_made

    async def _post_cv2(self, guild_id: int, feed_cfg: dict, channel, embeds: list) -> tuple:
        """Post/update feed entries as CV2 LayoutView messages via webhook.

        Unlike _post_embeds, this builds a discord.ui.LayoutView per entry
        and sends it with the webhook's `view=` parameter (supported in
        discord.py 2.7.1+). Per-feed username/avatar are preserved.

        Returns (posts_made, updates_made). An entry whose message went out
        gets `_sent` in its dict, as in _post_embeds.
        """
        posts_made = 0
        updates_made = 0
        name = feed_cfg.get("name")
        color = feed_cfg.get("color")
        if color is None:  # not "or": 0 (black) is a valid colour
            color = 0x3498DB
        if isinstance(color, str):
            color = int(color.lstrip("#"), 16)

        for e in embeds:
            try:
                is_update = e.get("is_update", False)
                message_info = e.get("message_info")
                guid = e.get("guid")
                entry_link = e.get("entry_link")
                # Video/GIF hosts (Imgur/Giphy/Tenor) post the raw URL for Discord's
                # auto-embed. RedGifs entries get a normal card, and so does one
                # the adult filter caught.
                video_url = None if e.get("_adult") else feeds_cv2.find_raw_video_url(e, entry_link)
                if video_url:
                    self.log.debug("%s: guid=%s posted as raw video URL %s", name, guid, video_url)
                    await self._post_raw_video_url(channel, feed_cfg, e, guild_id, guid, video_url, is_update, message_info)
                    posts_made += 1
                    continue
                # The entry IS a YouTube video: bare URL -> Discord's native player.
                if e.get("_video_url") and e.get("_video_only"):
                    if not is_update:  # a re-post would just duplicate the player
                        await self._post_raw_video_url(channel, feed_cfg, e, guild_id, guid,
                                                       e["_video_url"], False, None)
                        posts_made += 1
                    else:
                        # [C1] Nothing to edit on a bare-URL post, but it isn't a failure:
                        # p+u == 0 would count as a failed delivery in _deliver (3 in a
                        # row turn the feed off).
                        updates_made += 1
                    continue
                # Several images found with the entry (ITAD bundles, Bluesky posts)
                gallery_images = (e.get("_gallery_images") or [])[:feeds_cv2.MAX_MEDIA_ITEMS] or None
                attach_files = None

                # Hosts Discord can't hotlink (e.g. ANN behind Cloudflare): download
                # the image and upload it, or drop it rather than show a broken tile.
                if not gallery_images and not attach_files:
                    img_url = (e.get("image") or {}).get("url", "")
                    if img_url and feeds_cv2.needs_image_attachment(img_url):
                        att = await feeds_cv2.fetch_image_attachment(
                            img_url, await self._get_session(), referer=entry_link)
                        if att:
                            gallery_images = [att[0]]
                            attach_files = [att]
                        else:
                            self.log.debug("%s: guid=%s image dropped, download failed: %s",
                                           name, guid, img_url)
                            e["image"] = {}

                # Compute media resolution count for dashboard markers (an
                # attachment shown in the gallery is one item, not two)
                media_refs = set(gallery_images or []) | {ref for ref, _ in (attach_files or [])}
                media_count = len(media_refs)
                self.log.debug("%s: guid=%s %s, %d gallery images, %d attachments",
                               name, guid, "edit" if is_update else "new post",
                               len(gallery_images or []), len(attach_files or []))

                view = feeds_cv2.build_entry_view(e, name, int(color), gallery_images=gallery_images, guild_id=int(guild_id))

                def _make_files() -> list:
                    # Fresh discord.File objects per request: a File is consumed
                    # once sent, so a failed edit must not leave the post empty.
                    out = []
                    for ref, data in (attach_files or [])[:feeds_cv2.MAX_MEDIA_ITEMS]:
                        raw = data.getvalue() if hasattr(data, "getvalue") else data
                        out.append(discord.File(io.BytesIO(raw), filename=ref.split("://", 1)[-1]))
                    return out

                replaced_id = None  # an old message whose edit failed (see below)
                if is_update and message_info:
                    message_id, old_channel_id = message_info
                    if old_channel_id == channel.id:
                        try:
                            webhook = await self.get_or_create_webhook(channel, name)
                            if webhook:
                                edit_kwargs = dict(view=view, allowed_mentions=NO_MENTIONS)
                                if attach_files:
                                    # attachment:// refs in the view must match the
                                    # message's attachments, so replace them too.
                                    edit_kwargs["attachments"] = _make_files()
                                await webhook.edit_message(message_id, **edit_kwargs)
                                self.log.info("Updated CV2 message for %s", name)
                                await rss.mark_entry_posted(
                                    guild_id, guid, message_id, channel.id,
                                    self.bot.db, feed_id=feed_cfg.get("id"),
                                    entry_link=entry_link, media_count=media_count)
                                updates_made += 1
                                continue
                        except Exception as ex:
                            self.log.warning("Failed to update CV2 message for %s: %s", name, ex)
                            # Legacy embed posts can't be edited into a CV2 message
                            # ("embeds field cannot be used with IS_COMPONENTS_V2").
                            # The fresh CV2 post below replaces it, and later
                            # updates edit that one. The stale message is deleted
                            # only once the new one is out: if Discord refuses the
                            # card (the same view), the entry keeps its old one.
                            replaced_id = message_id

                # Post new CV2 message via webhook
                webhook = await self.get_or_create_webhook(channel, name)
                # Convert attachment refs to discord.File objects
                files = _make_files()
                if webhook:
                    kwargs = dict(view=view, username=name, allowed_mentions=NO_MENTIONS,
                                  avatar_url=feed_cfg.get("avatar_url"), wait=True)
                    if files:
                        kwargs["files"] = files
                    msg = await webhook.send(**kwargs)
                    self.log.info("Posted CV2 message for %s", name)
                else:
                    kwargs = dict(view=view, allowed_mentions=NO_MENTIONS)
                    if files:
                        kwargs["files"] = files
                    msg = await channel.send(**kwargs)
                if msg:
                    e["_sent"] = True  # out: never offered again, even if the next line fails
                    if replaced_id:
                        await _delete_replaced(self.log, webhook, channel, replaced_id, name)
                    await rss.mark_entry_posted(
                        guild_id, guid, msg.id, channel.id,
                        self.bot.db, feed_id=feed_cfg.get("id"),
                        entry_link=entry_link, media_count=media_count)
                    posts_made += 1

                    if not is_update:
                        await self._post_video_followup(channel, feed_cfg, e, entry_link)

            except asyncpg.exceptions.ForeignKeyViolationError:
                # The feed was deleted out-of-band (e.g. via the webapp dashboard)
                # while still in our cache. The message above is already posted;
                # evict the feed so it stops polling and re-posting.
                self.log.warning("Feed %s no longer exists in database - removing from cache", name)
                self._evict_feed(guild_id, name)
            except Exception as ex:
                self.log.exception("Failed to process CV2 entry for %s: %s", name, ex)
                await feed_events.record(
                    self.bot.db, guild_id, "error", "post_failed",
                    f"Couldn't post \"{self._entry_label(e)}\": {feed_events.short_error(ex)}",
                    feed_cfg)

        return posts_made, updates_made

    async def _post_video_followup(self, channel, feed_cfg: dict, entry: dict, entry_link: str):
        """Post an article's YouTube video as a bare URL right below its card.

        Cards (CV2 or embed) can't hold a playable YouTube player; a message
        whose content is just the URL gets Discord's native player. Failures
        are logged only — the card itself is already posted and recorded.
        """
        name = feed_cfg.get("name")
        template = feed_cfg.get("embed_template")
        if not feeds_video.followups_on(template):
            return  # the feed's Videos setting is off: cards only
        if entry.get("_adult"):
            return  # caught by the feed's adult filter
        try:
            video_url = entry.get("_video_url")
            if not video_url and entry_link:
                video_url = await feeds_video.resolve_site_video(entry_link, await self._get_session())
                if video_url and feeds_adult.filter_on(template):
                    mark = await asyncio.to_thread(feeds_adult.video_mark, video_url)
                    if mark:
                        self.log.info("%s: video marked as adult (%s), not posted: %s", name, mark, video_url)
                        return
            if not video_url:
                return
            webhook = await self.get_or_create_webhook(channel, name)
            if webhook:
                await webhook.send(content=video_url, username=name, allowed_mentions=NO_MENTIONS,
                                   avatar_url=feed_cfg.get("avatar_url"), wait=True)
            else:
                await channel.send(content=video_url, allowed_mentions=NO_MENTIONS)
            self.log.info("Posted video for %s: %s", name, video_url)
        except Exception as exc:
            self.log.warning("Video follow-up failed for %s", name, exc_info=True)
            guild_id = _guild_id_of(channel)
            if guild_id:
                await feed_events.record(
                    self.bot.db, guild_id, "warning", "video_failed",
                    "Posted the card, but not the video below it: "
                    f"{feed_events.short_error(exc)}", feed_cfg)

    async def _post_raw_video_url(self, channel, feed_cfg: dict, entry: dict, guild_id: int,
                                   guid: str, video_url: str, is_update: bool, message_info):
        """Post just the raw video/GIF URL — no embed, no CV2.

        Discord auto-embeds Imgur GIFs, Giphy, Tenor, YouTube, etc.
        as inline players when given a bare URL.
        """
        name = feed_cfg.get("name")
        webhook = await self.get_or_create_webhook(channel, name)
        if webhook:
            msg = await webhook.send(content=video_url, username=name, allowed_mentions=NO_MENTIONS,
                                     avatar_url=feed_cfg.get("avatar_url"), wait=True)
        else:
            msg = await channel.send(content=video_url, allowed_mentions=NO_MENTIONS)
        if msg:
            entry["_sent"] = True  # out (see _post_embeds)
            # An update replaces the old card (a card can't be edited into a
            # bare URL), deleted only now that the link is out.
            if is_update and message_info and message_info[1] == channel.id:
                await _delete_replaced(self.log, webhook, channel, message_info[0], name)
            await rss.mark_entry_posted(guild_id, guid, msg.id, channel.id,
                                        self.bot.db, feed_id=feed_cfg.get("id"),
                                        entry_link=entry.get("entry_link"),
                                        media_count=1)

    async def _deliver(self, guild_id: int, feed_cfg: dict, embeds: list, deleted_off: dict) -> tuple:
        """Post one feed's entries of this poll in its channel and keep its
        failed-delivery streak. Returns (posts, updates). A feed whose channel
        was deleted while the bot was offline is turned off and added to
        `deleted_off` ((guild_id, channel_id) -> feeds), for one alert per channel."""
        channel, problem = self._delivery_channel(guild_id, feed_cfg)
        if channel is None:
            self.log.warning("Feed '%s' (guild %s) not delivered: %s",
                             feed_cfg.get("name"), guild_id, problem)
            if self._channel_deleted(guild_id, feed_cfg):
                # Deleted while the bot was offline (on_guild_channel_delete
                # handles the rest): off now, as if it had seen it happen.
                if await self._turn_off_for_deleted_channel(guild_id, feed_cfg, alert=False):
                    deleted_off.setdefault((guild_id, feed_cfg.get("channel_id")), []).append(feed_cfg)
            else:
                await self._record_delivery_failure(guild_id, feed_cfg, problem)
            return 0, 0
        if feed_cfg.get("cv2"):
            p, u = await self._post_cv2(guild_id, feed_cfg, channel, embeds)
        else:
            p, u = await self._post_embeds(guild_id, feed_cfg, channel, embeds)
        # A cycle counts as a delivery failure when nothing got through,
        # or when the channel forbids webhooks (the feed can never post
        # with its intended webhook and the operator can't fix it).
        # Skip feeds evicted out-of-band during posting (stats entry gone).
        if channel.id in self._webhook_denied or p + u == 0:
            if feed_cfg.get("name") in self.stats.get(guild_id, {}):
                reason = (f"the bot can't create a webhook in #{channel.name} "
                          f"(it needs the Manage Webhooks permission there)"
                          if channel.id in self._webhook_denied else
                          "none of the new entries could be posted (see the errors above)")
                await self._record_delivery_failure(guild_id, feed_cfg, reason)
        else:
            await self._reset_delivery_failures(guild_id, feed_cfg)
        return p, u

    async def _retry_unsent(self, guild_id: int, feed_cfg: dict, embeds: list) -> None:
        """Offer this poll's new entries that didn't get out (the post failed,
        or the channel couldn't be used) again at the next poll, by forgetting
        the record extract_new_embeds wrote before posting them: a Discord
        error then delays an entry instead of losing it. At most POST_RETRIES
        times per entry, so one that can never be posted (a broken card)
        doesn't fail every poll; after that its record stays and the Log says
        it was given up. Edits, and entries whose message went out (`_sent`,
        even if storing it failed), aren't offered again. Never raises."""
        name = feed_cfg.get("name")
        for e in embeds:
            guid = e.get("guid")
            if not guid or e.get("is_update"):
                continue
            key = (guild_id, guid)
            retries = self._post_retries.pop(key, (0, 0.0))[0]
            if e.get("_sent"):
                continue
            if retries >= POST_RETRIES:
                if retries:  # (never offered again: the post's own error says it all)
                    self.log.warning("Feed '%s' (guild %s): gave up on %s after %d failed polls",
                                     name, guild_id, guid, retries + 1)
                    await feed_events.record(
                        self.bot.db, guild_id, "warning", "post_failed",
                        f"Gave up on \"{self._entry_label(e)}\" after {retries + 1} tries: "
                        f"it won't be posted.", feed_cfg)
                continue
            try:
                await self.bot.db.feeds.forget_unposted_entry(guild_id, guid)
            except Exception:
                self.log.warning("Couldn't forget the record of %s (feed '%s', guild %s), so it "
                                 "won't be posted", guid, name, guild_id, exc_info=True)
                continue
            self._post_retries[key] = (retries + 1, time.monotonic())
            self.log.info("Feed '%s' (guild %s): %s wasn't posted; offering it again at the next "
                          "poll (%d/%d)", name, guild_id, guid, retries + 1, POST_RETRIES)

    async def _post_via_bot_single(self, channel, embed, feed_cfg, name) -> Optional[discord.Message]:
        """Post single embed via bot with thread button. Raises if Discord
        refuses it, so _post_embeds records why (post_failed), as for CV2."""
        # discord.py 2 removed Embed.Empty; None means "not set".
        embed.set_author(name=name or "Feed", icon_url=feed_cfg.get("avatar_url") or None)

        view = discord.ui.View()
        view.add_item(discord.ui.Button(
            label="Start Thread",
            style=discord.ButtonStyle.primary,
            custom_id=f"thread_{name}_{hash(embed.url or embed.title or 'unknown')}"
        ))

        return await channel.send(embed=embed, view=view, allowed_mentions=NO_MENTIONS)
