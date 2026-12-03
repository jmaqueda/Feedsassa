#!/usr/bin/env bash
# Feedsassa: install or update on an Ubuntu server, with the web panel
# published through a Cloudflare Tunnel (no inbound ports). See DEPLOY.md.
#
#   git clone https://github.com/jmaqueda/Feedsassa.git && bash Feedsassa/deploy/setup-ubuntu.sh
#
# Run it again at any time to update: it pulls the latest code, rebuilds and
# restarts. Your .env (secrets) is created once and never overwritten.
#
# Options (environment variables):
#   INSTALL_DIR=/opt/feedsassa  where the code lives (default: the clone this
#                               script is in, else /opt/feedsassa)
#   BRANCH=main                 branch to deploy
#   SKIP_BACKUP_CRON=1          don't install the nightly database backup
#
# Needs: Ubuntu 22.04+ (x86-64 or ARM64), a user with sudo. Installs Docker
# Engine and the Compose plugin from Docker's apt repository if missing.

set -euo pipefail

REPO_URL="https://github.com/jmaqueda/Feedsassa.git"
BRANCH="${BRANCH:-main}"
BOT_UID=1000          # botuser in the bot image; owns logs/ and data/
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
    local mem_mb
    mem_mb=$(awk '/MemAvailable/ {print int($2/1024)}' /proc/meminfo 2>/dev/null || echo 0)
    if (( mem_mb > 0 && mem_mb < 700 )); then
        warn "Only ${mem_mb} MB RAM available. Feedsassa needs roughly 600-800 MB next to your other services."
    fi
}

# ── Docker ──────────────────────────────────────────────────────────────────

install_docker() {
    if command -v docker >/dev/null && $SUDO docker compose version >/dev/null 2>&1; then
        info "Docker $($SUDO docker version --format '{{.Server.Version}}' 2>/dev/null || echo '?') with Compose is installed."
        return
    fi
    if command -v docker >/dev/null; then
        log "Docker is installed, but the Compose plugin is missing; installing it"
        $SUDO apt-get update
        $SUDO apt-get install -y docker-compose-plugin \
            || die "Couldn't install docker-compose-plugin. Install Docker Compose v2, then run this again."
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

resolve_install_dir() {
    if [[ -n "${INSTALL_DIR:-}" ]]; then
        return
    fi
    local here
    here="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." 2>/dev/null && pwd || true)"
    if [[ -n "$here" && -f "$here/docker-compose.yml" && -d "$here/.git" ]]; then
        INSTALL_DIR="$here"
    else
        INSTALL_DIR=/opt/feedsassa
    fi
}

get_code() {
    command -v git >/dev/null || { $SUDO apt-get update; $SUDO apt-get install -y git; }
    if [[ -d "$INSTALL_DIR/.git" ]]; then
        log "Updating the code in $INSTALL_DIR ($BRANCH)"
        git -C "$INSTALL_DIR" fetch --quiet origin "$BRANCH"
        git -C "$INSTALL_DIR" checkout --quiet "$BRANCH"
        git -C "$INSTALL_DIR" merge --ff-only --quiet "origin/$BRANCH" \
            || die "Local changes in $INSTALL_DIR conflict with origin/$BRANCH. Resolve them, then run this again."
    else
        log "Downloading Feedsassa into $INSTALL_DIR"
        $SUDO mkdir -p "$INSTALL_DIR"
        $SUDO chown "$(id -u):$(id -g)" "$INSTALL_DIR"
        git clone --quiet --branch "$BRANCH" "$REPO_URL" "$INSTALL_DIR"
    fi
    info "At commit $(git -C "$INSTALL_DIR" log -1 --format='%h %s')"
}

# ── Configuration (.env) ────────────────────────────────────────────────────

random_hex() {  # random_hex <bytes>
    head -c "$1" /dev/urandom | od -An -tx1 | tr -d ' \n'
}

ask() {  # ask <prompt> <regex> <error> -> echoes the answer
    local answer
    while true; do
        read -r -p "    $1: " answer
        if [[ "$answer" =~ $2 ]]; then
            printf '%s' "$answer"
            return
        fi
        printf '    %s\n' "$3" >&2
    done
}

ask_secret() {  # ask_secret <prompt> <regex> <error> -> echoes the answer (input hidden)
    local answer
    while true; do
        read -r -s -p "    $1 (hidden): " answer
        printf '\n' >&2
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

write_env() {
    local env_file="$INSTALL_DIR/.env"
    if [[ -f "$env_file" ]]; then
        info "Keeping the existing .env (delete it to be asked again)."
        local missing=()
        local key
        for key in DISCORD_TOKEN DB_PASSWORD BOT_OWNER_ID DISCORD_CLIENT_ID DISCORD_CLIENT_SECRET \
                   WEBAPP_SECRET_KEY WEBAPP_BASE_URL CLOUDFLARE_TUNNEL_TOKEN COMPOSE_PROFILES; do
            grep -q "^${key}=." "$env_file" || missing+=("$key")
        done
        (( ${#missing[@]} == 0 )) || die ".env is missing: ${missing[*]}. Add them (see .env.example), then run this again."
        return
    fi

    log "Configuration: answers go into $env_file (only readable by you)"
    info "Use a separate Discord application for the public bot, not your test bot."
    info "Developer Portal: https://discord.com/developers/applications"
    local discord_token owner_id client_id client_secret hostname tunnel_token port
    discord_token=$(ask_secret "Bot token (Bot page)" '^[A-Za-z0-9_-]{20,}\.[A-Za-z0-9_-]{4,}\.[A-Za-z0-9_-]{20,}$' \
        "That doesn't look like a bot token (three parts separated by dots).")
    client_id=$(ask "Application ID (General Information page)" '^[0-9]{17,20}$' "Expected a 17-20 digit ID.")
    client_secret=$(ask_secret "OAuth2 client secret (OAuth2 page, Reset Secret)" '^[A-Za-z0-9_-]{16,}$' \
        "That doesn't look like a client secret.")
    owner_id=$(ask "Your Discord user ID (bot owner)" '^[0-9]{17,20}$' "Expected a 17-20 digit ID.")
    hostname=$(ask "Web panel hostname, e.g. panel.example.com" \
        '^([A-Za-z0-9]([A-Za-z0-9-]*[A-Za-z0-9])?\.)+[A-Za-z]{2,}$' "Expected a hostname like panel.example.com (no https://).")
    info "Cloudflare Zero Trust > Networks > Tunnels > your tunnel: copy the token (the long value after --token)."
    tunnel_token=$(ask_secret "Cloudflare Tunnel token" '^[A-Za-z0-9+/=_-]{80,}$' "That doesn't look like a tunnel token.")
    port=$(pick_port)

    (
        umask 077
        cat > "$env_file" <<EOF
# Feedsassa configuration, written by deploy/setup-ubuntu.sh on $(date -I).
# Secrets: keep this file private (chmod 600) and never commit it.

# Discord bot
DISCORD_TOKEN=${discord_token}
BOT_OWNER_ID=${owner_id}
AUTHORIZED_USERS=${owner_id}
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
    info "Wrote .env (database password and session key generated)."
    if [[ "$port" != 8081 ]]; then
        info "Port 8081 is taken on this server; the panel listens on 127.0.0.1:${port} instead."
    fi
}

env_value() {  # env_value <key> [default]: value from .env, else the default
    local value
    value=$(grep -m1 "^$1=" "$INSTALL_DIR/.env" 2>/dev/null | cut -d= -f2- || true)
    printf '%s' "${value:-${2:-}}"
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

panel_answers() {
    local code
    code=$(curl -s -o /dev/null -w '%{http_code}' "http://127.0.0.1:$(env_value WEBAPP_PORT 8081)/")
    [[ "$code" == 307 || "$code" == 200 ]]
}

bot_logged_in() { grep -q "Logged in as" < <($SUDO docker logs tausendsassa-bot 2>&1); }
tunnel_connected() { grep -q "Registered tunnel connection" < <($SUDO docker logs tausendsassa-tunnel 2>&1); }

check_stack() {
    log "Checking"
    local ok=0
    wait_for 90 "web panel answers on 127.0.0.1:$(env_value WEBAPP_PORT 8081)" panel_answers || ok=1
    wait_for 90 "bot logged in to Discord" bot_logged_in \
        || { ok=1; info "Bot log: sudo docker logs tausendsassa-bot --tail 50"; }
    wait_for 60 "Cloudflare Tunnel connected" tunnel_connected \
        || { ok=1; info "Tunnel log: sudo docker logs tausendsassa-tunnel --tail 30 (check the token)"; }
    return $ok
}

install_backup_cron() {
    if [[ "${SKIP_BACKUP_CRON:-}" == 1 ]]; then
        info "Skipping the backup cron job (SKIP_BACKUP_CRON=1)."
        return
    fi
    chmod +x "$INSTALL_DIR/deploy/backup.sh"
    $SUDO tee "$CRON_FILE" >/dev/null <<EOF
# Nightly Feedsassa database backup (deploy/setup-ubuntu.sh). Dumps go to
# /var/backups/feedsassa, 14 days kept; copy them off this server too.
SHELL=/bin/bash
PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
17 4 * * * root $INSTALL_DIR/deploy/backup.sh >> /var/log/feedsassa-backup.log 2>&1
EOF
    $SUDO chmod 644 "$CRON_FILE"
    info "Nightly backup at 04:17 into /var/backups/feedsassa (log: /var/log/feedsassa-backup.log)."
}

print_summary() {
    local host client_id
    host=$(env_value WEBAPP_BASE_URL)
    client_id=$(env_value DISCORD_CLIENT_ID)
    log "Done. Remaining steps, if not done yet"
    cat <<EOF
    1. Cloudflare dashboard > your tunnel > Public Hostname:
         hostname  ${host#https://}
         service   HTTP  webapp:8081
    2. Discord Developer Portal > OAuth2 > Redirects, add:
         ${host}/auth/callback
    3. Invite the bot:
         https://discord.com/oauth2/authorize?client_id=${client_id}&permissions=536923136&scope=bot%20applications.commands
       (to publish posts in announcement channels, also grant Manage Messages)
    4. Open ${host} and log in with Discord.

    Update later:   bash ${INSTALL_DIR}/deploy/setup-ubuntu.sh
    Logs:           sudo docker logs -f tausendsassa-bot
    Status:         cd ${INSTALL_DIR} && sudo docker compose ps
EOF
}

main() {
    check_system
    install_docker
    resolve_install_dir
    get_code
    write_env
    prepare_dirs
    start_stack
    install_backup_cron
    local healthy=0
    check_stack || healthy=1
    print_summary
    if (( healthy != 0 )); then
        warn "Some checks didn't pass yet; see the hints above. Re-running this script is safe."
    fi
}

if [[ "${BASH_SOURCE[0]}" == "$0" ]]; then
    main "$@"
fi
