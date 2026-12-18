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
cogs/feeds.py          FeedCog: its state, feed CRUD used by /feeds, the poll and
                       cleanup loops, listeners, /feeds; inherits the three below
                       (their methods are FeedCog's: tests and callers use
                       `FeedCog.<method>` wherever it's written)
cogs/feeds_posting.py  FeedPosting: posting (CV2 + legacy embeds), follow-ups,
                       Post latest, delivery and retries, NO_MENTIONS
cogs/feeds_health.py   FeedHealth: failed deliveries, turning feeds off, feed
                       alerts and owner DMs, deleted channels, which channel a
                       feed may post to (`_delivery_channel`), _guild_id_of
cogs/feeds_webhooks.py FeedWebhooks: each channel's webhook and its cache
cogs/feedback.py       /feedback, FeedCardFeedbackButton registration, DM listener
cogs/help.py           /help (body from resources/commands.md)
cogs/owner.py          /servers, the bot owner's command, in OWNER_GUILD_ID only;
                       OwnerAlerts: joins and leaves in OWNER_ALERT_CHANNEL_ID
core/feeds_rss.py      fetch (conditional GET), parse, per-guild posting decision,
                       category filter, templates
core/feeds_cv2.py      CV2 LayoutView card builder, gallery/image helpers
core/feeds_dashboard.py, core/feeds_add.py   /feeds dashboard, edit/categories
                       modals, add flow
core/feeds_video.py    YouTube / X follow-up detection
core/feeds_thumbnails.py   og:image and feed image extraction
core/feeds_adult.py    the adult filter: is an entry marked as adult by its site
core/html_tags.py      tags and attributes of pages and feed texts, in one pass
core/feedback_menu.py  feedback menu + FeedCardFeedbackButton (DynamicItem)
core/feed_events.py    web panel Log recording + change descriptions
core/api_server.py     internal aiohttp API :8090 for the web panel: a server's
                       text channels, admin check, feedback reply by DM,
                       post a feed's latest entry, the servers the bot is in;
                       every request needs BOT_API_SECRET (see Key invariants)
core/bot_servers.py    the servers the bot is in, for /servers and the panel;
                       the owner's join/leave alert text
core/status_reporter.py   data/status.json health snapshot (gateway, counters,
                       recent warnings); nothing reads it, `cat` it to check
core/colors.py         colour parser (names / "R, G, B" / hex); also copied
                       into the webapp image
core/support_link.py   SUPPORT_SERVER_URL check (Discord invites only); also
                       copied into the webapp image
core/net_guard.py      guarded downloads: public internet addresses only (every
                       redirect checked), size limits (see Key invariants)
db/schema.sql          fresh-install schema (9 tables)
db/migrations/         001 drop removed-feature tables (optional), 002 bot_events,
                       003 UNIQUE (guild_id, guid) on posted_entries,
                       004 clear feeds.webhook_url, drop analytics,
                       005 drop guild_timezones and entry_hashes (optional)
db/repositories/       per-table query classes (feeds, feedback, events, ...)
webapp/main.py         the FastAPI panel's app (uvicorn runs webapp.main:app):
                       database pool, sessions, security headers, /static, routers
webapp/common.py       what the routes share: .env settings, the `webapp` logger,
                       pool, templates, bot API client, admin re-check, Log
                       entries, notices, channel checks. Routes use `common.pool`
                       (the app opens it at startup), never an imported `pool`
webapp/feed_rules.py   the panel's copies of the bot's feed rules (new-feed
                       template, colour, categories, Videos, adult filter, feed
                       limit, sites without feeds); imports no other panel module
webapp/routes/         one APIRouter per area: auth.py (login, logout), servers.py
                       (server list, a server's page), feeds.py (feed forms, Post
                       latest, the feed URL check), feedback.py, settings.py
                       (alerts channel), legal_pages.py (/privacy, /terms; their
                       text is in webapp/legal.py)
webapp/static/dashboard.js   the server page's script (no inline JavaScript)
tests/                 standalone scripts: python tests/test_x.py <repo>
deploy/setup-ubuntu.sh install/update on Ubuntu with a Cloudflare Tunnel
                       (DEPLOY.md); safe to re-run, never overwrites .env
                       (only adds a generated BOT_API_SECRET if it's missing);
                       backs up before updating, re-runs itself when the
                       pull changed it; tests source it (main is guarded)
deploy/backup.sh       pg_dump to /var/backups/feedsassa; cron runs a root-owned
                       copy at /usr/local/sbin/feedsassa-backup
deploy/setup.py        install/update on any system with Docker (Windows,
                       macOS, other Linux; DEPLOY.md section 7): Python 3.8+,
                       standard library only; doesn't install Docker; panel
                       through a tunnel or on localhost only; backups through
                       the Compose `backup` service; `setup.py backup` dumps
                       now; tests import it (main is guarded)
```

Deployment invariants: the panel binds to `127.0.0.1` only (published Docker
ports bypass UFW); the bot image's UID is pinned to 1000 because the setup
scripts chown the mounted `logs/` and `data/` to it (setup.py on Linux only);
cron never runs files from the clone as root. The two setup scripts do the
same job, so a change to one (a question, an `.env` key, a check) belongs in
the other too: `setup-ubuntu.sh` (bash, Ubuntu, installs Docker, cron backups
to /var/backups) and `setup.py` (any system, Docker already there). setup.py
keeps to Python 3.8 syntax and the standard library, prints ASCII only, and
decodes command output as UTF-8 (Windows consoles). Its backups are the
Compose `backup` service (profile `backup`, `postgres:16-alpine`'s pg_dump,
no ports): a dump into `./backups` (git- and docker-ignored) when the newest
is a day old, checked every 10 minutes, older than `BACKUP_KEEP_DAYS` removed;
setup.py dumps before each update into the same folder. A live server set up
by setup-ubuntu.sh never enables that profile. `.env` and `backups/` are only
readable by the user (600/700, or on Windows an ACL of the user, SYSTEM and
Administrators). Every service uses the `x-logging` anchor (json-file,
3 × 10 MB); the setup script prunes the project's unused images (by compose
project label) and build cache older than a week after each update.
Both images pin every Python library, dependencies included, with SHA-256
hashes (`requirements.txt`, `requirements.webapp.txt`). pip-compile generates
those two from `requirements.in` / `requirements.webapp.in`, which name the
direct libraries: edit the `.in` file and regenerate as `requirements.in`'s
header says, never the `.txt` by hand. The Dockerfiles install with
`--require-hashes --only-binary :all:`, so a changed file or a library without
a wheel fails the build. The CI's pip-audit step checks both images.
The CI also runs pyflakes' checks (`flake8==7.5.0 --select=F`, no style
rules) over the code and tests. Its actions are pinned to full commit SHAs
with the version in a comment (`uses: owner/action@<sha>  # v1.2.3`).
Every image is pinned by digest (`name:tag@sha256:...`): both Dockerfiles'
`python:3.11-slim` (the same digest in both), Compose's postgres (the
database and the backup service, the same digest) and cloudflared, and the
CI's test database. Dependabot (`.github/dependabot.yml`) proposes new
action SHAs and image digests, one weekly pull request per kind; it doesn't
cover the CI's test database, so update that digest by hand. A changed
`image:` line recreates that container at the next deploy, even for the same
image (the database restarts for a few seconds; the bot and panel reconnect
on their own). The bot and panel containers drop every Linux capability
(`cap_drop: [ALL]`) and can't gain any (`security_opt:
no-new-privileges:true`): both run as UID 1000 and bind ports above 1024, so
they need none; a change that needs root or a capability must say why.
The webapp image builds `webapp/static/tailwind.css` with the Tailwind CLI
pinned in `Dockerfile.webapp` (version plus checksums; change them together).
The checked-in copy is that build's output, for running the panel without
Docker: after changing Tailwind's version or the templates' classes, copy it
out of the built image (`docker create`, then `docker cp`).

## Key invariants

- **CV2 cards**: all new feeds get `embed_template = {"cv2": true, ...}`
  (`FeedCog.add_feed`, and the panel's create route). Without a template the
  bot falls back to a legacy embed from an empty template.
- **One colour per feed**: the effective colour is the `color` column, else
  `embed_template.color`, else `0x3498DB` (`FeedCog._feed_to_dict`,
  `feeds_dashboard._feed_color`, `webapp.feed_rules.feed_color`). Writers keep both
  in sync: add/update in the cog copy the template colour into the column; the
  panel writes the column and the template's colour key.
- **Category filter**: `embed_template.categories` (list, or comma string),
  case-insensitive, applied before `max_items`. Rebuilding a template (Edit
  modal) must keep `cv2`, `categories`, `video_followups` and `adult_filter`;
  the panel changes only those keys (not `cv2`) and `color` in SQL.
- **Videos setting**: `embed_template.video_followups`, absent = on, only
  `false` turns it off (`feeds_video.followups_on`; the panel's copy is
  `webapp.feed_rules.feed_videos_on`). Off: no YouTube or X follow-up, the card keeps
  its image, and YouTube channel feeds post cards instead of the player. GIF
  hosts (Imgur, Giphy, Tenor) are not affected. Set with the `/feeds` Videos
  button or the panel checkbox; Log wording "video follow-ups on/off".
- **Adult filter**: `embed_template.adult_filter`, absent = on, only `false`
  turns it off (`feeds_adult.filter_on`; the panel's copy is
  `webapp.feed_rules.feed_adult_filter_on`). An entry its site marks as adult is
  still posted, but without pictures, GIF or video (`AdultContent` in
  `feeds_rss._create_embed`, `_adult` in the embed dict). An article that only
  embeds a marked YouTube video loses that video, not its picture. Marks, all
  in `core/feeds_adult.py`: the entry's `media:rating`, category or bracketed
  title tag; the page's `rating` meta tag or header, `isFamilyFriendly`,
  `og:restrictions:age`, itch.io's notice; X (`possibly_sensitive`, asked
  through FxEmbed's API), Steam's content codes 3 and 4, Bluesky's labels; a
  new site's mark goes there too. X's, Steam's and an embedded video's answers
  are kept for an hour (`feeds_adult._ask`), failed requests aren't. No mark,
  or a site that can't be asked, means not adult: most sites never say (none of
  ANN, Anime Corner, MyAnimeList or Crunchyroll does). IsThereAnyDeal is the
  exception: it marks every game, so only `"mature": false` counts as safe. Set
  when adding a feed (`/feeds` RSS and Bluesky screens, the panel's form) or
  later (`/feeds` button, panel checkbox); Log wording "adult filter on/off".
- **At most 50 feeds per server** (`feeds_config.MAX_FEEDS_PER_GUILD`, enabled
  or not; the bot is public and polls every feed each minute):
  `FeedCog.add_feed` refuses more (`FeedRepository.create_feed(max_feeds=)`
  raises `FeedLimitReached`), and the `/feeds` Add button, the RSS form's
  Create and the Bluesky preview's Confirm say why first
  (`FeedCog.feed_limit_problem`, `feed_limit_text`). The panel's create route
  refuses too, and its server page shows a note instead of the Add feed form.
  Both count in the insert's transaction while holding the server's `guilds`
  row (`LOCK_GUILD_ROW`, `FOR NO KEY UPDATE`, in the repository and in
  `webapp.feed_rules`), so adds at the same moment, from /feeds or the panel, can't
  pass the limit together. The panel keeps copies
  (`webapp.feed_rules.MAX_FEEDS_PER_GUILD`, `feed_limit_text`);
  `test_panel_template.py` checks the limits match.
- **SQL takes values as parameters** (`$1`, `$2`), never in the query text.
  `FeedRepository.update_feed` turns its keyword names into column names, so
  it accepts only `UPDATABLE_COLUMNS` (ValueError otherwise): a new column
  that /feeds edits goes there too. `test_static_security.py` lists the few
  helpers that build query text (`BUILDS_SQL`).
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
  *delivery* failures (no Manage Webhooks, nothing posted, channel missing
  during an outage) set `enabled = false` (`FeedCog._record_delivery_failure`).
  A new entry a poll couldn't post (post failed, or channel unusable) is
  offered again at the next poll: `FeedCog._retry_unsent` forgets the record
  `extract_new_embeds` wrote before posting (`forget_unposted_entry`), unless
  the poster set `_sent` (its message is out, even if storing it failed). At
  most `feeds_config.POST_RETRIES` (FAILURE_THRESHOLD − 2 = 1) times per
  server and entry, counted in memory for a day, so one entry alone can't turn
  its feed off; then the record stays and the Log says "Gave up on …"
  (`post_failed`, warning). Edits aren't retried.
  A deleted channel turns its feeds off at once: `on_guild_channel_delete`
  (reads the database, since the panel may have moved a feed since the last
  poll), or the first poll with new entries if it happened while the bot was
  offline (`_channel_deleted`: server loaded and available, channel nowhere).
  Both go through `_turn_off_feed` (Log `feed_auto_disabled`), then one alert
  per deleted channel for all its feeds (`_alert_deleted_channel`). Such a
  feed can't be enabled until it has another channel: the panel's toggle
  route checks the bot's channel list (allowed if the bot can't answer), the
  `/feeds` `_ToggleButton` checks `_channel_deleted` on a fresh copy. The
  panel card shows "Channel deleted", its Edit form starts on an empty
  selected option (the browser then asks for a channel), and `/feeds` says
  "deleted channel (ID n)". The
  bot deletes feeds itself only when it leaves a server (`on_guild_remove`).
- **Feed alerts**: `FeedCog._notify_monitor` posts to the server's
  `feed_monitor_channels` row when a feed can't be fetched 3 polls in a row,
  fails its first delivery, is turned off (its channel deleted, or failed
  deliveries), or fetches/posts again; same server
  only, no mentions, never raises (any error is a warning). Set in the panel's
  Server Settings card. A turned-off feed's alert goes to the server owner by
  DM when there's no usable alerts channel (`_send_alert(owner_fallback=True)`,
  `_dm_owner`; only turn-offs, never warnings or recoveries). A deleted alerts
  channel clears the setting (`_forget_alerts_channel`, Log `settings_updated`
  from the bot): at once in `on_guild_channel_delete`, else at the next alert
  (`_channel_gone`, not during an outage).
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
  of the server being edited (`webapp.common._checked_channel`, via the bot API).
- **Panel access is re-checked**: the session's server list is from login
  (7-day cookie); every server page and change asks the bot
  (`/api/bot/guild/{id}/admin/{user}`) whether the user is still an admin,
  falling back to the session list only if the bot can't answer (unreachable,
  or Discord's member lookup failed). The bot's "guild not found" refuses, and
  so does its 401 (BOT_API_SECRET refused): a wrong secret lasts, so it never
  turns the re-check off (the bot owner isn't re-checked;
  `webapp.common._still_admin`). The session key is never public:
  `webapp.common._session_key` replaces an unset, blank or `.env.example`
  placeholder WEBAPP_SECRET_KEY with a random one (error in the log), and
  `.env.example` leaves both secrets empty, so Compose's `:?` stops a copied
  file from starting.
- **The bot API needs a shared secret**: port 8090 isn't published, but every
  container on the Compose network reaches it (cloudflared too), and it can
  DM any user and post in any feed's channel. `core.api_server.require_secret`
  (aiohttp middleware) answers 401 `{"ok": false, "error": "unauthorized"}`
  before any handler (or 404) runs unless the `X-Bot-Api-Secret` header
  equals `BOT_API_SECRET` (`hmac.compare_digest` on bytes). Unset, every
  request is refused and the bot logs an error at startup. A refusal is a
  warning with method, path (`raw_path`, still percent-encoded, so it can't
  forge log lines), address and why (no header, wrong, unset), never the
  header's value. The panel sends it from `_bot_api_get` / `_post_bot_api`
  (`_bot_api_headers`, all in `webapp.common`); on a 401 it warns, refuses
  server pages to everyone but the bot owner (`_still_admin`), and otherwise works
  as if the bot were unreachable (no channel list, "can't be reached" for
  Post latest and replies). Change the secret with `docker compose up -d`
  (both services), never one service alone. Compose
  requires it for both services (`:?`); the setup script generates it in a
  new `.env` and appends one to an existing `.env` that lacks it
  (`add_bot_api_secret`). Tests call handlers directly or use
  `create_app(bot, secret=...)`.
- **Bot owner only** (BOT_OWNER_ID): the servers the bot is in, with
  members, feeds and join date (`core/bot_servers.server_list`, feed counts
  from the feed cache). Discord can't hide a command from everyone but one
  user, so `/servers` (`cogs/owner.py`) is a server command added only for
  `OWNER_GUILD_ID`, never global, with `default_member_permissions` 0
  (Administrator only; the owner can restrict it further under Server
  Settings → Integrations); it answers only `BOT_OWNER_ID`
  (`cogs.owner.is_bot_owner`, not discord.py's `is_owner`, which falls back
  to the Developer Portal owner or team), ephemeral. `setup_hook` calls
  `cogs.owner.sync_owner_command` after the global sync: it syncs that
  server and removes `/servers` from servers it was registered in before
  (`data/owner_guild.json`), so a changed or cleared OWNER_GUILD_ID doesn't
  leave it behind (a failed removal is retried at the next start). The
  panel's server list page has the same list in a section shown only when
  the session is the owner's and its id is still `BOT_OWNER_ID`
  (`webapp.common._is_bot_owner`); the panel asks the bot API
  (`GET /api/bot/servers`) only then.
- **Join/leave alerts for the owner** (`OWNER_ALERT_CHANNEL_ID`): the
  `OwnerAlerts` cog (`cogs/owner.py`, its own `on_guild_join` /
  `on_guild_remove` listeners, so the feed cog's cleanup can't stop it) posts
  one `notice_view` message (`core/bot_servers.alert_text`: joined or left,
  name through `escape_markdown`, ID, members, `len(bot.guilds)`, which
  discord.py has already updated) with `AllowedMentions.none()`.
  `alert_channel` accepts only a `discord.TextChannel` whose server is
  `OWNER_GUILD_ID` (`bot.get_channel()` searches every server, as for feeds);
  anything else, or no `OWNER_GUILD_ID`, is refused with a warning. Unset:
  nothing, silently. Leaving `OWNER_GUILD_ID` itself takes the channel with
  it, so that one alert goes to `BOT_OWNER_ID` by DM (`_dm_bot_owner`). `alert_owner` never raises (any error is a warning).
  `on_ready` checks the setting once per start (info or warning). A server
  Discord can't reach (outage) is `guild_unavailable`, not a leave; servers
  joined or left while the bot was offline aren't reported.
- **The bot only downloads from the public internet** (`core/net_guard.py`):
  feed URLs (any server admin can add the bot and set one), entry links and
  image URLs (a feed's author picks them) never reach the database, the panel,
  the bot API or the host's home network. `FeedCog._get_session` and the
  `/feeds` preview use `net_guard.public_session()` (aiohttp: a resolver that
  keeps public addresses only, plus trace hooks that check the URL when a
  request starts and each redirect's target before it's followed, since
  aiohttp doesn't resolve IP literals and runs the start hook once per
  request); the article-page og:image lookup (`feeds_thumbnails._get_page`,
  blocking, in a thread) uses `net_guard.get_page()` (urllib3, connects to the
  address it checked, TLS still verified against the name, up to 5 redirects,
  each checked, 10 seconds in all: `_Cutoff` shuts the connection down at the
  deadline from a timer thread, mid-handshake or mid-header too, since a
  socket timeout only limits each read and a server could send a byte at a
  time). Sizes: feeds at most `FEED_MAX_BYTES` (10 MB, refused past
  it, after decompression), article pages read up to `PAGE_MAX_BYTES` (2 MB),
  image attachments `MAX_ATTACH_IMAGE_BYTES`. A refusal reads the same whether
  anything listens at that address or not (`net_guard.refusal`, in the Log,
  Post latest and /feeds), so it can't map a network. Tests that serve feeds
  from 127.0.0.1 count that address as public (`test_preview.py`,
  `test_net_guard.py`'s `allow_loopback`); tests passing their own plain
  aiohttp session aren't affected. Fixed hosts (Bluesky's API;
  FxEmbed's and Steam's, asked by `feeds_adult._get_json`) use plain requests.
- **No text can keep the bot busy**: a feed's author writes the feed and picks
  the pages (up to 10 MB and 2 MB), and Python runs nothing else while a
  pattern works. Never search those with a pattern that starts over at every
  match of its beginning (`<meta[^>]+property=`, `<[^>]+>`): hours on a text
  made for it. Tags come from `core.html_tags` (`tags`, `attributes`);
  `test_html_tags.py` times every reader, so add new ones there.
- **Feed posts never ping**: every feed post, edit, video follow-up and
  /feeds preview passes `AllowedMentions.none()` (`cogs.feeds_posting.NO_MENTIONS`;
  the preview in `feeds_add` builds its own): entry text can say @everyone and
  webhooks may always mention everyone, and webhooks made from the cache don't
  use the bot's own default (also none, `bot.py`).
- **Feed text can't add links to a card**: the title loses `[`, `]`, `<`, `>`
  (`feeds_cv2._strip_emoji`); the entry URL in the title link is http(s) only,
  with brackets, quotes, backslashes and spaces percent-encoded
  (`feeds_cv2._link_url`), and the author line loses `[`, `]`, `<`, `>` and
  line breaks (`_plain_line`). Descriptions lose Markdown links
  (`_clean_description`).
- **Entry links Discord accepts**: Discord refuses a whole message over one
  badly formed URL (a link button's, an embed's), so an entry linking
  "…/a b" was never posted. `feeds_rss.link_for_discord` percent-encodes
  spaces, quotes, angle brackets, non-ASCII letters and bare `%` in the path,
  query and fragment (the host and existing escapes stay; running it twice
  changes nothing). It's applied to a classic embed's `url` in `_create_embed`
  and to the card's Open button and title link (`build_entry_view`, so the
  /feeds preview gets it too).
- **The panel never fetches internal addresses**: `/api/validate/feed-url`
  needs a login, allows only http(s) to public IPs, connects to the address it
  checked (`_public_addresses`; no second DNS lookup) and doesn't follow
  redirects. The create and edit routes accept only http(s) feed URLs
  (`_feed_url_problem`; the bot checks addresses itself; both in
  `webapp/routes/feeds.py`), and feedback status only `FEEDBACK_STATUSES`.
  The panel serves no `/docs`, `/redoc` or `/openapi.json`. Its stylesheet
  and script URLs carry a hash of the file (`?v=`, `_static_version`), so
  browsers fetch the new one after an update.
- **Panel headers** (`webapp.main.security_headers`, every response): a CSP
  with `script-src 'self'` (no inline JavaScript or `on...=` handlers: the
  server page's script is `static/dashboard.js`, template values reach it
  through `data-` attributes, `data-confirm` forms ask first, `data-tab`
  buttons switch tabs), `frame-ancestors 'none'` and X-Frame-Options DENY,
  nosniff, Referrer-Policy same-origin. With an https `WEBAPP_BASE_URL`: HSTS
  (one year, no subdomains), and a visitor who reached Cloudflare over plain
  http (`X-Forwarded-Proto` or `CF-Visitor`) gets a 308 to the same path on
  WEBAPP_BASE_URL's origin (never the Host header's). Tailwind reads
  `dashboard.js` and `webapp/routes/legal_pages.py` too (`@source` in
  `webapp/tailwind/input.css`); a class only Python writes needs such a line.
- **Post latest** (`FeedCog.post_latest`): posts the feed's newest entry that
  passes its category filter in its channel now, through `_post_cv2` /
  `_post_embeds` like the poller (image lookup, colour, Videos setting), so an
  admin can see a changed feed at once. No max_items or age limit; posted even
  if it was posted before, and for disabled feeds (they stay disabled). The
  entry is recorded as posted (content hash) before posting, so the poller
  doesn't repeat it, and `rss.undo_latest_mark` takes that back if the post
  fails (forget a new entry, restore an old one's hash and time). An entry the
  poller recorded less than `rss.BEING_POSTED` (5 min) ago without a message is
  being posted by it: refused, not posted twice. Posting as the bot because
  webhooks are denied doesn't end a failed-delivery streak (as in the poll
  loop). The fetch is unconditional and leaves the poller's cache and health
  counts alone. One request per feed at a time (`_posting_latest`). Log entry
  `latest_posted` by the bot, always: `/feeds` button `_PostLatestButton`
  (fresh copy from the database, the admin as actor); panel route
  `/guild/{id}/feeds/{fid}/post-latest` sends `{actor_id, actor_name}` to bot
  API `POST /api/bot/guild/{gid}/feeds/{fid}/post-latest` (404 for another
  server's feed), which logs it as the panel user with source `panel`, so it's
  there even when the panel's 90-second wait (`POST_LATEST_TIMEOUT`) runs out;
  the panel then says the bot may still post it.
- **Anonymous feedback stays anonymous**, in logs too: no user IDs in the
  feedback menu's or the interaction trace's debug lines.

## Web panel Log (`bot_events`)

One table, written by the bot (`core/feed_events.record`) and the panel
(`webapp.common._log_event`); each row has guild, feed (id + name), level
(info/warning/error), kind, message, actor (id, name) and source
(bot/discord/panel). Kinds: `fetch_failing`, `fetch_recovered`,
`delivery_failed`, `delivery_recovered`, `feed_auto_disabled`, `post_failed`,
`read_failed`, `video_failed`, `webhook_created`,
`feed_added`, `feed_updated`, `feed_enabled`, `feed_disabled`, `feed_deleted`,
`latest_posted`, `feedback_updated`, `feedback_replied`, `settings_updated`. Older rows may
have `feed_auto_deleted` (before feeds were turned off instead) or
`publish_failed` (before crosspost was removed).

- Recording never raises; without the table the bot warns once and stops.
- Panel entries are written after the change on their own connection.
- Never put webhook URLs in messages (they contain a token); a save that
  changes nothing writes nothing. Entries older than 30 days are pruned weekly.
- `/feeds` actions pass `actor=interaction.user` to `add_feed` /
  `update_feed` / `remove_feed`.
- `feed_events.record(..., source=)` overrides the source: Post latest from
  the panel is recorded by the bot with the panel user and source `panel`.

## Feed posting

Card layout: `## [title](url)`, byline with a dynamic timestamp, description
(cut to 500 chars in `feeds_rss._create_embed`, without a repeated title),
MediaGallery, then Open + Feedback buttons.
Posted through a per-channel webhook with the feed's name and avatar; falls back
to the bot user if webhooks are denied. A cached webhook is replaced only when
Discord says it's gone (404) or refuses it; a network or 5xx error keeps it
(`feeds_webhooks._PASSING_ERRORS`), since each new one would stay in the
channel (Discord allows 15). An update whose edit fails, or a card that becomes a
bare link, posts a new message and deletes the old one only once that's out
(`feeds_posting._delete_replaced`): if Discord refuses the new one, the old stays.

- **RSS/Atom**: thumbnail from OpenGraph or media tags.
- **Reddit** ended its RSS feeds on 13 November 2026. A `reddit.com` feed URL is
  refused when adding a feed or changing its address (`/feeds`, the panel and
  its URL check: `feeds_config.ended_feed_text`, copied in `webapp.feed_rules`);
  add other such sites there. A feed saved before that keeps failing to fetch,
  and can still be edited.
- **Bluesky**: `feeds_thumbnails.find_gallery` (`get_image_urls()`) for all post
  images.
- **BBC**: `/976/` upscaled CDN images.
- **Anime News Network**: og:image is behind Cloudflare, so hosts in
  `feeds_cv2.ATTACH_IMAGE_HOSTS` are downloaded and uploaded as attachments
  (dropped on failure).
- **Placeholder og:images** (<200px, favicon/apple-touch-icon paths) are ignored
  in favour of the feed's own `media:thumbnail` (e.g. Crunchyroll News).
- **IsThereAnyDeal bundles and giveaways**: every bundle page has the same
  site-wide og:image, and every giveaway page another. `feeds_thumbnails.find_gallery`
  reads the games' banners from the page's own data (`var page = [...]`); the
  card shows the first 10 (a legacy embed, the first). The deals feeds link the
  game's page, whose og:image is its banner.
- **IsThereAnyDeal adult games** show no banner while the feed's adult filter is
  on: only a game (and bundle or giveaway) the page marks `"mature": false`
  does. Other bundles and giveaways keep the site's picture, other deals have none.
- **YouTube**: a bare-URL follow-up after the card (new posts only); found via
  the entry, embedded players on the article page, or the Crunchyroll stories
  API. YouTube channel feeds post the player alone. None of this with the
  feed's Videos setting off (see Key invariants).
- **X/Twitter**: links to x.com/twitter.com status get a FxEmbed follow-up
  (`feeds_video.X_FIX_DOMAIN`), unless the Videos setting is off. The link ends
  in `/en` (`X_FIX_LANG`): FxEmbed then translates posts in other languages to
  English, with the original below, and shows English posts unchanged.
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
optional `OWNER_GUILD_ID` (the owner's server, where `/servers` is registered)
and `OWNER_ALERT_CHANNEL_ID` (a text channel there for join/leave alerts);
for the panel `DISCORD_CLIENT_ID`, `DISCORD_CLIENT_SECRET`, `WEBAPP_SECRET_KEY`,
`WEBAPP_BASE_URL` (OAuth redirect `<WEBAPP_BASE_URL>/auth/callback`);
`BOT_API_SECRET` for both (random, e.g. `secrets.token_hex(32)`, not the
session key): Compose refuses to start without it, and a bot without it
refuses every API request (see Key invariants). Compose
interpolates every service, so panel variables need placeholders even when only
the bot runs. `LOG_LEVEL=DEBUG` turns on debug logs for the bot's own loggers
(`tausendsassa.*`, `core.*`) and the panel's `webapp` logger; discord.py,
aiohttp and uvicorn stay as they are. Logs never contain tokens, cookies,
webhook URLs or the IDs of anonymous feedback senders.
`SUPPORT_SERVER_URL` (optional) is an invite to the bot's support server: a
"Support server" link button in `/help` and a link in the panel's footer
(`base.html`). Only `https://discord.gg/<code>` or
`https://discord.com/invite/<code>` with nothing after the code
(`core/support_link.py`, also copied into the webapp image); anything else is
ignored with a warning (the bot warns once per value). `/help`'s buttons go in
rows of at most 5 (`cogs.help.ROW_LIMIT`).
`WEBAPP_PORT` (default 8081) is the panel's port on `127.0.0.1`;
`COMPOSE_PROFILES=tunnel` plus `CLOUDFLARE_TUNNEL_TOKEN` starts the cloudflared
container (route the hostname to `http://webapp:8081`).
`LEGAL_CONTACT`, `LEGAL_LOCATION` and `LEGAL_BACKUPS` replace the placeholders
on the panel's /privacy and /terms (`webapp/legal.py`); unset, they show.
`RSS_MAX_POST_AGE_SECONDS` (default 86400, at least 60) skips new entries older
than that. `HTTP_TIMEOUT` (seconds) limits each feed request, except URLs
containing bluesky, bbc or postillon, which get 90
(`config.feed_specific_timeouts`). Slash commands sync globally at startup;
`/servers` syncs to `OWNER_GUILD_ID` only (see Key invariants).
The `{published_custom}` template value is in Europe/Berlin time.

`.env` is git-ignored and must never be committed.

## Testing

```bash
docker run --rm -v "$PWD:/src:ro" -w /src -e PYTHONPATH=/src -e DISCORD_TOKEN=dummy.dummy.dummy \
  tausendsassa-bot python tests/test_events.py /src
```

`test_ann.py` (category filter, ANN images, /feeds modals), `test_cr.py`
(placeholder og:images, IsThereAnyDeal giveaway and bundle images), `test_video.py` (YouTube/X follow-ups, posting, the
Videos setting and its /feeds button), `test_adult.py` (the adult filter: each
site's mark, what isn't one, what a marked card loses, asking each site once,
the /feeds buttons), `test_html_tags.py` (pictures, players and text read from
pages and feeds, and how long texts made to be slow take),
`test_health.py` (fetch health), `test_events.py` (Log, audit, toggles, colours,
auto-disable, deleted channels, feed alerts and owner DMs), `test_preview.py` (/feeds preview webhook), `test_post_latest.py` (Post
latest: /feeds button, bot API route, what's posted and what's refused),
`test_retry.py` (the real poll loop retries a new entry whose post failed, up
to `POST_RETRIES`; edits and posted-but-unstored cards aren't retried),
`test_deleted_channel_ui.py` (/feeds won't enable a feed whose channel is gone),
`test_security.py` (server boundaries, startup checks, the feeds-per-server
limit in /feeds, Reddit addresses refused there),
`test_api_secret.py` (every bot API route over HTTP: no, wrong or unset
BOT_API_SECRET is 401 and does nothing, the refusal is logged without the
value; the right one works; `test_panel_feeds.py`'s fake bot API refuses
requests without it, so it checks the panel sends it), `test_net_guard.py`
(private addresses refused, redirects included, the same answer for open
and closed ports, size limits and gzip bombs, article pages and their time
limit against servers that send a byte at a time; feed cards allow no
mentions, a title, URL or author can't add a link, and entry links are
encoded so Discord accepts them), `test_setup_env.py`
(the setup script's existing-.env step adds a generated BOT_API_SECRET and
changes nothing else; sources the script with a stand-in `sudo`),
`test_setup_py.py` (deploy/setup.py on any system: the first run's questions
and the .env they write, an existing .env, `backup` with a stand-in docker,
Docker through sudo on Linux, the summary, the Compose backup service, Python
3.8 grammar; runs on Windows too),
`test_legal.py`
(/privacy and /terms take the LEGAL_* settings), `test_panel_template.py`
(the panel's new-feed template, feed limit and refused sites match the bot's; reads
`webapp/feed_rules.py`'s source), `test_commands.py` (slash commands are registered
for server installs and server channels only, not User Install or DMs),
`test_owner.py` (/servers only in OWNER_GUILD_ID and only for BOT_OWNER_ID,
removed from a previous owner server; the bot API's server list),
`test_owner_alerts.py` (join/leave alerts: the message, no mentions, unset,
refused channels, failed sends, the startup check, real GUILD_CREATE /
GUILD_DELETE payloads through discord.py),
`test_help.py` (/help's link buttons: Support server only for a valid
SUPPORT_SERVER_URL, one warning per invalid value, at most 5 per row),
`test_integrity.py` (every file compiles, every bot module imports, every
`self.<name>` in the four feed cog files and every `cog.<name>` its callers
use is FeedCog's, no name defined in two of its parts, `FeedCog.<name>` in
the docs exists, the panel calls only bot API routes the bot has, CLAUDE.md's
Layout paths exist), `test_static_security.py` (read from the files, nothing
runs: no eval, pickle, shell, disabled TLS checks, `random` or assert checks,
requests with a timeout; SQL text built only in its `BUILDS_SQL` list and
update_feed's column allowlist; log calls don't print secret-named values
(`LOGS_REVIEWED` for reviewed ones); a secret scan of the files git would
track, never `.env`, naming file, line and kind only; `.env.example`
placeholders; ignore files; non-root images, libraries pinned with hashes pip
checks, every image pinned by digest,
127.0.0.1 ports, Compose's `:?` secrets, no capabilities and
no-new-privileges for the bot and panel; the CI token read-only, no event
text in a step, actions pinned to commit SHAs, Dependabot for actions and
images;
templates escape all but the legal pages' HTML). A new
exception to one of its rules goes in its list with the reason.
`test_panel_feeds.py` (panel feed forms: categories, colour, Videos, adult filter, Log
entries, scalar templates, Post latest, the owner's server list, the footer's
Support server link, security headers, input checks, the feed limit, also
with the panel and the bot's repository adding at the same moment; logging
in: the OAuth state is random, one-time and bound to the session, the session
cookie is HttpOnly, SameSite=Lax, 7 days and Secure under https, forged,
changed or expired cookies are refused, and every changing route refuses
visitors without a login or from another server; Discord's side is faked) runs in
the webapp image against a Postgres it can
create and drop its own database on; it prints SKIPPED in the bot image or
without `PANEL_TEST_DB_HOST` (commands in its docstring). It drives the panel
with Starlette's TestClient, a session cookie signed with
`itsdangerous.TimestampSigner(WEBAPP_SECRET_KEY)` and a fake bot API; do the
same, on a throwaway database, for other panel routes that write. It patches a
setting on the module that reads it: `webapp.common` (BOT_OWNER_ID,
BOT_API_BASE, BOT_API_SECRET), `webapp.main` (HTTPS_ONLY, `_BASE_ORIGIN`),
`webapp.routes.feeds` (POST_LATEST_TIMEOUT); a name imported elsewhere is a
copy, so patching it there changes nothing. The same goes for the feed cog's
settings: `FAILURE_THRESHOLD` is read by `cogs.feeds` (fetch alerts) and
`cogs.feeds_health` (turning a feed off), `POST_RETRIES` by `cogs.feeds_posting`.

## Known limitations

- Feeds feedparser flags as malformed ("bozo"), such as Latin-1 feeds, are
  rejected and count as failing.
- Single buttons in a CV2 ActionRow are always left-aligned; containers allow
  5 items.
