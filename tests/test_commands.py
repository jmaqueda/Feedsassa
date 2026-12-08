"""Slash commands are registered for servers only: not through Discord's User
Install (adding the bot to your account) and not in DMs. Builds each command's
registration payload the way the bot's tree.sync() does, without Discord.

Run: python tests/test_commands.py /path/to/Tausendsassa
"""
import os
import sys
import tempfile
from pathlib import Path

REPO = Path(sys.argv[1]).resolve()
sys.path.insert(0, str(REPO))
# bot.py opens logs/tausendsassa.log in the working directory on import.
os.chdir(tempfile.mkdtemp())
os.makedirs("logs")

import bot  # noqa: E402
from cogs.feedback import FeedbackCog  # noqa: E402
from cogs.feeds import FeedCog  # noqa: E402
from cogs.help import HelpCog  # noqa: E402

ok_count = 0


def check(cond, msg):
    global ok_count
    if not cond:
        raise AssertionError(msg)
    ok_count += 1
    print("  ok -", msg)


GUILD_INSTALL = 0   # Discord's integration type for a server install
GUILD_CONTEXT = 0   # Discord's interaction context for a server channel

print("slash commands: servers only")
tree = bot.Tausendsassa().tree
payloads = {cmd.name: cmd.to_dict(tree)
            for cog in (FeedCog, HelpCog, FeedbackCog)
            for cmd in cog.__cog_app_commands__}
check(sorted(payloads) == ["feedback", "feeds", "help"], "all three commands found: %s" % sorted(payloads))
for name, p in sorted(payloads.items()):
    check(p["integration_types"] == [GUILD_INSTALL],
          "/%s: server install only, not User Install: %s" % (name, p["integration_types"]))
    check(p["contexts"] == [GUILD_CONTEXT], "/%s: usable in servers only, not DMs: %s" % (name, p["contexts"]))
check(payloads["feeds"]["default_member_permissions"] == 8, "/feeds still needs Administrator")

print(f"\nALL PASSED ({ok_count} checks)")
