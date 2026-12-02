# Verification log — milestones 1 and 2 (2026-12-01 / 02)

Everything below ran in a Linux cloud sandbox. **Nothing was run in Windows PowerShell.**
The README's PowerShell commands are direct translations of the commands that ran here.

## Holdout2 — second paper test of frozen rule_v1 (IN PROGRESS; profit hidden until the stop condition)

- **Definition** (`jkl/campaign.py`):
  - rounds that opened at or after 2026-12-02 03:30 UTC; the first six rounds are kept separate,
    and a DB containing them is refused;
  - stops at ≥ 100 filled simulated orders over ≥ 3 UTC days, or after 7 days;
  - rule_v1 and its freeze are unchanged (0 hash mismatches).
- **Offline:** 89 tests pass. 8 of them are new campaign tests, covering separation, freeze check,
  counts-only progress, report refused before the stop condition, shortfall at 7 days, and the self-stopping runner.
- **Live start in the cloud sandbox:** 2026-12-02T04:06:05Z.
  - Health checks at 04:16, 04:26 and 04:36 were all OK: gaps 0 s / 16 s / 0 s; orderbook data under 2 s old.
  - The first complete round (04:15) closed with its official settlement observed.
  - Counts only: 1 round complete, 1 order, 0 filled, 1 missed, 0 skipped.
- **This cloud run cannot be relied on for 3–7 days:**
  - the container is temporary and reclaimed after inactivity or when the session ends;
  - its data sits on non-durable scratch disk;
  - a single background command is stopped after 2 hours.

  It is a best-effort fallback only. The reliable path is the README's one command on an always-on PC.

## 0. Milestone 2 — $250 PAPER test of frozen rule_v1 (fake money; no orders)

**Order of operations:**
1. Offline tests: 81 passed, 1 live test skipped.
2. **Freeze** at `2026-12-02T01:47:41.899704Z`, commit `13753e8` pushed at that minute.
   `rules/FROZEN.json` holds the sha256 of the rule (including the freshness limits), the fee file and the six code files.
3. Recording continued to 03:38:30.
4. Offline tests passed again, and the frozen hashes still matched (0 mismatches).
5. **One** holdout evaluation (`prior_holdout_evaluations_on_this_db: 0`).

Full output: [`results/holdout_rule_v1_2026-12-02.json`](results/holdout_rule_v1_2026-12-02.json).

**Rounds:**
- The holdout is the **6 rounds that opened 02:00–03:15 UTC**.
- **Skipped: 0** (every round had an official Kalshi settlement and a recorded standard fee regime, quadratic × 1).
- Excluded as incomplete: 1 (03:30, still open when recording ended).
- Orders: 6 (one signal per round). **Filled: 3; not filled: 3**, all `no_liquidity_at_limit`.
  In each miss the first eligible snapshot after the 1 s delay had no ask at or below the limit.

**Result at cent precision (reported, conservative):**

| | Paper $250 | Cash |
|---|---:|---:|
| Fills (orders filled / contracts) | **3** (3 / 43) | — |
| Wins / losses (Kalshi official result) | 2 / 1 | — |
| Gross P&L (before fees) | −$4.44 | $0 |
| Fees (trade + rounding, net of rebates) | $0.61 | $0 |
| **Net P&L after costs** | **−$5.05** (−2.02%) | **$0.00** |
| Ending equity | $244.95 | $250.00 |
| Max drawdown | $9.46 | $0 |

At $0.0001 precision (secondary): net −$5.0357, fees $0.5957. The account type is not claimed.

Per fill (hand-checked against the documented rounding):

| Round | Order | Official | Debit | P&L |
|---|---|---|---:|---:|
| 02:45 | NO 12 @ $0.81 | NO | $9.85 | +$2.15 |
| 03:00 | NO 19 @ $0.48 (limit $0.52) | YES | $9.46 | −$9.46 |
| 03:15 | NO 12 @ $0.80 | NO | $9.74 | +$2.26 |

**Worse fills (cent precision):**

| Scenario | Net P&L | Notes |
|---|---:|---|
| S1: +1 tick | −$5.47 | |
| S2: 3 s latency | −$11.83 | one more order filled, and lost |
| S3: fees ×1.5 | −$5.35 | |
| S4: half size | −$5.05 | no change |
| S5: all combined | −$12.84 | |

Survives worse fills: **no**. It was already negative in the base case.

**Probability:** 17 checkpoint samples. Rule Brier 0.1144 vs market mid (scoring only) 0.1083.
Log loss 0.347 vs 0.343. The rule was slightly worse than the market's own price.

**Verdict:** no evidence of an edge. This is **3 fills on 1 day**, far short of the first checkpoint
(≥ 100 fills over ≥ 3 days). A loss this size says as little as a gain would; it is noise-level.
The design's standard-error note applies: about 50¢ per contract per fill.
Observation only, **not** a reason to change rule_v1: all three YES signals missed because the ask moved
above the limit within about 1.5 s. That looks like the market reacting before the order would have arrived.
Any change means `rule_v2` and a fresh holdout.

**Diagnostics only (pre-freeze, never counted):**
[`results/diagnostic_prior3_2026-12-02.json`](results/diagnostic_prior3_2026-12-02.json) covers the three prior rounds (00:00, 00:15, 00:30):
- 00:00 excluded: recording began 47 s after its entry window opened.
- 00:15: a YES order didn't fill.
- 00:30: NO 15 @ $0.64 won, net +$5.15 at cent precision.

**Same holdout run, data quality:**
- 429s by endpoint: list 140/717, book 47/3428, market 0/22, fees 0/13, proxy 0/3540.
- Backoff isolation exercised live in all 187 rate-limit events; backoff respected.
- Proxy: 3532 accepted, 8 rejected as stale.
- Proxy vs official: 0 disagreements in 8 settled rounds (1 within $10 of target, 2 within $10–25).
  Basis mean +$1.16, sd $3.03, max |$5.96|.

**Fees:**
- The formula `0.07 × multiplier × qty × price × (1 − price)` is **confirmed by you** from the official PDF, page 2.
  I did not read the PDF myself (bot challenge).
- Rounding follows `docs.kalshi.com/getting_started/fee_rounding`, including the per-order accumulator.
  It is tested against your $0.49 fixture ($0.017493 fee; $0.5075 / $0.51) and the docs' two worked examples.
- Each contract used its own recorded regime: series `quadratic` × 1, no series or event fee changes.


## 1. Offline test suite — RAN, passing

`python -m unittest discover -s tests -t . -v` → **81 passed, 1 skipped** (63 at milestone 1). The skipped one is the opt-in live test.
It ran on CPython **3.9, 3.11, 3.12, 3.13** (Linux).

| Area | What the tests pin down |
|---|---|
| Rollover | `NO_CONTRACT` at the cutoff until the new ticker is received; the new contract never inherits the old quote; target unknown until published; list cadence around cutoffs |
| Stale / missing | no quotes invented during an outage; the last real quote ages into `QUOTE_STALE`; HTTP 500 → no row; one-sided book flagged; a CDN-cached response is aged by its `Date`/`Age` headers |
| Late settlement | never visible before first observation (even though `settlement_ts` is earlier); overdue, then late flags; a later conflicting result is logged, not applied |
| **Spot proxy** | Coinbase allowlist (only `/products/BTC-USD/ticker`). Each stored tick has source time + receipt time. **Rejected and logged, never stored:** stale (> 3 s at receipt), source time in the future, out of order, malformed payload. Table can't be marked official; no backfill. Replay ages the proxy from source time with separate `PROXY_*` flags. |
| **Proxy vs official** | Synthetic rounds with known answers: one disagreement $3 from target (bucket $0–10), two agreements, one round excluded for insufficient proxy data. **All settlements come from Kalshi responses**, including the round where the proxy disagreed. |
| Fee regime | series `fee_type`/`fee_multiplier`, series fee changes and per-event fee changes are recorded; an unexpected regime is flagged |
| Run report | ticker detection vs first usable quote; in a fixture, backoff isolation is shown but **not** reported as live |
| Backoff | a 429 on one endpoint does not pause the others, and the limited endpoint stays quiet for its backoff |
| Integrity / determinism | append-only, no backfill, host allowlist in raw evidence; fixtures regenerate byte-identically; replay digests pinned; ingest == direct run, including multi-session |

## 2. Live — RAN against Kalshi's public API and Coinbase's public ticker

The live smoke test (`JKL_LIVE=1`: Kalshi + proxy + fee check) **passed** on the final code.

### Final run (final code): 2026-12-01 23:46:46 → 2026-12-02 00:31:46 UTC, 45 min

**Requests and 429s by endpoint:**

| Endpoint | Requests | 200 | **429** | Other errors | p50 / p95 latency |
|---|---:|---:|---:|---:|---|
| `list` — `/markets` | 274 | 224 | **50** (18%) | 0 | 133 / 169 ms |
| `book` — `/markets/{t}/orderbook` | 1299 | 1278 | **20** (1.5%) | 1 (TCP reset) | 129 / 160 ms |
| `market` — `/markets/{t}` (settlement) | 9 | 9 | **0** | 0 | 116 / 120 ms |
| `fees` — series / fee-change endpoints | 6 | 6 | **0** | 0 | 133 / 133 ms |
| `proxy` — Coinbase ticker | 1349 | 1349 | **0** | 0 | 119 / 151 ms |

Kalshi's rate-limit docs say public endpoints are charged to the **caller's IP**. This sandbox shares its
outbound IP, so these 429 rates may not match what your connection sees.

**Ticker detection vs first usable quote.** "First usable quote" means an orderbook quote received
before cutoff, with both YES bid and YES ask present, and content ≤ 10 s old. Times are seconds after the contract opened:

| Contract (open) | Ticker first detected | Target first seen | First orderbook quote | **First usable quote** |
|---|---:|---:|---:|---:|
| `…011915-15` (00:00) | 15.08 | 15.08 | 15.21 | **15.21** |
| `…011930-30` (00:15) | 7.59 | 7.59 | 7.72 | **7.72** |
| `…011945-45` (00:30) | 3.66 | 3.66 | 3.79 | **3.79** |

In every live rollover the target arrived with the first listing, and the first usable quote came
about 0.13 s after detection. The detection delay came from list-endpoint 429s at the boundary
(00:00 rollover: 429 at 23:59:57, 00:00:03, 00:00:09; success at 00:00:15). Milestone 2's entry window
starts 60 s after open, so this delay does not reach any decision.
The contract `…011900-00` (opened 23:45) was already open when the run started; it is excluded from the table.

**Backoff isolation — exercised LIVE, not only in tests.** All 70 rate-limit events (50 list, 20 book)
had other endpoints succeed during that endpoint's 5 s backoff, counting only requests *sent* after the 429.
No rate-limited endpoint was re-requested during its own backoff.
For contrast, runs 1–3 used the earlier global backoff: 0 of 71 events had any other endpoint succeed.
Run 4 was the first with per-endpoint backoff: 15 of 22 did.

**Settlement (Kalshi only).** 3 rounds settled, each first observed 13.1–13.9 s after cutoff.

**Spot proxy:**
- 1349 ticks received: 1344 accepted, **5 rejected as stale** (last trade > 3 s old at receipt, real quiet moments).
- No proxy gaps.
- Source age at receipt: p50 1.02 s, p95 1.62 s.
- At replay steps, `PROXY_STALE` (> 5 s at the step) on 5 of 2699 steps.

**Proxy vs official outcome (`proxy-check`):**

| Round | Target | Official value (Kalshi) | Official | Proxy 60 s avg | Proxy says | Distance | Basis |
|---|---:|---:|---|---:|---|---:|---:|
| `…011900-00` | 59502.30 | 59618.27 | yes | 59615.06 | yes | +$115.97 | −$3.21 |
| `…011915-15` | 59618.27 | 59754.82 | yes | 59752.78 | yes | +$136.55 | −$2.04 |
| `…011930-30` | 59754.82 | 59670.60 | no | 59670.52 | no | −$84.22 | −$0.08 |

So: **0 disagreements in 3 rounds, but none landed within $50 of the target**, so this says nothing yet
about near-target behaviour, which is where it matters. Basis (proxy − official) was mean −$1.78, max |$3.21|.
That is the same order as the $5 distances where a disagreement would flip a round. This needs many more rounds.

**Fees recorded live:**
- `fee_type quadratic`, `fee_multiplier 1`.
- Series fee changes `[]`.
- Event fee changes `[]` for all 4 events seen.

Replay of the final run is deterministic: the same digest (`2376160…bd5c0`) came out on repeat runs.

### Earlier live runs (earlier code; why the code changed)

| Run (UTC) | Change it drove | Detection delay / 429s |
|---|---|---|
| 1: 22:11–22:18 | cache-busting `min_close_ts`, `content_us` | rollover +16.5 s (CDN cache), 2 × 429 (book) |
| 2: 22:19–22:31 | list every 10 s instead of 2 s | +2.2 s; 429s: list 49/273, book 2/223 |
| 3: 22:33–22:47 | per-endpoint backoff | +8.1 s; 429s: list 15/85, book 3/370 |
| 4: 22:48–23:02 | — (first run with per-endpoint backoff) | +3.4 s; 429s: list 14/83, book 8/388 |

## 3. Fees — what is and isn't verified

Verified from Kalshi's public API and docs (`docs.kalshi.com`):
- the series fee type and multiplier,
- that `quadratic` means the General Trading Fees Table with no maker fees,
- no fee changes scheduled,
- the per-fill rounding mechanics (Fee Rounding page),
- a worked example consistent with a 0.07 coefficient.

**Not verified:** the fee table itself. `kalshi.com/fee-schedule` and the fee PDF returned a Vercel bot
challenge from the sandbox, and I did not try to get around it. Your account's balance precision
(direct vs non-direct member) is also unknown. The milestone-2 design therefore **withholds all dollar
P&L** until `rules/fees_verified.json` is committed; see `MILESTONE2_DESIGN.md` §1.

## 4. NOT verified

- **Windows / PowerShell.** Not run. The pinned digests in `tests/test_determinism.py` are the cross-OS check.
- **Rate limits from your IP**, as above.
- **Proxy accuracy near the target.** 0 live rounds within $50 so far.
- **Long-running behavior.** The longest run was 45 minutes (2.9 MB). Multi-hour or multi-day runs,
  sleep/resume, and long-run disk growth (about 90 MB/day extrapolated with the proxy on) were not measured.
- **Exchange-side quote timestamps.** Kalshi's public orderbook has none (Date header and `updated_time` only).
- **Any trading edge.** The first holdout has 3 fills on 1 day (section 0); that cannot show or rule out an edge.
