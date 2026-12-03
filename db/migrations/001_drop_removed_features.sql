-- Drop the tables of the features this fork removed: map, calendar, moderation.
--
-- db/schema.sql no longer creates them, so a fresh install never has them.
-- This is for a database created from the upstream schema. The bot and the
-- web panel no longer read or write these tables, so keeping them is harmless;
-- dropping them deletes their data for good. To keep a copy first:
--   docker exec tausendsassa-db pg_dump -U tausendsassa -d tausendsassa \
--     -t calendars -t calendar_events -t calendar_reminders -t map_settings \
--     -t map_pins -t map_global_config -t moderation_config -t moderation_log \
--     > removed-features-backup.sql
--
-- Run:
--   docker exec -i tausendsassa-db psql -U tausendsassa -d tausendsassa \
--     -v ON_ERROR_STOP=1 < db/migrations/001_drop_removed_features.sql

BEGIN;

-- Only these tables reference each other (calendar_events/calendar_reminders
-- -> calendars), so one statement drops them without CASCADE. Their indexes
-- and updated_at triggers go with them.
DROP TABLE IF EXISTS
    calendar_reminders, calendar_events, calendars,
    map_pins, map_settings, map_global_config,
    moderation_log, moderation_config;

COMMIT;
