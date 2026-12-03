-- Tausendsassa Discord Bot - PostgreSQL Schema
-- Version: 1.0.0
-- Created: 2026-01-31

-- Enable extensions
CREATE EXTENSION IF NOT EXISTS "uuid-ossp";

-- ============================================
-- CORE TABLES
-- ============================================

-- Guilds (Discord Servers)
CREATE TABLE IF NOT EXISTS guilds (
    id              BIGINT PRIMARY KEY,     -- Discord Guild ID
    name            VARCHAR(255),
    icon_hash       VARCHAR(64),            -- Discord icon hash for CDN URL
    member_count    INTEGER DEFAULT 0,      -- Total member count
    joined_at       TIMESTAMP WITH TIME ZONE DEFAULT NOW(),
    created_at      TIMESTAMP WITH TIME ZONE DEFAULT NOW(),
    updated_at      TIMESTAMP WITH TIME ZONE DEFAULT NOW()
);

-- Guild timezone configuration
CREATE TABLE IF NOT EXISTS guild_timezones (
    guild_id        BIGINT PRIMARY KEY REFERENCES guilds(id) ON DELETE CASCADE,
    timezone        VARCHAR(64) NOT NULL DEFAULT 'Europe/Berlin',
    created_at      TIMESTAMP WITH TIME ZONE DEFAULT NOW(),
    updated_at      TIMESTAMP WITH TIME ZONE DEFAULT NOW()
);

-- ============================================
-- RSS FEEDS
-- ============================================

-- RSS Feed configurations
CREATE TABLE IF NOT EXISTS feeds (
    id                  SERIAL PRIMARY KEY,
    guild_id            BIGINT NOT NULL REFERENCES guilds(id) ON DELETE CASCADE,
    name                VARCHAR(255) NOT NULL,
    feed_url            TEXT NOT NULL,
    channel_id          BIGINT NOT NULL,
    webhook_url         TEXT,
    username            VARCHAR(255),
    avatar_url          TEXT,
    color               INTEGER,
    max_items           INTEGER DEFAULT 3,
    crosspost           BOOLEAN DEFAULT FALSE,
    embed_template      JSONB,
    enabled             BOOLEAN DEFAULT TRUE,
    failure_count       INTEGER DEFAULT 0,
    last_success        TIMESTAMP WITH TIME ZONE,
    created_at          TIMESTAMP WITH TIME ZONE DEFAULT NOW(),
    updated_at          TIMESTAMP WITH TIME ZONE DEFAULT NOW(),
    UNIQUE(guild_id, name)
);

-- Monitor channel per guild (from feed_config.yaml)
CREATE TABLE IF NOT EXISTS feed_monitor_channels (
    guild_id            BIGINT PRIMARY KEY REFERENCES guilds(id) ON DELETE CASCADE,
    channel_id          BIGINT NOT NULL,
    created_at          TIMESTAMP WITH TIME ZONE DEFAULT NOW()
);

-- Posted feed entries (deduplication)
CREATE TABLE IF NOT EXISTS posted_entries (
    id                  SERIAL PRIMARY KEY,
    guild_id            BIGINT NOT NULL REFERENCES guilds(id) ON DELETE CASCADE,
    feed_id             INTEGER REFERENCES feeds(id) ON DELETE SET NULL,
    guid                TEXT NOT NULL,
    message_id          BIGINT,
    channel_id          BIGINT,
    content_hash        VARCHAR(32),
    entry_link          TEXT,
    media_count         INTEGER,
    posted_at           TIMESTAMP WITH TIME ZONE DEFAULT NOW(),
    UNIQUE(guild_id, guid)
);

-- Global: Feed HTTP cache
CREATE TABLE IF NOT EXISTS feed_cache (
    url                 TEXT PRIMARY KEY,
    etag                TEXT,
    last_modified       TEXT,
    content_hash        VARCHAR(32),
    last_check          TIMESTAMP WITH TIME ZONE DEFAULT NOW(),
    created_at          TIMESTAMP WITH TIME ZONE DEFAULT NOW()
);

-- Global: Entry content hashes for change detection
CREATE TABLE IF NOT EXISTS entry_hashes (
    guid                TEXT PRIMARY KEY,
    content_hash        VARCHAR(32) NOT NULL,
    created_at          TIMESTAMP WITH TIME ZONE DEFAULT NOW()
);

-- Global: Webhook cache
CREATE TABLE IF NOT EXISTS webhook_cache (
    channel_id          BIGINT PRIMARY KEY,
    webhook_id          BIGINT NOT NULL,
    webhook_token       TEXT NOT NULL,
    webhook_name        VARCHAR(255),
    created_at          TIMESTAMP WITH TIME ZONE DEFAULT NOW()
);

-- ============================================
-- INDEXES FOR PERFORMANCE
-- ============================================

-- Feeds indexes
CREATE INDEX IF NOT EXISTS idx_feeds_guild ON feeds(guild_id);
CREATE INDEX IF NOT EXISTS idx_feeds_guild_enabled ON feeds(guild_id, enabled);

-- Posted entries indexes
CREATE INDEX IF NOT EXISTS idx_posted_entries_guild ON posted_entries(guild_id);
CREATE INDEX IF NOT EXISTS idx_posted_entries_guild_guid ON posted_entries(guild_id, guid);
CREATE INDEX IF NOT EXISTS idx_posted_entries_posted_at ON posted_entries(posted_at);
CREATE INDEX IF NOT EXISTS idx_posted_entries_feed ON posted_entries(feed_id);

-- ============================================
-- TRIGGER FOR updated_at
-- ============================================

CREATE OR REPLACE FUNCTION update_updated_at_column()
RETURNS TRIGGER AS $$
BEGIN
    NEW.updated_at = NOW();
    RETURN NEW;
END;
$$ language 'plpgsql';

-- Apply trigger to tables with updated_at
DO $$
DECLARE
    t text;
BEGIN
    FOREACH t IN ARRAY ARRAY['guilds', 'guild_timezones', 'feeds']
    LOOP
        EXECUTE format('DROP TRIGGER IF EXISTS update_%s_updated_at ON %s', t, t);
        EXECUTE format('CREATE TRIGGER update_%s_updated_at
                        BEFORE UPDATE ON %s
                        FOR EACH ROW EXECUTE FUNCTION update_updated_at_column()', t, t);
    END LOOP;
END $$;

-- ============================================
-- COMMENTS FOR DOCUMENTATION
-- ============================================

COMMENT ON TABLE guilds IS 'Discord server (guild) base information';
COMMENT ON TABLE guild_timezones IS 'Per-guild timezone settings';
COMMENT ON TABLE feeds IS 'RSS/Atom feed configurations';
COMMENT ON TABLE posted_entries IS 'Tracks posted feed entries to prevent duplicates';
COMMENT ON TABLE feed_cache IS 'HTTP caching for feed requests (ETag, Last-Modified)';
COMMENT ON TABLE entry_hashes IS 'Content hashes for feed entry change detection';
COMMENT ON TABLE webhook_cache IS 'Cached Discord webhook information per channel';

-- Feedback / contact form submissions (from /feedback and the feed card Feedback button)
CREATE TABLE IF NOT EXISTS feedback (
    id                  BIGSERIAL PRIMARY KEY,
    guild_id            BIGINT NOT NULL REFERENCES guilds(id) ON DELETE CASCADE,
    user_id             BIGINT NOT NULL,                     -- 0 when is_anonymous = true
    is_anonymous        BOOLEAN NOT NULL DEFAULT FALSE,
    subject             VARCHAR(32) NOT NULL DEFAULT 'other', -- feeds, proposals, other (older rows may hold removed subjects)
    message             TEXT NOT NULL,
    admin_note          TEXT,
    status              VARCHAR(16) NOT NULL DEFAULT 'new',   -- new, important, in_progress, archived
    read                BOOLEAN NOT NULL DEFAULT FALSE,
    created_at          TIMESTAMP WITH TIME ZONE DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_feedback_guild ON feedback(guild_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_feedback_status ON feedback(guild_id, status);

-- Feedback conversation: DM replies between the bot and a feedback sender.
-- 'in' = user -> bot, 'out' = bot -> user. The original feedback entry serves
-- as the thread's first 'in' message (synthesized by the API, not stored here).
CREATE TABLE IF NOT EXISTS feedback_messages (
    id          BIGSERIAL PRIMARY KEY,
    feedback_id BIGINT NOT NULL REFERENCES feedback(id) ON DELETE CASCADE,
    guild_id    BIGINT NOT NULL REFERENCES guilds(id) ON DELETE CASCADE,
    user_id     BIGINT NOT NULL,                     -- 0 when is_anonymous
    direction   VARCHAR(8) NOT NULL DEFAULT 'in',    -- in | out
    content     TEXT NOT NULL DEFAULT '',
    image       BYTEA,                               -- raw image bytes for image-only DMs
    image_mime  VARCHAR(64),                         -- e.g. image/png
    image_size  INTEGER,                             -- bytes
    read        BOOLEAN NOT NULL DEFAULT FALSE,      -- admin has seen this message (unread only tracked for 'in')
    created_at  TIMESTAMP WITH TIME ZONE DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_feedback_messages_thread ON feedback_messages(feedback_id, created_at);
CREATE INDEX IF NOT EXISTS idx_feedback_messages_user ON feedback_messages(user_id, created_at);

-- Per-guild events for the web panel's Log card: feed problems the bot hits
-- (fetch and delivery failures, posting errors, auto-deleted feeds,
-- recoveries) and what admins change (feeds added, edited, toggled, deleted;
-- feedback handled), from /feeds or the panel. Pruned after 30 days. Keep in
-- sync with db/migrations/002_bot_events.sql.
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
CREATE INDEX IF NOT EXISTS idx_bot_events_guild ON bot_events(guild_id, created_at DESC);
COMMENT ON TABLE bot_events IS 'Per-guild feed problems and admin changes shown in the web panel Log';

-- Analytics: page views and interactions, low-cardinality daily rollup
CREATE TABLE IF NOT EXISTS analytics (
    id              BIGSERIAL PRIMARY KEY,
    event_type      VARCHAR(64) NOT NULL,       -- 'page_view', 'slash_command', 'component_interaction', 'api_call'
    guild_id        BIGINT,                     -- NULL = global / not-guild-specific
    source          VARCHAR(32) NOT NULL DEFAULT 'web',  -- 'web', 'bot', 'api'
    count           INTEGER NOT NULL DEFAULT 1,
    day             DATE NOT NULL DEFAULT CURRENT_DATE,
    hour            SMALLINT NOT NULL DEFAULT EXTRACT(HOUR FROM NOW()),
    created_at      TIMESTAMP WITH TIME ZONE DEFAULT NOW(),
    UNIQUE(event_type, guild_id, source, day, hour)
);
CREATE INDEX IF NOT EXISTS idx_analytics_day ON analytics(day);
CREATE INDEX IF NOT EXISTS idx_analytics_event ON analytics(event_type, day);
COMMENT ON TABLE analytics IS 'Rolling analytics counters for dashboard metrics';
