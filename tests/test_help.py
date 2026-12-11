"""/help's link buttons and SUPPORT_SERVER_URL.

The "Support server" button shows only when SUPPORT_SERVER_URL is an https
Discord invite (discord.gg/<code> or discord.com/invite/<code>); anything else
is ignored with one warning per value. Buttons go in rows of at most 5.

Run: python tests/test_help.py /path/to/Tausendsassa
"""
import asyncio
import logging
import os
import sys
from pathlib import Path

REPO = Path(sys.argv[1]).resolve()
sys.path.insert(0, str(REPO))
os.environ.setdefault("DISCORD_TOKEN", "dummy.dummy.dummy")
for key in ("SUPPORT_SERVER_URL", "WEBAPP_URL"):
    os.environ.pop(key, None)

import discord  # noqa: E402

from cogs import help as help_cog  # noqa: E402
from core import support_link  # noqa: E402
from core.config import config  # noqa: E402

ok_count = 0


def check(cond, msg):
    global ok_count
    if not cond:
        raise AssertionError(msg)
    ok_count += 1
    print("  ok -", msg)


class Records(logging.Handler):
    def __init__(self):
        super().__init__()
        self.messages = []

    def emit(self, record):
        self.messages.append(record.getMessage())


warnings = Records()
logging.getLogger("tausendsassa.config").addHandler(warnings)


def rows(view):
    """The view's action rows, each as a list of (label, url, emoji) tuples."""
    container = view.children[0]
    return [[(b.label, b.url, str(b.emoji) if b.emoji else None) for b in item.children]
            for item in container.children if isinstance(item, discord.ui.ActionRow)]


def labels(view):
    return [label for row in rows(view) for (label, _url, _emoji) in row]


def support_button(view):
    found = [b for row in rows(view) for b in row if b[0] == "Support server"]
    return found[0] if found else None


async def main():
    print("the invite check")
    good = {
        "https://discord.gg/abcDEF12": "https://discord.gg/abcDEF12",
        "https://discord.com/invite/abc-def": "https://discord.com/invite/abc-def",
        "https://discord.gg/abc123/": "https://discord.gg/abc123",
        "  https://discord.gg/abc123\n": "https://discord.gg/abc123",
    }
    for value, expected in good.items():
        check(support_link.checked_invite(value) == expected, "accepted: %r" % value)
        check(not support_link.is_invalid(value), "no warning for %r" % value)
    bad = [
        "http://discord.gg/abc123",                 # not https
        "discord.gg/abc123",                        # no scheme
        "https://discord.gg",                       # no code
        "https://discord.gg/",
        "https://discord.com/abc123",               # not /invite/
        "https://discordapp.com/invite/abc123",     # another host
        "https://www.discord.gg/abc123",
        "https://discord.gg.evil.example/abc123",
        "https://evil.example/discord.gg/abc123",
        "https://discord.gg@evil.example/abc123",
        "https://discord.gg/abc123?event=1",        # anything after the code
        "https://discord.gg/abc123#x",
        "https://discord.gg/abc123/more",
        "https://discord.gg/ab c",
        "javascript:alert(1)",
    ]
    for value in bad:
        check(support_link.checked_invite(value) is None and support_link.is_invalid(value),
              "refused: %r" % value)
    for value in (None, "", "   "):
        check(support_link.checked_invite(value) is None and not support_link.is_invalid(value),
              "unset: %r" % value)

    print("unset: no Support server button, no warning")
    view = help_cog.build_help_view("body")
    check(labels(view) == ["GitHub", "Feedback"], "buttons: %s" % labels(view))
    check(config.support_server_url is None, "the setting is None")
    check(warnings.messages == [], "no warning")

    print("set: the button links the invite")
    os.environ["SUPPORT_SERVER_URL"] = "https://discord.gg/feedsassa"
    view = help_cog.build_help_view("body")
    check(labels(view) == ["GitHub", "Support server", "Feedback"], "buttons: %s" % labels(view))
    check(support_button(view) == ("Support server", "https://discord.gg/feedsassa", "🛟"),
          "label, invite and emoji: %s" % (support_button(view),))
    payload = view.to_components()
    check("https://discord.gg/feedsassa" in str(payload), "the invite is in the message Discord gets")
    os.environ["SUPPORT_SERVER_URL"] = "https://discord.com/invite/feedsassa/"
    check(support_button(help_cog.build_help_view("body"))[1] == "https://discord.com/invite/feedsassa",
          "discord.com/invite works too, without its trailing slash")
    check(warnings.messages == [], "no warning")

    print("with the panel link too: GitHub, Webapp, Support server, Feedback in one row")
    os.environ["WEBAPP_URL"] = "https://panel.example.com/"
    view = help_cog.build_help_view("body")
    check(rows(view) and len(rows(view)) == 1, "one row")
    check(labels(view) == ["GitHub", "Webapp", "Support server", "Feedback"], "buttons: %s" % labels(view))
    check(all(len(row) <= 5 for row in rows(view)), "at most 5 in a row")

    print("more buttons than a row holds start a new row")
    real_limit = help_cog.ROW_LIMIT
    help_cog.ROW_LIMIT = 3
    try:
        view = help_cog.build_help_view("body")
        check([len(row) for row in rows(view)] == [3, 1], "rows of 3 and 1: %s" % rows(view))
        check(labels(view) == ["GitHub", "Webapp", "Support server", "Feedback"], "order kept")
    finally:
        help_cog.ROW_LIMIT = real_limit
    os.environ.pop("WEBAPP_URL")

    print("invalid: no button, one warning per value")
    os.environ["SUPPORT_SERVER_URL"] = "https://example.com/support"
    view = help_cog.build_help_view("body")
    check(labels(view) == ["GitHub", "Feedback"], "buttons: %s" % labels(view))
    check(len(warnings.messages) == 1 and "SUPPORT_SERVER_URL" in warnings.messages[0]
          and "no Support server button" in warnings.messages[0], "warned: %s" % warnings.messages)
    check("example.com" not in warnings.messages[0], "the warning doesn't repeat the value")
    help_cog.build_help_view("body")
    check(len(warnings.messages) == 1, "not again for the same value")
    os.environ["SUPPORT_SERVER_URL"] = "http://discord.gg/feedsassa"
    view = help_cog.build_help_view("body")
    check(support_button(view) is None and len(warnings.messages) == 2,
          "a new invalid value (plain http) warns again and shows no button")

    print("/help itself sends the card with the button")
    os.environ["SUPPORT_SERVER_URL"] = "https://discord.gg/feedsassa"
    sent = {}

    class Response:
        async def send_message(self, *args, **kwargs):
            sent.update(kwargs)

    class Interaction:
        response = Response()

    cwd = os.getcwd()
    os.chdir(REPO)   # the cog reads resources/commands.md from the working directory
    try:
        cog = help_cog.HelpCog(bot=None)
        await cog.help_command.callback(cog, Interaction())
    finally:
        os.chdir(cwd)
    check(sent.get("ephemeral") is True, "ephemeral")
    check(isinstance(sent.get("view"), discord.ui.LayoutView), "a Components V2 card")
    check(support_button(sent["view"]) == ("Support server", "https://discord.gg/feedsassa", "🛟"),
          "with the Support server button")
    os.environ.pop("SUPPORT_SERVER_URL")

    print("startup log line")
    lines = Records()
    logging.getLogger("tausendsassa.config").addHandler(lines)
    logging.getLogger("tausendsassa.config").setLevel(logging.INFO)
    config.log_configuration()
    check(any(m.endswith("Support server (/help): not set") for m in lines.messages), "unset")
    os.environ["SUPPORT_SERVER_URL"] = "https://discord.gg/feedsassa"
    lines.messages.clear()
    config.log_configuration()
    check(any(m.endswith("Support server (/help): https://discord.gg/feedsassa") for m in lines.messages),
          "set")
    os.environ.pop("SUPPORT_SERVER_URL")


asyncio.run(main())
print(f"\nALL PASSED ({ok_count} checks)")
