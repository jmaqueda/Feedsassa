-- Add the bot_events table behind the web panel's Log card.
--
-- db/schema.sql creates it on a fresh install; this adds it to an existing
-- database. Only creates things, never drops or changes data, and is safe to
-- run again. Until it has run, the bot logs one warning and skips recording
-- events, and the panel's Log card says the table is missing.
--
-- Run:
--   docker exec -i tausendsassa-db psql -U tausendsassa -d tausendsassa \
--     -v ON_ERROR_STOP=1 < db/migrations/002_bot_events.sql

CREATE TABLE IF NOT EXISTS bot_events (
    id          BIGSERIAL PRIMARY KEY,
    guild_id    BIGINT NOT NULL REFERENCES guilds(id) ON DELETE CASCADE,
    feed_id     INTEGER REFERENCES feeds(id) ON DELETE SET NULL,
    feed_name   VARCHAR(255),                   -- kept after the feed is deleted
    level       VARCHAR(8) NOT NULL,            -- info | warning | error
    kind        VARCHAR(32) NOT NULL,           -- fetch_failing, feed_updated, ...
    message     TEXT NOT NULL,
    actor_id    BIGINT,                         -- Discord user who made the change
    actor_name  VARCHAR(100),
    source      VARCHAR(16) NOT NULL DEFAULT 'bot',  -- bot | discord | panel
    created_at  TIMESTAMP WITH TIME ZONE DEFAULT NOW()
);
-- For a table created by an earlier draft of this migration.
ALTER TABLE bot_events ADD COLUMN IF NOT EXISTS actor_id BIGINT;
ALTER TABLE bot_events ADD COLUMN IF NOT EXISTS actor_name VARCHAR(100);
ALTER TABLE bot_events ADD COLUMN IF NOT EXISTS source VARCHAR(16) NOT NULL DEFAULT 'bot';

CREATE INDEX IF NOT EXISTS idx_bot_events_guild ON bot_events(guild_id, created_at DESC);
COMMENT ON TABLE bot_events IS 'Per-guild feed problems and admin changes shown in the web panel Log';
