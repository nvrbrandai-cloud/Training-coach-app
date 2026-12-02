# Milestone 2 — design (IMPLEMENTED 2026-12-02; frozen as rule_v1 at 2026-12-02T01:47:41Z)

> **Status.** Implemented in `jkl/fees.py`, `jkl/rule_v1.py`, `jkl/paper.py` and `jkl/evaluate.py`.
> Frozen with `rules/rule_v1.json`, `rules/fees_verified.json` and `rules/FROZEN.json`, which holds the
> sha256 of those two files and of the six code files.
>
> The fee gate below is cleared by `rules/fees_verified.json`. You confirmed the 0.07 taker formula
> from the official PDF, page 2; the agent did not read the PDF. Balance precision stays unknown,
> so both precisions are computed and cents are reported.
>
> **Where the implementation pins down something this design left open** (all fixed before the freeze):
> - **Diagnostic vs holdout.** A round is *diagnostic* if it opened before the freeze, including the round
>   in progress at freeze time; *holdout* if it opened at or after. A round is excluded as incomplete
>   if recording began after its entry window opened, or if it had not closed when the data ends.
> - **One order per contract.** An order that doesn't fill is not retried.
> - **Fill price.** The limit order fills at the book's ask when that is at or better than the limit
>   (price improvement allowed). Contracts are integers: displayed sizes are floored.
> - **Fee in the edge test.** The fee is `ceil_6dp(model fee for 1 contract)`. Actual P&L uses the
>   full per-order accounting.
> - **Rule constants and freshness limits** are exactly as written in `rules/rule_v1.json`.

Goal: find out whether one simple, pre-declared BTC rule has an edge on KXBTC15M **after costs**,
measured on rounds that did not exist when the rule was frozen. A $250 paper bankroll is compared
with holding $250 in cash.

Read-only throughout: no keys, no orders, no paid data, and no changes to Paper250.

Everything below, including the constants, is fixed **now**, before any milestone-2 code exists.
Changing any of it means a new rule version (`rule_v2`) and a fresh, untouched holdout.

---

## 0. Inputs (milestone 1 already records them)

| Input | Source | Notes |
|---|---|---|
| Target, cutoff, book with sizes | Kalshi public API | `targets`, `contracts`, `quotes` (orderbook depth in `levels_json`) |
| **Official outcome** | **Kalshi only** | `settlements`, visible from `first_observed_us`. Nothing else ever settles a round. |
| BTC spot | **Coinbase Exchange BTC-USD ticker, labeled PROXY** | `spot_proxy`: last-trade price, `source_ts_us` (Coinbase trade time), `recv_us`. Ticks more than 3 s old at receipt, from the future, out of order, or malformed are rejected and logged in `quality_events`, never stored. Never official. |
| Fee regime | Kalshi public API | `fee_observations`: series `fee_type`/`fee_multiplier` (hourly), series fee changes, event fee changes (per event) |

**Proxy quality is measured, not assumed.** `python -m jkl proxy-check` averages accepted proxy ticks
over `[cutoff − 60 s, cutoff)` by source time. That mirrors Kalshi's 60-second index average.
It compares that average's implied outcome with Kalshi's official result, per round. Rounds are
bucketed by how far the official value landed from the target ($0–10, 10–25, 25–50, 50–100, ≥100).
The holdout report prints this table next to the trading results. A high disagreement rate in the
near-target buckets means the rule's probabilities are least reliable exactly where it would trade.

---

## 1. The rule — `rule_v1` (frozen)

At decision time `t`, use only data with `recv_us <= t` (milestone-1 replay enforces this):

| symbol | definition |
|---|---|
| `K` | target for the current contract. Unknown target (`TARGET_UNKNOWN`) → no decision. |
| `S` | price of the latest accepted proxy tick. Ticks are accepted only if ≤ 3 s old at receipt, and at `t` the tick's source age must be ≤ 5 s (acceptance limit + one poll interval). `PROXY_STALE` or `PROXY_MISSING` → no decision. |
| `τ` | seconds until cutoff |
| `σ` | realized volatility of 1-second log returns of the proxy over the trailing 900 s. Built on a 1-second grid by carrying forward the last accepted tick by receipt time (no lookahead). At least 600 grid points must have a tick ≤ 5 s old. Floor `σ_min = 2e-5` per √s. |
| `τ_eff` | `(τ − 60) + 20` for τ ≥ 60. Settlement averages the final 60 s, and the variance of a 60 s Brownian average equals 20 s of point variance. |
| `b` | proxy-to-index basis noise, fixed at `3e-5` (log units, ≈ $1.80 at $60k). The proxy-check basis table is reported next to it; `b` is **not** refit. |

```
p_yes = Φ( ln(S / K) / sqrt(σ² · τ_eff + b²) )      # strike_type greater_or_equal, zero drift
```

The rule therefore uses distance from target (`ln S/K`), time left (`τ_eff`) and volatility (`σ`).

### Entry

- Allowed only while 90 s ≤ τ ≤ 840 s. Never in the averaging minute, and never in the first minute after open.
- Decision-time quote must have no `QUOTE_MISSING` or `QUOTE_STALE` flag (content age ≤ 10 s).
- Buy prices come straight from the book. Midpoints are never used for fills:
  - YES: `ask_yes = 1 − best NO bid`
  - NO: `ask_no = 1 − best YES bid`
- `edge_yes = p_yes − ask_yes − fee_per_contract(ask_yes)` and `edge_no = (1 − p_yes) − ask_no − fee_per_contract(ask_no)`.
- Enter the side with the larger edge if it is ≥ **$0.04 per contract**. At most **one entry per contract**.
- Size: cost ≤ min($10, 4% of current paper equity), so `C = floor(cost_cap / ask)`.
  The fill model below may fill fewer.

### Execution model — first eligible snapshot, no interpolation

1. The order is a limit at the decision-time ask (immediate-or-cancel). It "arrives" at `a = t + L`.
   `L = 1.0 s` base. The milestone-1 run report shows orderbook request latency p50 ≈ 130 ms, p95 ≈ 200 ms from this sandbox.
2. The fill is evaluated against **exactly one orderbook snapshot**: the **first eligible snapshot with `recv_us ≥ a`**.
   A snapshot is eligible if all of these hold:
   - it was received before the contract's cutoff,
   - its content age (`recv_us − content_us`) is ≤ 10 s,
   - it has at least one level on the side being bought (YES buys take NO bids, NO buys take YES bids).

   Ineligible snapshots are skipped, never repaired. A snapshot received before `a` is never used,
   even if it is closer in time. Prices and sizes are **never interpolated** between snapshots, and
   levels from different snapshots are never combined.
3. Walk that snapshot's implied ask levels at prices ≤ the limit, up to each level's displayed size.
   Anything unfilled is cancelled.
4. No eligible snapshot by `min(a + 10 s, cutoff)`, or nothing at or below the limit → **no fill**.
   It is recorded as a missed order with its reason.
5. Positions are held to settlement. P&L is booked at the settlement's `first_observed_us`,
   never at Kalshi's `settlement_ts`.
6. **Cash benchmark:** $250 untouched, so P&L $0 and drawdown $0. No interest is assumed.

### Fees — status, model and a hard gate before any P&L

**What was verified on 2026-12-01 from Kalshi's own public sources:**

1. `GET /series/KXBTC15M` → `fee_type: "quadratic"`, `fee_multiplier: 1`. The collector re-records this every hour.
2. Kalshi API docs (Get Series): `quadratic` means *"described by the General Trading Fees Table"* of the
   fee schedule, with **no maker fees**. Maker fees apply only to the `quadratic_with_maker_fees` types.
3. `GET /series/fee_changes?series_ticker=KXBTC15M&show_historical=true` returned `[]`.
   `GET /events/fee_changes` returned `[]` for every observed event. These are recorded per event.
4. Kalshi docs "Fee Rounding" give the per-fill mechanics:
   - `trade_fee = ceil_6dp(model_fee)`
   - The balance change is then floored to the account's precision ($0.01 for non-direct/FCM members,
     $0.0001 for direct members). The difference is charged as a rounding fee.
   - A per-order accumulator rebates rounding overpayment in steps of that precision.
     The net fee is never negative.
5. The docs' worked example has a model fee of `$0.00363825` for a one-contract buy at `$0.055`.
   That equals `0.07 × 0.055 × 0.945` exactly, which is consistent with a 0.07 coefficient.

**NOT verified:**

- The General Trading Fees Table itself, i.e. the `0.07 × C × P × (1 − P)` form and coefficient.
  It lives in `kalshi.com/docs/kalshi-fee-schedule.pdf` / `kalshi.com/fee-schedule`. Both returned a
  Vercel bot challenge from the sandbox, and I did not try to get around it.
- Whether your account is a direct or a non-direct member, which sets the rounding precision.

**Fee model (applies once verified).** For each fill `i` of `C_i` contracts at price `P_i` within one paper order:

```
model_fee_i    = 0.07 · fee_multiplier · C_i · P_i · (1 − P_i)
trade_fee_i    = ceil_6dp(model_fee_i)
aligned_i      = floor_to_precision(−C_i·P_i − trade_fee_i)        # precision: $0.01 or $0.0001
rounding_fee_i = (−C_i·P_i − trade_fee_i) − aligned_i
accumulator   += rounding_fee_i; rebate in steps of precision, capped so the fill's net fee ≥ 0
```

P&L is reported at **$0.01 precision** (conservative), with $0.0001 shown as a secondary line.

**Gate.** `evaluate` refuses to print any dollar P&L, net or gross, unless both of these hold:

- (a) `rules/fees_verified.json` exists with:
  - `coefficient`
  - `formula`
  - `source_url`
  - `retrieved_utc`
  - `evidence`: the PDF's sha256, or "read in browser by <name>"
  - `balance_precision`

  It is committed **before the freeze**.
- (b) Every evaluated contract's recorded fee regime is `quadratic` / multiplier 1 with no series or
  event fee change. Contracts that fail (b) are excluded and counted.

Until both hold, the report shows probabilities, fill counts and missed fills, and prints
`P&L WITHHELD: fees unverified`.
To clear (a): open `https://kalshi.com/fee-schedule` in a normal browser and copy the taker formula
from the General Trading Fees Table, then confirm your member type in account settings.

---

## 2. Probability comparison

Record one sample per contract at each of these fixed checkpoints: τ = 600 s, 300 s and 120 s.
Each sample holds `p_yes`, `yes_bid` and `yes_ask`, and needs a usable quote and a fresh proxy.
After settlement, report:

- Brier score and log loss of `p_yes` against the market. Market probability for **scoring only**
  is `(yes_bid + yes_ask)/2`, labeled as such and never used as a fill price.
- A calibration table: 10 bins of `p_yes`, predicted vs realized frequency, with counts.
- The share of samples where `p_yes` falls outside `[yes_bid, yes_ask]`. Only those can ever trade.
- The proxy-check table for the same rounds (proxy vs official, by distance from target).

---

## 3. Freeze and holdout protocol

1. `rules/rule_v1.json` (all constants above) and `rules/fees_verified.json` are committed.
   `freeze-rule` then writes their sha256s and `frozen_at_us` into an append-only `frozen_rules` table.
2. **Development set:** rounds with `close_time < frozen_at`. Used only to check that the code runs.
   Nothing is tuned on it.
3. **Holdout set:** rounds with `open_time ≥ frozen_at`, so they did not exist at freeze time.
   `evaluate --holdout` refuses to run if either file's hash ≠ the frozen hash. Every holdout evaluation
   is appended to `holdout_evaluations`, and the report prints how many times the holdout has been looked at.
4. Any change means `rule_v2`, a new freeze, and only rounds after it count.

---

## 4. Report

- **Coverage:** holdout days and rounds, plus rounds skipped and why (stale/missing quote, no target,
  stale/missing proxy, gap, fee-regime mismatch).
- **Trading:**
  - decisions, fills, partial fills, missed fills (by reason), contracts
  - gross P&L, fees, **net P&L** — only after the fee gate passes
  - return on $250, **max drawdown** (peak-to-trough on the equity curve), worst day
- **Versus cash:** net P&L − 0.
- **Probability:** Brier / log loss for the rule vs the market, the calibration table, and the proxy-check table.
- **Robustness: does it survive worse fills?** Rerun on identical decisions with:
  - S1: +1 tick (0.01) worse on every fill
  - S2: latency 3 s instead of 1 s (re-selects the first eligible snapshot at or after `t + 3 s`)
  - S3: fees × 1.5
  - S4: only 50% of displayed size available
  - S5: S1 through S4 combined

  "Survives" means net P&L > 0 under each of S1–S4. S5 is reported regardless.
- **Uncertainty:** a day-block bootstrap 90% interval for net P&L per fill.

### Checkpoint, not proof

The **first checkpoint** is **≥ 100 fills spread over ≥ 3 distinct UTC days** of holdout. A contract near
50¢ has a per-contract P&L standard deviation of about 50¢. After 100 fills, the standard error of the
mean is about 5¢, which is larger than the 4¢ entry threshold. A positive result at 100 fills means
"keep collecting", not "edge found". The report must say so in words.

---

## 5. Implementation sketch (for later)

- `jkl/rule_v1.py`: a pure function `(view, proxy_history) -> p_yes | None`.
- `jkl/fees.py`: the fee model above, implemented exactly as documented (6-dp ceiling, precision floor,
  per-order accumulator). It is unit-tested against the docs' worked examples
  (`$0.00363825 → $0.003639 → balance −$0.06`; the three-fill accumulator table).
- `jkl/paper.py`: the execution model above, driven by `replay(..., on_step=...)`.
  It is tested so that:
  - a snapshot received before `t + L` is never used;
  - an ineligible first snapshot is skipped in favour of the next eligible one;
  - no fill combines two snapshots.
- `jkl/evaluate.py`: freeze, fee gate, holdout gating, stress scenarios S1–S5, and the report.
- Tests on synthetic fixtures with a known answer:
  - a planted edge must show;
  - a no-edge market must not show after fees;
  - a modified rule or fee file must be refused;
  - P&L must be withheld without `fees_verified.json`.
