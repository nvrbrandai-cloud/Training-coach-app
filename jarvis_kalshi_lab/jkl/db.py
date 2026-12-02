"""SQLite schema. Observation tables are APPEND-ONLY and enforced by triggers:
  * UPDATE / DELETE on raw_responses, contracts, targets, quotes, settlements, quality_events -> abort
  * a quote whose receipt time is earlier than the latest stored quote for the same
    (ticker, source) is refused -> nothing can be backfilled into the past.
"""
import hashlib
import json
import sqlite3
import zlib

SCHEMA_VERSION = 2

SCHEMA = r"""
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);

CREATE TABLE IF NOT EXISTS runs (
  run_id       INTEGER PRIMARY KEY,
  mode         TEXT NOT NULL CHECK (mode IN ('live','fixture','sim')),
  started_us   INTEGER NOT NULL,
  ended_us     INTEGER,
  code_version TEXT NOT NULL,
  config_json  TEXT NOT NULL,
  note         TEXT
);

-- Every HTTP exchange, verbatim (zlib-compressed body), so anything can be re-derived.
CREATE TABLE IF NOT EXISTS raw_responses (
  raw_id       INTEGER PRIMARY KEY,
  run_id       INTEGER NOT NULL REFERENCES runs(run_id),
  host         TEXT NOT NULL CHECK (host IN ('api.elections.kalshi.com', 'api.exchange.coinbase.com')),
  method       TEXT NOT NULL CHECK (method = 'GET'),
  path         TEXT NOT NULL,
  params_json  TEXT NOT NULL,
  sent_us      INTEGER NOT NULL,
  recv_us      INTEGER NOT NULL,           -- UTC receipt time, our clock
  http_status  INTEGER,
  http_date_us INTEGER,                    -- server Date header, 1 s resolution
  latency_ms   REAL NOT NULL,
  headers_json TEXT NOT NULL,
  body_zlib    BLOB,
  body_sha256  TEXT,
  error        TEXT
);

-- Contract identity and cutoff, as first observed.
CREATE TABLE IF NOT EXISTS contracts (
  ticker                 TEXT PRIMARY KEY CHECK (ticker LIKE 'KXBTC15M-%'),
  series_ticker          TEXT NOT NULL CHECK (series_ticker = 'KXBTC15M'),
  event_ticker           TEXT,
  open_time_us           INTEGER,
  close_time_us          INTEGER,           -- the cutoff
  expected_expiration_us INTEGER,
  latest_expiration_us   INTEGER,
  strike_type            TEXT,
  first_seen_us          INTEGER NOT NULL,
  first_seen_raw_id      INTEGER NOT NULL REFERENCES raw_responses(raw_id)
);

-- Target (floor_strike) as first observed. Absent until Kalshi publishes it.
CREATE TABLE IF NOT EXISTS targets (
  ticker        TEXT PRIMARY KEY REFERENCES contracts(ticker),
  floor_strike  REAL NOT NULL,
  cap_strike    REAL,
  first_seen_us INTEGER NOT NULL,
  raw_id        INTEGER NOT NULL REFERENCES raw_responses(raw_id)
);

-- Top-of-book observations. source='orderbook' (with depth) or 'market' (list snapshot).
-- NULL price/size = that side had no resting order. Never filled in later.
CREATE TABLE IF NOT EXISTS quotes (
  quote_id        INTEGER PRIMARY KEY,
  ticker          TEXT NOT NULL REFERENCES contracts(ticker),
  source          TEXT NOT NULL CHECK (source IN ('orderbook','market')),
  recv_us         INTEGER NOT NULL,  -- when we received it (visibility)
  content_us      INTEGER NOT NULL,  -- conservative content time from Date/Age headers (staleness)
  from_cache      INTEGER NOT NULL DEFAULT 0,
  raw_id          INTEGER NOT NULL REFERENCES raw_responses(raw_id),
  latency_ms      REAL NOT NULL,
  http_date_us    INTEGER,
  exch_updated_us INTEGER,   -- market.updated_time: Kalshi metadata time, NOT a quote timestamp
  status          TEXT,
  yes_bid REAL, yes_bid_size REAL,
  yes_ask REAL, yes_ask_size REAL,
  no_bid  REAL, no_bid_size  REAL,
  no_ask  REAL, no_ask_size  REAL,
  levels_json     TEXT       -- orderbook only: {"yes_bids": [[p,q]..], "no_bids": [[p,q]..]}
);
CREATE INDEX IF NOT EXISTS quotes_by_ticker ON quotes(ticker, source, recv_us);

-- Official settlement, recorded the FIRST time we observe it. first_observed_us is what
-- replay uses for visibility; settlement_ts_us is Kalshi's own claim and is informational.
CREATE TABLE IF NOT EXISTS settlements (
  ticker            TEXT PRIMARY KEY REFERENCES contracts(ticker),
  result            TEXT NOT NULL,
  settlement_value  REAL,
  expiration_value  REAL,
  settlement_ts_us  INTEGER,
  status            TEXT,
  first_observed_us INTEGER NOT NULL,
  raw_id            INTEGER NOT NULL REFERENCES raw_responses(raw_id)
);

CREATE TABLE IF NOT EXISTS quality_events (
  qe_id       INTEGER PRIMARY KEY,
  run_id      INTEGER NOT NULL,
  detected_us INTEGER NOT NULL,
  kind        TEXT NOT NULL,
  ticker      TEXT,
  start_us    INTEGER,
  end_us      INTEGER,
  detail_json TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS qe_kind ON quality_events(kind, ticker);

-- BTC spot PROXY (Coinbase Exchange BTC-USD ticker). Never official, never a settlement source.
-- Only observations that passed the freshness checks are stored; rejections go to quality_events.
CREATE TABLE IF NOT EXISTS spot_proxy (
  sp_id         INTEGER PRIMARY KEY,
  source        TEXT NOT NULL CHECK (length(source) > 0),
  is_official   INTEGER NOT NULL DEFAULT 0 CHECK (is_official = 0),
  label         TEXT NOT NULL DEFAULT 'SPOT PROXY - not the settlement index (CF Benchmarks BRTI); never used to settle',
  price         REAL NOT NULL CHECK (price > 0),   -- last trade price
  bid           REAL,
  ask           REAL,
  trade_id      INTEGER,
  source_ts_us  INTEGER NOT NULL,                  -- source time: Coinbase 'time' of the last trade
  recv_us       INTEGER NOT NULL,                  -- our UTC receipt time
  source_age_ms REAL NOT NULL,                     -- recv_us - source_ts_us at receipt
  raw_id        INTEGER NOT NULL REFERENCES raw_responses(raw_id)
);
CREATE INDEX IF NOT EXISTS spot_proxy_by_time ON spot_proxy(source, recv_us);

-- Every milestone-2 evaluation run against this database, so holdout looks are counted.
CREATE TABLE IF NOT EXISTS evaluations (
  eval_id      INTEGER PRIMARY KEY,
  at_us        INTEGER NOT NULL,
  mode         TEXT NOT NULL CHECK (mode IN ('holdout', 'diagnostic')),
  frozen_at_us INTEGER,
  hashes_json  TEXT NOT NULL,
  summary_json TEXT NOT NULL
);

-- Fee regime as published by Kalshi's public API, recorded so P&L can prove which fees applied.
CREATE TABLE IF NOT EXISTS fee_observations (
  fo_id          INTEGER PRIMARY KEY,
  recv_us        INTEGER NOT NULL,
  raw_id         INTEGER NOT NULL REFERENCES raw_responses(raw_id),
  scope          TEXT NOT NULL CHECK (scope IN ('series', 'series_fee_changes', 'event_fee_changes')),
  key            TEXT NOT NULL,          -- series or event ticker
  fee_type       TEXT,                   -- series scope only
  fee_multiplier REAL,                   -- series scope only
  changes_json   TEXT                    -- *_fee_changes scopes: the array as returned
);
"""

_APPEND_ONLY = ["raw_responses", "contracts", "targets", "quotes", "settlements", "quality_events", "spot_proxy",
                "fee_observations", "evaluations"]


def _triggers():
    out = []
    for t in _APPEND_ONLY:
        out.append(f"CREATE TRIGGER IF NOT EXISTS {t}_no_update BEFORE UPDATE ON {t} "
                   f"BEGIN SELECT RAISE(ABORT, '{t} is append-only'); END;")
        out.append(f"CREATE TRIGGER IF NOT EXISTS {t}_no_delete BEFORE DELETE ON {t} "
                   f"BEGIN SELECT RAISE(ABORT, '{t} is append-only'); END;")
    out.append(
        "CREATE TRIGGER IF NOT EXISTS quotes_no_backfill BEFORE INSERT ON quotes "
        "WHEN NEW.recv_us < (SELECT MAX(recv_us) FROM quotes WHERE ticker = NEW.ticker AND source = NEW.source) "
        "BEGIN SELECT RAISE(ABORT, 'refused: quote older than latest stored quote (no backfill)'); END;")
    out.append(
        "CREATE TRIGGER IF NOT EXISTS spot_proxy_no_backfill BEFORE INSERT ON spot_proxy "
        "WHEN NEW.recv_us < (SELECT MAX(recv_us) FROM spot_proxy WHERE source = NEW.source) "
        "OR NEW.source_ts_us < (SELECT MAX(source_ts_us) FROM spot_proxy WHERE source = NEW.source) "
        "BEGIN SELECT RAISE(ABORT, 'refused: proxy observation older than latest stored (no backfill)'); END;")
    return "\n".join(out)


def connect(path):
    conn = sqlite3.connect(str(path))
    conn.row_factory = sqlite3.Row
    if str(path) != ":memory:":
        conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.executescript(SCHEMA)
    cols = {r[1] for r in conn.execute("PRAGMA table_info(quotes)")}
    cols |= {"raw." + r[1] for r in conn.execute("PRAGMA table_info(raw_responses)")}
    cols |= {"sp." + r[1] for r in conn.execute("PRAGMA table_info(spot_proxy)")}
    if not {"content_us", "raw.host", "sp.source_age_ms"} <= cols:
        raise RuntimeError(f"{path} was created by an older pre-release schema; start a new DB file")
    conn.executescript(_triggers())
    conn.execute("INSERT OR IGNORE INTO meta(key, value) VALUES ('schema_version', ?)", (str(SCHEMA_VERSION),))
    conn.commit()
    return conn


def start_run(conn, mode, started_us, code_version, cfg, note=None):
    cur = conn.execute(
        "INSERT INTO runs(mode, started_us, code_version, config_json, note) VALUES (?,?,?,?,?)",
        (mode, started_us, code_version, json.dumps(cfg, sort_keys=True), note))
    conn.commit()
    return cur.lastrowid


def end_run(conn, run_id, ended_us):
    conn.execute("UPDATE runs SET ended_us = ? WHERE run_id = ?", (ended_us, run_id))
    conn.commit()


def insert_raw(conn, run_id, resp):
    body = resp.body_text.encode("utf-8") if resp.body_text is not None else None
    cur = conn.execute(
        "INSERT INTO raw_responses(run_id, host, method, path, params_json, sent_us, recv_us, http_status, "
        "http_date_us, latency_ms, headers_json, body_zlib, body_sha256, error) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (run_id, resp.host, "GET", resp.path, json.dumps(resp.params, sort_keys=True), resp.sent_us, resp.recv_us,
         resp.status, resp.http_date_us, resp.latency_ms, json.dumps(resp.headers, sort_keys=True),
         zlib.compress(body, 6) if body is not None else None,
         hashlib.sha256(body).hexdigest() if body is not None else None, resp.error))
    return cur.lastrowid


def raw_body(conn, raw_id):
    row = conn.execute("SELECT body_zlib FROM raw_responses WHERE raw_id = ?", (raw_id,)).fetchone()
    return zlib.decompress(row[0]).decode("utf-8") if row and row[0] is not None else None
