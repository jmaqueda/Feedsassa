-- Restore UNIQUE(guild_id, guid) on posted_entries.
--
-- The bot records posted entries with INSERT ... ON CONFLICT (guild_id, guid),
-- which needs this constraint. Upstream Tausendsassa's schema lost it at one
-- point; on a database created from that version the bot can't record what it
-- posted, so feeds post the same entries again. db/schema.sql has it for fresh
-- installs. Safe on any database: it does nothing if the constraint exists,
-- and can be run again.
--
-- Run:
--   docker exec -i tausendsassa-db psql -U tausendsassa -d tausendsassa \
--     -v ON_ERROR_STOP=1 < db/migrations/003_posted_entries_unique.sql

BEGIN;

DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint
        WHERE conrelid = 'posted_entries'::regclass
          AND contype IN ('u', 'p')
          AND conkey = ARRAY(
              SELECT attnum FROM pg_attribute
              WHERE attrelid = 'posted_entries'::regclass AND attname IN ('guild_id', 'guid')
              ORDER BY attnum)
    ) THEN
        -- Duplicates would block the constraint: keep the newest row of each.
        DELETE FROM posted_entries a USING posted_entries b
         WHERE a.guild_id = b.guild_id AND a.guid = b.guid AND a.id < b.id;
        ALTER TABLE posted_entries
            ADD CONSTRAINT posted_entries_guild_id_guid_key UNIQUE (guild_id, guid);
        RAISE NOTICE 'Added UNIQUE (guild_id, guid) to posted_entries';
    END IF;
END $$;

COMMIT;
