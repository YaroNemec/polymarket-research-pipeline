"""Explorer store schema (DuckDB). Documented for people in docs/DATOS.md, section 5.

Every table is keyed so collectors can INSERT OR REPLACE: re-running never duplicates rows.
Times are TIMESTAMPTZ in UTC. New columns go in MIGRATIONS so older files keep opening.
"""

from __future__ import annotations

SCHEMA_VERSION = "1"
MIGRATIONS = (("markets.fee_type", "VARCHAR"), ("markets.fee_rate", "DOUBLE"), ("markets.fee_exponent", "DOUBLE"))

DDL = """
CREATE TABLE IF NOT EXISTS schema_info (key VARCHAR PRIMARY KEY, value VARCHAR);

CREATE TABLE IF NOT EXISTS markets (
    condition_id      VARCHAR PRIMARY KEY,
    market_id         VARCHAR,
    question          VARCHAR,
    slug              VARCHAR,
    event_id          VARCHAR,
    event_slug        VARCHAR,
    category          VARCHAR,
    tags              VARCHAR[],
    protocol_version  TINYINT,
    neg_risk          BOOLEAN,
    neg_risk_id       VARCHAR,
    active            BOOLEAN,
    closed            BOOLEAN,
    accepting_orders  BOOLEAN,
    resolved          BOOLEAN,
    resolution_status VARCHAR,
    winner_index      SMALLINT,
    start_time        TIMESTAMPTZ,
    end_time          TIMESTAMPTZ,
    closed_time       TIMESTAMPTZ,
    game_start_time   TIMESTAMPTZ,
    volume_usd        DOUBLE,
    liquidity_usd     DOUBLE,
    tick_size         DOUBLE,
    min_order_size    DOUBLE,
    taker_fee_rate    DOUBLE,     -- FeeSchedule rate: fee = shares * rate * (p * (1 - p)) ** fee_exponent
    maker_fee_rate    DOUBLE,
    fee_type          VARCHAR,    -- Gamma feeType, e.g. sports_fees_v3, crypto_fees
    fee_rate          DOUBLE,     -- feeSchedule.rate as published
    fee_exponent      DOUBLE,     -- feeSchedule.exponent: fee = C * rate * (p * (1 - p)) ** exponent
    n_outcomes        SMALLINT,
    series_slug       VARCHAR,
    recurrence        VARCHAR,
    recurring_kind    VARCHAR,
    updated_at        TIMESTAMPTZ
);

CREATE TABLE IF NOT EXISTS outcomes (
    token_id      VARCHAR PRIMARY KEY,
    condition_id  VARCHAR NOT NULL,
    outcome_index SMALLINT,
    label         VARCHAR,
    last_price    DOUBLE,
    winner        BOOLEAN,
    payout        DOUBLE
);

CREATE TABLE IF NOT EXISTS events (
    event_id           VARCHAR PRIMARY KEY,
    slug               VARCHAR,
    title              VARCHAR,
    category           VARCHAR,
    tags               VARCHAR[],
    neg_risk           BOOLEAN,
    neg_risk_augmented BOOLEAN,
    series_slug        VARCHAR,
    recurrence         VARCHAR,
    start_time         TIMESTAMPTZ,
    end_time           TIMESTAMPTZ,
    closed_time        TIMESTAMPTZ,
    closed             BOOLEAN,
    volume_usd         DOUBLE,
    updated_at         TIMESTAMPTZ
);

CREATE TABLE IF NOT EXISTS prices (
    token_id       VARCHAR NOT NULL,
    ts             TIMESTAMPTZ NOT NULL,
    price          DOUBLE NOT NULL,
    bucket_seconds INTEGER NOT NULL,
    PRIMARY KEY (token_id, ts, bucket_seconds)
);

CREATE TABLE IF NOT EXISTS price_fetches (
    token_id         VARCHAR NOT NULL,
    bucket_requested INTEGER NOT NULL,
    condition_id     VARCHAR,
    n_points         INTEGER,
    first_ts         TIMESTAMPTZ,
    last_ts          TIMESTAMPTZ,
    status           VARCHAR,
    error            VARCHAR,
    fetched_at       TIMESTAMPTZ,
    PRIMARY KEY (token_id, bucket_requested)
);

CREATE TABLE IF NOT EXISTS trades (
    trade_key     VARCHAR PRIMARY KEY,
    tx_hash       VARCHAR,
    wallet        VARCHAR,
    token_id      VARCHAR,
    condition_id  VARCHAR,
    side          VARCHAR,
    price         DOUBLE,
    shares        DOUBLE,
    ts            TIMESTAMPTZ,
    outcome       VARCHAR,
    outcome_index SMALLINT,
    collected_at  TIMESTAMPTZ
);

CREATE TABLE IF NOT EXISTS leaderboard (
    snapshot_date DATE NOT NULL,
    time_period   VARCHAR NOT NULL,
    category      VARCHAR NOT NULL,
    sort_by       VARCHAR NOT NULL,
    wallet        VARCHAR NOT NULL,
    rank          INTEGER,
    user_name     VARCHAR,
    pnl_usd       DOUBLE,
    volume_shares DOUBLE,
    verified      BOOLEAN,
    collected_at  TIMESTAMPTZ,
    PRIMARY KEY (snapshot_date, time_period, category, sort_by, wallet)
);

CREATE TABLE IF NOT EXISTS wallet_pnl (
    wallet         VARCHAR NOT NULL,
    ts             TIMESTAMPTZ NOT NULL,
    realized_pnl   DOUBLE,
    unrealized_pnl DOUBLE,
    position_pnl   DOUBLE,
    economic_pnl   DOUBLE,
    fees           DOUBLE,
    volume_shares  DOUBLE,
    volume_usd     DOUBLE,
    trade_count    BIGINT,
    deposits       DOUBLE,
    withdrawals    DOUBLE,
    PRIMARY KEY (wallet, ts)
);

CREATE TABLE IF NOT EXISTS wallet_positions (
    wallet         VARCHAR NOT NULL,
    token_id       VARCHAR NOT NULL,
    status         VARCHAR NOT NULL,
    condition_id   VARCHAR,
    outcome        VARCHAR,
    outcome_index  SMALLINT,
    avg_price      DOUBLE,
    total_shares   DOUBLE,
    current_shares DOUBLE,
    current_price  DOUBLE,
    realized_pnl   DOUBLE,
    unrealized_pnl DOUBLE,
    total_pnl      DOUBLE,
    first_entry    TIMESTAMPTZ,
    last_event     TIMESTAMPTZ,
    title          VARCHAR,
    slug           VARCHAR,
    event_id       VARCHAR,
    end_date       VARCHAR,
    neg_risk       BOOLEAN,
    collected_at   TIMESTAMPTZ,
    PRIMARY KEY (wallet, token_id, status)
);

CREATE TABLE IF NOT EXISTS collect_runs (
    kind        VARCHAR NOT NULL,
    unit        VARCHAR NOT NULL,
    status      VARCHAR NOT NULL,
    cursor      VARCHAR,
    rows        BIGINT,
    pages       INTEGER,
    params      VARCHAR,
    error       VARCHAR,
    started_at  TIMESTAMPTZ,
    updated_at  TIMESTAMPTZ,
    finished_at TIMESTAMPTZ,
    PRIMARY KEY (kind, unit)
);

CREATE INDEX IF NOT EXISTS idx_outcomes_condition ON outcomes (condition_id);
CREATE INDEX IF NOT EXISTS idx_positions_condition ON wallet_positions (condition_id);
CREATE INDEX IF NOT EXISTS idx_trades_condition ON trades (condition_id);
"""

TABLES = (
    "markets", "outcomes", "events", "prices", "price_fetches", "trades",
    "leaderboard", "wallet_pnl", "wallet_positions", "collect_runs",
)
