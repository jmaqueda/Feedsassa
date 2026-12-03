-- Drop two tables nothing uses: guild_timezones and entry_hashes.
--
-- guild_timezones: per-server timezone settings. The panel's Timezone field
-- is gone and nothing reads the table; the {published_custom} template value
-- is always in Europe/Berlin time.
--
-- entry_hashes: content hashes that nothing ever wrote (posted_entries keeps
-- each entry's hash). The bot only pruned it.
--
-- db/schema.sql no longer creates them, so a fresh install never has them.
-- For every database created before this change. Optional: keeping the tables
-- is harmless. Run it after updating the bot, since older versions still prune
-- entry_hashes. Safe to run again. Their indexes and triggers go with them.
-- Back up first if you want to keep the timezone settings:
--   docker exec tausendsassa-db pg_dump -U tausendsassa -d tausendsassa -t guild_timezones > guild_timezones.sql
--
-- Run:
--   docker exec -i tausendsassa-db psql -U tausendsassa -d tausendsassa \
--     -v ON_ERROR_STOP=1 < db/migrations/005_drop_unused_tables.sql

BEGIN;

DROP TABLE IF EXISTS guild_timezones, entry_hashes;

COMMIT;
