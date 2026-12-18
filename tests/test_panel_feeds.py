"""The web panel's feed routes against a real Postgres: the dashboard, saving
and creating feeds (category filter, colour, Videos checkbox), the Log entries
they write, fields that can't be set from the panel (crosspost, webhook URL,
bot name), the bot owner's list of the servers the bot is in, the
feeds-per-server limit (also the bot's FeedRepository.create_feed, at the
same moment as the panel), and logging in: the OAuth state, the session
cookie's flags, refused cookies, and every changing route refused without a
login or for another server's admin.

It needs the webapp image (FastAPI) and a Postgres server it may create a
database on. It creates its own throwaway database, loads db/schema.sql into
it and drops it at the end; no other database is touched. The bot API is faked
in-process. Without those (e.g. in the bot image the other tests run in) it
prints SKIPPED and exits 0.

  docker run -d --name panel-test-db -e POSTGRES_PASSWORD=test postgres:16-alpine
  docker run --rm --network container:panel-test-db -v "$PWD:/src:ro" -w /src \\
    -e PYTHONPATH=/src -e PANEL_TEST_DB_HOST=127.0.0.1 -e PANEL_TEST_DB_USER=postgres \\
    -e PANEL_TEST_DB_PASSWORD=test tausendsassa-webapp python tests/test_panel_feeds.py /src
  docker rm -f panel-test-db

Run: python tests/test_panel_feeds.py /path/to/Tausendsassa
"""
import asyncio
import base64
import html as htmllib
import json
import logging
import os
import re
import secrets
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

REPO = Path(sys.argv[1]).resolve()
sys.path.insert(0, str(REPO))

try:
    import asyncpg
    import fastapi  # noqa: F401  (the webapp image only)
    from itsdangerous import TimestampSigner
    from starlette.testclient import TestClient
except ImportError as exc:
    print(f"SKIPPED: needs the webapp image ({exc.name} is missing)")
    sys.exit(0)

if not os.environ.get("PANEL_TEST_DB_HOST"):
    print("SKIPPED: set PANEL_TEST_DB_HOST/_USER/_PASSWORD to a Postgres server "
          "it may create a throwaway database on (see the docstring)")
    sys.exit(0)

GID = 111
ok_count = 0


def check(cond, msg):
    global ok_count
    if not cond:
        raise AssertionError(msg)
    ok_count += 1
    print("  ok -", msg)


# ── Fake bot API: channels 5 and 6, user 1 is an admin ──────────────────────
CHANNELS = [{"id": "5", "name": "anime-news", "category": "Feeds", "position": 0},
            {"id": "6", "name": "manga-news", "category": "Feeds", "position": 1}]


# What the bot answers to "post latest" (after `delay` seconds), and the paths
# and JSON bodies it was called with.
POST_LATEST = {"reply": {}, "calls": [], "bodies": [], "delay": 0}

# The servers the bot is in (for the bot owner's section), and each time the
# panel asked for them.
SERVERS = [
    {"id": "900", "name": "Alpha & Co", "icon": None, "members": 1200,
     "joined_at": "2026-01-02T03:04:05+00:00", "unavailable": False, "feeds": 3, "feeds_on": 2},
    {"id": "901", "name": "<b>Beta</b>", "icon": "abc", "members": 1050, "joined_at": None,
     "unavailable": False, "feeds": 0, "feeds_on": 0},
    {"id": "902", "name": None, "icon": None, "members": None, "joined_at": None,
     "unavailable": True, "feeds": 0, "feeds_on": 0},
]
SERVER_CALLS = []

# Like the bot, the fake answers only requests carrying BOT_API_SECRET; the
# others get 401 and are listed in AUTH["refused"].
BOT_SECRET = "panel-test-bot-api-secret"
os.environ["BOT_API_SECRET"] = BOT_SECRET
AUTH = {"ok": 0, "refused": []}


class FakeBotApi(BaseHTTPRequestHandler):
    def _send(self, body, status=200):
        data = json.dumps(body).encode()
        try:
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(data)
        except OSError:  # the panel stopped waiting (timeout test)
            pass

    def _authorized(self):
        if self.headers.get("X-Bot-Api-Secret") == BOT_SECRET:
            AUTH["ok"] += 1
            return True
        AUTH["refused"].append(f"{self.command} {self.path}")
        self._send({"ok": False, "error": "unauthorized"}, status=401)
        return False

    def do_GET(self):
        if not self._authorized():
            return
        admin = re.search(r"/admin/(\d+)$", self.path)
        if admin:
            self._send({"admin": admin.group(1) == "1"})
        elif self.path.endswith("/channels"):
            self._send(CHANNELS)
        elif self.path == "/api/bot/servers":
            SERVER_CALLS.append(self.path)
            self._send({"servers": SERVERS})
        else:
            self._send({})

    def do_POST(self):
        raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        if not self._authorized():
            return
        if self.path.endswith("/post-latest"):
            POST_LATEST["calls"].append(self.path)
            POST_LATEST["bodies"].append(json.loads(raw or b"null"))
            time.sleep(POST_LATEST["delay"])
            self._send(POST_LATEST["reply"])
            return
        self._send({"ok": True} if self.path.endswith("/dm") else {})

    def log_message(self, *args):
        pass


api = ThreadingHTTPServer(("127.0.0.1", 0), FakeBotApi)
threading.Thread(target=api.serve_forever, daemon=True).start()

# ── Throwaway database ──────────────────────────────────────────────────────
SERVER = dict(host=os.environ["PANEL_TEST_DB_HOST"], port=int(os.environ.get("PANEL_TEST_DB_PORT", "5432")),
              user=os.environ.get("PANEL_TEST_DB_USER", "postgres"),
              password=os.environ.get("PANEL_TEST_DB_PASSWORD", ""))
DB_NAME = f"feedsassa_panel_test_{secrets.token_hex(4)}"


async def admin_sql(sql):
    conn = await asyncpg.connect(database=os.environ.get("PANEL_TEST_DB_ADMIN_DB", "postgres"), **SERVER)
    try:
        await conn.execute(sql)
    finally:
        await conn.close()


async def db(query, *args, fetch=False):
    conn = await asyncpg.connect(database=DB_NAME, **SERVER)
    try:
        return await (conn.fetch(query, *args) if fetch else conn.execute(query, *args))
    finally:
        await conn.close()


def run(query, *args, fetch=False):
    return asyncio.run(db(query, *args, fetch=fetch))


asyncio.run(admin_sql(f'CREATE DATABASE "{DB_NAME}"'))
try:
    run((REPO / "db" / "schema.sql").read_text(encoding="utf-8"))
    os.environ.update(DB_HOST=SERVER["host"], DB_PORT=str(SERVER["port"]), DB_USER=SERVER["user"],
                      DB_PASSWORD=SERVER["password"], DB_NAME=DB_NAME,
                      WEBAPP_SECRET_KEY="panel-test-secret", WEBAPP_BASE_URL="http://localhost:8081",
                      BOT_API_BASE=f"http://127.0.0.1:{api.server_address[1]}", LOG_LEVEL="WARNING",
                      SUPPORT_SERVER_URL="https://discord.gg/feedsassa")
    # The app, and its security headers middleware's settings (HTTPS_ONLY, ...).
    import webapp.main as m
    # Patch a setting on the module that reads it: the bot API, BOT_OWNER_ID and
    # the access checks are in webapp.common, Post latest's timeout in the feeds
    # routes, the bot's feed rules the panel copies in webapp.feed_rules.
    from webapp import common, feed_rules
    from webapp.routes import feeds as feed_routes

    def core(t):
        """The template without its colour key (checked separately)."""
        return None if t is None else {k: v for k, v in t.items() if k != "color"}

    def col(name):
        return run("SELECT color FROM feeds WHERE name=$1", name, fetch=True)[0]["color"]

    def tpl(name):
        raw = run("SELECT embed_template FROM feeds WHERE name=$1", name, fetch=True)[0]["embed_template"]
        return None if raw is None else json.loads(raw)

    def crosspost(name):
        return run("SELECT crosspost FROM feeds WHERE name=$1", name, fetch=True)[0]["crosspost"]

    def events():
        return [dict(r) for r in run(
            "SELECT kind, feed_id, feed_name, message, actor_id, actor_name, source "
            "FROM bot_events ORDER BY id", fetch=True)]

    run("INSERT INTO guilds (id, name) VALUES ($1, 'g')", GID)
    seed = [("WithCats", {"cv2": True, "title": "{title}", "categories": ["Anime", "Manga"]}),
            ("NoTemplate", None), ("Cv2Only", {"cv2": True}), ("StringCats", {"categories": "News, Tech"})]
    for name, t in seed:
        run("INSERT INTO feeds (guild_id, name, feed_url, channel_id, embed_template) "
            "VALUES ($1, $2, 'https://example.com/f', 5, $3::jsonb)",
            GID, name, None if t is None else json.dumps(t))
    ids = {r["name"]: r["id"] for r in run("SELECT id, name FROM feeds", fetch=True)}
    HOOK = "https://discord.com/api/webhooks/9/SEEDSECRET"
    run("UPDATE feeds SET webhook_url=$1, username='Seeded' WHERE name='WithCats'", HOOK)

    session = {"user": {"id": "1", "username": "c", "avatar": None, "is_owner": False,
                        "guilds": [{"id": str(GID), "name": "g", "icon": None}]}}
    cookie = TimestampSigner(os.environ["WEBAPP_SECRET_KEY"]).sign(
        base64.b64encode(json.dumps(session).encode())).decode()

    def form(name, **extra):
        base = {"name": name, "feed_url": "https://example.com/f", "channel_id": "5",
                "avatar_url": "", "color": "#5865F2"}
        base.update(extra)
        return base

    with TestClient(m.app) as c:
        c.cookies.set("session", cookie)

        def save(name, **extra):
            return c.post(f"/guild/{GID}/feeds/{ids[name]}/update", data=form(name, **extra),
                          follow_redirects=False).status_code

        def create(name, **extra):
            return c.post(f"/guild/{GID}/feeds", data=form(name, **extra), follow_redirects=False).status_code

        print("dashboard")
        page = c.get(f"/guild/{GID}").text
        vals = re.findall(r'name="categories" value="([^"]*)"', page)
        check(sorted(vals) == sorted(["Anime, Manga", "", "", "News, Tech"]), "edit fields prefilled: %s" % vals)
        check("🏷️ Anime, Manga" in page and "🏷️ News, Tech" in page, "summary rows show the filter")
        check(page.count('name="categories"') == 5, "a field in each of 4 edit forms + the create form")
        check("SEEDSECRET" not in page and "api/webhooks" not in page, "the page never shows a webhook URL")
        check('name="webhook_url"' not in page and 'name="username"' not in page,
              "no Webhook URL or Bot username fields")
        names_attr = re.search(r'id="color-names" hidden data-names="([^"]*)"', page)
        names = json.loads(htmllib.unescape(names_attr.group(1))) if names_attr else {}
        check(names.get("red", "").startswith("#") and "COLOR_NAMES = JSON.parse(" in c.get("/static/dashboard.js").text,
              "colour names reach dashboard.js as a data- attribute, not inline JavaScript")

        print("security headers and https")
        r = c.get(f"/guild/{GID}")
        csp = r.headers.get("content-security-policy", "")
        script_src = csp.split("script-src", 1)[1].split(";", 1)[0] if "script-src" in csp else ""
        check(script_src.strip() == "'self'" and "frame-ancestors 'none'" in csp and "form-action 'self'" in csp,
              "CSP: scripts from the panel only, forms post to it only, no framing: %s" % csp)
        check(r.headers.get("x-frame-options") == "DENY" and r.headers.get("x-content-type-options") == "nosniff"
              and r.headers.get("referrer-policy") == "same-origin", "X-Frame-Options, nosniff, Referrer-Policy")
        check("<script>" not in r.text and "onsubmit=" not in r.text and "onclick=" not in r.text,
              "no inline JavaScript on the server page (the CSP would block it)")
        check('src="/static/dashboard.js?v=%s"' % common._static_version("dashboard.js") in r.text,
              "its script is /static/dashboard.js, versioned")
        js = c.get("/static/dashboard.js")
        check(js.status_code == 200 and "form[data-confirm]" in js.text and "[data-tab]" in js.text,
              "dashboard.js asks before Delete / Post latest and switches tabs")
        check('data-confirm="Delete feed WithCats?"' in r.text and 'data-tab="overview"' in r.text,
              "the forms and the tab carry data- attributes for it")
        img = c.get(f"/guild/{GID}/feedback/messages/0/image")
        check(img.status_code == 404 and img.headers.get("x-frame-options") == "DENY", "error pages get them too")
        check("strict-transport-security" not in r.headers, "an http WEBAPP_BASE_URL: no HSTS")
        check(c.get("/privacy", headers={"X-Forwarded-Proto": "http"}, follow_redirects=False).status_code == 200,
              "an http WEBAPP_BASE_URL: no redirect")
        saved = m.HTTPS_ONLY, m._BASE_ORIGIN
        m.HTTPS_ONLY, m._BASE_ORIGIN = True, "https://panel.example"
        try:
            r = c.get("/privacy?x=1", headers={"X-Forwarded-Proto": "http", "Host": "evil.example"},
                      follow_redirects=False)
            check(r.status_code == 308 and r.headers["location"] == "https://panel.example/privacy?x=1",
                  "a visitor over plain http goes to the https base URL (never the Host header's)")
            r = c.get("/privacy", headers={"CF-Visitor": '{"scheme":"http"}'}, follow_redirects=False)
            check(r.status_code == 308, "Cloudflare's CF-Visitor header too")
            r = c.get("/privacy", headers={"X-Forwarded-Proto": "https"}, follow_redirects=False)
            check(r.status_code == 200 and r.headers.get("strict-transport-security") == m.HSTS,
                  "over https: served, with HSTS")
            check(c.get("/privacy", follow_redirects=False).status_code == 200,
                  "no proxy header (the health check): served")
        finally:
            m.HTTPS_ONLY, m._BASE_ORIGIN = saved

        print("login: the OAuth state is one-time and bound to the session (RFC 9700)")
        import subprocess
        import types
        from urllib.parse import parse_qs, urlsplit

        import httpx
        from webapp.routes import auth as auth_routes

        DISCORD = []

        class FakeDiscord:
            """Discord's side of the login (token exchange, user, servers),
            in place of the login route's httpx.AsyncClient."""
            def __init__(self, *a, **k):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *a):
                return False

            async def post(self, url, data=None, **k):
                DISCORD.append(("POST", url, dict(data or {})))
                return httpx.Response(200, json={"access_token": "fake"}, request=httpx.Request("POST", url))

            async def get(self, url, **k):
                DISCORD.append(("GET", url, None))
                body = ({"id": "1", "username": "c", "avatar": None} if url.endswith("/users/@me")
                        else [{"id": str(GID), "name": "g", "icon": None, "permissions": "8"}])
                return httpx.Response(200, json=body, request=httpx.Request("GET", url))

        def fresh_session():
            c.cookies.clear()

        def not_logged_in(r):
            """401 from a route, or a page sending the visitor to /login."""
            return r.status_code == 401 or (r.status_code in (302, 303, 307)
                                            and r.headers.get("location") == "/login")

        def start_login():
            """/auth/discord: the state it sends to Discord, and the response."""
            r = c.get("/auth/discord", follow_redirects=False)
            query = parse_qs(urlsplit(r.headers.get("location", "")).query)
            return query.get("state", [""])[0], r, query

        def callback(**params):
            r = c.get("/auth/callback", params=params, follow_redirects=False)
            return r.headers.get("location", "")

        real_httpx, auth_routes.httpx = auth_routes.httpx, types.SimpleNamespace(AsyncClient=FakeDiscord)
        try:
            fresh_session()
            state, r, query = start_login()
            check(r.status_code in (302, 307) and r.headers["location"].startswith(
                  "https://discord.com/api/oauth2/authorize?")
                  and query.get("redirect_uri") == ["http://localhost:8081/auth/callback"]
                  and query.get("scope") == ["identify guilds"], "/auth/discord sends the visitor to Discord")
            check(len(state) >= 22 and state != start_login()[0], "with a new random state each time")
            cookie_header = r.headers.get("set-cookie", "").lower()
            check(cookie_header.startswith("session=") and "httponly" in cookie_header
                  and "samesite=lax" in cookie_header and "path=/" in cookie_header
                  and "max-age=604800" in cookie_header,
                  "session cookie: HttpOnly, SameSite=Lax, 7 days (OWASP ASVS 3.4.2, 3.4.3)")
            check("secure" not in cookie_header, "an http WEBAPP_BASE_URL: not Secure (the browser would drop it)")

            fresh_session()
            state, _, _ = start_login()
            check(callback(code="abc", state="wrong") == "/login?error=invalid_state" and not DISCORD,
                  "a wrong state: refused, Discord isn't asked")
            check(callback(code="abc", state=state) == "/login?error=invalid_state" and not DISCORD,
                  "and the state is spent by that try: the right one is refused after it")
            start_login()
            check(callback(code="abc") == "/login?error=invalid_state" and not DISCORD, "no state: refused")
            fresh_session()
            check(callback(code="abc", state=state) == "/login?error=invalid_state" and not DISCORD,
                  "a session that never started a login: refused")
            fresh_session()
            theirs, _, _ = start_login()
            fresh_session()
            start_login()
            check(callback(code="abc", state=theirs) == "/login?error=invalid_state" and not DISCORD,
                  "another session's state: refused (a login link can't be planted on someone)")
            check(callback(error="access_denied") == "/login?error=access_denied" and not DISCORD,
                  "cancelled at Discord: back to the login page")

            fresh_session()
            state, _, _ = start_login()
            check(callback(code="abc", state=state) == "/guilds", "the right state: logged in, sent to /guilds")
            token_call = DISCORD[0]
            check(token_call[0] == "POST" and token_call[2].get("code") == "abc"
                  and token_call[2].get("redirect_uri") == "http://localhost:8081/auth/callback"
                  and [d[1].rsplit("/", 1)[-1] for d in DISCORD[1:]] == ["@me", "guilds"],
                  "Discord was asked: the code exchanged, then the user and their servers")
            check(c.get(f"/guild/{GID}", follow_redirects=False).status_code == 200, "and the server page opens")
            asked = len(DISCORD)
            check(callback(code="abc", state=state) == "/login?error=invalid_state" and len(DISCORD) == asked,
                  "the same state again: refused (used once)")
            out = c.get("/logout", follow_redirects=False)
            after = c.get(f"/guild/{GID}", follow_redirects=False)
            check(out.headers.get("location") == "/login" and not_logged_in(after),
                  "logout ends the session: %s %s, then %s" % (out.status_code, out.headers.get("location"),
                                                                 after.status_code))
        finally:
            auth_routes.httpx = real_httpx

        print("session cookies the panel refuses")

        class OldSigner(TimestampSigner):
            def get_timestamp(self):
                return int(time.time()) - 8 * 86400

        payload = base64.b64encode(json.dumps(session).encode())
        good = TimestampSigner(os.environ["WEBAPP_SECRET_KEY"]).sign(payload).decode()
        for what, value in (("signed with another key", TimestampSigner("not-the-key").sign(payload).decode()),
                            ("changed after signing", good.replace(good.split(".")[0], base64.b64encode(
                                json.dumps({"user": dict(session["user"], id="42", is_owner=True)}).encode()
                            ).decode(), 1)),
                            ("older than 7 days", OldSigner(os.environ["WEBAPP_SECRET_KEY"]).sign(payload).decode()),
                            ("not a cookie at all", "garbage")):
            c.cookies.clear()
            c.cookies.set("session", value)
            check(not_logged_in(c.get(f"/guild/{GID}", follow_redirects=False)), f"{what}: not logged in")

        with tempfile.TemporaryDirectory() as tmp:
            probe = Path(tmp) / "probe.py"
            probe.write_text(
                "import sys\nsys.path.insert(0, sys.argv[1])\n"
                "from starlette.testclient import TestClient\nimport webapp.main as m\n"
                "r = TestClient(m.app, base_url='https://panel.example').get('/auth/discord', follow_redirects=False)\n"
                "print(r.headers.get('set-cookie', ''))\nprint(r.headers.get('location', ''))\n",
                encoding="utf-8")
            out = subprocess.run([sys.executable, str(probe), str(REPO)], capture_output=True, text=True, timeout=60,
                                 env=dict(os.environ, WEBAPP_BASE_URL="https://panel.example"))
        lines = out.stdout.lower().splitlines()
        check(len(lines) == 2 and "secure" in lines[0] and "httponly" in lines[0] and "samesite=lax" in lines[0]
              and "redirect_uri=https://panel.example/auth/callback" in lines[1],
              "an https WEBAPP_BASE_URL: the session cookie is Secure too (ASVS 3.4.1)"
              + ("" if out.returncode == 0 else ": " + out.stderr[-300:]))

        print("every route that changes something needs a login and that server")

        def table_state():
            return [[tuple(r) for r in run(f"SELECT * FROM {t} ORDER BY 1", fetch=True)]
                    for t in ("guilds", "feeds", "bot_events", "feedback", "feedback_messages",
                              "feed_monitor_channels")]

        PARAMS = {"guild_id": GID, "feed_id": ids["WithCats"], "feedback_id": 1, "message_id": 1}
        PUBLIC = {"/", "/login", "/auth/discord", "/auth/callback", "/logout", "/privacy", "/terms"}

        def app_routes(entries):
            """The app's routes; FastAPI 0.165 wraps each included router
            (none has a prefix)."""
            for route in entries:
                inner = getattr(route, "original_router", None)
                if inner is not None:
                    yield from app_routes(inner.routes)
                elif getattr(route, "methods", None):
                    yield route

        routes = [(method, re.sub(r"\{(\w+)\}", lambda mt: str(PARAMS[mt.group(1)]), route.path))
                  for route in app_routes(m.app.routes) for method in sorted(route.methods)
                  if method != "HEAD" and route.path not in PUBLIC]
        writes = [(meth, p) for meth, p in routes if meth != "GET"]
        check(len(writes) >= 9 and all(meth == "POST" for meth, _ in writes),
              f"{len(writes)} routes change something, all POST (a link or image can't trigger one)")
        fields = dict(form("Anon"), status="resolved", message="hi", admin_note="x", categories="", videos="on")
        before, bot_calls = table_state(), (len(POST_LATEST["calls"]), AUTH["ok"])
        stranger = {"user": {"id": "3", "username": "s", "avatar": None, "is_owner": False,
                             "guilds": [{"id": "1234", "name": "elsewhere", "icon": None}]}}
        for who, value, expected in (
                ("not logged in", None, {401, "to /login"}),
                ("an admin of another server", TimestampSigner(os.environ["WEBAPP_SECRET_KEY"]).sign(
                    base64.b64encode(json.dumps(stranger).encode())).decode(), {403})):
            c.cookies.clear()
            if value:
                c.cookies.set("session", value)
            answers = {}
            for meth, path in routes:
                if who != "not logged in" and not path.startswith(f"/guild/{GID}"):
                    continue  # the URL check is for any logged-in user
                if path == "/api/validate/feed-url":
                    r = c.post(path, json={"url": "https://example.com/f"}, follow_redirects=False)
                else:
                    r = c.request(meth, path, data=fields if meth == "POST" else None, follow_redirects=False)
                answers[f"{meth} {path}"] = ("to /login" if r.status_code in (302, 303, 307)
                                             and r.headers.get("location") == "/login" else r.status_code)
            wrong = {k: v for k, v in answers.items() if v not in expected}
            check(len(answers) >= 9 and not wrong, f"{who}: all {len(answers)} routes answer "
                  f"{' or '.join(map(str, sorted(expected, key=str)))}"
                  + (f", except {wrong}" if wrong else ""))
        check(table_state() == before and (len(POST_LATEST["calls"]), AUTH["ok"]) == bot_calls,
              "and nothing changed: no rows, no Log entries, the bot wasn't asked to post")
        c.cookies.clear()
        c.cookies.set("session", cookie)

        print("input checks")
        before = run("SELECT count(*) FROM feeds WHERE guild_id=$1", GID, fetch=True)[0][0]
        for bad in ("file:///etc/passwd", "ftp://example.com/feed", "javascript:alert(1)", "example.com/feed"):
            r = c.post(f"/guild/{GID}/feeds", data=form("Bad", feed_url=bad), follow_redirects=True)
            check("must start with http:// or https://" in r.text, "create refuses %s" % bad)
        r = c.post(f"/guild/{GID}/feeds/{ids['WithCats']}/update", data=form("WithCats", feed_url="file:///x"),
                   follow_redirects=True)
        check("must start with http:// or https://" in r.text, "an edit refuses it too")
        check(run("SELECT count(*) FROM feeds WHERE guild_id=$1", GID, fetch=True)[0][0] == before
              and run("SELECT feed_url FROM feeds WHERE id=$1", ids["WithCats"], fetch=True)[0][0] != "file:///x",
              "nothing was saved")
        broken = "https://[broken/feed"
        r = c.post(f"/guild/{GID}/feeds", data=form("Bad", feed_url=broken), follow_redirects=True)
        check(r.status_code == 200 and "The feed URL isn&#39;t valid. Nothing was saved." in r.text,
              "create refuses an address that can't be read, and says so")
        r = c.post(f"/guild/{GID}/feeds/{ids['WithCats']}/update", data=form("WithCats", feed_url=broken),
                   follow_redirects=True)
        check(r.status_code == 200 and "The feed URL isn&#39;t valid." in r.text, "so does an edit")
        r = c.post("/api/validate/feed-url", json={"url": broken})
        check(r.json() == {"valid": False, "error": "That isn't a valid URL."}, "and the check under the address field")
        reddit = "https://www.reddit.com/r/anime/new.rss"
        r = c.post(f"/guild/{GID}/feeds", data=form("Bad", feed_url=reddit), follow_redirects=True)
        check("Reddit ended its RSS feeds" in r.text, "create refuses a Reddit feed and says why")
        r = c.post(f"/guild/{GID}/feeds/{ids['WithCats']}/update", data=form("WithCats", feed_url=reddit),
                   follow_redirects=True)
        check("Reddit ended its RSS feeds" in r.text, "so does an edit that changes the address to one")
        check(c.post("/api/validate/feed-url", json={"url": reddit}).json()["error"].startswith("Reddit ended"),
              "and the check under the address field")
        check(run("SELECT count(*) FROM feeds WHERE guild_id=$1 AND (id=$2 OR name='Bad') AND feed_url LIKE '%reddit%'",
                  GID, ids["WithCats"], fetch=True)[0][0] == 0, "nothing was saved")
        old = run("INSERT INTO feeds (guild_id, name, feed_url, channel_id) VALUES ($1, 'OldReddit', $2, 5) RETURNING id",
                  GID, reddit, fetch=True)[0][0]
        c.post(f"/guild/{GID}/feeds/{old}/update", data=form("Renamed", feed_url=reddit), follow_redirects=False)
        check(run("SELECT name FROM feeds WHERE id=$1", old, fetch=True)[0][0] == "Renamed",
              "a Reddit feed from before can still be edited")
        run("DELETE FROM feeds WHERE id=$1", old)
        fb = run("INSERT INTO feedback (guild_id, user_id, is_anonymous, subject, message) "
                 "VALUES ($1, 5, false, 'other', 'hi') RETURNING id", GID, fetch=True)[0][0]
        r = c.post(f"/guild/{GID}/feedback/{fb}/status", data={"status": "x" * 40, "admin_note": "n"},
                   follow_redirects=True)
        check(r.status_code == 200 and "Unknown feedback status" in r.text, "an unknown feedback status is refused")
        check(run("SELECT status, admin_note FROM feedback WHERE id=$1", fb, fetch=True)[0][:] == ("new", None),
              "and nothing was saved")
        c.post(f"/guild/{GID}/feedback/{fb}/status", data={"status": "in_progress"}, follow_redirects=False)
        check(run("SELECT status FROM feedback WHERE id=$1", fb, fetch=True)[0][0] == "in_progress",
              "a real status is saved")

        def notice_in(text):
            """The card (or 'top') holding the page's only notice."""
            assert text.count('id="flash"') == 1, text.count('id="flash"')
            at = text.index('id="flash"')
            before = [(text.index(f'id="{card}"'), card) for card in ("tab-bar", "feedback", "log", "settings")]
            return max([(pos, card) for pos, card in before if pos < at], default=(0, "top"))[1]

        r = c.post(f"/guild/{GID}/feedback/{fb}/dm", data={"message": "hello"}, follow_redirects=True)
        check("DM sent to the feedback sender." in r.text and notice_in(r.text) == "feedback",
              "a DM reply's result shows in the Feedback card, where the page jumps to")
        check('id="flash"' not in c.get(f"/guild/{GID}").text, "once")
        r = c.post(f"/guild/{GID}/monitor-channel", data={"channel_id": "999"}, follow_redirects=True)
        check(notice_in(r.text) == "settings", "a refused alerts channel shows in the Server Settings card")
        r = c.post(f"/guild/{GID}/feeds", data=form("Bad", feed_url="ftp://x"), follow_redirects=True)
        check(notice_in(r.text) == "top", "a refused feed shows at the top of the page")
        source = "\n".join(f.read_text(encoding="utf-8") for f in sorted((REPO / "webapp").rglob("*.py")))
        template = (REPO / "webapp" / "templates" / "dashboard.html").read_text(encoding="utf-8")
        cards = set(re.findall(r'anchor="#([\w-]+)"', source))
        check(cards and all(f"notice('{card}')" in template and f'id="{card}"' in template for card in cards),
              "every card a notice can jump to shows it: %s" % sorted(cards))
        real_owner = common.BOT_OWNER_ID
        try:
            common.BOT_OWNER_ID = 42
            former = {"id": "43", "username": "f", "is_owner": True, "guilds": []}
            check(asyncio.run(common._still_admin(GID, former)) is False,
                  "a former bot owner's session (BOT_OWNER_ID changed) gets no server it isn't an admin of")
            check(asyncio.run(common._still_admin(GID, dict(former, id="42"))) is True,
                  "the current bot owner does")
        finally:
            common.BOT_OWNER_ID = real_owner

        print("at most MAX_FEEDS_PER_GUILD feeds per server")
        have = run("SELECT count(*) FROM feeds WHERE guild_id=$1", GID, fetch=True)[0][0]
        check(f'action="/guild/{GID}/feeds"' in c.get(f"/guild/{GID}").text, "%d feeds: the Add feed form is there" % have)
        run("INSERT INTO feeds (guild_id, name, feed_url, channel_id) "
            "SELECT $1, 'Filler ' || i, 'https://example.com/' || i, 5 FROM generate_series(1, $2) i",
            GID, feed_rules.MAX_FEEDS_PER_GUILD - have)
        page = c.get(f"/guild/{GID}").text
        check(f'action="/guild/{GID}/feeds"' not in page and "50 is the most a server can have" in page,
              "50 feeds: a note instead of the form")
        r = c.post(f"/guild/{GID}/feeds", data=form("FiftyOne"), follow_redirects=True)
        check("This server has 50 feeds" in r.text and "Nothing was saved" in r.text, "creating a 51st is refused")
        check(run("SELECT count(*) FROM feeds WHERE guild_id=$1", GID, fetch=True)[0][0] == 50, "nothing was saved")

        # Adds at the same moment, at 49 feeds: 4 from the panel, 4 from the
        # bot's repository (as /feeds does). Both count under the server row's
        # lock in the insert's transaction, so exactly one gets the last place.
        from concurrent.futures import ThreadPoolExecutor
        from db.repositories.feed_repository import FeedLimitReached, FeedRepository
        run("DELETE FROM feeds WHERE guild_id=$1 AND name = 'Filler 1'", GID)

        async def bot_adds(n):
            bot_pool = await asyncpg.create_pool(database=DB_NAME, min_size=n, max_size=n, **SERVER)
            try:
                repo = FeedRepository(bot_pool)
                return await asyncio.gather(*(
                    repo.create_feed(GID, {"name": f"BotRace{i}", "feed_url": "https://example.com/b",
                                           "channel_id": 5}, max_feeds=feed_rules.MAX_FEEDS_PER_GUILD)
                    for i in range(n)), return_exceptions=True)
            finally:
                await bot_pool.close()

        with ThreadPoolExecutor(8) as pool_x:
            from_bot = pool_x.submit(lambda: asyncio.run(bot_adds(4)))
            list(pool_x.map(lambda i: c.post(f"/guild/{GID}/feeds", data=form(f"Race{i}"),
                                              follow_redirects=False), range(4)))
            from_bot = from_bot.result()
        raced = run("SELECT name FROM feeds WHERE guild_id=$1 AND name LIKE '%Race%'", GID, fetch=True)
        total = run("SELECT count(*) FROM feeds WHERE guild_id=$1", GID, fetch=True)[0][0]
        check(total == 50 and len(raced) == 1,
              f"8 adds at once at 49 feeds: one is saved ({[r[0] for r in raced]}), {total} in all")
        refused = [r for r in from_bot if isinstance(r, FeedLimitReached)]
        check(all(isinstance(r, FeedLimitReached) or r.name.startswith("BotRace") for r in from_bot)
              and all(r.count == 50 for r in refused),
              "the bot's refused adds say the server has 50 feeds, nothing else failed")
        run("DELETE FROM feeds WHERE guild_id=$1 AND (name LIKE 'Filler %' OR name LIKE '%Race%')", GID)
        check(f'action="/guild/{GID}/feeds"' in c.get(f"/guild/{GID}").text, "after deleting some, the form is back")


        print("save: category filter")
        check(save("WithCats", categories="") == 303, "save -> 303")
        check(core(tpl("WithCats")) == {"cv2": True, "title": "{title}"},
              "blank clears only categories: %s" % tpl("WithCats"))
        save("WithCats", categories=" Anime,  Manga ,, ")
        check(core(tpl("WithCats")) == {"cv2": True, "title": "{title}", "categories": ["Anime", "Manga"]},
              "set again, trimmed, other keys kept: %s" % tpl("WithCats"))
        save("NoTemplate", categories="")
        check(tpl("NoTemplate") is None, "blank on a feed without template leaves it NULL")
        save("NoTemplate", categories="News")
        check(core(tpl("NoTemplate")) == {"categories": ["News"]}, "set on a feed without template")
        save("Cv2Only")  # an old form without the field
        check(core(tpl("Cv2Only")) == {"cv2": True}, "a form without the categories field leaves them alone")
        save("StringCats", categories="News, Tech")
        check(core(tpl("StringCats")) == {"categories": ["News", "Tech"]}, "comma-string filter saved as a list")

        print("create")
        check(create("New1", categories="") == 303, "create -> 303")
        t1 = tpl("New1") or {}
        check(t1.get("cv2") is True and t1.get("color") == 0x5865F2 and t1.get("title") == "{title}"
              and "categories" not in t1, "new feed is a CV2 card with its colour: %s" % t1)
        create("New2", categories="A, B")
        check((tpl("New2") or {}).get("categories") == ["A", "B"], "new feed with a filter")

        print("Log entries")
        ev = events()
        check(all(e["source"] == "panel" and e["actor_id"] == 1 and e["actor_name"] == "c" for e in ev),
              "every entry is from the panel, with the logged-in admin")
        check([e["kind"] for e in ev].count("feed_added") == 2, "both creates logged")
        first = next(e for e in ev if e["kind"] == "feed_updated" and e["feed_name"] == "WithCats")
        check("categories Anime, Manga → all" in first["message"], "clearing categories described")
        n = len(ev)
        save("WithCats", categories="Anime, Manga")  # same values as now
        check(len(events()) == n, "a save that changes nothing writes no entry")
        # An old form (or a forged post) that still sends removed fields.
        save("WithCats", categories="Anime, Manga", channel_id="6",
             webhook_url="https://discord.com/api/webhooks/9/TOPSECRET", username="Evil")
        row = run("SELECT webhook_url, username FROM feeds WHERE name='WithCats'", fetch=True)[0]
        check(row["webhook_url"] == HOOK and row["username"] == "Seeded",
              "webhook URL and bot name can't be changed from the panel")
        check(events()[-1]["message"] == "Changed channel → #manga-news (was #anime-news).",
              "only the channel change is logged: %s" % events()[-1]["message"])
        c.post(f"/guild/{GID}/feeds/{ids['Cv2Only']}/toggle", follow_redirects=False)
        last = events()[-1]
        check(last["kind"] == "feed_disabled" and last["feed_id"] == ids["Cv2Only"], "disable logged")
        c.post(f"/guild/{GID}/feeds/{ids['Cv2Only']}/toggle", follow_redirects=False)
        check(events()[-1]["kind"] == "feed_enabled", "enable logged")

        print("a feed whose channel was deleted (the bot turned it off)")
        run("INSERT INTO feeds (guild_id, name, feed_url, channel_id, enabled) "
            "VALUES ($1, 'Orphan', 'https://example.com/o', 99, false)", GID)
        ids["Orphan"] = run("SELECT id FROM feeds WHERE name='Orphan'", fetch=True)[0]["id"]

        def card(name):
            return next(d for d in c.get(f"/guild/{GID}").text.split("<details") if f">{name}</p>" in d)

        orphan = card("Orphan")
        check("Channel deleted" in orphan and "Channel deleted" not in card("Cv2Only"),
              "its card says the channel was deleted, next to Disabled")
        select = orphan[orphan.index('name="channel_id"'):orphan.index("</select>")]
        options = re.findall(r"<option[^>]*>", select)
        check(options[0] == '<option value="" selected disabled>'
              and "ID: 99 (deleted): pick another channel" in select
              and sum("selected" in o for o in options) == 1,
              "the Edit form's channel is an empty, selected first option, so the browser asks for "
              "a channel before saving instead of quietly picking the first one: %s" % options[:2])

        def enabled(name):
            return run("SELECT enabled FROM feeds WHERE name=$1", name, fetch=True)[0]["enabled"]

        n = len(events())
        r = c.post(f"/guild/{GID}/feeds/{ids['Orphan']}/toggle", follow_redirects=True)
        check("Orphan: its channel was deleted, so it stays off" in r.text and "pick" in r.text
              and enabled("Orphan") is False and len(events()) == n,
              "Enable is refused, with what to do; nothing logged")
        run("UPDATE feeds SET channel_id=6 WHERE name='Orphan'")
        c.post(f"/guild/{GID}/feeds/{ids['Orphan']}/toggle", follow_redirects=False)
        check(enabled("Orphan") is True and events()[-1]["kind"] == "feed_enabled",
              "after picking another channel it can be enabled")
        run("UPDATE feeds SET channel_id=99 WHERE name='Orphan'")
        c.post(f"/guild/{GID}/feeds/{ids['Orphan']}/toggle", follow_redirects=False)
        check(enabled("Orphan") is False, "disabling is never refused")
        real_base, common.BOT_API_BASE = common.BOT_API_BASE, "http://127.0.0.1:9"
        try:
            c.post(f"/guild/{GID}/feeds/{ids['Orphan']}/toggle", follow_redirects=False)
        finally:
            common.BOT_API_BASE = real_base
        check(enabled("Orphan") is True, "bot unreachable (can't tell): enabled as before")
        run("DELETE FROM feeds WHERE name='Orphan'")
        c.post(f"/guild/{GID}/feeds/{ids['NoTemplate']}/delete", follow_redirects=False)
        last = events()[-1]
        check(last["kind"] == "feed_deleted" and last["feed_name"] == "NoTemplate" and last["feed_id"] is None,
              "delete logged with the name kept")

        print("colour: same input as the /feeds Edit modal")
        run("INSERT INTO feeds (guild_id, name, feed_url, channel_id, embed_template) "
            "VALUES ($1, 'TplColor', 'https://example.com/f', 5, $2::jsonb)",
            GID, json.dumps({"cv2": True, "color": 0x123456}))
        ids["TplColor"] = run("SELECT id FROM feeds WHERE name='TplColor'", fetch=True)[0]["id"]
        check(f'id="color-{ids["TplColor"]}" name="color" value="123456"' in c.get(f"/guild/{GID}").text,
              "a feed with only a template colour shows that colour")
        save("TplColor", color="discordred")
        check(col("TplColor") == 0xE74C3C and tpl("TplColor")["color"] == 0xE74C3C,
              "a colour name sets the column and the template")
        check(events()[-1]["message"] == "Changed colour → #E74C3C.", "colour change logged")
        save("TplColor", color="214, 25, 33")
        check(col("TplColor") == 0xD61921, "R, G, B accepted")
        n = len(events())
        r = c.post(f"/guild/{GID}/feeds/{ids['TplColor']}/update",
                   data=form("Renamed", color="214. 25. 33"), follow_redirects=False)
        names_now = [row["name"] for row in run("SELECT name FROM feeds", fetch=True)]
        check(r.status_code == 303 and "Renamed" not in names_now and col("TplColor") == 0xD61921
              and len(events()) == n, "an invalid colour saves nothing (not even the other fields)")
        check("Invalid colour" in c.get(f"/guild/{GID}").text, "and says why")
        save("TplColor", color="")
        check(col("TplColor") == 0xD61921, "a blank colour keeps the current one")

        print("crosspost: removed")
        page = c.get(f"/guild/{GID}").text
        check("crosspost" not in page.lower(), "no Crosspost checkbox or label on the page")
        run("UPDATE feeds SET crosspost=true WHERE name='WithCats'")
        check("crosspost" not in c.get(f"/guild/{GID}").text.lower(), "a leftover crosspost flag isn't shown")
        n = len(events())
        save("WithCats", categories="Anime, Manga", channel_id="6", crosspost="0")
        check(crosspost("WithCats") is True and len(events()) == n,
              "a stale crosspost field from an old form changes nothing and logs nothing")
        create("New3", crosspost="1")
        check(crosspost("New3") is False and "crosspost" not in events()[-1]["message"],
              "creating with a stale crosspost field leaves it off")
        run("UPDATE feeds SET crosspost=false WHERE name='WithCats'")

        print("Videos: same setting as the /feeds Videos button")
        run("INSERT INTO feeds (guild_id, name, feed_url, channel_id, embed_template) "
            "VALUES ($1, 'NullTpl', 'https://example.com/f', 5, NULL)", GID)
        ids["NullTpl"] = run("SELECT id FROM feeds WHERE name='NullTpl'", fetch=True)[0]["id"]
        n_feeds = len(run("SELECT id FROM feeds", fetch=True))
        page = c.get(f"/guild/{GID}").text
        check(page.count('type="checkbox" name="video_followups"') == n_feeds + 1,
              "a checkbox in each of %d edit forms + the create form" % n_feeds)
        check(page.count('type="hidden" name="video_followups" value="0"') == n_feeds + 1,
              "every form also sends 0, so unticking is saved")
        check(page.count('name="video_followups" value="1" checked') == n_feeds + 1 and "Videos off" not in page,
              "on by default, for existing feeds and in the create form")
        before = tpl("WithCats")
        save("WithCats", categories="Anime, Manga", channel_id="6", video_followups="0")
        check(tpl("WithCats") == dict(before, video_followups=False), "unticked -> off, the rest kept")
        check(events()[-1]["message"] == "Changed video follow-ups off.", "logged")
        page = c.get(f"/guild/{GID}").text
        check(page.count("🎬 Videos off") == 1 and page.count('name="video_followups" value="1" checked') == n_feeds,
              "the box shows unticked and the feed's row says so")
        n = len(events())
        save("WithCats", categories="Anime, Manga", channel_id="6", video_followups="0")
        check(len(events()) == n, "saving it off again writes no entry")
        save("WithCats", categories="Anime, Manga", channel_id="6")  # an old form without the field
        check(tpl("WithCats").get("video_followups") is False and len(events()) == n,
              "a form without the field leaves it alone")
        save("WithCats", categories="Anime, Manga", channel_id="6", video_followups=["0", "1"])
        check(tpl("WithCats") == before, "ticked -> on: the key is removed")
        check(events()[-1]["message"] == "Changed video follow-ups on.", "logged")
        n = len(events())
        save("NullTpl", color="", video_followups=["0", "1"])
        check(tpl("NullTpl") is None and len(events()) == n, "on, on a feed without a template: stays NULL")
        save("NullTpl", color="", video_followups="0")
        check(tpl("NullTpl") == {"video_followups": False}, "off, on a feed without a template")
        create("New6", categories="A", video_followups="0")
        t6 = tpl("New6") or {}
        check(t6.get("video_followups") is False and t6.get("cv2") is True, "create unticked: off")
        check(events()[-1]["message"].endswith("(only categories: A; video follow-ups off)"),
              "in the Log entry: %s" % events()[-1]["message"])
        create("New7", video_followups=["0", "1"])
        check("video_followups" not in (tpl("New7") or {}) and "video" not in events()[-1]["message"],
              "create ticked: on, nothing extra stored or logged")
        create("New8")
        check("video_followups" not in (tpl("New8") or {}), "create from a form without the field: on")

        print("Adult filter: same setting as the /feeds button")
        n_feeds = len(run("SELECT id FROM feeds", fetch=True))
        page = c.get(f"/guild/{GID}").text
        check(page.count('type="hidden" name="adult_filter" value="0"') == n_feeds + 1
              and page.count('name="adult_filter" value="1" checked') == n_feeds + 1
              and "Adult filter off" not in page,
              "a ticked box in each of %d edit forms + the create form" % n_feeds)
        before = tpl("WithCats")
        save("WithCats", categories="Anime, Manga", channel_id="6", adult_filter="0")
        check(tpl("WithCats") == dict(before, adult_filter=False), "unticked -> off, the rest kept")
        check(events()[-1]["message"] == "Changed adult filter off.", "logged")
        page = c.get(f"/guild/{GID}").text
        check(page.count("🔞 Adult filter off") == 1 and page.count('name="adult_filter" value="1" checked') == n_feeds,
              "the box shows unticked and the feed's row says so")
        n = len(events())
        save("WithCats", categories="Anime, Manga", channel_id="6")  # an old form without the field
        check(tpl("WithCats").get("adult_filter") is False and len(events()) == n,
              "a form without the field leaves it alone")
        save("WithCats", categories="Anime, Manga", channel_id="6", video_followups="0", adult_filter="0")
        check(tpl("WithCats") == dict(before, video_followups=False, adult_filter=False),
              "both settings off together")
        save("WithCats", categories="Anime, Manga", channel_id="6", video_followups=["0", "1"], adult_filter=["0", "1"])
        check(tpl("WithCats") == before and events()[-1]["message"] == "Changed video follow-ups on; adult filter on.",
              "both on again: the keys are removed, one entry: %s" % events()[-1]["message"])
        create("New9", video_followups="0", adult_filter="0")
        t9 = tpl("New9") or {}
        check(t9.get("adult_filter") is False and t9.get("cv2") is True, "create unticked: off")
        check(events()[-1]["message"].endswith("(video follow-ups off; adult filter off)"),
              "in the Log entry: %s" % events()[-1]["message"])
        create("New10", adult_filter=["0", "1"])
        create("New11")
        check("adult_filter" not in (tpl("New10") or {}) and "adult_filter" not in (tpl("New11") or {})
              and "adult" not in events()[-1]["message"], "create ticked, or without the field: on")

        print("templates stored as a JSON scalar")
        # A JSON null, and a JSON string holding the object (the bot decodes
        # both): saves must work and store the object the bot reads.
        for name, raw in (("ScalarNull", json.dumps(None)),
                          ("ScalarString", json.dumps(json.dumps({"cv2": True, "categories": ["A"]})))):
            run("INSERT INTO feeds (guild_id, name, feed_url, channel_id, embed_template) "
                "VALUES ($1, $2, 'https://example.com/f', 5, $3::jsonb)", GID, name, raw)
            ids[name] = run("SELECT id FROM feeds WHERE name=$1", name, fetch=True)[0]["id"]
        page = c.get(f"/guild/{GID}").text
        check("🏷️ A<" in page.replace("</p>", "<"), "the string-held template's filter is shown, like the bot reads it")
        check(save("ScalarNull", categories="", video_followups=["0", "1"]) == 303,
              "a JSON null template: the save works (no 'cannot delete from scalar')")
        check(core(tpl("ScalarNull")) == {}, "and is stored as an object: %s" % tpl("ScalarNull"))
        check(save("ScalarString", categories="A", video_followups="0") == 303,
              "a string-held template: the save works")
        check(core(tpl("ScalarString")) == {"cv2": True, "categories": ["A"], "video_followups": False},
              "and is stored as the object it held, with the change: %s" % tpl("ScalarString"))

        print("Post latest: the bot posts the newest entry now")
        page = c.get(f"/guild/{GID}").text
        forms = re.findall(r'action="/guild/%d/feeds/(\d+)/post-latest"' % GID, page)
        check(len(forms) == len(run("SELECT id FROM feeds", fetch=True)), "a Post latest button on every feed")
        check('data-confirm="Post the newest entry of WithCats in its channel now?"' in page,
              "it asks first (the post is public); the name is in a data- attribute, not the script")
        wid = ids["WithCats"]
        POST_LATEST["reply"] = {"ok": True, "title": "Free game <b>now</b>",
                                "message": "Posted “Free game <b>now</b>” in #manga-news."}
        n = len(events())
        r = c.post(f"/guild/{GID}/feeds/{wid}/post-latest", follow_redirects=True)
        check(r.status_code == 200 and POST_LATEST["calls"][-1] == f"/api/bot/guild/{GID}/feeds/{wid}/post-latest",
              "asks the bot for this server's feed: %s" % POST_LATEST["calls"])
        check("WithCats: Posted “Free game &lt;b&gt;now&lt;/b&gt;” in #manga-news." in r.text,
              "shows the bot's answer, escaped")
        check(POST_LATEST["bodies"][-1] == {"actor_id": "1", "actor_name": "c"} and len(events()) == n,
              "sends the admin to the bot, which writes the Log entry (so it's there even after a "
              "timeout); the panel writes none: %s" % POST_LATEST["bodies"][-1])

        POST_LATEST["reply"] = {"ok": False, "title": None,
                                "message": "Nothing was posted: none of its 3 entries is in its categories (anime)."}
        n = len(events())
        r = c.post(f"/guild/{GID}/feeds/{wid}/post-latest", follow_redirects=True)
        check("WithCats: Nothing was posted: none of its 3 entries is in its categories (anime)." in r.text
              and len(events()) == n, "nothing posted: says why, no Log entry")

        real_base, common.BOT_API_BASE = common.BOT_API_BASE, "http://127.0.0.1:9"
        try:
            r = c.post(f"/guild/{GID}/feeds/{wid}/post-latest", follow_redirects=True)
        finally:
            common.BOT_API_BASE = real_base
        check("the bot can&#39;t be reached, so nothing was posted" in r.text and len(events()) == n,
              "bot unreachable: says so, no Log entry")

        print("bot API secret: the panel sends BOT_API_SECRET")
        check(common.BOT_API_SECRET == BOT_SECRET and AUTH["ok"] > 0 and AUTH["refused"] == [],
              "read from BOT_API_SECRET, and sent with every request so far (%d)" % AUTH["ok"])
        panel_log = []
        catcher = logging.Handler(logging.WARNING)
        catcher.emit = lambda record: panel_log.append(record.getMessage())
        common.log.addHandler(catcher)
        calls = len(POST_LATEST["calls"])
        owner_user = dict(session["user"], id="42", username="o", is_owner=True)
        try:
            for what, value in (("a wrong secret", "not-the-bot-api-secret"), ("no secret", "")):
                real_secret, common.BOT_API_SECRET = common.BOT_API_SECRET, value
                panel_log.clear()
                try:
                    page = c.get(f"/guild/{GID}")
                    r = c.post(f"/guild/{GID}/feeds/{wid}/post-latest", follow_redirects=False)
                    posted = asyncio.run(common._post_bot_api(f"/api/bot/guild/{GID}/feeds/{wid}/post-latest",
                                                              {"actor_id": "1", "actor_name": "c"}))
                    # The access check alone: another TestClient can't share this one's database pool.
                    real_owner, common.BOT_OWNER_ID = common.BOT_OWNER_ID, 42  # owner_user is BOT_OWNER_ID
                    owner_ok = asyncio.run(common._still_admin(GID, owner_user))
                finally:
                    common.BOT_API_SECRET = real_secret
                    common.BOT_OWNER_ID = real_owner
                check(page.status_code == 403 and r.status_code == 403
                      and f"GET /api/bot/guild/{GID}/admin/1" in AUTH["refused"],
                      "%s: the bot refuses the admin check (401), so the server's pages are refused (403), "
                      "never opened from the login-time list" % what)
                check(owner_ok is True, "%s: the bot owner still gets in (not re-checked)" % what)
                check(posted is None and len(POST_LATEST["calls"]) == calls and len(events()) == n
                      and f"POST /api/bot/guild/{GID}/feeds/{wid}/post-latest" in AUTH["refused"],
                      "%s: a refused POST counts as 'the bot can't be reached': nothing posted, no Log entry"
                      % what)
                check(any("BOT_API_SECRET must be set" in t for t in panel_log)
                      and any("rejected the panel's BOT_API_SECRET" in t for t in panel_log)
                      and not (value and any(value in t for t in panel_log)),
                      "%s: the panel warns about BOT_API_SECRET, never with its value: %s" % (what, panel_log[-1:]))
                AUTH["refused"].clear()
        finally:
            common.log.removeHandler(catcher)

        real_timeout, feed_routes.POST_LATEST_TIMEOUT = feed_routes.POST_LATEST_TIMEOUT, 0.5
        POST_LATEST["delay"], POST_LATEST["reply"] = 2, {"ok": True, "title": "Late", "message": "Posted “Late”."}
        try:
            r = c.post(f"/guild/{GID}/feeds/{wid}/post-latest", follow_redirects=True)
        finally:
            feed_routes.POST_LATEST_TIMEOUT, POST_LATEST["delay"] = real_timeout, 0
        check("still working on it" in r.text and "may still post the entry" in r.text
              and "nothing was posted" not in r.text,
              "the bot took the request but is slow: says it may still post, not 'nothing was posted'")

        calls = len(POST_LATEST["calls"])
        run("INSERT INTO guilds (id, name) VALUES (222, 'other')")
        run("INSERT INTO feeds (guild_id, name, feed_url, channel_id) VALUES (222, 'Theirs', 'https://x/f', 7)")
        theirs = run("SELECT id FROM feeds WHERE name='Theirs'", fetch=True)[0]["id"]
        r = c.post(f"/guild/{GID}/feeds/{theirs}/post-latest", follow_redirects=True)
        check("That feed doesn&#39;t exist any more." in r.text and len(POST_LATEST["calls"]) == calls,
              "another server's feed through this server's page: refused, the bot isn't asked")

        other = {"user": dict(session["user"], id="2", username="d")}
        with TestClient(m.app) as c2:
            c2.cookies.set("session", TimestampSigner(os.environ["WEBAPP_SECRET_KEY"]).sign(
                base64.b64encode(json.dumps(other).encode())).decode())
            r = c2.post(f"/guild/{GID}/feeds/{wid}/post-latest", follow_redirects=False)
        check(r.status_code == 403 and len(POST_LATEST["calls"]) == calls,
              "someone who's no longer an admin: 403, the bot isn't asked")

        print("bot owner: the servers the bot is in")

        def guilds_page(user):
            with TestClient(m.app) as c3:
                c3.cookies.set("session", TimestampSigner(os.environ["WEBAPP_SECRET_KEY"]).sign(
                    base64.b64encode(json.dumps({"user": user}).encode())).decode())
                return c3.get("/guilds")

        asked = len(SERVER_CALLS)
        r = c.get("/guilds")
        check(r.status_code == 200 and 'id="bot-servers"' not in r.text and len(SERVER_CALLS) == asked,
              "an admin who isn't the bot owner: no section, and the bot isn't asked")
        real_owner, common.BOT_OWNER_ID = common.BOT_OWNER_ID, 42
        try:
            owner = dict(session["user"], id="42", username="o", is_owner=True)
            r = guilds_page(owner)
            check('id="bot-servers"' in r.text and len(SERVER_CALLS) == asked + 1,
                  "the bot owner (BOT_OWNER_ID) gets the section, from the bot")
            sec = r.text[r.text.index('id="bot-servers"'):]
            sec = sec[:sec.index("</section>")]
            check("3 servers" in sec and "2,250 members in all" in sec and "3 feeds (2 on)" in sec,
                  "the count and totals")
            check("Alpha &amp; Co" in sec and "1,200" in sec and "2026-01-02" in sec and "(2 on)" in sec,
                  "a server's name, members, feeds and the day the bot joined")
            check("&lt;b&gt;Beta&lt;/b&gt;" in sec and "<b>Beta" not in sec, "server names are escaped")
            check("reach right now (ID 902)" in sec, "a server Discord can't reach is listed by ID")
            check(sec.index("Alpha") < sec.index("Beta"), "in the bot's order (biggest first)")
            asked = len(SERVER_CALLS)
            for who, user in (("marked owner at login, but BOT_OWNER_ID is someone else now", dict(owner, id="43")),
                              ("BOT_OWNER_ID's id without the owner mark", dict(owner, is_owner=False))):
                r = guilds_page(user)
                check('id="bot-servers"' not in r.text and len(SERVER_CALLS) == asked, who + ": hidden, bot not asked")
            common.BOT_OWNER_ID = 0
            r = guilds_page(dict(owner, id="0"))
            check('id="bot-servers"' not in r.text, "BOT_OWNER_ID unset: nobody gets it")
            common.BOT_OWNER_ID = 42
            real_base, common.BOT_API_BASE = common.BOT_API_BASE, "http://127.0.0.1:9"
            try:
                r = guilds_page(owner)
            finally:
                common.BOT_API_BASE = real_base
            check('id="bot-servers"' in r.text and "The bot isn't answering right now" in r.text,
                  "bot unreachable: the owner is told, the page still loads")
        finally:
            common.BOT_OWNER_ID = real_owner

        print("stylesheet: its URL changes when the file does")
        css = (REPO / "webapp" / "static" / "tailwind.css").read_bytes()
        expected = __import__("hashlib").sha1(css).hexdigest()[:10]
        check(f'href="/static/tailwind.css?v={expected}"' in c.get("/guilds").text,
              "?v= is the file's hash, so browsers fetch the new one after an update")
        check(c.get(f"/static/tailwind.css?v={expected}").status_code == 200, "the URL serves the file")

        print("footer: the support server link")
        link = '<a href="https://discord.gg/feedsassa" target="_blank" rel="noopener"'
        check(common.templates.env.globals["support_server_url"] == "https://discord.gg/feedsassa",
              "read from SUPPORT_SERVER_URL")
        for path in ("/privacy", "/terms", "/guilds"):
            page = c.get(path).text
            check(link in page and ">Support server</a>" in page, "set: linked on " + path)
        common.templates.env.globals["support_server_url"] = None
        try:
            page = c.get("/privacy").text
            check("Support server" not in page and "discord.gg" not in page, "unset: no link")
        finally:
            common.templates.env.globals["support_server_url"] = "https://discord.gg/feedsassa"

        print("session key: never the public placeholder")
        for what, value in (("the .env.example placeholder", "your_random_secret_key_here"),
                            ("unset", None), ("blank", "   ")):
            key = common._session_key(value)
            check(len(key) == 64 and key != (value or "").strip() and key != common._session_key(value),
                  "%s: a new random key each time, never the given value" % what)
        check(common._session_key("  " + "k" * 40 + " ") == "k" * 40, "a real key is used as it is (trimmed)")
        check(common.WEBAPP_SECRET_KEY == "panel-test-secret", "this test's own key was kept")

        print("helpers")
        check(feed_rules.feed_videos_on({"embed_template": '{"video_followups": false}'}) is False
              and feed_rules.feed_videos_on({"embed_template": None}) is True
              and feed_rules.feed_videos_on({"embed_template": "not json"}) is True, "feed_videos_on")
        check(feed_rules.feed_adult_filter_on({"embed_template": '{"adult_filter": false}'}) is False
              and feed_rules.feed_adult_filter_on({"embed_template": None}) is True
              and feed_rules.feed_adult_filter_on({"embed_template": "not json"}) is True, "feed_adult_filter_on")
        check(feed_rules.feed_categories({"embed_template": '{"categories": ["X", " Y "]}'}) == ["X", "Y"], "json text")
        check(feed_rules.feed_categories({"embed_template": json.dumps(json.dumps({"categories": ["Z"]}))}) == ["Z"],
              "a JSON string holding the object")
        check(feed_rules.feed_categories({"embed_template": None}) == [] and
              feed_rules.feed_categories({"embed_template": "not json"}) == [], "no template, bad json")
finally:
    api.shutdown()
    asyncio.run(admin_sql(f'DROP DATABASE IF EXISTS "{DB_NAME}" WITH (FORCE)'))

check(AUTH["refused"] == [], "every other bot API request carried BOT_API_SECRET (%d in all)" % AUTH["ok"])
print(f"\nALL PASSED ({ok_count} checks)")
