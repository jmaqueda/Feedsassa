"""SUPPORT_SERVER_URL: the invite to the bot's support server, shown as a
"Support server" button in /help and a link in the web panel's footer.

No dependencies, so the webapp image copies it too (Dockerfile.webapp).
"""
import os
import re
from typing import Optional

# https only, Discord's own invite hosts only, nothing after the code (no
# query, fragment or second path part), so the button can't point elsewhere.
_INVITE = re.compile(r"https://(?:discord\.gg|discord\.com/invite)/[A-Za-z0-9-]{2,64}/?")

WARNING = ("SUPPORT_SERVER_URL isn't an https Discord invite link "
           "(https://discord.gg/... or https://discord.com/invite/...)")


def checked_invite(value: Optional[str]) -> Optional[str]:
    """The invite link if it's a valid one (without a trailing slash), else
    None. Blank counts as unset."""
    value = (value or "").strip()
    if value and _INVITE.fullmatch(value):
        return value.rstrip("/")
    return None


def is_invalid(value: Optional[str]) -> bool:
    """Set to something that isn't a valid invite link (worth a warning)."""
    return bool((value or "").strip()) and checked_invite(value) is None


def from_env() -> Optional[str]:
    return checked_invite(os.getenv("SUPPORT_SERVER_URL"))
