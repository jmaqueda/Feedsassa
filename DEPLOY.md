# Deploying Feedsassa on an Ubuntu server

This runs Feedsassa on a Linux server you already have (it happily shares one
with, say, a Minecraft server) and publishes the web panel through a
**Cloudflare Tunnel**: the server makes an outbound connection to Cloudflare,
so no inbound port is opened and no certificate is managed on the server.

```
Discord  <── bot (outbound)
Browser ──HTTPS──> Cloudflare ──tunnel (outbound from your server)──> web panel
                                                                      │
                                         bot ── PostgreSQL ───────────┘   (Docker, one private network)
```

**Footprint:** four containers (bot, web panel, PostgreSQL, cloudflared), about
600–800 MB of RAM, ~2 GB of disk for the images, very little CPU. Nothing listens
on a public port; the panel is bound to `127.0.0.1` (port 8081, or the next free
one if something else uses it). It uses its own Docker network and container
names, so it doesn't touch other services.

**Disk use stays bounded:** Docker keeps at most 30 MB of output per container
(3 files of 10 MB), the bot's own log files are kept 30 days, backups 14 days
(`BACKUP_KEEP_DAYS`), and the database prunes old posted entries (7 days) and
Log entries (30 days).
Each update removes the previous images and build cache unused for a week.

## 1. Before you start (once)

### A domain on Cloudflare
Buy one at [Cloudflare Registrar](https://www.cloudflare.com/products/registrar/)
(at-cost pricing), or add a domain you own to Cloudflare and switch its
nameservers there. The panel will live on a subdomain, e.g. `panel.example.com`.

### A Discord application for the public bot
In the [Developer Portal](https://discord.com/developers/applications), create a
**new** application. Keep your test bot separate: one token must never run in
two places.
- **Bot** page: Reset Token and copy it. No privileged intents are needed.
- **General Information**: copy the Application ID.
- **OAuth2** page: Reset Secret and copy the client secret.

### A Cloudflare Tunnel
1. Cloudflare dashboard → **Zero Trust** → **Networks** → **Tunnels** →
   **Create a tunnel** → **Cloudflared**. Name it `feedsassa`.
2. On the connector step, pick **Docker** and copy the token: the long value
   after `--token` (starts with `eyJ`). Don't run the command shown; the setup
   script runs cloudflared for you.
3. **Public Hostname** → add one:
   - Subdomain `panel`, Domain your domain
   - Service type **HTTP**, URL **`webapp:8081`**
   
   `webapp` is the panel's name on the Docker network that cloudflared joins.

## 2. Install

On the server, as a user with `sudo`:

```bash
git clone https://github.com/jmaqueda/Feedsassa.git ~/feedsassa
bash ~/feedsassa/deploy/setup-ubuntu.sh
```

Run it in an interactive SSH session (it asks questions on the first run). The
script works on the clone it lives in, so keep that folder. It:
1. checks the server: free memory and disk, and points out disk space the
   system volume doesn't use yet (Ubuntu's installer often leaves most of an
   LVM disk unused) with the command to add it;
2. installs Docker Engine and Compose from Docker's apt repository if they're
   missing; an existing Docker install is reused (Compose is added if needed,
   also for Ubuntu's own `docker.io`). Either way Docker is set to start at
   boot, so the bot comes back after a reboot;
3. asks for the bot token, application ID, client secret, your Discord user ID,
   the panel hostname and the tunnel token (secrets are typed hidden), then,
   optionally, a contact and the server's country for the privacy policy and
   terms. It writes them to `~/feedsassa/.env` (mode 600), generating the
   database password, the session key and the bot API secret, and describing
   the backups below in the privacy policy;
4. installs a nightly database backup: a root-owned copy of `deploy/backup.sh`
   at `/usr/local/sbin/feedsassa-backup`, run from `/etc/cron.d/feedsassa-backup`;
5. builds and starts the containers;
6. checks that the panel answers, the bot logged in, the tunnel connected and
   a backup works, and prints the remaining steps.

Already publishing the panel another way? Create `.env` yourself without
`COMPOSE_PROFILES=tunnel`; the script then skips the tunnel.

Then:
- **Discord Developer Portal → OAuth2 → Redirects**: add
  `https://panel.example.com/auth/callback`.
- **Invite the bot** with the link the script prints (View Channels, Send
  Messages, Embed Links, Attach Files, Manage Webhooks).
- Open `https://panel.example.com` and log in with Discord.
- **Skipped the privacy questions?** Fill them in before other servers use the
  bot: set `LEGAL_CONTACT` and `LEGAL_LOCATION` in `~/feedsassa/.env`
  (examples in `.env.example`), then run `sudo docker compose up -d` in
  `~/feedsassa`. Each update reminds you while one is empty.

## 3. Day to day

| Task | Command |
|---|---|
| Update to the latest code (backs up the database first) | `bash ~/feedsassa/deploy/setup-ubuntu.sh` |
| Back up now | `sudo FEEDSASSA_DIR="$HOME/feedsassa" /usr/local/sbin/feedsassa-backup` |
| Status | `cd ~/feedsassa && sudo docker compose ps` |
| Bot log | `sudo docker logs -f tausendsassa-bot` |
| Panel / tunnel log | `sudo docker logs tausendsassa-webapp` / `sudo docker logs tausendsassa-tunnel` |
| Restart everything | `cd ~/feedsassa && sudo docker compose restart` |
| Stop / start | `sudo docker compose stop` / `sudo docker compose up -d` (in `~/feedsassa`) |
| More detailed logs | set `LOG_LEVEL=DEBUG` in `.env`, then `sudo docker compose up -d` |

The script never overwrites `.env`. The one thing an update adds is a
generated `BOT_API_SECRET` (the key the panel needs for the bot's internal
API), to an `.env` written before that setting existed; Compose won't start
without it. To change a setting, edit `.env` and run
`sudo docker compose up -d` in `~/feedsassa`. If you delete `.env` and run the
script again, it asks the questions again and keeps your existing database,
updating its password to the newly generated one.

## 4. Backups and restore

Dumps go to `/var/backups/feedsassa` (root-only, log in
`/var/log/feedsassa-backup.log`): one every night at 04:17 server time, and one
each time the setup script updates, before the containers are replaced (if an
update goes wrong, restore that one). They're kept 14 days; to change that,
set `BACKUP_KEEP_DAYS` in `.env` and run the setup script again (and update
`LEGAL_BACKUPS`, which the privacy policy shows). They contain everything in
the database, including cached webhook tokens, so keep copies off the server
somewhere private as well (for example a nightly `rsync` or `rclone` from
another machine). Take one now with
`sudo FEEDSASSA_DIR="$HOME/feedsassa" /usr/local/sbin/feedsassa-backup`.
The cron job runs that root-owned copy rather than the script in your clone,
so nothing your user can change runs as root; re-running the setup script
refreshes the copy. To run without backups, use `SKIP_BACKUP_CRON=1 bash
~/feedsassa/deploy/setup-ubuntu.sh` (on every run); it removes the nightly job
an earlier run installed and leaves the dumps already made.

Restore a dump (replaces the current database):

```bash
cd ~/feedsassa
sudo docker compose stop bot webapp
sudo docker exec tausendsassa-db psql -U tausendsassa -d postgres \
  -c "DROP DATABASE tausendsassa;" -c "CREATE DATABASE tausendsassa OWNER tausendsassa;"
gunzip -c /var/backups/feedsassa/feedsassa-YYYYMMDD-HHMMSS.sql.gz \
  | sudo docker exec -i tausendsassa-db psql -U tausendsassa -d tausendsassa -v ON_ERROR_STOP=1
sudo docker compose start bot webapp
```

### Bringing your feeds over from another machine (optional)
On the old machine: `docker exec tausendsassa-db pg_dump -U tausendsassa -d tausendsassa --no-owner | gzip > feedsassa.sql.gz`,
copy the file to the server, then restore it as above. A database from upstream
Tausendsassa also needs `db/migrations/002_bot_events.sql` and
`003_posted_entries_unique.sql` (see the README).

### After updating from an older version
An install from before migration 004 should run it once (it clears webhook URLs
typed into an old panel field and drops an unused table):
`sudo docker exec -i tausendsassa-db psql -U tausendsassa -d tausendsassa -v ON_ERROR_STOP=1 < ~/feedsassa/db/migrations/004_clear_webhook_urls_drop_analytics.sql`

Migration 005 is optional and drops two tables nothing uses (per-server
timezones, entry hashes). Run it after the update, not before:
`sudo docker exec -i tausendsassa-db psql -U tausendsassa -d tausendsassa -v ON_ERROR_STOP=1 < ~/feedsassa/db/migrations/005_drop_unused_tables.sql`
Older versions also kept a `data/cache` folder, which can be deleted.

## 5. Security notes

- Secrets live only in `.env` on the server (`chmod 600`, git-ignored).
- No inbound ports: the bot connects out to Discord, the tunnel out to
  Cloudflare. Docker's published ports bypass UFW, which is why the panel is
  bound to `127.0.0.1` only; keep it that way.
- The bot's internal API (port 8090) isn't published, and it answers only
  requests carrying `BOT_API_SECRET`, so other containers on the Docker
  network (such as the tunnel) can't use it.
- The panel already requires Discord login and only shows servers you
  administer. For extra protection, Cloudflare Access can put a login in front
  of it (note that other servers' admins would then need access too).
- Keep the server patched (`unattended-upgrades`) and SSH key-only.
- The bot refuses feed and image addresses inside private networks (your
  LAN, Docker's network, the server itself), so server admins and feed authors
  can't use it to reach other machines.

## 6. Troubleshooting

| Symptom | Fix |
|---|---|
| Cloudflare shows error 1033 / tunnel down | `sudo docker logs tausendsassa-tunnel`: usually a wrong or revoked token. Fix `CLOUDFLARE_TUNNEL_TOKEN` in `.env`, then `sudo docker compose up -d`. |
| Cloudflare shows 502 | The public hostname's service must be `HTTP` + `webapp:8081`; check `sudo docker compose ps` that the panel is up. |
| Discord login says "Invalid OAuth2 redirect_uri" | The redirect in the Developer Portal must be exactly `https://<your hostname>/auth/callback`, matching `WEBAPP_BASE_URL`. |
| Bot exits with "Directory is not writable: logs" | `sudo chown -R 1000:1000 ~/feedsassa/logs ~/feedsassa/data` (the bot runs as UID 1000) |
| The script stops with "No input" | Run it in an interactive session: `ssh -t user@server bash ~/feedsassa/deploy/setup-ubuntu.sh` |
| Bot can't post in a channel | It needs Manage Webhooks there; the web panel's Log says which channel and why. |
| Is the bot connected? | `cat ~/feedsassa/data/status.json`: gateway status, loaded cogs, counters and recent warnings, updated by the running bot. |
