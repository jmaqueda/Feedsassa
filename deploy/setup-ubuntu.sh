#!/usr/bin/env bash
# Feedsassa: install or update on an Ubuntu server, with the web panel
# published through a Cloudflare Tunnel (no inbound ports). See DEPLOY.md.
#
#   git clone https://github.com/jmaqueda/Feedsassa.git ~/feedsassa
#   bash ~/feedsassa/deploy/setup-ubuntu.sh
#
# It works on the clone it lives in. Run it again at any time to update: it
# pulls the latest code, rebuilds, restarts and removes the old images. Your
# .env (secrets) is created once and never overwritten.
#
# Options (environment variables):
#   BRANCH=main          branch to deploy
#   SKIP_BACKUP_CRON=1   don't install the nightly database backup
#
# Needs: Ubuntu 22.04+ (x86-64 or ARM64), a user with sudo, an interactive
# terminal on the first run (for the questions). Installs Docker Engine and
# the Compose plugin if missing; an existing Docker install is reused.

set -euo pipefail

BRANCH="${BRANCH:-main}"
BOT_UID=1000                      # botuser in the bot image (pinned in Dockerfile)
DB_CONTAINER="${DB_CONTAINER:-tausendsassa-db}"
DB_VOLUME=tausendsassa-postgres-data
BACKUP_BIN=/usr/local/sbin/feedsassa-backup
BACKUP_DIR=/var/backups/feedsassa
BACKUP_KEEP_DAYS=14
CRON_FILE=/etc/cron.d/feedsassa-backup

log()  { printf '\n\033[1;34m==>\033[0m %s\n' "$*"; }
info() { printf '    %s\n' "$*"; }
warn() { printf '\033[1;33mWARNING:\033[0m %s\n' "$*" >&2; }
die()  { printf '\033[1;31mERROR:\033[0m %s\n' "$*" >&2; exit 1; }

SUDO=""
if [[ $EUID -ne 0 ]]; then
    command -v sudo >/dev/null || die "Run as root or install sudo."
    SUDO="sudo"
fi

# The clone this script lives in: deploy/.. of this file.
INSTALL_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

# ── Checks ──────────────────────────────────────────────────────────────────

check_system() {
    if [[ -r /etc/os-release ]]; then
        # shellcheck disable=SC1091
        . /etc/os-release
        [[ "${ID:-}" == "ubuntu" ]] || warn "This is ${PRETTY_NAME:-not Ubuntu}; the script targets Ubuntu."
    fi
    case "$(uname -m)" in
        x86_64|aarch64|arm64) ;;
        *) die "Unsupported CPU architecture: $(uname -m) (need x86-64 or ARM64)." ;;
    esac
    [[ -f "$INSTALL_DIR/docker-compose.yml" && -d "$INSTALL_DIR/.git" ]] \
        || die "Run this script from a clone of the repository (see DEPLOY.md)."
    local mem_mb
    mem_mb=$(awk '/MemAvailable/ {print int($2/1024)}' /proc/meminfo 2>/dev/null || echo 0)
    if (( mem_mb > 0 && mem_mb < 700 )); then
        warn "Only ${mem_mb} MB RAM available. Feedsassa needs roughly 600-800 MB next to your other services."
    fi
}

# ── Docker ──────────────────────────────────────────────────────────────────

installed() { dpkg -s "$1" >/dev/null 2>&1; }

compose_package() {  # the Compose v2 package matching the installed Docker
    if installed docker-ce; then
        echo docker-compose-plugin        # Docker's apt repository
    elif installed docker.io; then
        echo docker-compose-v2            # Ubuntu's own packages
    fi
}

install_docker() {
    if command -v docker >/dev/null && $SUDO docker compose version >/dev/null 2>&1; then
        info "Docker $($SUDO docker version --format '{{.Server.Version}}' 2>/dev/null || echo '?') with Compose is installed."
        return
    fi
    if command -v docker >/dev/null; then
        local pkg
        pkg=$(compose_package)
        [[ -n "$pkg" ]] || die "Docker is installed (not from apt, e.g. a snap) but 'docker compose' is missing. Install Docker Compose v2, then run this again."
        log "Docker is installed, but Compose v2 is missing; installing $pkg"
        $SUDO apt-get update
        $SUDO apt-get install -y "$pkg" \
            || die "Couldn't install $pkg. Install Docker Compose v2, then run this again."
        return
    fi
    log "Installing Docker Engine from Docker's apt repository"
    $SUDO apt-get update
    $SUDO apt-get install -y ca-certificates curl
    $SUDO install -m 0755 -d /etc/apt/keyrings
    $SUDO curl -fsSL https://download.docker.com/linux/ubuntu/gpg -o /etc/apt/keyrings/docker.asc
    $SUDO chmod a+r /etc/apt/keyrings/docker.asc
    local codename
    # shellcheck disable=SC1091
    codename=$(. /etc/os-release && echo "${UBUNTU_CODENAME:-$VERSION_CODENAME}")
    echo "deb [arch=$(dpkg --print-architecture) signed-by=/etc/apt/keyrings/docker.asc] https://download.docker.com/linux/ubuntu ${codename} stable" \
        | $SUDO tee /etc/apt/sources.list.d/docker.list >/dev/null
    $SUDO apt-get update
    $SUDO apt-get install -y docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin
    $SUDO systemctl enable --now docker
}

# ── Code ────────────────────────────────────────────────────────────────────

update_code() {
    command -v git >/dev/null || { $SUDO apt-get update; $SUDO apt-get install -y git; }
    log "Updating the code in $INSTALL_DIR ($BRANCH)"
    git -C "$INSTALL_DIR" fetch --quiet origin "$BRANCH"
    git -C "$INSTALL_DIR" checkout --quiet "$BRANCH"
    git -C "$INSTALL_DIR" merge --ff-only --quiet "origin/$BRANCH" \
        || die "Local changes in $INSTALL_DIR conflict with origin/$BRANCH. Resolve them, then run this again."
    info "At commit $(git -C "$INSTALL_DIR" log -1 --format='%h %s')"
}

# ── Configuration (.env) ────────────────────────────────────────────────────

random_hex() {  # random_hex <bytes>
    head -c "$1" /dev/urandom | od -An -tx1 | tr -d ' \n'
}

ask() {  # ask [-s] <prompt> <regex> <error>: echoes a valid answer (-s: hidden input)
    local hidden=""
    if [[ "$1" == "-s" ]]; then hidden=1; shift; fi
    local answer
    while true; do
        if [[ -n "$hidden" ]]; then
            read -r -s -p "    $1 (hidden): " answer || die "No input. Run this in an interactive terminal (ssh -t)."
            printf '\n' >&2
        else
            read -r -p "    $1: " answer || die "No input. Run this in an interactive terminal (ssh -t)."
        fi
        if [[ "$answer" =~ $2 ]]; then
            printf '%s' "$answer"
            return
        fi
        printf '    %s\n' "$3" >&2
    done
}

port_in_use() {  # port_in_use <port>: true if something listens on it
    # Not "cmd | grep -q": with pipefail, grep exiting early can fail the pipe.
    grep -q . < <(ss -Hltn "sport = :$1" 2>/dev/null)
}

pick_port() {
    local port=8081
    while port_in_use "$port"; do
        port=$((port + 1))
        (( port > 8099 )) && die "No free port between 8081 and 8099 for the web panel."
    done
    printf '%s' "$port"
}

env_value() {  # env_value <key> [default]: value from .env, else the default
    local value
    value=$(grep -m1 "^$1=" "$INSTALL_DIR/.env" 2>/dev/null | cut -d= -f2- || true)
    printf '%s' "${value:-${2:-}}"
}

tunnel_enabled() { [[ ",$(env_value COMPOSE_PROFILES)," == *",tunnel,"* ]]; }

check_existing_env() {
    info "Keeping the existing .env."
    local missing=() key
    for key in DISCORD_TOKEN DB_PASSWORD BOT_OWNER_ID DISCORD_CLIENT_ID DISCORD_CLIENT_SECRET \
               WEBAPP_SECRET_KEY WEBAPP_BASE_URL; do
        [[ -n "$(env_value "$key")" ]] || missing+=("$key")
    done
    if tunnel_enabled && [[ -z "$(env_value CLOUDFLARE_TUNNEL_TOKEN)" ]]; then
        missing+=(CLOUDFLARE_TUNNEL_TOKEN)
    fi
    (( ${#missing[@]} == 0 )) || die ".env is missing: ${missing[*]}. Add them (see .env.example), then run this again."
    tunnel_enabled || warn "The Cloudflare Tunnel isn't enabled in .env (COMPOSE_PROFILES=tunnel): the panel is only reachable on 127.0.0.1:$(env_value WEBAPP_PORT 8081)."
}

write_env() {  # sets NEW_ENV=1 when it creates .env
    local env_file="$INSTALL_DIR/.env"
    NEW_ENV=0
    if [[ -f "$env_file" ]]; then
        check_existing_env
        return
    fi

    log "Configuration: answers go into $env_file (only readable by you)"
    info "Use a separate Discord application for the public bot, not your test bot."
    info "Developer Portal: https://discord.com/developers/applications"
    local discord_token owner_id client_id client_secret hostname tunnel_token port
    discord_token=$(ask -s "Bot token (Bot page)" '^[A-Za-z0-9_-]{20,}\.[A-Za-z0-9_-]{4,}\.[A-Za-z0-9_-]{20,}$' \
        "That doesn't look like a bot token (three parts separated by dots).")
    client_id=$(ask "Application ID (General Information page)" '^[0-9]{17,20}$' "Expected a 17-20 digit ID.")
    client_secret=$(ask -s "OAuth2 client secret (OAuth2 page, Reset Secret)" '^[A-Za-z0-9_-]{16,}$' \
        "That doesn't look like a client secret.")
    owner_id=$(ask "Your Discord user ID (bot owner)" '^[0-9]{17,20}$' "Expected a 17-20 digit ID.")
    hostname=$(ask "Web panel hostname, e.g. panel.example.com" \
        '^([A-Za-z0-9]([A-Za-z0-9-]*[A-Za-z0-9])?\.)+[A-Za-z]{2,}$' "Expected a hostname like panel.example.com (no https://).")
    info "Cloudflare Zero Trust > Networks > Tunnels > your tunnel: copy the token (the long value after --token)."
    tunnel_token=$(ask -s "Cloudflare Tunnel token" '^[A-Za-z0-9+/=_-]{80,}$' "That doesn't look like a tunnel token.")
    port=$(pick_port)

    (
        umask 077
        cat > "$env_file" <<EOF
# Feedsassa configuration, written by deploy/setup-ubuntu.sh on $(date -I).
# Secrets: keep this file private (chmod 600) and never commit it.

# Discord bot
DISCORD_TOKEN=${discord_token}
BOT_OWNER_ID=${owner_id}
LOG_LEVEL=INFO

# Database (generated)
DB_PASSWORD=$(random_hex 24)

# Web panel
DISCORD_CLIENT_ID=${client_id}
DISCORD_CLIENT_SECRET=${client_secret}
WEBAPP_SECRET_KEY=$(random_hex 32)
WEBAPP_BASE_URL=https://${hostname}
WEBAPP_URL=https://${hostname}
WEBAPP_PORT=${port}

# Cloudflare Tunnel (starts the cloudflared container)
COMPOSE_PROFILES=tunnel
CLOUDFLARE_TUNNEL_TOKEN=${tunnel_token}
EOF
    )
    NEW_ENV=1
    info "Wrote .env (database password and session key generated)."
    if [[ "$port" != 8081 ]]; then
        info "Port 8081 is taken on this server; the panel listens on 127.0.0.1:${port} instead."
    fi
}

sync_db_password() {
    # A new .env brings a new DB_PASSWORD, but an existing database volume
    # keeps the password it was created with (Postgres ignores
    # POSTGRES_PASSWORD then). Set the volume's password to the new one so
    # the data stays usable. The SQL goes through stdin, not the command
    # line, so the password never shows up in the process list.
    [[ "${NEW_ENV:-0}" == 1 ]] || return 0
    $SUDO docker volume inspect "$DB_VOLUME" >/dev/null 2>&1 || return 0
    log "Found the database from an earlier install; setting its password to the new one in .env"
    (cd "$INSTALL_DIR" && $SUDO docker compose up -d postgres)
    local user db i
    user=$(env_value DB_USER tausendsassa)
    db=$(env_value DB_NAME tausendsassa)
    for (( i = 0; i < 30; i++ )); do
        $SUDO docker exec "$DB_CONTAINER" pg_isready -U "$user" -d "$db" >/dev/null 2>&1 && break
        sleep 2
    done
    printf "ALTER USER \"%s\" PASSWORD '%s';\n" "$user" "$(env_value DB_PASSWORD)" \
        | $SUDO docker exec -i "$DB_CONTAINER" psql -q -v ON_ERROR_STOP=1 -U "$user" -d "$db" >/dev/null \
        || die "Couldn't update the database password. To start with an empty database instead: sudo docker volume rm $DB_VOLUME"
    info "Database password updated; existing feeds and feedback are kept."
}

# ── Start ───────────────────────────────────────────────────────────────────

prepare_dirs() {
    mkdir -p "$INSTALL_DIR/logs" "$INSTALL_DIR/data"
    $SUDO chown -R "$BOT_UID:$BOT_UID" "$INSTALL_DIR/logs" "$INSTALL_DIR/data"
}

start_stack() {
    log "Building and starting the containers (the first build takes a few minutes)"
    (cd "$INSTALL_DIR" && $SUDO docker compose up -d --build --remove-orphans)
}

clean_old_images() {
    # Each update builds new bot and panel images. Remove this project's old ones
    # (no container uses them) and build cache unused for a week, so updates
    # don't fill the disk. Other projects' images are left alone.
    local project result
    project=$($SUDO docker inspect -f '{{index .Config.Labels "com.docker.compose.project"}}' \
        tausendsassa-bot 2>/dev/null || true)
    if [[ -n "$project" ]]; then
        if result=$($SUDO docker image prune -f --filter "label=com.docker.compose.project=$project" 2>&1 | tail -n 1); then
            info "Removed old images (freed ${result##*: })."
        else
            warn "Couldn't remove old images: ${result}"
        fi
    fi
    if ! $SUDO docker builder prune -f --filter until=168h >/dev/null 2>&1; then
        warn "Couldn't clean the build cache (sudo docker builder prune)."
    fi
}

wait_for() {  # wait_for <seconds> <description> <command...>
    local seconds=$1 what=$2
    shift 2
    local i
    for (( i = 0; i < seconds; i += 3 )); do
        if "$@" >/dev/null 2>&1; then
            info "OK   $what"
            return 0
        fi
        sleep 3
    done
    warn "Not confirmed after ${seconds}s: $what"
    return 1
}

panel_answers() {  # panel_answers <port>
    local code
    code=$(curl -s -o /dev/null -w '%{http_code}' "http://127.0.0.1:$1/")
    [[ "$code" == 307 || "$code" == 200 ]]
}

running_with_log() {  # running_with_log <container> <text>: running, and its current run logged <text>
    # Only the current run's log counts (--since its start), so a line left
    # over from before a crash or restart can't pass for a healthy service.
    local started
    [[ "$($SUDO docker inspect -f '{{.State.Running}}' "$1" 2>/dev/null)" == true ]] || return 1
    started=$($SUDO docker inspect -f '{{.State.StartedAt}}' "$1")
    grep -q "$2" < <($SUDO docker logs --since "$started" "$1" 2>&1)
}

check_stack() {  # returns non-zero if any check failed
    log "Checking"
    local failed=0 port
    port=$(env_value WEBAPP_PORT 8081)
    wait_for 90 "web panel answers on 127.0.0.1:${port}" panel_answers "$port" || failed=1
    wait_for 90 "bot logged in to Discord" running_with_log tausendsassa-bot "Logged in as" \
        || { failed=1; info "Bot log: sudo docker logs tausendsassa-bot --tail 50"; }
    if tunnel_enabled; then
        wait_for 60 "Cloudflare Tunnel connected" running_with_log tausendsassa-tunnel "Registered tunnel connection" \
            || { failed=1; info "Tunnel log: sudo docker logs tausendsassa-tunnel --tail 30 (check the token)"; }
    fi
    return $failed
}

install_backup_cron() {
    if [[ "${SKIP_BACKUP_CRON:-}" == 1 ]]; then
        info "Skipping the backup cron job (SKIP_BACKUP_CRON=1)."
        return
    fi
    # Cron runs as root, so it runs a root-owned copy, not the script in the
    # clone (which your user, and git pull, can change).
    $SUDO install -o root -g root -m 0755 "$INSTALL_DIR/deploy/backup.sh" "$BACKUP_BIN"
    $SUDO tee "$CRON_FILE" >/dev/null <<EOF
# Nightly Feedsassa database backup, installed by deploy/setup-ubuntu.sh
# (re-run it to update $BACKUP_BIN). Copy the dumps off this server too.
SHELL=/bin/bash
PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
17 4 * * * root FEEDSASSA_DIR=$INSTALL_DIR BACKUP_DIR=$BACKUP_DIR KEEP_DAYS=$BACKUP_KEEP_DAYS $BACKUP_BIN >> /var/log/feedsassa-backup.log 2>&1
EOF
    $SUDO chmod 644 "$CRON_FILE"
    info "Nightly backup at 04:17 into $BACKUP_DIR, $BACKUP_KEEP_DAYS days kept (log: /var/log/feedsassa-backup.log)."
}

print_summary() {
    local url client_id
    url=$(env_value WEBAPP_BASE_URL)
    client_id=$(env_value DISCORD_CLIENT_ID)
    log "Done. Remaining steps, if not done yet"
    if tunnel_enabled; then
        cat <<EOF
    1. Cloudflare dashboard > your tunnel > Public Hostname:
         hostname  ${url#https://}
         service   HTTP  webapp:8081
EOF
    else
        info "1. Publish the panel (127.0.0.1:$(env_value WEBAPP_PORT 8081)) through a tunnel or reverse proxy."
    fi
    cat <<EOF
    2. Discord Developer Portal > OAuth2 > Redirects, add:
         ${url}/auth/callback
    3. Invite the bot:
         https://discord.com/oauth2/authorize?client_id=${client_id}&permissions=536923136&scope=bot%20applications.commands
       (to publish posts in announcement channels, also grant Manage Messages)
    4. Open ${url} and log in with Discord.

    Update later:   bash ${INSTALL_DIR}/deploy/setup-ubuntu.sh
    Logs:           sudo docker logs -f tausendsassa-bot
    Status:         cd ${INSTALL_DIR} && sudo docker compose ps
    Backup now:     sudo FEEDSASSA_DIR=${INSTALL_DIR} ${BACKUP_BIN}
EOF
}

main() {
    check_system
    install_docker
    update_code
    write_env
    sync_db_password
    prepare_dirs
    start_stack
    clean_old_images
    install_backup_cron
    local failed=0
    check_stack || failed=1
    print_summary
    if (( failed )); then
        warn "Some checks didn't pass yet; see the hints above. Re-running this script is safe."
    fi
}

# Run main only when executed, so tests can source the functions.
if [[ "${BASH_SOURCE[0]}" == "$0" ]]; then
    main "$@"
fi
