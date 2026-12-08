# Feedsassa (code name: Tausendsassa) — Discord news-feed bot

A fork of [spa1teN/Tausendsassa](https://github.com/spa1teN/Tausendsassa)
trimmed to **news feeds, feedback and the web panel** (map, calendar and
moderation removed). discord.py 2.7.1, PostgreSQL 16 via asyncpg, FastAPI web
panel, Docker Compose. The web panel's header, login page and default tab title
say "Feedsassa"; its footer credits Tausendsassa and its creator (keep that).
Code, containers and the bot's own messages still say "Tausendsassa".

`upstream` (spa1teN) has pushing disabled; `origin` is jmaqueda/Feedsassa.

## Layout

```
bot.py                 startup, logging (LOG_LEVEL), default intents, cog list
cogs/feeds.py          FeedCog: poll loop, posting (CV2 + legacy embeds), health,
                       webhooks, feed CRUD used by /feeds, Log events
cogs/feedback.py       /feedback, FeedCardFeedbackButton registration, DM listener
cogs/help.py           /help (body from resources/commands.md)
core/feeds_rss.py      fetch (conditional GET), parse, per-guild posting decision,
                       category filter, templates
core/feeds_cv2.py      CV2 LayoutView card builder, gallery/image helpers
core/feeds_dashboard.py, core/feeds_add.py   /feeds dashboard, edit/categories
                       modals, add flow
core/feeds_video.py    YouTube / X follow-up detection
core/feeds_thumbnails.py   og:image and feed image extraction
core/feedback_menu.py  feedback menu + FeedCardFeedbackButton (DynamicItem)
core/feed_events.py    web panel Log recording + change descriptions
core/api_server.py     internal aiohttp API :8090 for the web panel: a server's
                       text channels, admin check, feedback reply by DM
core/status_reporter.py   data/status.json health snapshot (gateway, counters,
                       recent warnings); nothing reads it, `cat` it to check
core/colors.py         colour parser (names / "R, G, B" / hex); also copied
                       into the webapp image
db/schema.sql          fresh-install schema (9 tables)
db/migrations/         001 drop removed-feature tables (optional), 002 bot_events,
                       003 UNIQUE (guild_id, guid) on posted_entries,
                       004 clear feeds.webhook_url, drop analytics,
                       005 drop guild_timezones and entry_hashes (optional)
db/repositories/       per-table query classes (feeds, feedback, events, ...)
webapp/main.py         FastAPI panel: OAuth2, dashboard, feed/feedback routes,
                       Log card, legal pages (webapp/legal.py)
tests/                 standalone scripts: python tests/test_x.py <repo>
deploy/setup-ubuntu.sh install/update on Ubuntu with a Cloudflare Tunnel
                       (DEPLOY.md); safe to re-run, never overwrites .env;
                       backs up before updating, re-runs itself when the
                       pull changed it; tests source it (main is guarded)
deploy/backup.sh       pg_dump to /var/backups/feedsassa; cron runs a root-owned
                       copy at /usr/local/sbin/feedsassa-backup
```

Deployment invariants: the panel binds to `127.0.0.1` only (published Docker
ports bypass UFW); the bot image's UID is pinned to 1000 because the setup
script chowns the mounted `logs/` and `data/` to it; cron never runs files
from the clone as root. Every service uses the `x-logging` anchor (json-file,
3 × 10 MB); the setup script prunes the project's unused images (by compose
project label) and build cache older than a week after each update.

## Key invariants

- **CV2 cards**: all new feeds get `embed_template = {"cv2": true, ...}`
  (`FeedCog.add_feed`, and the panel's create route). Without a template the
  bot falls back to a legacy embed from an empty template.
- **One colour per feed**: the effective colour is the `color` column, else
  `embed_template.color`, else `0x3498DB` (`FeedCog._feed_to_dict`,
  `feeds_dashboard._feed_color`, `webapp.main.feed_color`). Writers keep both
  in sync: add/update in the cog copy the template colour into the column; the
  panel writes the column and the template's colour key.
- **Category filter**: `embed_template.categories` (list, or comma string),
  case-insensitive, applied before `max_items`. Rebuilding a template (Edit
  modal) must keep `cv2`, `categories` and `video_followups`; the panel changes
  only the `categories`, `color` and `video_followups` keys in SQL.
- **Videos setting**: `embed_template.video_followups`, absent = on, only
  `false` turns it off (`feeds_video.followups_on`; the panel's copy is
  `webapp.main.feed_videos_on`). Off: no YouTube or X follow-up, the card keeps
  its image, and YouTube channel feeds post cards instead of the player. GIF
  hosts (Imgur, Giphy, Tenor) are not affected. Set with the `/feeds` Videos
  button or the panel checkbox; Log wording "video follow-ups on/off".
- **Disabled feeds stay cached**: the cog loads feeds with
  `get_guild_feeds(..., enabled_only=False)`; the poll loop skips disabled
  feeds itself. (The repository's default is enabled-only.)
- **Feed card Feedback button** is a `DynamicItem` matching
  `feed_cv2_feedback:<guild_id>`, registered once in `FeedbackCog.cog_load`, so
  it works on cards posted before a restart and cards hold no per-message view.
- **Health**: a fetch that returns nothing (HTTP error, unparseable body,
  network error) counts as a failed poll; the reason is in
  `feeds_rss.last_fetch_error`. In-memory failure counts start from
  `feeds.failure_count`. Fetch failures never turn a feed off; 3 consecutive
  *delivery* failures (channel gone, no Manage Webhooks, nothing posted) set
  `enabled = false` (`FeedCog._record_delivery_failure`). The bot deletes
  feeds itself only when it leaves a server (`on_guild_remove`).
- **Feed alerts**: `FeedCog._notify_monitor` posts to the server's
  `feed_monitor_channels` row when a feed can't be fetched 3 polls in a row,
  fails its first delivery, is turned off, or fetches/posts again; same server
  only, no mentions, never raises (any error is a warning). Set in the panel's
  Server Settings card.
- **Webhook URLs never reach the panel** (they hold a token): the dashboard
  query doesn't select them and the forms have no webhook or bot-name field.
  Nothing writes `feeds.webhook_url` (migration 004 emptied it); the bot's own
  webhooks are in `webhook_cache`. No usage analytics are collected.
  The `/feeds` preview posts through the feed's own channel webhook
  (`FeedCog.get_or_create_webhook`, with the admin as the Log entry's actor)
  and first removes old `Preview-*` webhooks the bot made.
- **No privileged intents**: `discord.Intents.default()`. DM content still
  arrives. The API's DM route falls back to `fetch_user()`.
- **A feed posts only inside its own server**: `bot.get_channel()` searches
  every server, so the poller (`FeedCog._delivery_channel`, via `_guild_id_of`)
  rejects a channel of another server, and the panel only stores text channels
  of the server being edited (`webapp.main._checked_channel`, via the bot API).
- **Panel access is re-checked**: the session's server list is from login
  (7-day cookie); every server page and change asks the bot
  (`/api/bot/guild/{id}/admin/{user}`) whether the user is still an admin,
  falling back to the session list only if the bot can't answer (unreachable,
  or Discord's member lookup failed). The bot's "guild not found" refuses.
- **The panel never fetches internal addresses**: `/api/validate/feed-url`
  needs a login, allows only http(s) to public IPs, connects to the address it
  checked (`_public_addresses`; no second DNS lookup) and doesn't follow
  redirects. The panel serves no `/docs`, `/redoc` or `/openapi.json`. Template values never go into inline JavaScript (use `data-`
  attributes).
- **Anonymous feedback stays anonymous**, in logs too: no user IDs in the
  feedback menu's or the interaction trace's debug lines.

## Web panel Log (`bot_events`)

One table, written by the bot (`core/feed_events.record`) and the panel
(`webapp.main._log_event`); each row has guild, feed (id + name), level
(info/warning/error), kind, message, actor (id, name) and source
(bot/discord/panel). Kinds: `fetch_failing`, `fetch_recovered`,
`delivery_failed`, `delivery_recovered`, `feed_auto_disabled`, `post_failed`,
`read_failed`, `video_failed`, `webhook_created`,
`feed_added`, `feed_updated`, `feed_enabled`, `feed_disabled`, `feed_deleted`,
`feedback_updated`, `feedback_replied`, `settings_updated`. Older rows may
have `feed_auto_deleted` (before feeds were turned off instead) or
`publish_failed` (before crosspost was removed).

- Recording never raises; without the table the bot warns once and stops.
- Panel entries are written after the change on their own connection.
- Never put webhook URLs in messages (they contain a token); a save that
  changes nothing writes nothing. Entries older than 30 days are pruned weekly.
- `/feeds` actions pass `actor=interaction.user` to `add_feed` /
  `update_feed` / `remove_feed`.

## Feed posting

Card layout: `## [title](url)`, byline with a dynamic timestamp, description
(cut to 500 chars in `feeds_rss._create_embed`, boilerplate stripped),
MediaGallery, then Open + Feedback buttons.
Posted through a per-channel webhook with the feed's name and avatar; falls back
to the bot user if webhooks are denied.

- **RSS/Atom**: thumbnail from OpenGraph or media tags.
- **Reddit**: `/new.rss`; `i.redd.it` full-res images; galleries via the Reddit
  JSON API with the cookie in `COOKIES_PATH` if present.
- **Bluesky**: `get_image_urls()` for all post images.
- **BBC**: `/976/` upscaled CDN images.
- **Anime News Network**: og:image is behind Cloudflare, so hosts in
  `feeds_cv2.ATTACH_IMAGE_HOSTS` are downloaded and uploaded as attachments
  (dropped on failure).
- **Placeholder og:images** (<200px, favicon/apple-touch-icon paths) are ignored
  in favour of the feed's own `media:thumbnail` (e.g. Crunchyroll News).
- **YouTube**: a bare-URL follow-up after the card (new posts only); found via
  the entry, embedded players on the article page, or the Crunchyroll stories
  API. YouTube channel feeds post the player alone. None of this with the
  feed's Videos setting off (see Key invariants).
- **X/Twitter**: links to x.com/twitter.com status get a FxEmbed follow-up
  (`feeds_video.X_FIX_DOMAIN`), unless the Videos setting is off.
- **RedGifs**: a normal card (other GIF hosts such as Imgur, Giphy and Tenor
  post the bare URL for Discord's own player).

## Feedback in the panel

Each feedback card lists its DM thread (`feedback_messages`): text, time and
images. Images are served by `/guild/{id}/feedback/messages/{mid}/image` only
for PNG, JPEG, GIF and WebP, scoped to the server, with `nosniff` and a
sandbox CSP. A user's DM marks the feedback unread; a status change or reply
in the panel marks the thread's incoming messages read. A DM is filed under
the feedback an admin last replied to, or the user's newest feedback if that
is more recent (`FeedbackRepository.get_thread_for_dm`), never just the newest
feedback from any server.

## Configuration

See `.env.example`. Required: `DISCORD_TOKEN`, `DB_PASSWORD`, `BOT_OWNER_ID`;
for the panel `DISCORD_CLIENT_ID`, `DISCORD_CLIENT_SECRET`, `WEBAPP_SECRET_KEY`,
`WEBAPP_BASE_URL` (OAuth redirect `<WEBAPP_BASE_URL>/auth/callback`). Compose
interpolates every service, so panel variables need placeholders even when only
the bot runs. `LOG_LEVEL=DEBUG` turns on debug logs for the bot's own loggers
(`tausendsassa.*`, `core.*`) and the panel's `webapp` logger; discord.py,
aiohttp and uvicorn stay as they are. Logs never contain tokens, cookies,
webhook URLs or the IDs of anonymous feedback senders.
`WEBAPP_PORT` (default 8081) is the panel's port on `127.0.0.1`;
`COMPOSE_PROFILES=tunnel` plus `CLOUDFLARE_TUNNEL_TOKEN` starts the cloudflared
container (route the hostname to `http://webapp:8081`).
`LEGAL_CONTACT`, `LEGAL_LOCATION` and `LEGAL_BACKUPS` replace the placeholders
on the panel's /privacy and /terms (`webapp/legal.py`); unset, they show.
`RSS_MAX_POST_AGE_SECONDS` (default 86400, at least 60) skips new entries older
than that. `HTTP_TIMEOUT` (seconds) limits each feed request, except URLs
containing bluesky, bbc or postillon, which get 90
(`config.feed_specific_timeouts`). Slash commands sync globally at startup.
The `{published_custom}` template value is in Europe/Berlin time.

`.env` is git-ignored and must never be committed.

## Testing

```bash
docker run --rm -v "$PWD:/src:ro" -w /src -e PYTHONPATH=/src -e DISCORD_TOKEN=dummy.dummy.dummy \
  tausendsassa-bot python tests/test_events.py /src
```

`test_ann.py` (category filter, ANN images, /feeds modals), `test_cr.py`
(placeholder og:images), `test_video.py` (YouTube/X follow-ups, posting, the
Videos setting and its /feeds button),
`test_health.py` (fetch health), `test_events.py` (Log, audit, toggles, colours,
auto-disable, feed alerts), `test_preview.py` (/feeds preview webhook),
`test_security.py` (server boundaries, startup checks), `test_legal.py`
(/privacy and /terms take the LEGAL_* settings), `test_panel_template.py`
(the panel's new-feed template matches `feeds_config.new_feed_template`; reads
`webapp/main.py`'s source), `test_commands.py` (slash commands are registered
for server installs and server channels only, not User Install or DMs).
`test_panel_feeds.py` (panel feed forms: categories, colour, Videos, Log
entries, scalar templates) runs in the webapp image against a Postgres it can
create and drop its own database on; it prints SKIPPED in the bot image or
without `PANEL_TEST_DB_HOST` (commands in its docstring). It drives the panel
with Starlette's TestClient, a session cookie signed with
`itsdangerous.TimestampSigner(WEBAPP_SECRET_KEY)` and a fake bot API; do the
same, on a throwaway database, for other panel routes that write.

## Known limitations

- Reddit's JSON API is blocked from datacenter IPs without a `reddit_session`
  cookie, so galleries need `cookies.txt`.
- Feeds feedparser flags as malformed ("bozo"), such as Latin-1 feeds, are
  rejected and count as failing.
- Single buttons in a CV2 ActionRow are always left-aligned; containers allow
  5 items.
