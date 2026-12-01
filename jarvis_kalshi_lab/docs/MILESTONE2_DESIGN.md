# Milestone 2 — design only (NOT implemented)

Goal: find out whether one simple, pre-declared BTC rule has an edge on KXBTC15M **after costs**,
measured on rounds that did not exist when the rule was frozen. A $250 paper bankroll is compared
with holding $250 in cash. Nothing here places orders, and nothing here touches Paper250.

Everything below, including the constants, is fixed **now**, before any milestone-2 evaluation code
exists. Changing any of it means a new rule version (`rule_v2`) and a fresh, untouched holdout.

---

## 0. Blocking decision for you: the spot proxy

The rule needs a live BTC price. Kalshi settles on **CF Benchmarks BRTI** (60-second average before
the cutoff, per the market's `rules_primary`). BRTI is not available as a free real-time feed, and
Kalshi's public API has no BTC spot price. Distance-from-target therefore needs a **proxy**.

Proposal: Coinbase Exchange public ticker `GET https://api.exchange.coinbase.com/products/BTC-USD/ticker`
(no key, free; Coinbase is one of BRTI's constituent exchanges). It would go only into the
`spot_proxy` table, which already exists in the milestone-1 schema. That table:

- requires a `source` name,
- cannot be marked official (`CHECK (is_official = 0)`),
- labels every row `SPOT PROXY - not the settlement index (CF Benchmarks BRTI)`.

This steps outside "Kalshi public GET only", so it needs your approval and a new allowed host.
Without a proxy, milestone 2 can only use Kalshi's own data, and the rule as specified cannot be computed.

Proxy quality is measured, never assumed. For each settled round, compare the proxy's 60-second
average before the cutoff with Kalshi's `expiration_value`. Report that basis
(mean, sd, 95th percentile of |basis|) next to every result.

---

## 1. The rule — `rule_v1` (frozen)

At decision time `t`, use only data with `recv_us <= t` (the milestone-1 replay already enforces this):

| symbol | definition |
|---|---|
| `K` | target = `targets.floor_strike` for the current contract. No target → no decision. |
| `S` | last proxy price with `recv_us <= t` and age ≤ 5 s. Otherwise no decision. |
| `τ` | seconds until `close_time` |
| `σ` | realized vol of 1-second log returns of the proxy over the trailing 900 s (last-known price on a 1 s grid, no lookahead), per √s. At least 600 valid seconds are required. Floor `σ_min = 2e-5`. |
| `τ_eff` | `(τ − 60) + 20` for τ ≥ 60. Settlement averages the last 60 s; the variance of a Brownian average over 60 s equals 20 s of point variance. |
| `b` | proxy-to-BRTI basis noise, fixed at `3e-5` (log units, ≈ $1.80 at $60k) |

```
p_yes = Φ( ln(S / K) / sqrt(σ² · τ_eff + b²) )      # strike_type = greater_or_equal, zero drift
```

This combines distance from target (`ln S/K`), time left (`τ_eff`) and volatility (`σ`), as required.

### Entry

- Only while 90 s ≤ τ ≤ 840 s. Never in the averaging minute, and never in the first minute after open.
- The quote must be usable: not `QUOTE_MISSING`, not `QUOTE_STALE` (content age ≤ 10 s), and target known.
- Market-implied buy prices come straight from the book. Midpoints are never used for fills:
  - `ask_yes = yes_ask`
  - `ask_no = no_ask = 1 − yes_bid`
- Fee per contract at price `P` for `C` contracts: `ceil_to_cent(0.07 · C · P · (1 − P)) / C`.
  **UNVERIFIED.** The live series endpoint reports `fee_type: "quadratic"` and `fee_multiplier: 1`,
  but the docs host was unreachable, so the 0.07 coefficient and the rounding still need checking
  against Kalshi's fee schedule before the freeze.
- `edge_yes = p_yes − ask_yes − fee(ask_yes)` and `edge_no = (1 − p_yes) − ask_no − fee(ask_no)`.
- Enter the side with the larger edge if that edge ≥ **0.04** ($0.04 per contract). At most **one entry per contract**.
- Size: cost ≤ min($10, 4% of current paper equity). `contracts = floor(cost_cap / limit_price)`.

### Execution model (pessimistic by construction)

- **Latency:** the order reaches the book at `t + L`, with `L = 1.0 s`. The base is fixed now.
  The measured `latency_ms` distribution from milestone 1 is reported alongside.
- **Fill:** an immediate-or-cancel limit at the decision-time ask. It fills against the **first orderbook
  snapshot with `recv_us ≥ t + L`**, walking the implied ask levels (from the opposite side's bids) at
  prices ≤ the limit, up to each level's displayed size. Whatever is unfilled is cancelled.
- No such snapshot within 10 s, or nothing available at or below the limit → **no fill**, recorded as a missed trade.
- Positions are held to settlement. P&L per contract is `(1 − P)` on a win and `−P` on a loss, minus fees.
- P&L is booked at the settlement's `first_observed_us` (milestone 1 enforces this), never at Kalshi's `settlement_ts`.
- **Cash benchmark:** $250 untouched, so P&L $0 and drawdown $0. No interest is assumed.

---

## 2. Probability comparison

Scoring every second would over-count correlated samples. Instead, record one sample per contract at
each of these fixed checkpoints: τ = 600 s, 300 s and 120 s. Each sample holds `p_yes`, `yes_bid` and `yes_ask`.
After settlement, report:

- Brier score and log loss of `p_yes` against the market. Market probability for **scoring only**
  is `(yes_bid + yes_ask)/2`, labeled as such and never used as a fill price.
- A calibration table: 10 bins of `p_yes`, predicted vs realized frequency, with counts.
- The share of samples where `p_yes` falls outside `[yes_bid, yes_ask]`. Only those can ever trade.

---

## 3. Freeze and holdout protocol

1. `rules/rule_v1.json` holds every constant above. The repo is committed, then `freeze-rule` writes
   `sha256(rule file)` and `frozen_at_us` (wall clock) into a new append-only `frozen_rules` table.
2. **Development set:** rounds with `close_time < frozen_at`. Used only to check that the code runs
   (no exceptions, plausible fill counts). Nothing is tuned on it; the constants are already fixed.
3. **Holdout set:** rounds with `open_time ≥ frozen_at`, so they did not exist at freeze time.
   `evaluate --holdout` refuses to run if the rule file's hash ≠ the frozen hash. Every holdout evaluation
   is appended to `holdout_evaluations`, and the report prints how many times the holdout has been looked at.
4. Changing anything means `rule_v2` and a new freeze, and only rounds after the new freeze count for it.

---

## 4. Report (one page, plain text + JSON)

- **Coverage:** holdout days, rounds, rounds skipped (and why: stale/missing quote, no target, no proxy, gap).
- **Trading:** decisions, fills, partial fills, missed fills, contracts, gross P&L, fees, **net P&L**,
  return on $250, **max drawdown** (peak-to-trough on the equity curve), worst day, longest losing streak.
- **Versus cash:** net P&L − 0.
- **Probability:** Brier / log loss for the rule vs the market, plus the calibration table.
- **Robustness: does it survive worse fills?** Rerun on identical decisions with:
  - S1: +1 tick (0.01) worse on every fill
  - S2: latency 3 s instead of 1 s
  - S3: fees × 1.5
  - S4: only 50% of displayed size available
  - S5: S1 through S4 combined

  "Survives" means net P&L > 0 under each of S1–S4. S5 is reported regardless.
- **Uncertainty:** a day-block bootstrap 90% interval for net P&L per fill.

### Checkpoint, not proof

The **first checkpoint** is **≥ 100 fills spread over ≥ 3 distinct UTC days** of holdout. Even then the
noise is large. A binary contract near 50¢ has a per-contract P&L standard deviation of about 50¢.
After 100 fills, the standard error of the mean is about 5¢, which is larger than the 4¢ entry threshold.
A positive result at 100 fills means "keep collecting", not "edge found". The report must say so in words.

---

## 5. Implementation sketch (for later)

- `jkl/proxy.py`: a GET-only Coinbase ticker poller writing to `spot_proxy`, behind an explicit opt-in flag.
- `jkl/rule_v1.py`: a pure function `(view, proxy_history) -> p_yes | None`.
- `jkl/paper.py`: the execution model above, driven by `replay(..., on_step=...)`.
- `jkl/evaluate.py`: freeze, holdout gating, stress scenarios S1–S5, and the report.
- Tests against synthetic fixtures with a known answer, including:
  - a rule that has a planted edge must show it;
  - a no-edge market must not show it after fees;
  - holdout gating must refuse a modified rule file.
