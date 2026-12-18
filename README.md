<p align="center">
  <img src="resources/favicon.png" width="96" alt="Feedsassa logo">
</p>

<h1 align="center">Feedsassa</h1>

<p align="center">
  <strong>A self-hosted Discord bot for news feeds</strong>: RSS/Atom and Bluesky
  posted as rich cards, a feedback inbox with DM replies, and a web admin panel.
  Built with discord.py and PostgreSQL, run with Docker Compose.
</p>

<p align="center">
  <img src="https://img.shields.io/badge/python-3.11-blue?logo=python&logoColor=white" alt="Python 3.11">
  <img src="https://img.shields.io/badge/discord.py-2.7-5865F2?logo=discord&logoColor=white" alt="discord.py 2.7">
  <img src="https://img.shields.io/badge/license-MIT-green" alt="MIT License">
  <img src="https://img.shields.io/badge/docker-compose-2496ED?logo=docker&logoColor=white" alt="Docker Compose">
</p>

Feedsassa is a trimmed fork of [Tausendsassa](https://github.com/spa1teN/Tausendsassa)
by spa1teN, focused on news feeds. It keeps feeds, feedback and the web panel,
and drops the map, calendar and moderation features. The web panel shows the
name Feedsassa and credits Tausendsassa at the bottom; the code, the containers
and the bot's messages still use the original name.

**Support:** questions, problems or ideas? Join the
[Feedsassa support server](https://discord.gg/NasqnCdsPX) on Discord.

## Features

| | |
|---|---|
| **News feeds** | RSS, Atom and Bluesky. Posts are Components V2 cards with images and galleries, plus a follow-up message for YouTube videos and X posts (each feed's Videos setting can turn it off). Pictures and videos that their site marks as adult are left out, unless you turn off the feed's adult filter. Each feed posts under its own name, avatar and colour, and can be limited to certain categories (e.g. only "Anime, Manga"). A server can have up to 50 feeds. |
| **Feed health** | Fetch failures are counted per feed. A feed whose channel is deleted is turned off at once; one whose channel is locked, after 3 failed deliveries in a row. Either way it stays listed, so you can move it to another channel and enable it again, or delete it. Pick a feed alerts channel in the panel to hear when a feed starts failing, recovers or is turned off. Without one (or if it's deleted), the server owner gets a DM when a feed is turned off. |
| **Feedback** | `/feedback` or a feed card's Feedback button: subject, optional anonymity, a status workflow (new, important, in progress, archived) and admin notes. Admins reply by DM from the web panel; the panel shows the whole conversation, and a user's answer marks the feedback unread again. |
| **Web panel** | Discord login for server admins: manage feeds (channel, categories, colour, videos, adult filter, enable/disable), handle feedback, and read the **Log**. |
| **Post latest** | A button in `/feeds` and the panel posts a feed's newest entry in its channel right away, the way the bot would. Use it to see a feed you just changed without waiting for a new entry. If the post fails, the bot still posts that entry later as usual. |
| **Log** | Per server: feed problems the bot hit (failed fetches with the reason, failed deliveries, posting errors, feeds turned off, recoveries) and every change admins make in `/feeds` or the panel, with who did it and where. Filter by problems or changes. |

## Screenshots

<table>
  <tr>
    <td><strong>Feed post</strong></td>
    <td><strong>Web panel</strong> (demo data)</td>
  </tr>
  <tr>
    <td><img src="resources/screenshots/feed-post.png" width="400" alt="Feed post: a card with the article image, Open and Feedback buttons"></td>
    <td><img src="resources/screenshots/web-panel.png" width="400" alt="Web panel: feeds (one with videos off), feedback, the Log with a Post latest entry, and the feed alerts channel"></td>
  </tr>
  <tr>
    <td colspan="2"><strong>Servers the bot is in</strong> (bot owner only, demo data)</td>
  </tr>
  <tr>
    <td colspan="2"><img src="resources/screenshots/server-list.png" width="600" alt="Server list page: the owner's table of the servers the bot is in, with members, feeds and join dates"></td>
  </tr>
</table>

## Commands

| Command | Who | What |
|---|---|---|
| `/feeds` | Admins | One dashboard for all feeds: add, edit, categories, videos, adult filter, channel, enable/disable, post latest, remove |
| `/feedback` | Everyone | Send feedback to the server admins and the bot owner |
| `/help` | Everyone | Command list, with links to the source, the web panel and the support server |
| `/servers` | Bot owner | How many servers the bot is in, with each one's members and feeds. Only in your own server (`OWNER_GUILD_ID`), hidden there from members without Administrator, and it answers only `BOT_OWNER_ID`. To hide it from other admins too, allow only yourself in Server Settings → Integrations → the bot → `/servers`. The web panel shows you the same list on its server page. |

## Changes from Tausendsassa

- **Removed:** the map, calendar and moderation features (bot, web panel and database tables), the separate db-browser service, and the upstream developer's IDs as defaults. Also code nothing ran: an unused cache, retry and HTTP-client layer, per-server timezones, a RedGifs downloader limited to the upstream developer's server, and four bot API routes the panel never called. Crosspost (publishing a feed's posts in an announcement channel) is gone too: no feed used it, it stopped working after every bot restart, and it needed the Manage Messages permission. Reddit feeds are gone because Reddit [ended its RSS feeds](https://techcrunch.com/2026/09/30/reddit-is-killing-rss-feeds-ending-public-api-access-because-of-ai-bots/) in November 2026.
- **Lighter:** the bot needs no privileged intents, and its image went from 3.2 GB to about 270 MB.
- **Added:** the web panel Log, a category filter field in the panel, a Videos setting per feed (YouTube and X follow-ups on or off), an adult filter per feed (on by default), feed alerts in a channel you pick, a Post latest button (`/feeds` and the panel), the feedback conversation in the panel, the bot owner's list of the servers the bot is in (`/servers` and the panel) and a message to them when the bot joins or leaves a server, a Support server link (`/help` and the panel's footer), and debug logging (`LOG_LEVEL=DEBUG`).
- **Fixed:**
  - Feed card Feedback buttons work after a restart.
  - Feeds that fail with HTTP errors count as failing.
  - Disabled feeds stay in `/feeds`, so they can be enabled again.
  - A feed has one colour in `/feeds`, the panel and its cards.
  - Feeds created in the panel post as cards.
  - All slash commands, `/help` included, are now offered in servers only. Through User Install or in DMs, `/feeds` and `/feedback` showed up but couldn't work.
  - A fresh database install works (the missing unique constraint is back).
  - A feed that can't deliver is turned off instead of deleted, so its settings aren't lost.
  - Deleting a feed's channel turns the feed off right away, with a Log entry and an alert that say to pick another channel or delete the feed. Before, it took 3 polls with new entries (days, for a slow feed), and those entries were lost. Several feeds in that channel get one alert. Without a usable alerts channel, the server owner gets the alert by DM, and deleting the alerts channel itself clears that setting. The panel shows "Channel deleted" on such a feed and asks for another channel before saving it, and neither the panel nor `/feeds` enables it until it has one.
  - Legacy (non-CV2) feeds posting as the bot now record why a post failed in the Log, as CV2 feeds do.
  - IsThereAnyDeal giveaway cards show the game's image instead of the site's generic Giveaways banner.
  - IsThereAnyDeal bundle cards show the banners of the bundle's games (up to 10) instead of the site's generic Bundles banner.
  - X posts in other languages come with an English translation, above the original text.
  - Previewing a feed in `/feeds` no longer leaves a webhook behind each time.
  - `/feeds` buttons and forms no longer undo a change made in the web panel while `/feeds` was open.
  - Imgur `.gifv` links are posted as they are, not cut to `.gif`.
  - A card whose update Discord refuses keeps its old version instead of disappearing, and a failed update of a classic embed no longer posts the entry twice.
  - A brief network or Discord error no longer makes the bot leave an extra webhook in the channel (Discord allows 15 per channel; past that, feeds posted as the bot).
  - One entry with an invalid character code (such as `&#99999999999;`) no longer stops its whole feed from posting.
  - Adding a Bluesky feed in `/feeds` no longer fails when Bluesky is slow to answer.
  - The panel's feed URL checker always says why a check failed (it could show an empty error).
  - The panel no longer publishes its API docs (`/docs`, `/openapi.json`), and the unused analytics (hourly counts nothing read, with a page-view counter that added a row per view) are gone.
  - Settings that did nothing are gone: the panel's Timezone, Webhook URL and Bot username fields, and `RSS_RATE_LIMIT_SECONDS`, `AUTHORIZED_USERS`, `TEST_GUILD_ID`, `RSS_MAX_RETRIES`, `RSS_BASE_RETRY_DELAY`, `MAX_CACHE_SIZE_MB`, `MAX_MEMORY_CACHE_ITEMS`, `MAX_HTTP_CONNECTIONS` and `MAX_HTTP_CONNECTIONS_PER_HOST` (you can delete them from `.env`). `RSS_MAX_POST_AGE_SECONDS` now works.
  - Security: a feed can only post in its own server's channels; the panel re-checks with the bot that you're still an admin; the feed URL checker needs a login and won't fetch internal addresses; feed names can't run script in the panel; anonymous feedback stays anonymous in debug logs; the bot's internal API answers only the panel (`BOT_API_SECRET`), not other containers; the panel never signs logins with `.env.example`'s public placeholder key; the bot only downloads feeds, pages and images from the public internet (never your home network or its own containers), with size and time limits; no feed or page, however it's written, can keep the bot busy for hours (they're read in a single pass); feed posts can't ping @everyone, roles or members, and a feed can't slip extra links into its cards; a server can have at most 50 feeds, so no one server can make the bot fetch an unbounded number of URLs; the panel sends security headers (no inline scripts, no framing, HSTS) and moves plain-http visitors to https; both images pin their libraries, and a weekly GitHub check reports known vulnerabilities in them; the bot and panel containers run without any Linux capabilities and can't gain privileges; the GitHub Actions the checks use are pinned to exact commits and every container image to an exact digest, both updated through Dependabot; every Python library is pinned with the SHA-256 hashes of its files, and a build stops if a download doesn't match; tests check the panel's login (a one-time login state, session cookie flags, forged or expired cookies refused, every change needs a login and that server) and scan the code and settings on every push for secrets, risky calls and container settings.

## Architecture

```
bot.py              Startup, logging, intents, cog loading
cogs/
  feeds.py          Feed polling, adding, editing and removing feeds
  feeds_posting.py  Posting cards, follow-ups, Post latest, retries
  feeds_health.py   Failed deliveries, turning feeds off, feed alerts
  feeds_webhooks.py Each channel's feed webhook
  feedback.py       /feedback, feed card Feedback button, DM listener
  help.py           /help
  owner.py          /servers and join/leave alerts, for the bot owner only
core/
  feeds_rss.py      Fetching, parsing, posting decisions, category filter
  feeds_cv2.py      Components V2 card builder
  feeds_dashboard.py, feeds_add.py   /feeds dashboard and add flow
  feeds_video.py, feeds_thumbnails.py   YouTube/X follow-ups, images
  feeds_adult.py    Adult filter: is an entry marked as adult by its site
  html_tags.py      Reads tags from pages and feed text in one pass
  net_guard.py      Downloads from the public internet only, with size and time limits
  feed_events.py    Web panel Log entries
  api_server.py     Internal API for the web panel (8090, not published, BOT_API_SECRET)
  bot_servers.py    The servers the bot is in, for /servers and the panel
db/
  schema.sql        Fresh-install schema
  migrations/       Upgrades for databases created from the upstream schema
  repositories/     Query classes per table
webapp/             FastAPI web panel (Discord OAuth2)
tests/              Standalone test scripts
```

| Container | Role | Port |
|:---|:---|:---|
| `tausendsassa-bot` | Discord bot and internal API | 8090 (internal only) |
| `tausendsassa-webapp` | Web panel | `WEBAPP_PORT` (default 8081) on `127.0.0.1` only |
| `tausendsassa-db` | PostgreSQL 16 | none |
| `tausendsassa-tunnel` | Cloudflare Tunnel (optional, `COMPOSE_PROFILES=tunnel`) | none (outbound only) |
| `tausendsassa-backup` | Daily database dumps into `backups/` (optional, `COMPOSE_PROFILES=backup`; `deploy/setup.py` turns it on) | none |

## Setup

**Running it on a server?** See [DEPLOY.md](DEPLOY.md): one script sets it up on
Ubuntu, with the web panel published through a Cloudflare Tunnel (no open
ports). **On Windows, macOS or another Linux**, `deploy/setup.py` does the same
with the Docker you've installed, and can keep the panel on your own computer
([DEPLOY.md, section 7](DEPLOY.md#7-any-other-system-windows-macos-other-linux)).
The steps below are the manual setup, e.g. for local testing.

### Prerequisites

- Docker with Docker Compose
- A [Discord application](https://discord.com/developers/applications) with a bot. No privileged intents are needed.

### 1. Configure

```bash
git clone https://github.com/jmaqueda/Feedsassa.git
cd Feedsassa
cp .env.example .env
```

Fill in `.env`. It's git-ignored; keep it that way, since it holds your secrets.
Set the variables below; everything else in `.env.example` can stay as it is.

| Variable | Needed for | Value |
|---|---|---|
| `DISCORD_TOKEN` | Bot | Bot token (Developer Portal → Bot) |
| `DB_PASSWORD` | Bot, panel, database | Any strong password |
| `BOT_OWNER_ID` | Bot, panel | Your Discord user ID |
| `OWNER_GUILD_ID` | Optional | Your own server's ID: the only server where `/servers` is registered (changed or cleared: removed from the old server at the next start) |
| `OWNER_ALERT_CHANNEL_ID` | Optional | A text channel in `OWNER_GUILD_ID`: the bot posts there when it joins or leaves a server (name, ID, members, new server count). A channel in another server is refused with a warning in the logs. Servers joined or left while the bot is offline aren't reported |
| `DISCORD_CLIENT_ID`, `DISCORD_CLIENT_SECRET` | Panel | Developer Portal → OAuth2 |
| `WEBAPP_SECRET_KEY` | Panel | `python -c "import secrets; print(secrets.token_hex(32))"` |
| `BOT_API_SECRET` | Bot, panel | Another value made the same way. The panel sends it to the bot's internal API, which refuses every request without it (and all of them while it's unset) |
| `WEBAPP_BASE_URL` | Panel | Public URL of the panel, default `http://localhost:8081` |
| `WEBAPP_URL` | Optional | Shows a "Webapp" button in `/help` |
| `SUPPORT_SERVER_URL` | Optional | Invite to your support server (`https://discord.gg/...` or `https://discord.com/invite/...`, nothing else): a "Support server" button in `/help` and a link in the panel's footer. Any other value is ignored with a warning in the logs |
| `WEBAPP_PORT` | Optional | Panel port on `127.0.0.1`, default 8081 (change `WEBAPP_BASE_URL` to match locally) |
| `COMPOSE_PROFILES`, `CLOUDFLARE_TUNNEL_TOKEN` | Optional | `tunnel` plus a tunnel token publishes the panel through Cloudflare (see [DEPLOY.md](DEPLOY.md)); `backup` makes a daily database dump into `backups/` (both: `tunnel,backup`) |
| `LOG_LEVEL` | Optional | `DEBUG` for detailed feed, interaction and feedback logs (bot and web panel) |
| `LEGAL_CONTACT`, `LEGAL_LOCATION`, `LEGAL_BACKUPS` | Public instance | Your contact, server location and backups for the panel's privacy policy and terms (examples in `.env.example`) |

In the Developer Portal, under **OAuth2 → Redirects**, add `<WEBAPP_BASE_URL>/auth/callback`
(for example `http://localhost:8081/auth/callback`).

Compose checks the panel's variables even when you start only the bot. If you
don't run the panel, set them to any placeholder.

### 2. Start

```bash
docker compose up -d
docker compose logs bot --tail 30
```

Invite the bot with the permissions below, then open the panel at
`WEBAPP_BASE_URL` and log in with Discord.

### Bot permissions

View Channels, Send Messages, Embed Links, Attach Files and Manage Webhooks.
The commands work in servers only: they aren't offered through Discord's User
Install or in DMs, so you can turn User Install off in the Developer Portal
(Installation page).

### Upgrading a Tausendsassa database

A new install gets the right schema automatically. A database created before
these migrations (this fork's own installs included) should run them once,
after updating the bot:

```bash
# Clears webhook URLs typed into the old panel field (they hold a token) and
# drops the unused analytics table
docker exec -i tausendsassa-db psql -U tausendsassa -d tausendsassa -v ON_ERROR_STOP=1 < db/migrations/004_clear_webhook_urls_drop_analytics.sql
# Optional: drops two tables nothing uses (per-server timezones, entry hashes)
docker exec -i tausendsassa-db psql -U tausendsassa -d tausendsassa -v ON_ERROR_STOP=1 < db/migrations/005_drop_unused_tables.sql
```

For a database created by upstream Tausendsassa, also:

```bash
# Required: adds the table behind the web panel Log
docker exec -i tausendsassa-db psql -U tausendsassa -d tausendsassa -v ON_ERROR_STOP=1 < db/migrations/002_bot_events.sql
# Required if the database lacks it (does nothing otherwise): restores the
# constraint the bot needs to remember what it posted
docker exec -i tausendsassa-db psql -U tausendsassa -d tausendsassa -v ON_ERROR_STOP=1 < db/migrations/003_posted_entries_unique.sql
# Optional: drops the map, calendar and moderation tables (back them up first, see the file)
docker exec -i tausendsassa-db psql -U tausendsassa -d tausendsassa -v ON_ERROR_STOP=1 < db/migrations/001_drop_removed_features.sql
```

## Tests

The tests are standalone scripts that take the repository path. Run them in the bot image:

```bash
docker compose build bot
for t in tests/test_*.py; do
  docker run --rm -v "$PWD:/src:ro" -w /src -e PYTHONPATH=/src -e DISCORD_TOKEN=dummy.dummy.dummy \
    tausendsassa-bot python "$t" /src
done
```

`tests/test_integrity.py` checks that the code holds together (every file
compiles and imports, the feed cog's parts and the code that uses it agree on
its names, the panel calls only routes the bot's API has).
`tests/test_static_security.py` reads the code and settings without running
them: no risky calls (eval, pickle, a shell, turned-off certificate checks),
SQL values passed as parameters, no secrets in log lines or in the
repository's files (`.env` is never read), non-root containers without
capabilities, libraries pinned with hashes, images pinned by digest, the panel on
`127.0.0.1` only, a read-only CI token and actions pinned to exact commits.

`tests/test_panel_feeds.py` tests the web panel's feed forms, its Post latest button, the owner's server list,
its security headers, input checks, the 50-feed limit, and logging in (the
OAuth state, the session cookie, refused cookies, and that every change needs
a login and that server). It skips in the bot
image: it runs in the webapp image against a throwaway PostgreSQL, where it
creates and drops its own database (the commands are at the top of the file).

GitHub Actions runs the same tests on every push and pull request
([`.github/workflows/tests.yml`](.github/workflows/tests.yml)): it builds both
images, runs every test in the bot image, then runs `tests/test_panel_feeds.py`
in the webapp image against a PostgreSQL 16 service container, and fails if
any test fails or the panel test skips. It also runs pip-audit on both images'
libraries and pyflakes' checks on the code. It uses dummy values only, no
repository secrets.

## Credits and license

Feedsassa is based on [Tausendsassa](https://github.com/spa1teN/Tausendsassa) by
[spa1teN](https://github.com/spa1teN), and is released under the same
[MIT License](LICENSE), which keeps the original copyright notice.

If you'd like to support the original creator of the bot, they're on
[Ko-fi](https://ko-fi.com/S5J826XE6U). Donations there go to spa1teN, not to
this fork.

Running a public instance? The web panel's privacy policy and terms
(`webapp/legal.py`) are a draft with placeholders for your contact details,
hosting location and backups. Set `LEGAL_CONTACT`, `LEGAL_LOCATION` and
`LEGAL_BACKUPS` in `.env` before inviting others, and review the text.
