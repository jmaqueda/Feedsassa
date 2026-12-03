-- Clear webhook URLs typed into the old web panel field, and drop the unused
-- analytics table.
--
-- feeds.webhook_url: the panel used to have a "Webhook URL" field. The bot
-- never used it (it posts through its own channel webhook, kept in
-- webhook_cache), but the URLs hold a webhook token and end up in every
-- backup. Nothing writes the column any more; this empties it.
--
-- analytics: hourly counts of page views, commands and button clicks that
-- nothing read. The bot and the panel no longer write them.
--
-- For every database created before this change (this fork's own installs
-- included). Safe to run again. Back up first if you want to keep the counts:
--   docker exec tausendsassa-db pg_dump -U tausendsassa -d tausendsassa -t analytics > analytics.sql
--
-- Run:
--   docker exec -i tausendsassa-db psql -U tausendsassa -d tausendsassa \
--     -v ON_ERROR_STOP=1 < db/migrations/004_clear_webhook_urls_drop_analytics.sql

BEGIN;

UPDATE feeds SET webhook_url = NULL WHERE webhook_url IS NOT NULL;

DROP TABLE IF EXISTS analytics;

COMMIT;
