"""The bot owner's /servers command and the bot API's server list, without
Discord: /servers is registered only in OWNER_GUILD_ID (never globally),
hidden there from members without Administrator, removed from a server it was
in before, and answers only BOT_OWNER_ID, privately. (The panel's owner-only
section is in test_panel_feeds.py.)

Run: python tests/test_owner.py /path/to/Tausendsassa
"""
import asyncio
import json
import os
import sys
import tempfile
import types
from datetime import datetime, timezone
from pathlib import Path

REPO = Path(sys.argv[1]).resolve()
sys.path.insert(0, str(REPO))
# bot.py opens logs/tausendsassa.log in the working directory on import.
os.chdir(tempfile.mkdtemp())
os.makedirs("logs")
os.environ["BOT_OWNER_ID"] = "42"

import discord  # noqa: E402

import bot  # noqa: E402
from cogs import owner  # noqa: E402
from core import api_server  # noqa: E402
from core.bot_servers import server_list, servers_text  # noqa: E402

OWNER_ID = 42
GID = 9001
ok_count = 0


def check(cond, msg):
    global ok_count
    if not cond:
        raise AssertionError(msg)
    ok_count += 1
    print("  ok -", msg)


def guild(gid, name, members, feeds=(), joined=None, unavailable=False, icon=None):
    me = types.SimpleNamespace(joined_at=joined)
    return types.SimpleNamespace(id=gid, name=name, member_count=members, me=me, unavailable=unavailable,
                                 icon=types.SimpleNamespace(key=icon) if icon else None), list(feeds)


def fake_bot(*guilds_and_feeds):
    guilds = [g for g, _ in guilds_and_feeds]
    cache = {g.id: feeds for g, feeds in guilds_and_feeds if feeds}
    cog = types.SimpleNamespace(_feeds_cache=cache)

    async def is_owner(user):
        return user.id == OWNER_ID

    return types.SimpleNamespace(guilds=guilds, get_cog=lambda name: cog if name == "FeedCog" else None,
                                 is_owner=is_owner, user=types.SimpleNamespace(name="Feedsassa"))


class Response:
    def __init__(self):
        self.sent = []

    async def send_message(self, content=None, view=None, **kw):
        self.sent.append((view, kw))


def interaction(user_id, client):
    return types.SimpleNamespace(user=types.SimpleNamespace(id=user_id), client=client, response=Response())


def texts(view):
    return " ".join(i.content for i in view.walk_children() if isinstance(i, discord.ui.TextDisplay))


async def main():
    print("registration: only in OWNER_GUILD_ID")
    for value, why in (("", "unset"), ("my-server", "not a number")):
        os.environ["OWNER_GUILD_ID"] = value
        b = bot.Tausendsassa()
        await owner.setup(b)
        check(not b.tree.get_commands() and not b.tree.get_commands(guild=discord.Object(id=GID)),
              f"OWNER_GUILD_ID {why}: /servers isn't registered anywhere")
    os.environ["OWNER_GUILD_ID"] = str(GID)
    b = bot.Tausendsassa()
    await owner.setup(b)
    check([c.name for c in b.tree.get_commands()] == [], "never a global command (other servers never see it)")
    here = b.tree.get_commands(guild=discord.Object(id=GID))
    check([c.name for c in here] == ["servers"], "registered in the owner's server")
    payload = here[0].to_dict(b.tree)
    check(payload["default_member_permissions"] == 0,
          "hidden there from members without Administrator: %r" % payload["default_member_permissions"])
    check(payload["integration_types"] == [0] and payload["contexts"] == [0],
          "server install and server channels only, like the other commands: %r %r"
          % (payload["integration_types"], payload["contexts"]))
    await owner.setup(b)
    check(len(b.tree.get_commands(guild=discord.Object(id=GID))) == 1, "loading it again doesn't fail or duplicate")
    check("cogs.owner" in bot.COGS, "the bot loads it")
    src = (REPO / "bot.py").read_text(encoding="utf-8")
    check("await sync_owner_command(self)" in src, "the bot syncs it at startup, after the global commands")

    print("/servers answers only the bot owner")
    joined = datetime(2026, 3, 4, 5, 6, tzinfo=timezone.utc)
    client = fake_bot(
        guild(1, "Small *club*", 12, [{"enabled": True}], joined),
        guild(2, "Big", 5000, [{"enabled": True}, {"enabled": False}, {"enabled": True}], joined, icon="abc"),
        guild(3, None, None, unavailable=True),
    )
    it = interaction(7, client)
    await owner.servers.callback(it)
    view, kw = it.response.sent[-1]
    check(kw.get("ephemeral") and "Only the bot's owner" in texts(view) and "Big" not in texts(view),
          "someone else (even an admin who can see it): refused privately, nothing listed")
    it = interaction(OWNER_ID, client)
    await owner.servers.callback(it)
    view, kw = it.response.sent[-1]
    text = texts(view)
    print("    " + text.replace("\n", "\n    "))
    check(kw.get("ephemeral"), "the owner's answer is private")
    check("Feedsassa is in 3 servers" in text and "5,012 members in all" in text and "4 feeds (3 on)" in text,
          "the count and totals")
    check(text.index("**Big**") < text.index("Small"), "biggest server first")
    check("**Big** · 5,000 members · 3 feeds (2 on) · added <t:" in text and "1 feed · added" in text,
          "each server's members, feeds and when the bot joined")
    check(r"Small \*club\*" in text, "server names can't add formatting")
    check("can't reach right now* (ID 3)" in text, "a server Discord can't reach is listed by ID")
    check(kw.get("allowed_mentions") is not None and not kw["allowed_mentions"].everyone,
          "a server name can't ping anyone")

    os.environ["BOT_OWNER_ID"] = ""
    it = interaction(OWNER_ID, client)
    await owner.servers.callback(it)
    check("Only the bot's owner" in texts(it.response.sent[-1][0]),
          "BOT_OWNER_ID unset: nobody, not even the Developer Portal's owner (discord.py's fallback)")
    os.environ["BOT_OWNER_ID"] = str(OWNER_ID)

    print("startup sync: only in OWNER_GUILD_ID, removed from the server it was in before")

    def http_error(cls, status, code):
        return cls(types.SimpleNamespace(status=status, reason="x"), {"code": code, "message": "x"})

    class Tree:
        def __init__(self, fail=None):
            self.cleared, self.synced, self.fail = [], [], fail or {}

        def clear_commands(self, *, guild):
            self.cleared.append(guild.id)

        async def sync(self, *, guild=None):
            if guild is None:
                raise AssertionError("never a global sync from here")
            if guild.id in self.fail:
                raise self.fail[guild.id]
            self.synced.append(guild.id)

    async def start(owner_guild, fail=None):
        os.environ["OWNER_GUILD_ID"] = str(owner_guild or "")
        tree = Tree(fail)
        await owner.sync_owner_command(types.SimpleNamespace(tree=tree))
        return tree, json.load(open(owner.REGISTERED_FILE, encoding="utf-8"))["guilds"]

    tree, saved = await start(GID)
    check(tree.synced == [GID] and not tree.cleared and saved == [str(GID)], "first start: synced there, remembered")
    tree, saved = await start(GID)
    check(tree.synced == [GID] and not tree.cleared, "same server again: nothing removed")
    tree, saved = await start(777)
    check(tree.cleared == [GID] and tree.synced == [GID, 777] and saved == ["777"],
          "OWNER_GUILD_ID changed: removed from the old server (synced empty), added to the new one")
    tree, saved = await start(None)
    check(tree.cleared == [777] and tree.synced == [777] and saved == [],
          "OWNER_GUILD_ID cleared: removed from the old server, nothing registered")
    await start(GID)
    tree, saved = await start(777, fail={GID: http_error(discord.HTTPException, 500, 0)})
    check(set(saved) == {str(GID), "777"} and tree.synced == [777],
          "removal failed (Discord error): remembered, retried at the next start")
    tree, saved = await start(777, fail={GID: http_error(discord.Forbidden, 403, 50001)})
    check(saved == ["777"], "the bot isn't in the old server any more: nothing to remove, forgotten")
    tree, saved = await start(GID, fail={GID: http_error(discord.Forbidden, 403, 50001)})
    check(saved == [] and tree.cleared == [777],
          "the new server refuses (the bot isn't in it): not remembered, the old one still removed")
    with open(owner.REGISTERED_FILE, "w", encoding="utf-8") as fh:
        fh.write("not json")
    tree, saved = await start(GID)
    check(tree.synced == [GID] and saved == [str(GID)], "an unreadable file: a warning, then a fresh start")

    print("a long list fits in one message")
    many = fake_bot(*[guild(i, "Server number %d with a long name" % i, 1000 - i) for i in range(400)])
    text = servers_text(server_list(many), "Feedsassa")
    check(len(text) <= 4000 and "is in 400 servers" in text and "more" in text.splitlines()[-1],
          "%d characters, ends with '%s'" % (len(text), text.splitlines()[-1]))

    print("bot API: GET /api/bot/servers for the panel")
    check(any(getattr(r, "canonical", None) == "/api/bot/servers"
              for r in api_server.create_app(client).router.resources()), "the route exists")
    resp = await api_server.handle_servers(types.SimpleNamespace(app={"bot": client}))
    servers = json.loads(resp.text)["servers"]
    check([s["name"] for s in servers] == ["Big", "Small *club*", None], "every server, biggest first")
    big = servers[0]
    check(big == {"id": "2", "name": "Big", "icon": "abc", "members": 5000, "joined_at": joined.isoformat(),
                  "unavailable": False, "feeds": 3, "feeds_on": 2}, "what the panel gets: %r" % big)
    check(servers[2]["unavailable"] is True and servers[2]["feeds"] == 0, "an unreachable server")
    check(server_list(types.SimpleNamespace(guilds=[guild(5, "x", 1)[0]], get_cog=lambda n: None))[0]["feeds"] == 0,
          "without the feed cog: 0 feeds, no error")

    print(f"\nALL PASSED ({ok_count} checks)")


asyncio.run(main())
