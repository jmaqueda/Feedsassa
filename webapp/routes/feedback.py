"""Feedback management on a server's page: status and note, a reply to the
sender by DM, and the images users send in their DM answers
(/guild/{id}/feedback...)."""

from __future__ import annotations

from typing import Optional

from fastapi import APIRouter, Request, HTTPException, Form
from fastapi.responses import RedirectResponse, Response

from webapp import common
from webapp.common import (
    FEEDBACK_STATUSES, _back_with_notice, _log_event, _post_bot_api, _require_guild_access,
    _safe_image_type, log,
)

router = APIRouter()


@router.post("/guild/{guild_id}/feedback/{feedback_id}/status")
async def feedback_status_update(
    request: Request,
    guild_id: int,
    feedback_id: int,
    status: str = Form(...),
    admin_note: Optional[str] = Form(None),
):
    user = await _require_guild_access(request, guild_id)
    if status not in FEEDBACK_STATUSES:
        log.info("Feedback #%s of guild %s: status %r refused", feedback_id, guild_id, status[:40])
        return _back_with_notice(request, guild_id, "Unknown feedback status. Nothing was saved.",
                                 anchor="#feedback")
    async with common.pool.acquire() as conn:
        old = await conn.fetchrow(
            "SELECT status, admin_note FROM feedback WHERE id=$1 AND guild_id=$2",
            feedback_id, guild_id,
        )
        await conn.execute(
            "UPDATE feedback SET status=$1, admin_note=$2, read=true WHERE id=$3 AND guild_id=$4",
            status, admin_note or None, feedback_id, guild_id,
        )
        await _mark_thread_read(conn, guild_id, feedback_id)
    if old:
        changes = []
        if old["status"] != status:
            changes.append(f"status {old['status'].replace('_', ' ')} → {status.replace('_', ' ')}")
        if (old["admin_note"] or None) != (admin_note or None):
            changes.append("note removed" if not admin_note else "note updated")
        if changes:
            await _log_event(guild_id, "feedback_updated",
                             f"Feedback #{feedback_id}: " + "; ".join(changes) + ".", user)
    return RedirectResponse(f"/guild/{guild_id}", status_code=303)


@router.post("/guild/{guild_id}/feedback/{feedback_id}/dm")
async def feedback_dm_reply(
    request: Request,
    guild_id: int,
    feedback_id: int,
    message: str = Form(...),
):
    """Reply to a feedback sender via a bot DM."""
    user = await _require_guild_access(request, guild_id)
    async with common.pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT user_id, is_anonymous FROM feedback WHERE id=$1 AND guild_id=$2",
            feedback_id, guild_id,
        )
        if not row:
            raise HTTPException(status_code=404, detail="Feedback not found")
        if row["is_anonymous"] or not row["user_id"]:
            return _back_with_notice(request, guild_id, "Anonymous feedback cannot be replied to by DM.",
                                     anchor="#feedback")

    text = message.strip()
    if not text:
        return _back_with_notice(request, guild_id, "Reply message must not be empty.", anchor="#feedback")

    result = await _post_bot_api("/api/bot/dm", {"user_id": row["user_id"], "message": text, "feedback_id": feedback_id})
    if result is None:
        return _back_with_notice(request, guild_id, "Bot API unreachable — DM not sent.", anchor="#feedback")

    if result.get("ok"):
        async with common.pool.acquire() as conn:
            await conn.execute(
                "UPDATE feedback SET read=true WHERE id=$1 AND guild_id=$2",
                feedback_id, guild_id,
            )
            await _mark_thread_read(conn, guild_id, feedback_id)
        # Who replied, not what: the text stays in the feedback thread.
        await _log_event(guild_id, "feedback_replied",
                         f"Replied by DM to feedback #{feedback_id}.", user)
        return _back_with_notice(request, guild_id, "DM sent to the feedback sender.",
                                 kind="success", anchor="#feedback")
    error = result.get("error", "unknown error")
    log.warning("DM reply to feedback #%s of guild %s failed: %s", feedback_id, guild_id, error)
    return _back_with_notice(request, guild_id, f"DM failed: {error}", anchor="#feedback")


async def _mark_thread_read(conn, guild_id: int, feedback_id: int) -> None:
    """An admin acted on this feedback: its user's DM answers count as read."""
    await conn.execute(
        "UPDATE feedback_messages SET read=true "
        "WHERE feedback_id=$1 AND guild_id=$2 AND direction='in' AND NOT read",
        feedback_id, guild_id,
    )


@router.get("/guild/{guild_id}/feedback/messages/{message_id}/image")
async def feedback_message_image(request: Request, guild_id: int, message_id: int):
    """An image from a user's DM answer, for the feedback thread."""
    await _require_guild_access(request, guild_id)
    async with common.pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT image, image_mime FROM feedback_messages "
            "WHERE id=$1 AND guild_id=$2 AND image IS NOT NULL",
            message_id, guild_id,
        )
    mime = _safe_image_type(row["image_mime"]) if row else None
    if mime is None:
        log.debug("Feedback image %s of guild %s not served: %s", message_id, guild_id,
                  "no such image in this server" if row is None else f"type {row['image_mime']!r}")
        raise HTTPException(status_code=404, detail="Image not found")
    return Response(bytes(row["image"]), media_type=mime, headers={
        "X-Content-Type-Options": "nosniff",
        "Content-Security-Policy": "default-src 'none'; sandbox",
        "Cache-Control": "private, max-age=3600",
    })
