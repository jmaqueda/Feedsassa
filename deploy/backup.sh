#!/usr/bin/env bash
# Dump the Feedsassa database to a gzip file and keep the last KEEP_DAYS days.
# deploy/setup-ubuntu.sh installs a root-owned copy as
# /usr/local/sbin/feedsassa-backup and runs it nightly from cron. See
# DEPLOY.md for restoring.
#
# Environment:
#   FEEDSASSA_DIR  the clone; DB_USER / DB_NAME are read from its .env if set
#   BACKUP_DIR     where dumps go           (default /var/backups/feedsassa)
#   KEEP_DAYS      days of dumps to keep    (default 14)
#   DB_CONTAINER   database container name  (default tausendsassa-db)
#
# The dumps contain everything in the database (feeds, feedback, cached
# webhook tokens), so the folder is root-only. Copy them off the server too.

set -euo pipefail

BACKUP_DIR="${BACKUP_DIR:-/var/backups/feedsassa}"
KEEP_DAYS="${KEEP_DAYS:-14}"
CONTAINER="${DB_CONTAINER:-tausendsassa-db}"

env_value() {  # env_value <key> <default>: value from $FEEDSASSA_DIR/.env (read, never sourced)
    local value=""
    if [[ -n "${FEEDSASSA_DIR:-}" && -r "$FEEDSASSA_DIR/.env" ]]; then
        value=$(grep -m1 "^$1=" "$FEEDSASSA_DIR/.env" | cut -d= -f2- || true)
    fi
    printf '%s' "${value:-$2}"
}
DB_USER=$(env_value DB_USER tausendsassa)
DB_NAME=$(env_value DB_NAME tausendsassa)

umask 077
mkdir -p "$BACKUP_DIR"
chmod 700 "$BACKUP_DIR"

out="$BACKUP_DIR/feedsassa-$(date +%Y%m%d-%H%M%S).sql.gz"
tmp="$out.partial"
trap 'rm -f "$tmp"' EXIT

# pipefail: a failed pg_dump fails the script before the file is kept.
docker exec "$CONTAINER" pg_dump -U "$DB_USER" -d "$DB_NAME" --no-owner | gzip > "$tmp"
mv "$tmp" "$out"

find "$BACKUP_DIR" -maxdepth 1 -name 'feedsassa-*.sql.gz' -mtime +"$KEEP_DAYS" -delete
echo "$(date -Is) backup written: $out ($(du -h "$out" | cut -f1))"
