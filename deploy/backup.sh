#!/usr/bin/env bash
# Dump the Feedsassa database to a gzip file and keep the last KEEP_DAYS days.
# Installed as a nightly cron job by deploy/setup-ubuntu.sh; run by hand with
# sudo. See DEPLOY.md for restoring.
#
#   BACKUP_DIR=/var/backups/feedsassa  KEEP_DAYS=14
#
# The dumps contain everything in the database (feeds, feedback, cached
# webhook tokens), so the folder is root-only. Copy them off the server too.

set -euo pipefail

BACKUP_DIR="${BACKUP_DIR:-/var/backups/feedsassa}"
KEEP_DAYS="${KEEP_DAYS:-14}"
CONTAINER="${DB_CONTAINER:-tausendsassa-db}"
DB_USER="${DB_USER:-tausendsassa}"
DB_NAME="${DB_NAME:-tausendsassa}"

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
