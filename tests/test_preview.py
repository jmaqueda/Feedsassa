"""The /feeds add-flow preview: it posts through the feed's own channel webhook
and cleans up the "Preview-*" webhooks earlier versions left behind.

Run: python tests/test_preview.py /path/to/Tausendsassa
"""
import asyncio
import sys
import types
from pathlib import Path

REPO = Path(sys.argv[1]).resolve()
sys.path.insert(0, str(REPO))

import discord
from aiohttp import web

from core.feeds_add import _PreviewLayout, remove_preview_webhooks
from core.feeds_rss import DESCRIPTION_MAX_CHARS
from core import net_guard

# The test's feed is served from 127.0.0.1, which the bot refuses to fetch
# (core.net_guard; tests/test_net_guard.py): count only that address as public.
_is_public = net_guard.is_public
net_guard.is_public = lambda address: address == "127.0.0.1" or _is_public(address)

ok_count = 0
BOT = types.SimpleNamespace(id=1)
ADMIN = types.SimpleNamespace(id=7, display_name="Admin")
OTHER = types.SimpleNamespace(id=2)

RSS = """<?xml version="1.0"?><rss version="2.0"><channel><title>T</title>
<item><title>First entry</title><link>https://example.com/1</link>
<description>{desc}</description></item></channel></rss>""".format(desc="word " * 300)


def check(cond, msg):
    global ok_count
    if not cond:
        raise AssertionError(msg)
    ok_count += 1
    print("  ok -", msg)


def http_error(status):
    return discord.HTTPException(types.SimpleNamespace(status=status, reason="x"), "boom")


class Hook:
    def __init__(self, name, user, fail_delete=False):
        self.name, self.user, self.fail_delete, self.deleted = name, user, fail_delete, False

    async def delete(self, reason=None):
        if self.fail_delete:
            raise http_error(404)
        self.deleted = True


class Channel:
    def __init__(self, hooks, fail=False):
        self.id, self.mention, self.hooks, self.fail = 42, "<#42>", hooks, fail

    async def webhooks(self):
        if self.fail:
            raise discord.Forbidden(types.SimpleNamespace(status=403, reason="Forbidden"), "Missing Permissions")
        return list(self.hooks)


class Msg:
    def __init__(self):
        self.deleted = False

    async def delete(self):
        self.deleted = True


class FeedHook:
    def __init__(self):
        self.sent = []

    async def send(self, **kw):
        m = Msg()
        self.sent.append((kw, m))
        return m


def interaction(channel):
    followups = []

    async def defer(**kw):
        pass

    async def send_message(content=None, **kw):
        followups.append(content)

    async def followup_send(content=None, **kw):
        followups.append(content)

    inter = types.SimpleNamespace(
        guild=types.SimpleNamespace(get_channel=lambda cid: channel if cid == channel.id else None),
        client=types.SimpleNamespace(user=BOT),
        user=ADMIN,
        response=types.SimpleNamespace(defer=defer, send_message=send_message),
        followup=types.SimpleNamespace(send=followup_send),
    )
    return inter, followups


async def main():
    print("remove_preview_webhooks")
    mine, theirs, feed = Hook("Preview-ANN", BOT), Hook("Preview-ANN", OTHER), Hook("ANN", BOT)
    gone = Hook("Preview-X", BOT, fail_delete=True)
    n = await remove_preview_webhooks(Channel([mine, theirs, feed, gone]), BOT)
    check(n == 1 and mine.deleted, "removes the bot's own Preview-* webhook")
    check(not theirs.deleted and not feed.deleted,
          "keeps other users' webhooks and the feed's own webhook")
    check(await remove_preview_webhooks(Channel([mine], fail=True), BOT) == 0,
          "no Manage Webhooks: nothing removed, no exception")

    app = web.Application()
    app.router.add_get("/feed", lambda r: web.Response(text=RSS, content_type="application/rss+xml"))
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    url = f"http://127.0.0.1:{site._server.sockets[0].getsockname()[1]}/feed"

    try:
        print("the preview uses the feed's channel webhook")
        old = Hook("Preview-ANN", BOT)
        channel = Channel([old])
        feed_hook = FeedHook()
        asked = []

        async def get_or_create(ch, name, actor=None):
            asked.append((ch.id, name, actor))
            return feed_hook

        cog = types.SimpleNamespace(get_or_create_webhook=get_or_create)
        layout = _PreviewLayout(cog, "rss", "ANN", url, "https://example.com/a.png", "ANN")
        layout.channel_id = channel.id
        inter, followups = interaction(channel)
        await layout.create_preview(inter)
        check(asked == [(42, "ANN", ADMIN)],
              "asks the cog for the channel's feed webhook, naming the admin for the Log: %s" % asked)
        check(old.deleted, "removes a leftover Preview-* webhook first")
        check(len(feed_hook.sent) == 1 and feed_hook.sent[0][0]["username"] == "ANN"
              and feed_hook.sent[0][0]["avatar_url"] == "https://example.com/a.png",
              "posts under the feed's name and avatar")
        check(followups and followups[-1].startswith("✅ Preview sent"), "tells the admin it worked")
        texts = [getattr(i, "content", "") for i in feed_hook.sent[0][0]["view"].walk_children()]
        desc = [t for t in texts if t.startswith("word")]
        check(desc and len(desc[0]) <= DESCRIPTION_MAX_CHARS + 5 and desc[0].endswith("[...]"),
              "the preview cuts the description like a posted card (%d chars)" % len(desc[0] if desc else ""))

        first = feed_hook.sent[0][1]
        await layout.create_preview(inter)
        check(first.deleted and len(feed_hook.sent) == 2 and layout.preview_msg is feed_hook.sent[1][1],
              "a second preview replaces the first message")
        check(len(asked) == 2, "and reuses the webhook instead of making another")

        print("no webhook permission")

        async def none(ch, name, actor=None):
            return None

        layout = _PreviewLayout(types.SimpleNamespace(get_or_create_webhook=none), "rss", "ANN", url, None, "ANN")
        layout.channel_id = channel.id
        inter, followups = interaction(channel)
        await layout.create_preview(inter)
        check(followups and "Manage Webhooks" in followups[-1] and layout.preview_msg is None,
              "says which permission is missing: %r" % followups[-1:])
    finally:
        await runner.cleanup()

    print(f"\nAll {ok_count} checks passed.")


asyncio.run(main())
