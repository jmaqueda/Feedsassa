"""The adult filter: which entries count as marked adult (the feed's own marks,
the linked page, X, Steam, Bluesky, YouTube), what a marked entry's card loses,
and the /feeds buttons. IsThereAnyDeal's marks are in test_cr.py, the web
panel's checkbox in test_panel_feeds.py. No network: pages and APIs are faked.

    python tests/test_adult.py <repo>
"""
import asyncio
import email.utils
import json
import logging
import sys
import types

sys.path.insert(0, sys.argv[1] if len(sys.argv) > 1 else ".")

import discord
import feedparser

from core import feeds_adult as adult
from core import feeds_rss as rss
from core import feeds_thumbnails as th

logging.disable(logging.CRITICAL)
n = 0


def check(cond, label):
    global n
    n += 1
    if not cond:
        print("FAIL:", label)
        sys.exit(1)
    print("  ok:", label)


PIC = "https://cdn.example.com/pic.jpg"
OG = f'<meta property="og:image" content="{PIC}">'
TPL = {"cv2": True, "title": "{title}", "description": "{description}", "url": "{link}",
       "image": {"url": "{thumbnail}"}}
OFF = dict(TPL, adult_filter=False)
asked = []


def entry(link="https://site.example/post", title="T", extra="", desc="Text"):
    return feedparser.parse(f"""<?xml version="1.0"?><rss version="2.0" xmlns:media="http://search.yahoo.com/mrss/">
<channel><title>F</title><item><guid>g</guid><title><![CDATA[{title}]]></title><link>{link}</link>
<pubDate>{email.utils.formatdate()}</pubDate><description><![CDATA[{desc}]]></description>{extra}</item></channel></rss>""").entries[0]


def serve(pages=None, api=None, headers=None):
    """Pages by URL and API answers by the start of their URL; others fail.
    Answers kept from earlier checks are forgotten."""
    asked.clear()
    adult._answers.clear()

    def page(url, headers_sent=None, timeout=None, **kw):
        asked.append(url)
        if url not in (pages or {}):
            raise RuntimeError("HTTP 503")
        return types.SimpleNamespace(text=pages[url], raise_for_status=lambda: None,
                                     headers={"content-type": "text/html", **(headers or {})})

    def get_json(url, params=None):
        asked.append(url)
        for start, answer in (api or {}).items():
            if url.startswith(start):
                return answer
        raise RuntimeError("HTTP 503")

    th._get_page = lambda url, headers=None, timeout=None: page(url)
    adult._get_page = page
    adult._get_json = get_json


def card(e, tpl=TPL, feed_url="https://site.example/feed"):
    return rss._create_embed(e, {"name": "F", "feed_url": feed_url, "embed_template": tpl})


def hidden(e):
    return bool(e.get("_adult")) and not (e.get("image") or {}).get("url") and "_gallery_images" not in e \
        and "_video_url" not in e


def shown(e, url=PIC):
    return "_adult" not in e and (e.get("image") or {}).get("url") == url


def setting_tests():
    print("the setting")
    check(adult.filter_on(None) and adult.filter_on({}) and adult.filter_on({"adult_filter": True}),
          "on unless set to false")
    check(not adult.filter_on({"adult_filter": False}), "false turns it off")
    t = {"cv2": True}
    adult.set_filter(t, False)
    check(t == {"cv2": True, "adult_filter": False}, "off is stored")
    adult.set_filter(t, True)
    adult.set_filter(t, True)
    check(t == {"cv2": True}, "on is the default: nothing stored")


def feed_mark_tests():
    print("marks in the feed itself")
    page = {"https://site.example/post": OG}
    media = '<media:content url="https://cdn.example.com/m.jpg">{}</media:content>'
    for what, e in (
            ("Mastodon: media:rating adult", entry(extra=media.format('<media:rating scheme="urn:simple">adult</media:rating>'))),
            ("DeviantArt: media:rating adult, no scheme", entry(extra="<media:rating>adult</media:rating>")),
            ("media:adult", entry(extra="<media:adult>true</media:adult>")),
            ("category NSFW", entry(extra="<category>News</category><category>NSFW</category>")),
            ("category 18+", entry(extra="<category>18+</category>")),
            ("[NSFW] in the title", entry(title="[NSFW] New figure")),
            ("(R18) in the title", entry(title="New figure (R18)"))):
        serve(page)
        e2 = card(e)
        check(hidden(e2) and e2["title"] and e2["description"] == "Text", f"{what}: posted, without a picture")
        check(asked == [], f"{what}: no need to open the page")
        check(shown(card(e, OFF)), f"{what}: shown with the filter off")
    for what, e in (
            ("media:rating nonadult", entry(extra="<media:rating>nonadult</media:rating>")),
            ("category Adult Swim", entry(extra="<category>Adult Swim</category>")),
            ("category Adult (an audience, at libraries)", entry(extra="<category>Adult</category>")),
            ("a headline about NSFW content", entry(title="Platform bans NSFW games, 18+ label planned")),
            ("a title with [18]", entry(title="Episode list [18]")),
            ("no mark at all", entry())):
        serve(page)
        check(shown(card(e)), f"{what}: picture kept")


def page_mark_tests():
    print("marks on the linked page")
    url = "https://site.example/post"
    for what, html in (
            ("rating adult", '<meta name="rating" content="adult">'),
            ("rating mature, content first, single quotes", "<META content='Mature' name='rating'>"),
            ("rating without quotes", "<meta name=rating content=adult>"),
            ("the RTA label", '<meta name="RATING" content="RTA-5042-1996-1400-1577-RTA" />'),
            ("isFamilyFriendly false", '<meta itemprop="isFamilyFriendly" content="false">'),
            ("isFamilyFriendly false in JSON-LD", '<script type="application/ld+json">{"isFamilyFriendly": false}</script>'),
            ("... written as a schema.org link", '{"isFamilyFriendly":"http:\\/\\/schema.org\\/False"}'),
            ("og:restrictions:age 18+", '<meta property="og:restrictions:age" content="18+">')):
        serve({url: html + OG})
        check(hidden(card(entry())), f"{what}: no picture")
        check(shown(card(entry(), OFF)), f"{what}: shown with the filter off")
    for what, html in (
            ("rating general", '<meta name="rating" content="general">'),
            ("isFamilyFriendly true", '<meta itemprop="isFamilyFriendly" content="true">{"isFamilyFriendly": true}'),
            ("another meta tag saying adult", '<meta name="keywords" content="adult">'),
            ("og:restrictions:age 13+", '<meta property="og:restrictions:age" content="13+">'),
            ("the word adult in the article", "<p>rating: adult, isFamilyFriendly, 18+</p>"),
            ("itch.io's notice quoted on another site", '<div class="content_warning_widget base_widget">')):
        serve({url: html + OG})
        check(shown(card(entry())), f"{what}: picture kept")

    serve({url: OG}, headers={"rating": "RTA-5042-1996-1400-1577-RTA"})
    check(hidden(card(entry())), "a rating header: no picture")
    game = "https://dev.itch.io/game"
    serve({game: '<div id="content_warning_1" class="content_warning_widget base_widget">' + OG})
    check(hidden(card(entry(game))), "itch.io's 18+ notice: no picture")
    serve({game: OG})
    check(shown(card(entry(game))), "another itch.io game: picture kept")

    own = entry(extra='<media:thumbnail url="https://cdn.example.com/thumb.jpg"/>')
    serve({url: '<meta name="rating" content="adult">'})
    check(hidden(card(own)), "the feed's own thumbnail isn't used for a marked page either")
    serve({})
    check(shown(card(own), "https://cdn.example.com/thumb.jpg"), "page down: not marked, the feed's thumbnail is used")
    serve({url: '<meta name="rating" content="adult"><iframe src="https://www.youtube.com/embed/abcdefghijk"></iframe>'})
    check(hidden(card(entry())), "a marked page's video isn't posted")


def asked_once_tests():
    print("each site is asked once")
    x, api = "https://x.com/user/status/123", "https://api.fxtwitter.com/user/status/123"
    serve(api={api: {"tweet": {"possibly_sensitive": True}}})
    check(all(hidden(card(entry(x))) for _ in range(30)) and asked == [api], "30 servers with the same marked post: one request")
    W, article = "https://www.youtube.com/watch?v=abcdefghijk", "https://site.example/post"
    embed = OG + '<iframe src="https://www.youtube.com/embed/abcdefghijk"></iframe>'
    serve({article: embed, W: '<meta itemprop="isFamilyFriendly" content="false">'})
    check(all("_video_url" not in card(entry()) for _ in range(3)) and asked.count(W) == 1, "an article's video: one request")
    serve({article: embed, W: OG})
    check(all(card(entry())["_video_url"] == W for _ in range(3)) and asked.count(W) == 1, "an unmarked one too")
    serve()
    check(adult.link_mark(x) is None and adult.link_mark(x) is None and asked == [api, api], "a failed request is tried again")
    serve(api={api: {"tweet": {"possibly_sensitive": True}}})
    adult.link_mark(x)
    when, mark = adult._answers[x]
    adult._answers[x] = (when - adult._ANSWER_KEPT_FOR - 1, mark)
    adult.link_mark(x)
    check(asked == [api, api], "and an answer older than an hour is asked for again")
    for i in range(adult._ANSWERS_MAX + 50):
        adult._ask(f"https://example.com/{i}", lambda url: None)
    check(len(adult._answers) == adult._ANSWERS_MAX, f"at most {adult._ANSWERS_MAX} answers are kept")


def site_tests():
    print("X")
    x = entry("https://x.com/user/status/123", extra='<media:thumbnail url="https://cdn.example.com/thumb.jpg"/>')
    api = "https://api.fxtwitter.com/user/status/123"
    fix = "https://fixupx.com/user/status/123/en"
    serve(api={api: {"tweet": {"possibly_sensitive": True}}})
    check(hidden(card(x)) and asked == [api], "marked sensitive: no link, no picture")
    check(hidden(card(x, dict(TPL, video_followups=False))), "the same with Videos off")
    asked.clear()
    check(card(x, OFF)["_video_url"] == fix and asked == [], "filter off: the link, X isn't asked")
    serve(api={api: {"tweet": {"possibly_sensitive": False}}})
    check(card(x)["_video_url"] == fix, "not sensitive: the link as before")
    for what, answers in (("no answer", {}), ("an unknown post", {api: {"code": 404, "tweet": None}}),
                          ("an answer that isn't an object", {api: []})):
        serve(api=answers)
        check(card(x)["_video_url"] == fix, f"{what}: counts as not marked")

    print("Steam")
    steam = "https://store.steampowered.com/api/appdetails"
    news = "https://store.steampowered.com/news/app/42/view/1"

    def codes(*ids):
        return {steam: {"42": {"success": True, "data": {"content_descriptors": {"ids": list(ids)}}}}}
    for ids, adult_game in (((1, 3, 4, 5), True), ((4,), True), ((1, 2, 5), False), ((), False)):
        serve({news: OG}, codes(*ids))
        e = card(entry(news))
        check(hidden(e) if adult_game else shown(e), f"content codes {ids}: picture {'left out' if adult_game else 'kept'}")
    for what, answer in (("no data", {"42": {"success": True, "data": []}}), ("unknown game", {"42": {"success": False}}),
                         ("no answer", None)):
        serve({news: OG}, {steam: answer})
        check(shown(card(entry(news))), f"{what}: counts as not marked")
    group = "https://store.steampowered.com/news/group/7/view/1"
    serve({group: OG})
    check(shown(card(entry(group))) and asked == [group], "news that isn't about one game: nothing to ask")

    print("Bluesky")
    post_url = "https://bsky.app/profile/did:plc:abc/post/xyz"

    def bluesky(labels=(), account=()):
        post = {"labels": [{"val": v} for v in labels], "author": {"labels": [{"val": v} for v in account]},
                "embed": {"$type": "app.bsky.embed.images#view",
                          "images": [{"fullsize": f"https://cdn.bsky.app/{i}.jpg"} for i in (1, 2)]}}
        calls = []

        def get(url, params=None, timeout=None):
            calls.append(params)
            return types.SimpleNamespace(raise_for_status=lambda: None, json=lambda: {"thread": {"post": post}})
        th.requests = types.SimpleNamespace(get=get)
        return calls
    saved = th.requests
    serve({})
    calls = bluesky()
    e = card(entry(post_url))
    check(shown(e, "https://cdn.bsky.app/1.jpg") and e["_gallery_images"] == [f"https://cdn.bsky.app/{i}.jpg" for i in (1, 2)],
          "every picture of the post")
    check(len(calls) == 1 and asked == [], "with one request")
    bluesky(["!no-unauthenticated", "spam"])
    check("_gallery_images" in card(entry(post_url)), "other labels don't matter")
    for what, labels in (("a label on the post", (["porn"], [])), ("a label on the account", ([], ["sexual"]))):
        bluesky(*labels)
        check(hidden(card(entry(post_url))), f"{what}: no pictures")
        check(len(card(entry(post_url), OFF)["_gallery_images"]) == 2, f"{what}: shown with the filter off")
    th.requests = saved


def video_tests():
    print("YouTube")
    W = "https://www.youtube.com/watch?v=abcdefghijk"
    channel = "https://www.youtube.com/feeds/videos.xml?channel_id=UC1"
    marked, fine = ('<meta itemprop="isFamilyFriendly" content="%s">' % v + OG for v in ("false", "true"))
    serve({W: marked})
    check(hidden(card(entry(W), feed_url=channel)), "a channel's age-restricted video: a card instead of the player")
    e = card(entry(W), OFF, channel)
    check(e["_video_url"] == W and e["_video_only"], "filter off: the player")
    serve({W: fine})
    check(card(entry(W), feed_url=channel)["_video_only"], "another video: the player")

    article = "https://site.example/post"
    embed = OG + '<iframe src="https://www.youtube.com/embed/abcdefghijk"></iframe>'
    serve({article: embed, W: marked})
    e = card(entry())
    check(shown(e) and "_video_url" not in e, "an article with an age-restricted video: its picture, not the video")
    check(card(entry(), OFF)["_video_url"] == W, "filter off: both")
    serve({article: embed, W: fine})
    check(card(entry())["_video_url"] == W, "another video: both")
    serve({article: embed})
    check(card(entry())["_video_url"] == W, "the video's page is down: counts as not marked")


async def posting_tests():
    print("posting")
    from cogs.feeds import FeedCog
    sent = []

    class Hook:
        async def send(self, **kw):
            sent.append(kw)
            return types.SimpleNamespace(id=len(sent))

    async def hook(*a, **k):
        return Hook()

    async def none(*a, **k):
        return None
    stub = types.SimpleNamespace(log=logging.getLogger("t"), _get_session=none, get_or_create_webhook=hook,
                                 bot=types.SimpleNamespace(db=types.SimpleNamespace(
                                     feeds=types.SimpleNamespace(mark_entry_posted=none))))
    stub._post_video_followup = types.MethodType(FeedCog._post_video_followup, stub)
    stub._post_raw_video_url = types.MethodType(FeedCog._post_raw_video_url, stub)
    ch = types.SimpleNamespace(id=5, guild=types.SimpleNamespace(id=1))
    gif = "https://i.imgur.com/abc.gifv"

    def ready(e, **more):
        return dict(card(e, **more), guid="g", entry_link=e.link, is_update=False)

    def pictures(kw):
        return [i for i in kw["view"].walk_children() if isinstance(i, discord.ui.MediaGallery)]
    serve({"https://site.example/post": OG})
    cfg = {"id": 1, "name": "F", "embed_template": TPL}
    e = entry(title="[NSFW] Clip", desc=f'See <a href="{gif}">it</a>')
    await FeedCog._post_cv2(stub, 1, cfg, ch, [ready(e)])
    check(len(sent) == 1 and sent[0].get("view") and not pictures(sent[0]), "a marked entry with a GIF: one card, no picture")
    sent.clear()
    await FeedCog._post_cv2(stub, 1, dict(cfg, embed_template=OFF), ch, [ready(e, tpl=OFF)])
    check([kw.get("content") for kw in sent] == [gif], "filter off: the GIF as before")
    sent.clear()
    await FeedCog._post_embeds(stub, 1, cfg, ch, [ready(e)])
    check(len(sent) == 1 and not sent[0]["embed"].image.url, "a classic embed: no picture")

    from core import feeds_video as fv
    story = "https://www.crunchyroll.com/news/latest/2026/12/16/x"
    W = "https://www.youtube.com/watch?v=abcdefghijk"
    real, calls = fv.resolve_site_video, []

    async def resolve(link, session):
        calls.append(link)
        return W
    fv.resolve_site_video = resolve
    for what, value, tpl, want in (("age-restricted", "false", TPL, [None]), ("not restricted", "true", TPL, [None, W]),
                                   ("age-restricted, filter off", "false", OFF, [None, W])):
        sent.clear()
        serve({story: OG, W: f'<meta itemprop="isFamilyFriendly" content="{value}">'})
        await FeedCog._post_cv2(stub, 1, dict(cfg, embed_template=tpl), ch, [ready(entry(story), tpl=tpl)])
        check([kw.get("content") for kw in sent] == want, f"a Crunchyroll story's video, {what}")
    sent.clear(), calls.clear()
    await FeedCog._post_cv2(stub, 1, cfg, ch, [ready(entry(story, title="[NSFW] x"))])
    check(len(sent) == 1 and calls == [], "a marked story: its video isn't looked up")
    fv.resolve_site_video = real


# ── /feeds ───────────────────────────────────────────────────────────

def interaction(admin=True):
    it = types.SimpleNamespace(views=[], refused=None, notices=[])

    async def edit(view=None, **kw):
        it.views.append(view)

    async def send(text=None, **kw):
        it.refused = text or kw.get("view")

    async def notice(view=None, **kw):
        it.notices.append(view)

    async def nothing(**kw):
        pass
    it.user = types.SimpleNamespace(id=7, guild_permissions=types.SimpleNamespace(administrator=admin))
    it.guild = types.SimpleNamespace(id=1, get_channel=lambda cid: None)
    it.response = types.SimpleNamespace(edit_message=edit, send_message=send, defer=nothing)
    it.followup = types.SimpleNamespace(send=notice)
    it.edit_original_response = edit
    return it


class Cog:
    def __init__(self, feed=None):
        self.feed, self.updates, self.added, self.stats = feed, [], [], {}
        self.bot = types.SimpleNamespace(get_guild=lambda gid: None)

    async def update_feed(self, guild_id, name, updates, actor=None):
        self.updates.append(updates)
        self.feed = {**self.feed, **updates}
        return True

    async def add_feed(self, guild_id, feed, actor=None):
        self.added.append(feed)
        return True

    async def get_guild_feeds(self, guild_id):
        return [self.feed] if self.feed else []

    async def get_feed_fresh(self, guild_id, name):
        return self.feed

    async def feed_limit_problem(self, guild_id):
        return None


def texts(view):
    return " ".join(i.content for i in view.walk_children() if isinstance(i, discord.ui.TextDisplay))


def button(view, start):
    return next(i for i in view.walk_children() if isinstance(i, discord.ui.Button) and i.label.startswith(start))


async def feeds_command_tests():
    print("/feeds: an existing feed")
    from core import feeds_add, feeds_dashboard as fd
    feed = {"name": "F", "feed_url": "https://site.example/feed", "channel_id": 5, "color": 1,
            "embed_template": {"cv2": True, "categories": ["Anime"], "video_followups": False}}
    view = fd.FeedDetailLayout(None, None, feed)
    check("Adult filter: on" in texts(view), "the feed's settings say it's on")
    view.to_components()  # raises if layout limits are violated
    cog, it = Cog(dict(feed)), interaction()
    await fd._AdultFilterButton(cog, feed).callback(it)
    check(cog.updates[-1] == {"embed_template": dict(feed["embed_template"], adult_filter=False)},
          "turned off, the rest of the template kept")
    check("adult_filter" not in feed["embed_template"], "the cached feed isn't changed in place")
    check("Adult filter: off" in texts(it.views[-1]) and button(it.views[-1], "🔞").label == "🔞 Turn adult filter on",
          "the settings show it")
    check("age-restricted channel" in texts(it.notices[-1]), "the notice names the channel it needs")
    it = interaction(admin=False)
    await fd._AdultFilterButton(cog, cog.feed).callback(it)
    check(len(cog.updates) == 1 and "administrator" in it.refused, "only admins can change it")
    await fd._EditModal(cog, cog.feed).on_submit(interaction())
    check(cog.updates[-1]["embed_template"].get("adult_filter") is False, "the Edit form keeps it off")
    await fd._AdultFilterButton(cog, cog.feed).callback(interaction())
    check("adult_filter" not in cog.updates[-1]["embed_template"], "turned on again: key removed")

    print("/feeds: adding a feed")
    for what, make in (("RSS", lambda cog: fd.FeedAddLayout(cog)),
                       ("Bluesky", lambda cog: feeds_add._PreviewLayout(
                           cog, "@a.b", "https://bsky.app/profile/a.b/rss", None))):
        for presses, stored in ((0, None), (1, False), (2, None)):
            cog = Cog()
            view = make(cog)
            view.name, view.feed_url, view.channel_id = "F", getattr(view, "feed_url", None) or "https://site.example/feed", 5
            view.to_components()
            it = interaction()
            for _ in range(presses):
                await button(view, "🔞").callback(it)
            label = button(view, "🔞").label
            await button(view, "✅").callback(interaction())
            got = cog.added[0]["embed_template"].get("adult_filter")
            check(got is stored and label == f"🔞 Adult filter: {'off' if stored is False else 'on'}",
                  f"{what}, pressed {presses}x: {label[2:]}, saved that way")
        check(it.views[-1] is view and "age-restricted channel" in texts(view), f"{what}: the screen explains it")
        payload = json.dumps(view.to_components())
        check('"default_values": [{"id": 5, "type": "channel"}]' in payload, f"{what}: the picked channel stays picked")


async def main():
    setting_tests()
    feed_mark_tests()
    page_mark_tests()
    site_tests()
    asked_once_tests()
    video_tests()
    await posting_tests()
    await feeds_command_tests()
    print(f"\nALL PASSED ({n} checks)")


asyncio.run(main())
