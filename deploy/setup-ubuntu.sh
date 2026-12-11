#!/usr/bin/env bash
# Feedsassa: install or update on an Ubuntu server, with the web panel
# published through a Cloudflare Tunnel (no inbound ports). See DEPLOY.md.
#
#   git clone https://github.com/jmaqueda/Feedsassa.git ~/feedsassa
#   bash ~/feedsassa/deploy/setup-ubuntu.sh
#
# It works on the clone it lives in. Run it again at any time to update: it
# pulls the latest code, backs up the database, rebuilds, restarts and removes
# the old images. Your .env (secrets) is created once and never overwritten;
# an update only adds a generated BOT_API_SECRET to an .env that lacks one.
#
# Options (environment variables):
#   BRANCH=main          branch to deploy
#   SKIP_BACKUP_CRON=1   no database backups (neither nightly nor before updates)
# How many days of backups to keep is BACKUP_KEEP_DAYS in .env (default 14).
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
BACKUP_KEEP_DAYS=14               # default; main() reads BACKUP_KEEP_DAYS from .env
CRON_FILE=/etc/cron.d/feedsassa-backup
PRE_UPDATE_BACKUP=0               # set to 1 once a backup ran before this update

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
    check_disk
}

check_disk() {
    local path=/ free_gb root_dev vg="" lv="" vg_free
    [[ -d /var/lib/docker ]] && path=/var/lib/docker
    free_gb=$(df -BG --output=avail "$path" 2>/dev/null | tail -n 1 | tr -dc '0-9')
    if [[ -n "$free_gb" ]] && (( free_gb < 5 )); then
        warn "Only ${free_gb} GB free for Docker ($path). The images need about 2 GB, plus room for logs and backups."
    fi
    # Ubuntu's installer often gives the system volume only part of an LVM disk
    # (e.g. 100 GB) and leaves the rest unused. Changing disks is the
    # operator's call, so this only points it out.
    root_dev=$(findmnt -n -o SOURCE / 2>/dev/null || true)
    [[ "$root_dev" == /dev/mapper/* ]] && command -v lvs >/dev/null || return 0
    read -r vg lv < <($SUDO lvs --noheadings -o vg_name,lv_name "$root_dev" 2>/dev/null) || true
    [[ -n "$vg" && -n "$lv" ]] || return 0
    # Some locales print "828,46": treat the comma as the decimal point.
    vg_free=$($SUDO vgs --noheadings --units g --nosuffix -o vg_free "$vg" 2>/dev/null \
        | tr ',' '.' | tr -dc '0-9.' | cut -d. -f1)
    if (( ${vg_free:-0} >= 10 )); then
        info "${vg_free} GB of this disk isn't used by the system volume yet (Ubuntu's installer leaves it free)."
        info "To add it to /, which works while everything runs:  sudo lvextend -r -l +100%FREE /dev/$vg/$lv"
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

ensure_docker_at_boot() {
    # The containers come back after a reboot only if Docker itself starts at
    # boot (an existing install may only be socket-activated, or disabled).
    command -v systemctl >/dev/null || return 0
    [[ -n "$(systemctl list-unit-files --no-legend docker.service 2>/dev/null)" ]] || return 0
    [[ "$(systemctl is-enabled docker.service 2>/dev/null)" == enabled ]] && return 0
    if $SUDO systemctl enable --now docker.service >/dev/null 2>&1; then
        info "Docker now starts at boot, so the bot comes back after a reboot."
    else
        warn "Couldn't make Docker start at boot (sudo systemctl enable docker). After a reboot, start it yourself."
    fi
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

script_version() {  # the committed version (git blob) of this script
    git -C "$INSTALL_DIR" rev-parse HEAD:deploy/setup-ubuntu.sh 2>/dev/null || true
}

rerun_if_updated() {  # rerun_if_updated <version before update_code> <args...>
    # Bash already read this run's functions, so after the pull brought a new
    # version of this script, run that one; its new steps apply right away.
    local before=$1
    shift
    [[ -n "$before" && "$(script_version)" != "$before" && -z "${FEEDSASSA_SETUP_RERUN:-}" ]] || return 0
    info "This script was updated; running the new version."
    export FEEDSASSA_SETUP_RERUN=1
    exec bash "$INSTALL_DIR/deploy/setup-ubuntu.sh" "$@"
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

env_value() {  # env_value <key> [default]: value from .env without surrounding quotes, else the default
    local value dq='^"(.*)"$' sq="^'(.*)'\$"
    value=$(grep -m1 "^$1=" "$INSTALL_DIR/.env" 2>/dev/null | cut -d= -f2- || true)
    value=${value%$'\r'}
    if [[ "$value" =~ $dq || "$value" =~ $sq ]]; then value=${BASH_REMATCH[1]}; fi
    printf '%s' "${value:-${2:-}}"
}

tunnel_enabled() { [[ ",$(env_value COMPOSE_PROFILES)," == *",tunnel,"* ]]; }

env_filled() {  # env_filled <key>: set in .env to something other than blanks or empty quotes
    local value
    value=$(env_value "$1")
    value=${value//[\"\' ]/}
    [[ -n "$value" ]]
}

backups_enabled() { [[ "${SKIP_BACKUP_CRON:-}" != 1 ]]; }

backup_keep_days() {  # BACKUP_KEEP_DAYS from .env, else the default
    local days
    days=$(env_value BACKUP_KEEP_DAYS "$BACKUP_KEEP_DAYS")
    [[ "$days" =~ ^[1-9][0-9]{0,3}$ ]] \
        || die "BACKUP_KEEP_DAYS in .env must be a number of days (1-9999), not '$days'."
    printf '%s' "$days"
}

check_legal_backups() {  # warn when the privacy policy's backup sentence no longer matches the backups
    local text days re='([0-9]+) days'
    text=$(env_value LEGAL_BACKUPS)
    [[ -n "${text// /}" ]] || return 0
    if ! backups_enabled; then
        if [[ "$text" == *"every night"* ]]; then
            warn "LEGAL_BACKUPS in .env (shown in the privacy policy) still describes nightly backups, but SKIP_BACKUP_CRON=1 turns them off. Update it, then run this again."
        fi
        return 0
    fi
    [[ "$text" =~ $re ]] || return 0
    days=${BASH_REMATCH[1]}
    if (( days != BACKUP_KEEP_DAYS )); then
        warn "LEGAL_BACKUPS in .env (shown in the privacy policy) says ${days} days, but backups are kept ${BACKUP_KEEP_DAYS} days (BACKUP_KEEP_DAYS). Update it, then run this again."
    fi
}

add_bot_api_secret() {  # an .env from before BOT_API_SECRET existed gets a generated one
    local env_file="$INSTALL_DIR/.env"
    grep -q "^BOT_API_SECRET=" "$env_file" && return 0
    {
        [[ -z "$(tail -c1 "$env_file")" ]] || printf '\n'  # the last line may lack its newline
        printf '\n# Shared secret the web panel sends to the bot API (generated)\n'
        printf 'BOT_API_SECRET=%s\n' "$(random_hex 32)"
    } >> "$env_file" || die "Couldn't add BOT_API_SECRET to $env_file. Add a line BOT_API_SECRET=<64 random hex characters> yourself, then run this again."
    info "Added a generated BOT_API_SECRET to .env (the web panel's key to the bot API)."
}

check_existing_env() {
    info "Keeping the existing .env."
    add_bot_api_secret
    local missing=() key
    for key in DISCORD_TOKEN DB_PASSWORD BOT_OWNER_ID DISCORD_CLIENT_ID DISCORD_CLIENT_SECRET \
               WEBAPP_SECRET_KEY WEBAPP_BASE_URL BOT_API_SECRET; do
        [[ -n "$(env_value "$key")" ]] || missing+=("$key")
    done
    if tunnel_enabled && [[ -z "$(env_value CLOUDFLARE_TUNNEL_TOKEN)" ]]; then
        missing+=(CLOUDFLARE_TUNNEL_TOKEN)
    fi
    (( ${#missing[@]} == 0 )) || die ".env is missing: ${missing[*]}. Add them (see .env.example), then run this again."
    tunnel_enabled || warn "The Cloudflare Tunnel isn't enabled in .env (COMPOSE_PROFILES=tunnel): the panel is only reachable on 127.0.0.1:$(env_value WEBAPP_PORT 8081)."
    local legal=()
    for key in LEGAL_CONTACT LEGAL_LOCATION LEGAL_BACKUPS; do
        env_filled "$key" || legal+=("$key")
    done
    if (( ${#legal[@]} )); then
        info "The privacy policy and terms still show placeholders. Set ${legal[*]} in .env"
        info "(examples in .env.example), then run this again."
    fi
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
    local legal_contact legal_location legal_backups=""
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
    info "The web panel's privacy policy and terms show your details. Press Enter to skip one;"
    info "it shows a placeholder until you add it to .env."
    # The answers go into double quotes in .env, so these characters can't.
    local text_re='^[^"$`\\]{0,200}$' text_err='Leave out quotes ("), $, ` and \.'
    legal_contact=$(ask "Contact for privacy questions (Discord username, email or a URL)" "$text_re" "$text_err")
    legal_location=$(ask "Country or region of this server, e.g. Germany or the United States" "$text_re" "$text_err")
    if backups_enabled; then
        legal_backups="A copy of the database is made every night and before each update, and kept on the same server for ${BACKUP_KEEP_DAYS} days, readable only by the operator."
    fi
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
# Shared secret the web panel sends to the bot API (generated)
BOT_API_SECRET=$(random_hex 32)
WEBAPP_BASE_URL=https://${hostname}
WEBAPP_URL=https://${hostname}
WEBAPP_PORT=${port}

# Cloudflare Tunnel (starts the cloudflared container)
COMPOSE_PROFILES=tunnel
CLOUDFLARE_TUNNEL_TOKEN=${tunnel_token}

# The web panel's privacy policy and terms (/privacy, /terms); empty shows a
# placeholder. If you change BACKUP_KEEP_DAYS, update LEGAL_BACKUPS too.
LEGAL_CONTACT="${legal_contact}"
LEGAL_LOCATION="${legal_location}"
LEGAL_BACKUPS="${legal_backups}"

# Database backups: days of dumps to keep in ${BACKUP_DIR} (run this script
# again after changing it)
BACKUP_KEEP_DAYS=${BACKUP_KEEP_DAYS}
EOF
    )
    NEW_ENV=1
    info "Wrote .env (database password, session key and bot API secret generated)."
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
    if backups_enabled && (( PRE_UPDATE_BACKUP == 0 )); then
        # No backup ran before this update (a first install, or it failed): make
        # one now, which also shows that the nightly job works.
        local result
        if result=$(run_backup); then
            info "OK   database backup works: $result"
        else
            warn "The database backup failed: $result"
            failed=1
        fi
    fi
    return $failed
}

install_backup_cron() {
    if ! backups_enabled; then
        info "Skipping database backups (SKIP_BACKUP_CRON=1)."
        if [[ -e "$CRON_FILE" ]]; then
            $SUDO rm -f "$CRON_FILE"
            info "Removed the nightly backup job an earlier run installed ($CRON_FILE)."
            info "Dumps already made stay in $BACKUP_DIR; delete them yourself if you don't want them."
        fi
        return 0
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
    info "Nightly backup at 04:17 ($(date +%Z) server time) into $BACKUP_DIR, $BACKUP_KEEP_DAYS days kept (log: /var/log/feedsassa-backup.log)."
}

run_backup() {  # one database dump now with the installed backup script; prints "<file> (<size>)"
    local out
    out=$($SUDO env FEEDSASSA_DIR="$INSTALL_DIR" BACKUP_DIR="$BACKUP_DIR" KEEP_DAYS="$BACKUP_KEEP_DAYS" \
        DB_CONTAINER="$DB_CONTAINER" "$BACKUP_BIN" 2>&1) || { printf '%s' "$out"; return 1; }
    printf '%s' "${out##*backup written: }"
}

backup_before_update() {
    # Dump the database the running containers use before they're replaced, so
    # an update that goes wrong can be rolled back (DEPLOY.md, section 4). The
    # update goes on without it if it fails: the nightly backups still exist.
    backups_enabled || return 0
    [[ "$($SUDO docker inspect -f '{{.State.Running}}' "$DB_CONTAINER" 2>/dev/null)" == true ]] || return 0
    log "Backing up the database before updating"
    local result
    if result=$(run_backup); then
        PRE_UPDATE_BACKUP=1
        info "Saved $result"
    else
        warn "The backup before updating failed, so this update has none: $result"
    fi
}

print_summary() {
    local url client_id backups
    url=$(env_value WEBAPP_BASE_URL)
    client_id=$(env_value DISCORD_CLIENT_ID)
    if backups_enabled; then
        backups="nightly and before each update, in ${BACKUP_DIR}, ${BACKUP_KEEP_DAYS} days kept.
                    Copy them off this server too (DEPLOY.md, section 4)."
    else
        backups="off (SKIP_BACKUP_CRON=1)"
    fi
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
    4. Open ${url} and log in with Discord.

    Update later:   bash ${INSTALL_DIR}/deploy/setup-ubuntu.sh
    Logs:           sudo docker logs -f tausendsassa-bot
    Status:         cd ${INSTALL_DIR} && sudo docker compose ps
    Backups:        ${backups}
    Backup now:     sudo FEEDSASSA_DIR=${INSTALL_DIR} ${BACKUP_BIN}
EOF
}

main() {
    check_system
    install_docker
    ensure_docker_at_boot
    local script_before
    script_before=$(script_version)
    update_code
    rerun_if_updated "$script_before" "$@"
    write_env
    BACKUP_KEEP_DAYS=$(backup_keep_days)
    check_legal_backups
    sync_db_password
    prepare_dirs
    install_backup_cron
    backup_before_update
    start_stack
    clean_old_images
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
