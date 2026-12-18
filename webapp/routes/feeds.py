"""A server's feeds: add, edit, enable/disable, delete and Post latest
(/guild/{id}/feeds...), and the feed URL check the forms use
(/api/validate/feed-url). How the bot reads a feed's settings, the template a
new feed gets and the feed limit are copies in webapp.feed_rules."""

from __future__ import annotations

import asyncio
import ipaddress
import json
import socket
from typing import Optional
from urllib.parse import urlsplit

import httpx
from fastapi import APIRouter, Request, HTTPException, Form
from fastapi.responses import RedirectResponse, JSONResponse

from core.colors import get_discord_embed_color
from webapp import common
from webapp.common import (
    _back_with_notice, _channel_labels, _checked_channel, _guild_channels, _log_event,
    _post_bot_api, _require_guild_access, _require_login, log,
)
from webapp.feed_rules import (
    DEFAULT_FEED_COLOR, LOCK_GUILD_ROW, MAX_FEEDS_PER_GUILD, _describe_feed_changes,
    _new_feed_template, _template_of, ended_feed_text, feed_limit_text,
)

router = APIRouter()


# ── Form input ───────────────────────────────────────────────────────────────

def _parse_color(value: Optional[str]) -> Optional[int]:
    """Same input as the /feeds Edit modal: a name (red, discordblue, ...),
    'R, G, B' or hex with or without '#'. None if blank or invalid."""
    return get_discord_embed_color(value) if value and value.strip() else None


def _bad_color_text(value: Optional[str]) -> str:
    return (f"Invalid colour “{(value or '').strip()[:50]}”: use a name like red or discordblue, "
            f"R, G, B like 214, 25, 33, or hex like D61921. Nothing was saved.")


def _parse_categories(value: Optional[str]) -> list[str]:
    """'Anime, Manga' -> ['Anime', 'Manga']; blank -> []."""
    return [c.strip() for c in (value or "").split(",") if c.strip()]


def _checkbox(form, field: str) -> Optional[bool]:
    """A checkbox sent with a hidden "0" before it: True if ticked (its "1" is
    also sent), False if not, None if the form has no such field."""
    return ("1" in form.getlist(field)) if field in form else None


def _feed_url_problem(feed_url: str) -> Optional[str]:
    """Why a feed URL can't be saved, or None. Only http(s) URLs with a host;
    the bot itself refuses addresses that aren't public (core.net_guard)."""
    try:
        parts = urlsplit(feed_url.strip())
    except ValueError:  # e.g. "https://[broken/feed"
        log.info("Feed URL refused: not a valid URL")
        return "The feed URL isn't valid. Nothing was saved."
    if parts.scheme not in ("http", "https") or not parts.hostname:
        log.info("Feed URL refused: %r isn't an http(s) URL", feed_url[:80])
        return "The feed URL must start with http:// or https://. Nothing was saved."
    return None


# ── Feed CRUD routes ──────────────────────────────────────────────────────────

@router.post("/guild/{guild_id}/feeds")
async def feed_create(
    request: Request,
    guild_id: int,
    name: str = Form(...),
    feed_url: str = Form(...),
    channel_id: str = Form(...),
    avatar_url: Optional[str] = Form(None),
    color: Optional[str] = Form(None),
    categories: Optional[str] = Form(None),
):
    user = await _require_guild_access(request, guild_id)
    feed_url = feed_url.strip()
    if problem := _feed_url_problem(feed_url):
        return _back_with_notice(request, guild_id, problem)
    if problem := ended_feed_text(feed_url):
        return _back_with_notice(request, guild_id, f"{problem} Nothing was saved.")
    # Videos and the adult filter: on unless the form says otherwise (a form
    # without them gets the default).
    form = await request.form()
    videos = _checkbox(form, "video_followups") is not False
    adult_filter = _checkbox(form, "adult_filter") is not False
    color_value = _parse_color(color) if (color or "").strip() else DEFAULT_FEED_COLOR
    if color_value is None:
        return _back_with_notice(request, guild_id, _bad_color_text(color))
    channels = await _guild_channels(guild_id)
    channel, problem = _checked_channel(channel_id, channels)
    if problem:
        return _back_with_notice(request, guild_id, problem)
    # Same template /feeds gives a new feed: a Components V2 card whose title
    # comes from the entry.
    template = _new_feed_template(name, feed_url, color_value)
    cats = _parse_categories(categories)
    if cats:
        template["categories"] = cats
    if not videos:
        template["video_followups"] = False
    if not adult_filter:
        template["adult_filter"] = False
    async with common.pool.acquire() as conn:
        async with conn.transaction():
            await conn.execute(LOCK_GUILD_ROW, guild_id)
            count = await conn.fetchval("SELECT count(*) FROM feeds WHERE guild_id = $1", guild_id)
            new_id = None if count >= MAX_FEEDS_PER_GUILD else await conn.fetchval(
                """INSERT INTO feeds
                   (guild_id, name, feed_url, channel_id, avatar_url,
                    color, embed_template, enabled, failure_count)
                   VALUES ($1,$2,$3,$4,$5,$6,$7::jsonb,true,0)
                   RETURNING id""",
                guild_id, name, feed_url, channel, avatar_url or None,
                color_value, json.dumps(template),
            )
    if new_id is None:
        return _back_with_notice(request, guild_id, f"{feed_limit_text(count)} Nothing was saved.")
    labels = _channel_labels(channels)
    extras = (([f"only categories: {', '.join(cats)}"] if cats else [])
              + ([] if videos else ["video follow-ups off"])
              + ([] if adult_filter else ["adult filter off"]))
    await _log_event(
        guild_id, "feed_added",
        f"Added the feed, posting to {labels.get(str(channel), f'channel {channel}')}: "
        f"{feed_url}" + (f" ({'; '.join(extras)})" if extras else ""),
        user, feed_id=new_id, feed_name=name)
    return RedirectResponse(f"/guild/{guild_id}", status_code=303)


@router.post("/guild/{guild_id}/feeds/{feed_id}/update")
async def feed_update(
    request: Request,
    guild_id: int,
    feed_id: int,
    name: str = Form(...),
    feed_url: str = Form(...),
    channel_id: str = Form(...),
    avatar_url: Optional[str] = Form(None),
    color: Optional[str] = Form(None),
):
    user = await _require_guild_access(request, guild_id)
    feed_url = feed_url.strip()
    if problem := _feed_url_problem(feed_url):
        return _back_with_notice(request, guild_id, problem)
    # In embed_template only the "categories" key changes here ("color",
    # "video_followups" and "adult_filter" below), so the rest of the template
    # (cv2 flag, legacy embed fields) stays as the bot left it. Read from the
    # raw form: FastAPI turns a blank optional field into None, but blank means
    # "clear the filter" here, while a form without the field (NULL param)
    # leaves it alone.
    form = await request.form()
    cats = _parse_categories(form["categories"]) if "categories" in form else None
    cats_json = None if cats is None else json.dumps(cats)
    # Checkboxes: a hidden "0" plus the box's "1" when ticked (an unticked box
    # sends nothing). A form without the field leaves the setting alone.
    videos = _checkbox(form, "video_followups")
    adult_filter = _checkbox(form, "adult_filter")
    # Colour: same input as the /feeds Edit modal; blank keeps the current one.
    color_value = _parse_color(color)
    if (color or "").strip() and color_value is None:
        return _back_with_notice(request, guild_id, _bad_color_text(color))
    async with common.pool.acquire() as conn:
        old = await conn.fetchrow(
            "SELECT name, feed_url, channel_id, avatar_url, color, embed_template, "
            "jsonb_typeof(embed_template) AS template_kind "
            "FROM feeds WHERE id=$1 AND guild_id=$2", feed_id, guild_id)
    if not old:
        raise HTTPException(status_code=404, detail="Feed not found")
    # Only for a new address: a feed that has one already can still be edited.
    if feed_url != old["feed_url"] and (problem := ended_feed_text(feed_url)):
        return _back_with_notice(request, guild_id, f"{problem} Nothing was saved.")
    channels = await _guild_channels(guild_id)
    if str(channel_id).strip() == str(old["channel_id"]):
        channel = old["channel_id"]   # unchanged: editable even if that channel is gone
    else:
        channel, problem = _checked_channel(channel_id, channels)
        if problem:
            return _back_with_notice(request, guild_id, problem)
    new = {"name": name, "feed_url": feed_url, "channel_id": channel,
           "avatar_url": avatar_url or None, "color": color_value, "categories": cats,
           "videos": videos, "adult_filter": adult_filter}
    async with common.pool.acquire() as conn:
        async with conn.transaction():
            if old["template_kind"] not in (None, "object"):
                # A template stored as a JSON scalar (null, or a string holding
                # the object) breaks the key updates below ("cannot delete
                # from scalar"): store it as the object the bot reads it as.
                await conn.execute(
                    "UPDATE feeds SET embed_template = $1::jsonb WHERE id=$2 AND guild_id=$3",
                    json.dumps(_template_of(dict(old))), feed_id, guild_id,
                )
            await conn.execute(
                """UPDATE feeds SET name=$1, feed_url=$2, channel_id=$3,
                   avatar_url=$4, color=COALESCE($5, color),
                   embed_template = CASE
                       WHEN $8::jsonb IS NULL THEN embed_template
                       WHEN $8::jsonb = '[]'::jsonb THEN embed_template - 'categories'
                       ELSE COALESCE(embed_template, '{}'::jsonb)
                            || jsonb_build_object('categories', $8::jsonb)
                   END
                   WHERE id=$6 AND guild_id=$7""",
                name, feed_url, channel, avatar_url or None,
                color_value,
                feed_id, guild_id, cats_json,
            )
            if color_value is not None:
                # Keep the template's colour in step: /feeds reads it as a
                # fallback and legacy (non-CV2) embeds use it.
                await conn.execute(
                    """UPDATE feeds SET embed_template = embed_template
                           || jsonb_build_object('color', $1::int)
                       WHERE id=$2 AND guild_id=$3 AND embed_template IS NOT NULL""",
                    color_value, feed_id, guild_id,
                )
            for key, on in (("video_followups", videos), ("adult_filter", adult_filter)):
                if on is None:
                    continue
                # These settings are template keys (absent = on), like the
                # category filter; the rest of the template stays as it is.
                await conn.execute(
                    """UPDATE feeds SET embed_template = CASE
                           WHEN $1::boolean THEN embed_template - $2::text
                           ELSE COALESCE(embed_template, '{}'::jsonb)
                                || jsonb_build_object($2::text, false)
                       END
                       WHERE id=$3 AND guild_id=$4""",
                    on, key, feed_id, guild_id,
                )
    changes = _describe_feed_changes(dict(old), new, _channel_labels(channels))
    if changes:
        await _log_event(guild_id, "feed_updated", "Changed " + "; ".join(changes) + ".",
                         user, feed_id=feed_id, feed_name=name)
    return RedirectResponse(f"/guild/{guild_id}", status_code=303)


@router.post("/guild/{guild_id}/feeds/{feed_id}/delete")
async def feed_delete(request: Request, guild_id: int, feed_id: int):
    user = await _require_guild_access(request, guild_id)
    async with common.pool.acquire() as conn:
        gone = await conn.fetchrow(
            "DELETE FROM feeds WHERE id=$1 AND guild_id=$2 RETURNING name, feed_url",
            feed_id, guild_id,
        )
    if gone:  # the row is gone, so the event keeps the name only
        await _log_event(guild_id, "feed_deleted", f"Deleted the feed ({gone['feed_url']}).",
                         user, feed_name=gone["name"])
    return RedirectResponse(f"/guild/{guild_id}", status_code=303)


@router.post("/guild/{guild_id}/feeds/{feed_id}/toggle")
async def feed_toggle(request: Request, guild_id: int, feed_id: int):
    user = await _require_guild_access(request, guild_id)
    async with common.pool.acquire() as conn:
        current = await conn.fetchrow(
            "SELECT name, enabled, channel_id FROM feeds WHERE id=$1 AND guild_id=$2", feed_id, guild_id)
    if current is None:
        return RedirectResponse(f"/guild/{guild_id}", status_code=303)
    if not current["enabled"]:
        # Enabling a feed whose channel is gone would only get it turned off
        # again at its next new entry. (Bot unreachable: we can't tell, allow it.)
        channels = await _guild_channels(guild_id)
        if channels is not None and str(current["channel_id"]) not in {ch["id"] for ch in channels}:
            return _back_with_notice(
                request, guild_id,
                f"{current['name']}: its channel was deleted, so it stays off. Open the feed, pick "
                f"another channel and save, then enable it.")
    async with common.pool.acquire() as conn:
        # `enabled = $3`: a double click toggles once, not back again.
        row = await conn.fetchrow(
            "UPDATE feeds SET enabled = NOT enabled WHERE id=$1 AND guild_id=$2 AND enabled = $3 "
            "RETURNING name, enabled",
            feed_id, guild_id, current["enabled"],
        )
    if row:
        await _log_event(
            guild_id, "feed_enabled" if row["enabled"] else "feed_disabled",
            "Enabled the feed." if row["enabled"] else
            "Disabled the feed: it doesn't post until it's enabled again.",
            user, feed_id=feed_id, feed_name=row["name"])
    return RedirectResponse(f"/guild/{guild_id}", status_code=303)


# Fetching a feed and its article page, then posting, can take a while; this
# stays under Cloudflare's 100-second limit for the whole request.
POST_LATEST_TIMEOUT = 90.0


@router.post("/guild/{guild_id}/feeds/{feed_id}/post-latest")
async def feed_post_latest(request: Request, guild_id: int, feed_id: int):
    """Ask the bot to post the feed's newest entry in its channel now, to see a
    changed feed without waiting for a new entry (FeedCog.post_latest)."""
    user = await _require_guild_access(request, guild_id)
    async with common.pool.acquire() as conn:
        row = await conn.fetchrow("SELECT name FROM feeds WHERE id=$1 AND guild_id=$2", feed_id, guild_id)
    if not row:
        return _back_with_notice(request, guild_id, "That feed doesn't exist any more.")
    name = row["name"]
    # The bot writes the Log entry, with this user, even if we stop waiting.
    who = {"actor_id": str(user.get("id") or ""), "actor_name": (user.get("username") or "")[:100]}
    result = await _post_bot_api(f"/api/bot/guild/{guild_id}/feeds/{feed_id}/post-latest", who,
                                 timeout=POST_LATEST_TIMEOUT)
    if result is None:
        return _back_with_notice(request, guild_id,
                                 f"{name}: the bot can't be reached, so nothing was posted. Try again in a minute.")
    if result.get("timeout"):
        return _back_with_notice(request, guild_id,
                                 f"{name}: the bot is still working on it (the feed or its article page is slow), "
                                 f"so it may still post the entry. Check the channel and the Log in a minute "
                                 f"before trying again.")
    if result.get("ok"):
        return _back_with_notice(request, guild_id, f"{name}: {result.get('message')}", kind="success")
    log.info("Post latest for feed %s of guild %s: %s", feed_id, guild_id,
             result.get("message") or result.get("error"))
    return _back_with_notice(request, guild_id,
                             f"{name}: {result.get('message') or result.get('error') or 'nothing was posted.'}")


# ── Feed URL validation ─────────────────────────────────────────────────────

async def _public_addresses(url: str) -> tuple[list[str], Optional[str]]:
    """(addresses to connect to, None) if the panel may fetch this URL, else
    ([], why not).

    The panel runs next to the bot API and the database, so it only fetches
    http(s) URLs whose host resolves to public addresses only: no loopback,
    private (Docker network included), link-local or reserved ranges. The
    caller connects to these addresses, not the host name: looking the name up
    again could get a different, internal answer (DNS rebinding).
    """
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        return [], "Only http:// and https:// URLs can be checked."
    try:
        port = parts.port or (443 if parts.scheme == "https" else 80)
        infos = await asyncio.get_running_loop().getaddrinfo(
            parts.hostname, port, type=socket.SOCK_STREAM)
    except (OSError, UnicodeError, ValueError):
        return [], "Host not found."
    addresses: list[str] = []
    for info in infos:
        try:
            address = ipaddress.ip_address(str(info[4][0]).split("%", 1)[0])
        except ValueError:
            return [], "That address can't be checked."
        if not address.is_global:
            return [], "That address is inside a private network, so it isn't checked."
        if str(address) not in addresses:
            addresses.append(str(address))
    if not addresses:
        return [], "Host not found."
    return addresses, None


def _url_check_error(exc: Exception) -> str:
    """What the panel shows when a feed URL check fails: the error's own text, or
    a plain sentence when it has none (some connection failures and timeouts
    carry no message, which left the panel showing an empty error)."""
    text = str(exc).strip()
    if text:
        return text[:200]
    if isinstance(exc, httpx.TimeoutException):
        return "The server didn't answer in time."
    if isinstance(exc, httpx.ConnectError):
        return "Couldn't connect to the server."
    return f"The check failed ({type(exc).__name__})."


@router.post("/api/validate/feed-url")
async def validate_feed_url(request: Request):
    """Check a feed URL for the add/edit forms: reachable, and looks like a feed.

    Logged-in users only, and never inside the server's own network
    (_public_addresses), connecting to an address that was checked. Redirects
    aren't followed, so a public URL can't bounce the request to an internal
    one; a redirect still counts as reachable.
    """
    _require_login(request)
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"valid": False, "error": "Invalid JSON"}, status_code=400)
    url = (body.get("url") or "").strip()
    if not url:
        return JSONResponse({"valid": False, "error": "URL required"}, status_code=400)
    if problem := ended_feed_text(url):
        return JSONResponse({"valid": False, "error": problem})
    try:
        host = urlsplit(url).hostname
    except ValueError:  # e.g. "https://[broken/feed"
        return JSONResponse({"valid": False, "error": "That isn't a valid URL."})
    addresses, problem = await _public_addresses(url)
    if problem:
        log.info("Feed URL check refused for %s: %s", host, problem)
        return JSONResponse({"valid": False, "error": problem})
    try:
        target = httpx.URL(url)
        async with httpx.AsyncClient(timeout=8.0, follow_redirects=False) as client:
            for i, address in enumerate(addresses[:3]):  # the next one if a connect fails
                try:
                    resp = await client.get(
                        target.copy_with(host=address),
                        headers={
                            "Host": target.netloc.decode("ascii"),
                            "User-Agent": "Tausendsassa/1.0 (Feed Validator)",
                            "Accept": "application/rss+xml, application/atom+xml, application/xml, text/xml, */*",
                        },
                        # TLS still checks the certificate against the host name.
                        extensions={"sni_hostname": target.raw_host.decode("ascii")}
                        if target.scheme == "https" else None,
                    )
                    break
                except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
                    log.debug("Feed URL check %s: connecting to %s failed: %r", host, address, exc)
                    if i == min(len(addresses), 3) - 1:
                        raise
        log.debug("Feed URL check %s (%s) -> %d %s", host, address, resp.status_code,
                  resp.headers.get("content-type", ""))
        content_type = resp.headers.get("content-type", "")
        is_xml = any(t in content_type for t in ("xml", "rss", "atom"))
        return JSONResponse({
            "valid": resp.status_code < 400,
            "status": resp.status_code,
            "content_type": content_type,
            "is_feed": is_xml or ".xml" in url or "/feed" in url or "/rss" in url,
        })
    except Exception as e:
        log.info("Feed URL check for %s failed: %r", host, e)
        return JSONResponse({"valid": False, "error": _url_check_error(e)})
