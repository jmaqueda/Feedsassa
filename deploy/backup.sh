#!/usr/bin/env bash
# Dump the Feedsassa database to a gzip file and keep the last KEEP_DAYS days.
# deploy/setup-ubuntu.sh installs a root-owned copy as
# /usr/local/sbin/feedsassa-backup and runs it nightly from cron. See
# DEPLOY.md for restoring.
#
# Environment:
#   FEEDSASSA_DIR  the clone; DB_USER / DB_NAME are read from its .env if set
#   BACKUP_DIR     where dumps go           (default /var/backups/feedsassa)
#   KEEP_DAYS      days of dumps to keep    (default: BACKUP_KEEP_DAYS in
#                  the .env, else 14)
#   DB_CONTAINER   database container name  (default tausendsassa-db)
#
# The dumps contain everything in the database (feeds, feedback, cached
# webhook tokens), so the folder is root-only. Copy them off the server too.

set -euo pipefail

BACKUP_DIR="${BACKUP_DIR:-/var/backups/feedsassa}"
CONTAINER="${DB_CONTAINER:-tausendsassa-db}"

env_value() {  # env_value <key> <default>: value from $FEEDSASSA_DIR/.env (read, never sourced)
    local value="" dq='^"(.*)"$' sq="^'(.*)'\$"
    if [[ -n "${FEEDSASSA_DIR:-}" && -r "$FEEDSASSA_DIR/.env" ]]; then
        value=$(grep -m1 "^$1=" "$FEEDSASSA_DIR/.env" | cut -d= -f2- || true)
        value=${value%$'\r'}
        if [[ "$value" =~ $dq || "$value" =~ $sq ]]; then value=${BASH_REMATCH[1]}; fi
    fi
    printf '%s' "${value:-$2}"
}
DB_USER=$(env_value DB_USER tausendsassa)
DB_NAME=$(env_value DB_NAME tausendsassa)
# Cron passes KEEP_DAYS; a manual run keeps what .env says, like the nightly job.
KEEP_DAYS="${KEEP_DAYS:-$(env_value BACKUP_KEEP_DAYS 14)}"

umask 077
mkdir -p "$BACKUP_DIR"
chmod 700 "$BACKUP_DIR"

out="$BACKUP_DIR/feedsassa-$(date +%Y%m%d-%H%M%S).sql.gz"
tmp="$out.partial"
trap 'rm -f "$tmp"' EXIT

# pipefail: a failed pg_dump fails the script before the file is kept.
docker exec "$CONTAINER" pg_dump -U "$DB_USER" -d "$DB_NAME" --no-owner | gzip > "$tmp"
mv "$tmp" "$out"

if [[ "$KEEP_DAYS" =~ ^[1-9][0-9]{0,3}$ ]]; then
    find "$BACKUP_DIR" -maxdepth 1 -name 'feedsassa-*.sql.gz' -mtime +"$KEEP_DAYS" -delete
else
    # A typo in the setting must not cost the dump: keep it, remove nothing.
    echo "$(date -Is) KEEP_DAYS (BACKUP_KEEP_DAYS in .env) must be a number of days, not '$KEEP_DAYS'; no old backups were removed." >&2
fi
echo "$(date -Is) backup written: $out ($(du -h "$out" | cut -f1))"
