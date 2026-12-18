"""Login with Discord (OAuth2) and logout: /, /login, /auth/discord,
/auth/callback, /logout."""

from __future__ import annotations

import secrets
from typing import Optional

import httpx
from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from webapp import common
from webapp.common import (
    DISCORD_CLIENT_ID, DISCORD_CLIENT_SECRET, WEBAPP_BASE_URL, log, templates,
)

router = APIRouter()

DISCORD_API = "https://discord.com/api/v10"
REDIRECT_URI = f"{WEBAPP_BASE_URL}/auth/callback"
OAUTH_SCOPES = "identify guilds"

ADMINISTRATOR_PERMISSION = 0x8


async def get_bot_guild_ids() -> set[int]:
    """Return all guild IDs the bot is present in (from DB)."""
    async with common.pool.acquire() as conn:
        rows = await conn.fetch("SELECT id FROM guilds")
        return {int(r["id"]) for r in rows}


def has_admin_permission(permissions: int) -> bool:
    return bool(permissions & ADMINISTRATOR_PERMISSION)


@router.get("/", response_class=HTMLResponse)
async def index(request: Request):
    if request.session.get("user"):
        return RedirectResponse("/guilds")
    return RedirectResponse("/login")


@router.get("/login", response_class=HTMLResponse)
async def login_page(request: Request):
    if request.session.get("user"):
        return RedirectResponse("/guilds")
    error = request.query_params.get("error")
    return templates.TemplateResponse(request, "login.html", {"error": error})


@router.get("/auth/discord")
async def auth_discord(request: Request):
    """Redirect user to Discord OAuth2 authorization page."""
    state = secrets.token_urlsafe(16)
    request.session["oauth_state"] = state
    url = (
        "https://discord.com/api/oauth2/authorize"
        f"?client_id={DISCORD_CLIENT_ID}"
        f"&redirect_uri={REDIRECT_URI}"
        f"&response_type=code"
        f"&scope={OAUTH_SCOPES.replace(' ', '%20')}"
        f"&state={state}"
    )
    return RedirectResponse(url)


@router.get("/auth/callback")
async def auth_callback(
    request: Request,
    code: Optional[str] = None,
    state: Optional[str] = None,
    error: Optional[str] = None,
):
    """Handle Discord OAuth2 callback, establish session."""
    if error:
        log.info("Login cancelled at Discord: %s", error[:100])
        return RedirectResponse("/login?error=access_denied")
    if not code:
        log.info("Login callback without a code")
        return RedirectResponse("/login?error=no_code")

    expected_state = request.session.pop("oauth_state", None)
    if not state or state != expected_state:
        log.warning("Login refused: the OAuth state doesn't match (an old or reused login "
                    "link, or the session cookie was lost on the way back)")
        return RedirectResponse("/login?error=invalid_state")

    async with httpx.AsyncClient() as client:
        # 1. Exchange authorization code for access token
        token_resp = await client.post(
            f"{DISCORD_API}/oauth2/token",
            data={
                "client_id": DISCORD_CLIENT_ID,
                "client_secret": DISCORD_CLIENT_SECRET,
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": REDIRECT_URI,
            },
        )
        if token_resp.status_code != 200:
            # Discord's error body names the problem (e.g. invalid_client,
            # invalid_grant); it never contains the secret or the code.
            log.warning("Login failed: token exchange -> %d %s. Check DISCORD_CLIENT_ID, "
                        "DISCORD_CLIENT_SECRET and that %s is a redirect URI of the app.",
                        token_resp.status_code, token_resp.text[:200], REDIRECT_URI)
            return RedirectResponse("/login?error=token_exchange_failed")

        access_token = token_resp.json()["access_token"]
        headers = {"Authorization": f"Bearer {access_token}"}

        # 2. Fetch user identity
        user_resp = await client.get(f"{DISCORD_API}/users/@me", headers=headers)
        if user_resp.status_code != 200:
            log.warning("Login failed: Discord user lookup -> %d", user_resp.status_code)
            return RedirectResponse("/login?error=user_fetch_failed")
        user_data = user_resp.json()

        # 3. Fetch user's guild list
        guilds_resp = await client.get(f"{DISCORD_API}/users/@me/guilds", headers=headers)
        if guilds_resp.status_code != 200:
            log.warning("Login failed: Discord server list -> %d", guilds_resp.status_code)
            return RedirectResponse("/login?error=guilds_fetch_failed")
        guilds_data = guilds_resp.json()

    user_id = int(user_data["id"])
    is_owner = user_id == common.BOT_OWNER_ID

    # Filter to guilds where user is admin AND bot is present
    bot_guild_ids = await get_bot_guild_ids()
    admin_guilds = []
    for g in guilds_data:
        gid = int(g["id"])
        perms = int(g.get("permissions", 0))
        if (is_owner or has_admin_permission(perms)) and gid in bot_guild_ids:
            admin_guilds.append({
                "id": g["id"],
                "name": g["name"],
                "icon": g.get("icon"),
            })

    log.debug("Login: user %s is in %d servers, the bot in %d", user_id, len(guilds_data), len(bot_guild_ids))
    if not admin_guilds and not is_owner:
        log.info("Login refused: user %s isn't an admin of any server the bot is in", user_id)
        return RedirectResponse("/login?error=no_admin_guilds")
    log.info("Login: user %s, %d server(s)%s", user_id, len(admin_guilds), " (bot owner)" if is_owner else "")

    request.session["user"] = {
        "id": str(user_data["id"]),
        "username": user_data["username"],
        "avatar": user_data.get("avatar"),
        "is_owner": is_owner,
        "guilds": admin_guilds,
    }
    return RedirectResponse("/guilds")


@router.get("/logout")
async def logout(request: Request):
    request.session.clear()
    return RedirectResponse("/login")
