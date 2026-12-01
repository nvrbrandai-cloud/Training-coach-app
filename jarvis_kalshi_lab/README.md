# Jarvis Kalshi Lab — KXBTC15M (milestone 1: recorder + deterministic replay)

Question this lab exists to answer: **does a simple BTC signal have an edge on KXBTC15M after costs?**

Milestone 1, in this folder, only records and replays data honestly. Milestone 2, the rule and the
$250 paper test against cash, is designed in [`docs/MILESTONE2_DESIGN.md`](docs/MILESTONE2_DESIGN.md)
and **not implemented**.

- Python standard library only (3.9+). Offline tests pass on CPython 3.9, 3.11, 3.12, 3.13 (Linux). Nothing to `pip install`.
- SQLite storage. No keys, no orders, no paid feeds, no dashboard. Paper250 is not touched.
- Network: Kalshi's public, unauthenticated `GET` endpoints only, at `https://api.elections.kalshi.com/trade-api/v2`.
  - The client refuses any other path, any other series, and any parameter outside its allowlist.
  - The allowlist is in [`jkl/kalshi_client.py`](jkl/kalshi_client.py).

| Endpoint | Used for |
|---|---|
| `GET /markets?series_ticker=KXBTC15M&status=open&min_close_ts=<now>` | contract ID, cutoff, target, top-of-book + sizes, status. Polled every 10 s, and every cycle around a cutoff or while a target is unpublished (uncached list calls get rate-limited). |
| `GET /markets/{ticker}/orderbook?depth=10` | **primary quote source**, every 2 s: full bid ladder on both sides (YES ask = 1 − best NO bid) |
| `GET /markets/{ticker}` | settlement, polled every 5 s after cutoff until first observed |

## What gets recorded

| Requirement | Where |
|---|---|
| contract ID, cutoff | `contracts.ticker`, `contracts.close_time_us` (plus open / expected expiration) |
| target | `targets.floor_strike` and `targets.first_seen_us`. A missing target is logged as `target_missing`, never guessed. |
| bid/ask + available size | `quotes`: `yes_bid`/`yes_bid_size`, `yes_ask`/`yes_ask_size` (and NO side). Depth is in `levels_json`. An empty side is `NULL`, never 0/1. |
| exchange timestamp | Kalshi's orderbook carries **no** quote timestamp. Instead we store the HTTP `Date` header (`http_date_us`, 1 s resolution) and `market.updated_time` (`exch_updated_us`, which is metadata time, **not** a quote time). |
| UTC receipt time | `recv_us`, epoch microseconds, on every row. `recv_utc` is shown by the CLI. |
| official settlement, first observed | `settlements`: written once, with `first_observed_us`. Kalshi's `settlement_ts` is stored but never used for visibility. |
| spot proxy, labeled | `spot_proxy` table. It cannot be marked official and carries a "SPOT PROXY - not BRTI" label. Empty in M1. |
| stale data / gaps | `quality_events`: `gap`, `poll_error`, `http_error`, `rate_limited`, `cached_response`, `clock_skew`, `target_missing`, `settlement_overdue`, `settlement_late`, `settlement_changed`, `rollover`, … |
| raw evidence | `raw_responses`: every HTTP exchange verbatim (zlib-compressed) with a sha256 |

**Never backfill, never expose early.** These are enforced in the database, not only in code.
SQLite triggers make every observation table append-only. A quote whose receipt time is earlier than
the latest stored quote for that contract is rejected. Replay only shows a fact at time *t* if we
*received* it at or before *t*.

**CDN caching (found in live testing).** `/markets` is served with `cache-control: public, max-age=15`,
so a cached copy can be ~10–15 s old on arrival. The collector adds a per-second `min_close_ts`,
a documented filter, so each poll reads fresh data. Every quote also stores `content_us`, the time
implied by the `Date`/`Age` headers. Replay measures staleness from `content_us`, not from receipt.

## PowerShell commands (Windows)

Run these from the repository root (`Training-coach-app`). If `py` isn't available, use `python`.

```powershell
cd .\jarvis_kalshi_lab
py -3 --version                                    # 3.9 or newer

# 1) Offline test suite (synthetic fixtures; no network)
py -3 -m unittest discover -s tests -t . -v

# 2) Live smoke test: 3 poll cycles against Kalshi's public API
$env:JKL_LIVE = "1"; py -3 -m unittest tests.test_live -v; Remove-Item Env:JKL_LIVE

# 3) Record live data (Ctrl+C to stop; omit --minutes to run until stopped)
py -3 -m jkl collect --db data\kxbtc15m.sqlite --minutes 60

# 4) Data-quality log and deterministic replay of what was recorded
py -3 -m jkl quality --db data\kxbtc15m.sqlite --limit 100
py -3 -m jkl replay  --db data\kxbtc15m.sqlite --step 1 --out data\replay_steps.jsonl
py -3 -m jkl replay  --db data\kxbtc15m.sqlite --start 2026-12-01T22:00:00Z --end 2026-12-01T22:30:00Z

# 5) Replay a synthetic fixture (use a fresh DB file; re-ingesting into the same DB is refused as a backfill)
Remove-Item data\fx_rollover.sqlite* -ErrorAction SilentlyContinue
py -3 -m jkl ingest-fixture --db data\fx_rollover.sqlite --fixture tests\fixtures\rollover.jsonl
py -3 -m jkl replay --db data\fx_rollover.sqlite

# 6) Regenerate fixtures (must be byte-identical; the test suite checks this)
py -3 -m jkl make-fixtures --out tests\fixtures
```

`replay` prints a JSON summary with:
- flag counts (`QUOTE_MISSING`, `QUOTE_STALE`, `TARGET_UNKNOWN`, `NO_CONTRACT`, `YES_BID_MISSING`, `YES_ASK_MISSING`),
- recomputed gaps,
- settlement lags,
- a `digest_sha256` of every step.

The same DB and arguments always give the same digest. The test suite pins the fixture digests,
so a Windows run must reproduce the Linux numbers exactly.

## Synthetic fixtures (`tests/fixtures/*.jsonl`, all clearly SYNTHETIC)

These are produced by `jkl/sim.py`, a deterministic fake exchange that speaks the same paths and
response shapes observed live. The real collector runs against it on a virtual clock, and the captured
HTTP responses are the fixtures. Ingesting a fixture goes through the same `Collector.handle()` code
the live poller uses.

| Fixture | Scenario |
|---|---|
| `rollover` | A closes 22:00:00 → B opens. B's target is published 3 s after open. A settles on time. |
| `stale_missing` | 30 s network outage, an HTTP 500 on the orderbook, a one-sided book (no YES bids), and an HTTP 429. |
| `late_settlement` | D closes 22:45. Kalshi's `settlement_ts` says 22:45:06, but the API only returns the result at 22:52:00. It must stay invisible until then and be flagged late. |

## Layout

```
jkl/config.py         thresholds (stale 10 s, gap 8 s, late settlement 120 s, book 2 s, list 10 s)
jkl/kalshi_client.py  GET-only allowlisted client (no auth headers exist)
jkl/parse.py          JSON -> normalized rows (field names from live responses)
jkl/db.py             schema + append-only / no-backfill triggers
jkl/collector.py      live poller and fixture ingestion (shared handler)
jkl/replay.py         no-lookahead replay, gap recomputation, digest
jkl/sim.py            deterministic synthetic exchange + fixture builder
jkl/cli.py            python -m jkl ...
tests/                47 tests (46 offline + 1 live, opt-in)
docs/MILESTONE2_DESIGN.md
```

## Verification status

See [`docs/VERIFICATION.md`](docs/VERIFICATION.md) for what ran, where, and what was not verified.
