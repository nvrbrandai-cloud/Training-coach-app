# Verification log — milestone 1 (2026-12-01 / 02)

Everything below ran in a Linux cloud sandbox. **Nothing was run in Windows PowerShell.**
The README's PowerShell commands are direct translations of the commands that ran here.

## 1. Offline test suite — RAN, passing

`python -m unittest discover -s tests -t . -v` → **63 passed, 1 skipped**. The skipped one is the opt-in live test.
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
- **Any trading edge.** Milestone 2 is design only.
