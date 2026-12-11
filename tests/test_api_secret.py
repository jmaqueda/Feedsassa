"""The bot API answers only requests carrying BOT_API_SECRET: through the real
aiohttp app (middleware included) over HTTP, with a fake bot that records what
the handlers did, so a refused request is shown to change nothing.

Run: python tests/test_api_secret.py /path/to/Tausendsassa
"""
import asyncio
import logging
import os
import sys
import types
from pathlib import Path

REPO = Path(sys.argv[1]).resolve()
sys.path.insert(0, str(REPO))

from aiohttp.test_utils import TestClient, TestServer

from core import api_server, bot_servers

SECRET = "s3cret-" + "a" * 57
HEADER = api_server.SECRET_HEADER
ok_count = 0


def check(cond, msg):
    global ok_count
    if not cond:
        raise AssertionError(msg)
    ok_count += 1
    print("  ok -", msg)


class Records(logging.Handler):
    def __init__(self):
        super().__init__(logging.DEBUG)
        self.records = []

    def emit(self, record):
        self.records.append(record)

    def texts(self):
        return [r.getMessage() for r in self.records]


def fake_bot():
    """A bot whose every Discord-side effect is recorded in bot.did."""
    did = []
    perms = types.SimpleNamespace(administrator=True)
    channel = types.SimpleNamespace(id=5, name="feed-test", category=None, position=0)

    class Guild:
        id = 1
        owner_id = 900
        text_channels = [channel]

        def get_member(self, uid):
            did.append(("get_member", uid))
            return types.SimpleNamespace(guild_permissions=perms)

    class User:
        async def send(self, message):
            did.append(("dm", message))

    class Cog:
        def _feed_to_dict(self, feed):
            return {"id": feed.id}

        async def post_latest(self, guild_id, feed, actor=None, source=None):
            did.append(("post_latest", guild_id, feed["id"]))
            return {"ok": True, "message": "Posted.", "title": "t"}

    async def get_feed(fid):
        did.append(("get_feed", fid))
        return types.SimpleNamespace(id=fid, guild_id=1) if fid == 9 else None

    def get_guild(gid):
        did.append(("get_guild", gid))
        return Guild() if gid == 1 else None

    def get_user(uid):
        did.append(("get_user", uid))
        return User()

    async def fetch_user(uid):
        did.append(("fetch_user", uid))
        return User()

    cog = Cog()
    return types.SimpleNamespace(
        did=did, get_guild=get_guild, get_user=get_user, fetch_user=fetch_user,
        get_cog=lambda name: cog if name == "FeedCog" else None,
        db=types.SimpleNamespace(is_connected=False, feeds=types.SimpleNamespace(get_feed=get_feed)))


# Every route, with what it does when allowed. (method, path, JSON body)
ROUTES = [
    ("GET", "/api/bot/guild/1/channels", None),
    ("GET", "/api/bot/guild/1/admin/2", None),
    ("GET", "/api/bot/servers", None),
    ("POST", "/api/bot/dm", {"user_id": 2, "message": "hello", "feedback_id": 3}),
    ("POST", "/api/bot/guild/1/feeds/9/post-latest", {"actor_id": "2", "actor_name": "x"}),
]


async def request(client, method, path, body, headers):
    if method == "GET":
        resp = await client.get(path, headers=headers)
    else:
        resp = await client.post(path, json=body, headers=headers)
    try:
        data = await resp.json()
    except Exception:  # noqa: BLE001
        data = None
    return resp.status, data


async def main():
    records = Records()
    api_log = logging.getLogger("tausendsassa.api")
    api_log.addHandler(records)
    api_log.setLevel(logging.DEBUG)
    api_log.propagate = False

    listed = []

    def fake_server_list(bot):
        listed.append(bot)
        return [{"id": "1", "name": "g"}]

    bot_servers.server_list = fake_server_list  # handle_servers imports it at call time

    print("routes the API has (each is checked below)")
    bot = fake_bot()
    app = api_server.create_app(bot, secret=SECRET)
    registered = {(r.method, r.resource.canonical) for r in app.router.routes() if r.method != "HEAD"}
    check(len(registered) == len(ROUTES) == 5, "5 routes (HEAD comes with GET): %s" % sorted(registered))

    async with TestClient(TestServer(app)) as client:
        print("no header, or a wrong one: 401 before any handler runs")
        wrong_values = {
            "no header": None,
            "empty": "",
            "wrong": "nope",
            "a prefix of the secret": SECRET[:-1],
            "the secret plus more": SECRET + "x",
            "another case": SECRET.upper(),
        }
        for what, value in wrong_values.items():
            headers = {} if value is None else {HEADER: value}
            for method, path, body in ROUTES:
                records.records.clear()
                status, data = await request(client, method, path, body, headers)
                check(status == 401 and data == {"ok": False, "error": "unauthorized"},
                      "%s: %s %s -> 401 %s" % (what, method, path, data))
                check(bot.did == [] and listed == [],
                      "%s: %s %s changed nothing: %s" % (what, method, path, bot.did))
                logged = [r for r in records.records if r.levelno == logging.WARNING]
                check(len(logged) == 1 and method in logged[0].getMessage() and path in logged[0].getMessage(),
                      "%s: one warning with method and path: %s" % (what, records.texts()))
                if value:
                    check(all(value not in t and value not in repr(r.args)
                              for t, r in zip(records.texts(), records.records)),
                          "%s: the header's value isn't logged" % what)
            reason = records.texts()[-1]
            check(("no X-Bot-Api-Secret header" in reason) == (value is None)
                  and ("wrong X-Bot-Api-Secret" in reason) == (value is not None),
                  "%s: the warning says why: %s" % (what, reason))

        status, data = await request(client, "GET", "/api/bot/nothing-here", None, {})
        check(status == 401, "an unknown path without the secret is 401 too, so routes can't be probed")
        status, data = await request(client, "GET", "/api/bot/nothing-here", None, {HEADER: SECRET})
        check(status == 404, "with the secret it is the usual 404")

        records.records.clear()
        forged = "/api/bot/x%0A2026-12-11 19:00:00 INFO tausendsassa: forged line"
        status, data = await request(client, "GET", forged, None, {})
        logged = records.texts()
        check(status == 401 and len(logged) == 1 and "\n" not in logged[0] and "%0A" in logged[0],
              "a path with an encoded newline is logged as sent, so it can't add a fake line: %r" % logged)

        print("the right secret: every route works as before")
        for method, path, body in ROUTES:
            bot.did.clear()
            listed.clear()
            status, data = await request(client, method, path, body, {HEADER: SECRET})
            check(status == 200, "%s %s -> 200 %s" % (method, path, data))
        bot.did.clear()
        status, data = await request(client, "POST", "/api/bot/dm", ROUTES[3][2], {HEADER: SECRET})
        check(("dm", "hello") in bot.did, "the DM is sent: %s" % bot.did)
        bot.did.clear()
        status, data = await request(client, "POST", ROUTES[4][1], ROUTES[4][2], {HEADER: SECRET})
        check(("post_latest", 1, 9) in bot.did and data["ok"], "Post latest runs: %s" % bot.did)
        status, data = await request(client, "GET", "/api/bot/servers", None, {HEADER.lower(): SECRET})
        check(status == 200 and data == {"servers": [{"id": "1", "name": "g"}]},
              "header names are case-insensitive: %s" % data)
        api_server._guild_cache.clear()
        status, data = await request(client, "GET", "/api/bot/guild/1/channels", None, {HEADER: SECRET})
        check(status == 200 and data[0]["name"] == "feed-test", "channels: %s" % data)

    print("BOT_API_SECRET unset: every request is refused")
    bot = fake_bot()
    listed.clear()
    async with TestClient(TestServer(api_server.create_app(bot, secret=""))) as client:
        for headers in ({}, {HEADER: ""}, {HEADER: SECRET}):
            for method, path, body in ROUTES:
                records.records.clear()
                status, _ = await request(client, method, path, body, headers)
                check(status == 401 and bot.did == [] and listed == [],
                      "unset, %s: %s %s -> 401, nothing done" % (headers or "no header", method, path))
            check("BOT_API_SECRET isn't set" in records.texts()[-1], "the warning says it's unset")

    print("the setting")
    os.environ["BOT_API_SECRET"] = "  from-env \n"
    check(api_server.create_app(fake_bot())["api_secret"] == "from-env",
          "create_app reads BOT_API_SECRET (core.config), without surrounding blanks")
    os.environ.pop("BOT_API_SECRET")
    check(api_server.create_app(fake_bot())["api_secret"] == "", "unset -> empty")

    print("startup says so when it's unset")
    records.records.clear()
    runner = await api_server.start_api_server(fake_bot(), port=0)
    await runner.cleanup()
    errors = [t for r, t in zip(records.records, records.texts()) if r.levelno == logging.ERROR]
    check(len(errors) == 1 and "BOT_API_SECRET isn't set" in errors[0], "one error: %s" % errors)
    os.environ["BOT_API_SECRET"] = SECRET
    records.records.clear()
    runner = await api_server.start_api_server(fake_bot(), port=0)
    await runner.cleanup()
    check(not [r for r in records.records if r.levelno >= logging.WARNING], "set: no warning or error")
    os.environ.pop("BOT_API_SECRET")

    print("comparison")
    check(api_server.secret_matches(SECRET, SECRET), "the same value matches")
    check(not api_server.secret_matches("", "") and not api_server.secret_matches(None, ""),
          "an unset secret matches nothing, not even an empty header")
    check(not api_server.secret_matches("é" + SECRET, SECRET)
          and not api_server.secret_matches("\udcff" + SECRET[1:], SECRET),
          "non-ASCII and undecodable header bytes are unequal, not an error")

    print(f"\nALL PASSED ({ok_count} checks)")


asyncio.run(main())
