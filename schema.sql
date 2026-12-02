-- Advertising analytics schema (SQLite; also valid-ish for MySQL/Postgres with minor type tweaks)
DROP TABLE IF EXISTS daily_spends;
DROP TABLE IF EXISTS ad_sets;
DROP TABLE IF EXISTS campaigns;

CREATE TABLE campaigns (
    campaign_id   INTEGER PRIMARY KEY,
    campaign_name TEXT NOT NULL UNIQUE,
    platform      TEXT NOT NULL CHECK (platform IN ('Meta','Google')),
    status        TEXT NOT NULL CHECK (status IN ('active','paused','ended')),
    objective     TEXT
);

CREATE TABLE ad_sets (
    ad_set_id         INTEGER PRIMARY KEY,
    campaign_id       INTEGER NOT NULL REFERENCES campaigns(campaign_id),
    ad_set_name       TEXT NOT NULL,
    targeting_summary TEXT,
    daily_budget      REAL NOT NULL          -- INR
);

CREATE TABLE daily_spends (
    id            INTEGER PRIMARY KEY,
    spend_date    TEXT NOT NULL,             -- YYYY-MM-DD
    campaign_id   INTEGER NOT NULL REFERENCES campaigns(campaign_id),
    amount_spent  REAL NOT NULL,             -- INR
    impressions   INTEGER NOT NULL,
    clicks        INTEGER NOT NULL,
    conversions   INTEGER NOT NULL,
    UNIQUE (spend_date, campaign_id)
);

CREATE INDEX idx_spend_date ON daily_spends(spend_date);
CREATE INDEX idx_spend_campaign ON daily_spends(campaign_id);
