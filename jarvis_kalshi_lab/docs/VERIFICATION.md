# Verification log — milestone 1 (2026-12-01)

Everything below ran in a Linux cloud sandbox. **Nothing was run in Windows PowerShell.**
The PowerShell commands in the README are straight translations of the commands that ran here.
On Windows they have not been executed by me.

## 1. Offline test suite — RAN, passing

`python -m unittest discover -s tests -t . -v` → **47 passed, 1 skipped**. The skipped one is the opt-in live test.

It ran on CPython **3.9, 3.11, 3.12, 3.13** (Linux). Areas covered:

| Area | Tests |
|---|---|
| Rollover | old contract before cutoff; `NO_CONTRACT` exactly at cutoff until the new contract is received; the new contract never inherits the old quote; target unknown until first published; no stored quotes after cutoff; the switch happens exactly once; list cadence around rollover |
| Stale / missing | no quotes invented during a 30 s outage; the last real quote ages into `QUOTE_STALE`; the gap is logged live and recomputed in replay; HTTP 500 → no quote row; a one-sided book is flagged as `YES_BID_MISSING`, not filled; a 429 backs off only that endpoint; a CDN-cached response is aged by its `Date`/`Age` headers |
| Late settlement | a result is never visible before first observation, even though Kalshi's `settlement_ts` is earlier; `settlement_overdue`, then `settlement_late` with the lag; polling stops after settlement; a later conflicting result is logged, not applied |
| Integrity | update/delete refused; backfill (an out-of-order quote) refused; a spot proxy can't be marked official; only KXBTC15M contracts; the client allowlist refuses other series, `/portfolio`, unknown params; no auth headers are sent |
| Determinism | fixtures regenerate byte-identically; replay digests pinned; fixture ingestion produces exactly the rows the collector wrote while running against the simulator |

## 2. Live Kalshi public API — RAN (from this sandbox)

The live smoke test (`JKL_LIVE=1`, 3 poll cycles) **passed** on the final code.
It failed once earlier, while a second collector was running at the same time; see the rate-limit note below.

Four live recordings were made. Only run 4 used the final code; runs 1–3 were what led to the fixes in that code.

| Run (UTC) | Code | What it showed |
|---|---|---|
| 1: 22:11–22:18 | first version | Rollover seen **16.5 s late**, because `/markets` is CDN-cached (`max-age=15`). Clock-skew flags were really cache age. → added `min_close_ts` cache-busting and `content_us`, and started treating cache hits as cached rather than as clock skew. |
| 2: 22:19–22:31 | + cache fix | All list responses were cache misses, and rollover was seen 2.2 s after open. But 51 of 499 responses were 429s, causing 27 gaps. → poll the list every 10 s; the orderbook every 2 s is the quote source. |
| 3: 22:33–22:47 | + list cadence | 429s fell to 18 of 457 and gaps to 9, but a list 429 also paused orderbook polling (rollover 8.1 s late). → backoff per endpoint. |
| 4: 22:48–23:02 | **final** | 474 requests, 452 OK, 22 × 429, 5 gaps of about 8 s. Rollover to `KXBTC15M-26DEC011815-15` seen **3.4 s** after open, target 59799.66 at the same time. Settlement of `…011800-00` = **yes**, 59799.66, first observed 13.7 s after close (Kalshi `settlement_ts` 5.9 s after close). Orderbook latency p50 132 ms, p95 205 ms. |

Facts confirmed across runs 1–4:
- The next round's target equals the previous round's `expiration_value`. This held in 4 of 4 observed rollovers.
- The orderbook returns bids only on each side.
- Prices use 0.001 ticks below 0.10 and above 0.90 (`tapered_deci_cent`).
- The single-market endpoint is cached (`max-age=5`), so settlement observation can lag by a few seconds. That only delays visibility; it never reveals a result early.

Replaying the run-4 database twice gave the same digest
(`b1f0d33e…5c82`), and so did each of runs 2 and 3.

## 3. NOT verified

- **Windows / PowerShell.** Not run. No Windows-specific risk is known: standard library only, paths built with `os.path`,
  fixtures pinned to LF via `.gitattributes`. The pinned digests in `tests/test_determinism.py` are the check:
  they must match on Windows.
- **Rate limits from your connection.** `x-ratelimit-remaining` jumped between ~580 and single digits from one
  request to the next at our steady ~1 req/s. That points to a budget shared by this sandbox's outbound proxy,
  so the 429 rates above may not apply on your home IP. Kalshi's written rate-limit docs were not read.
- **Kalshi's written docs.** `docs.kalshi.com` and `kalshi.com` were blocked from this sandbox. Every field name
  comes from live responses, not from documentation. The milestone-2 fee coefficient (0.07, quadratic) is unverified.
- **Long-running behavior.** The longest run was 14 minutes. Multi-hour or multi-day collection, sleep/resume,
  and long-run disk growth were not measured. Run 4 wrote 0.6 MB in 13.5 min, which extrapolates to about 65 MB/day.
- **Exchange-side quote timestamps.** Kalshi's public orderbook has none. We store the `Date` header (1 s resolution)
  and `updated_time` (metadata, not quote time). True exchange-side quote age is unknowable from these endpoints.
- **Any trading edge.** Milestone 2 is design only. Nothing in this milestone says anything about edge.
