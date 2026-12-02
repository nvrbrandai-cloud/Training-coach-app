# Jarvis Kalshi Lab — KXBTC15M (recorder, deterministic replay, $250 paper test)

Question this lab exists to answer: **does a simple BTC signal have an edge on KXBTC15M after costs?**

- **Milestone 1** records and replays data honestly.
- **Milestone 2** is a **paper-only** $250 test of one frozen rule (`rule_v1`) against holding cash.
  It uses fake money and has no order path. It is specified in [`docs/MILESTONE2_DESIGN.md`](docs/MILESTONE2_DESIGN.md)
  and frozen in [`rules/`](rules/). Results are in [`docs/VERIFICATION.md`](docs/VERIFICATION.md).

- Python standard library only (3.9+). Offline tests pass on CPython 3.9, 3.11, 3.12, 3.13 (Linux). Nothing to `pip install`.
- SQLite storage. No keys, no orders, no paid feeds, no dashboard. Paper250 is not touched.
- Network: unauthenticated `GET` only, to two hosts, each with its own path allowlist in [`jkl/kalshi_client.py`](jkl/kalshi_client.py):
  - `api.elections.kalshi.com/trade-api/v2`: Kalshi public market data, KXBTC15M only. **Kalshi is the only settlement source.**
  - `api.exchange.coinbase.com/products/BTC-USD/ticker`: a BTC spot **proxy**, labeled as such. It is never official and never used to settle.
    Skip it with `--no-proxy`.

| Endpoint | Used for |
|---|---|
| `GET /markets?series_ticker=KXBTC15M&status=open&min_close_ts=<now>` | contract ID, cutoff, target, top-of-book + sizes, status. Polled every 10 s, and every cycle around a cutoff or while a target is unpublished (uncached list calls get rate-limited). |
| `GET /markets/{ticker}/orderbook?depth=10` | **primary quote source**, every 2 s: full bid ladder on both sides (YES ask = 1 − best NO bid) |
| `GET /markets/{ticker}` | settlement, polled every 5 s after cutoff until first observed |
| `GET /series/KXBTC15M`, `GET /series/fee_changes`, `GET /events/fee_changes` | fee regime (`fee_type`, `fee_multiplier`, scheduled changes): series hourly, event once per new contract |
| Coinbase `GET /products/BTC-USD/ticker` | spot proxy, every 2 s, at the end of each cycle |

## What gets recorded

| Requirement | Where |
|---|---|
| contract ID, cutoff | `contracts.ticker`, `contracts.close_time_us` (plus open / expected expiration) |
| target | `targets.floor_strike` and `targets.first_seen_us`. A missing target is logged as `target_missing`, never guessed. |
| bid/ask + available size | `quotes`: `yes_bid`/`yes_bid_size`, `yes_ask`/`yes_ask_size` (and NO side). Depth is in `levels_json`. An empty side is `NULL`, never 0/1. |
| exchange timestamp | Kalshi's orderbook carries **no** quote timestamp. Instead we store the HTTP `Date` header (`http_date_us`, 1 s resolution) and `market.updated_time` (`exch_updated_us`, which is metadata time, **not** a quote time). |
| UTC receipt time | `recv_us`, epoch microseconds, on every row. `recv_utc` is shown by the CLI. |
| official settlement, first observed | `settlements`: written once, with `first_observed_us`. Kalshi's `settlement_ts` is stored but never used for visibility. |
| spot proxy, labeled | `spot_proxy`: last-trade price, bid/ask, `source_ts_us` (Coinbase trade time), `recv_us`, `source_age_ms`. It can't be marked official and is labeled "SPOT PROXY". **Stale observations are rejected:** a tick > 3 s old at receipt, a source time > 2 s in our future, a tick older than the previous one, or a malformed payload is logged as `proxy_rejected` with a reason and never stored. |
| fee regime | `fee_observations`: series fee type/multiplier and series/event fee changes, as published by Kalshi |
| stale data / gaps | `quality_events`: `gap`, `proxy_gap`, `proxy_rejected`, `poll_error`, `http_error`, `rate_limited` (with endpoint), `cached_response`, `clock_skew`, `target_missing`, `settlement_overdue`, `settlement_late`, `settlement_changed`, `fee_regime_changed`, `fee_change_listed`, `rollover`, … |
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

# 2) Live smoke test: 3 poll cycles against Kalshi's public API + the Coinbase proxy
$env:JKL_LIVE = "1"; py -3 -m unittest tests.test_live -v; Remove-Item Env:JKL_LIVE

# 3) Record live data (Ctrl+C to stop; omit --minutes to run until stopped)
py -3 -m jkl collect --db data\kxbtc15m.sqlite --minutes 60

# 4) Data-quality log, run report, proxy-vs-official check, deterministic replay
py -3 -m jkl quality     --db data\kxbtc15m.sqlite --limit 100
py -3 -m jkl run-report  --db data\kxbtc15m.sqlite              # 429s by endpoint, rollover timing, backoff isolation
py -3 -m jkl proxy-check --db data\kxbtc15m.sqlite --rounds     # proxy vs Kalshi official outcome, by distance from target
py -3 -m jkl replay  --db data\kxbtc15m.sqlite --step 1 --out data\replay_steps.jsonl
py -3 -m jkl replay  --db data\kxbtc15m.sqlite --start 2026-12-01T22:00:00Z --end 2026-12-01T22:30:00Z

# 5) Replay a synthetic fixture (use a fresh DB file; re-ingesting into the same DB is refused as a backfill)
Remove-Item data\fx_rollover.sqlite* -ErrorAction SilentlyContinue
py -3 -m jkl ingest-fixture --db data\fx_rollover.sqlite --fixture tests\fixtures\rollover.jsonl
py -3 -m jkl replay --db data\fx_rollover.sqlite

# 6) Regenerate fixtures (must be byte-identical; the test suite checks this)
py -3 -m jkl make-fixtures --out tests\fixtures

# 7) Milestone 2 (paper only). rule_v1 is already frozen (rules\FROZEN.json); `freeze` refuses to run twice.
py -3 -m jkl evaluate --db data\kxbtc15m.sqlite --mode holdout --rounds      # rounds opened after the freeze
py -3 -m jkl evaluate --db data\kxbtc15m.sqlite --mode diagnostic           # earlier rounds, never counted
```

### Second paper test ("holdout2"): run it on an always-on Windows PC

This is the same frozen `rule_v1` on new rounds: those that opened at or after **2026-12-02 03:30 UTC**.
The first six holdout rounds stay separate, and a DB containing any of them is refused.
The campaign stops by itself at **≥ 100 filled simulated orders over ≥ 3 UTC days**, or after **7 days**,
whichever comes first. It then writes the final report next to the DB.
While it runs it prints only recording health (hourly) and fill counts (every 6 h). Profit stays hidden
until the stop condition. It uses public read-only data only: no keys, no orders.

```powershell
# once: get this branch
git clone -b claude/happy-clarke-dey48k https://github.com/nvrbrandai-cloud/Training-coach-app.git
cd Training-coach-app\jarvis_kalshi_lab

# the one command: leave the window open; it stops by itself (Ctrl+C pauses, rerun to resume)
py -3 -m jkl campaign run --db data\holdout2.sqlite

# any time, from a second window: health + fill counts only (no profit)
py -3 -m jkl campaign status --db data\holdout2.sqlite

# after it stops (refused before): the final report, also saved as data\holdout2_report.json
py -3 -m jkl campaign report --db data\holdout2.sqlite
```

Keep the PC awake (sleep creates gaps, which are logged, and rounds without fresh data are skipped).

`evaluate --mode holdout` refuses to run if any frozen file (the rule, the fee file, or the code
implementing them) changed after the freeze. Every evaluation is logged in the DB's `evaluations` table,
and the report prints how many holdout looks came before it. P&L is reported at **cent** precision
(conservative), with $0.0001 as a secondary line. The account type is not claimed.

`replay` prints a JSON summary with:
- flag counts (`QUOTE_MISSING`, `QUOTE_STALE`, `TARGET_UNKNOWN`, `NO_CONTRACT`, `YES_BID_MISSING`, `YES_ASK_MISSING`,
  and, kept separate, `PROXY_MISSING` and `PROXY_STALE`, with proxy age measured from Coinbase's source time),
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
| `stale_missing` | 30 s network outage, an HTTP 500 on the orderbook, a one-sided book (no YES bids), an HTTP 429, plus proxy faults: frozen feed, source clock ahead, a backwards tick, a malformed payload. |
| `late_settlement` | D closes 22:45. Kalshi's `settlement_ts` says 22:45:06, but the API only returns the result at 22:52:00. It must stay invisible until then and be flagged late. |
| `proxy_check` | Four collector sessions around four cutoffs: the proxy disagrees with the official outcome $3 from the target, agrees in two rounds, and has too few ticks in the fourth (excluded). |

## Layout

```
jkl/config.py         thresholds (stale 10 s, gap 8 s, late settlement 120 s, book 2 s, list 10 s)
jkl/kalshi_client.py  GET-only allowlisted clients: Kalshi + Coinbase ticker (no auth headers exist)
jkl/parse.py          JSON -> normalized rows (field names from live responses)
jkl/db.py             schema + append-only / no-backfill triggers
jkl/collector.py      live poller and fixture ingestion (shared handler)
jkl/replay.py         no-lookahead replay, gap recomputation, digest
jkl/proxycheck.py     proxy vs Kalshi official outcome, bucketed by distance from target
jkl/report.py         per-run report: endpoints, rollover timing, backoff isolation, proxy, fees
jkl/fees.py           Kalshi fee model + documented rounding with the per-order accumulator (exact decimals)
jkl/rule_v1.py        the frozen rule: sigma from the proxy, p_yes, edge after fees
jkl/paper.py          paper execution (first eligible snapshot after the delay) + accounting
jkl/evaluate.py       freeze, holdout gating, per-contract fee regime, stresses, report
jkl/campaign.py       holdout2: self-stopping multi-day paper test; health + counts only until the stop
rules/                rule_v1.json, fees_verified.json, FROZEN.json
jkl/sim.py            deterministic synthetic exchange + fixture builder
jkl/cli.py            python -m jkl ...
tests/                90 tests (89 offline + 1 live, opt-in)
docs/MILESTONE2_DESIGN.md
```

## Verification status

See [`docs/VERIFICATION.md`](docs/VERIFICATION.md) for what ran, where, and what was not verified.
