"""Paper execution and accounting. Fake money only; nothing here can place an order.

Execution, exactly one snapshot per order:
  arrival a = decision time + latency. The fill uses the FIRST ELIGIBLE orderbook snapshot with
  recv_us >= a and recv_us <= min(a + max_wait, cutoff). Eligible means content age <= limit and at least
  one level on the side being bought. Ineligible snapshots are skipped, never repaired. No snapshot
  received before `a` is ever used. Nothing is interpolated, and levels from different snapshots are
  never combined. The order is an immediate-or-cancel limit at the decision-time ask; unfilled
  quantity is cancelled. No midpoint fills.

Accounting: each order's fills go through one OrderFeeAccumulator (per-order rounding accumulator).
Positions are held to Kalshi's official settlement and booked at its first_observed_us.
"""
import bisect
import json
from dataclasses import dataclass, field
from decimal import ROUND_FLOOR, Decimal

from .fees import D, OrderFeeAccumulator

S_US = 1_000_000
ONE = Decimal(1)
MAX_PRICE = Decimal("0.999")


@dataclass
class Decision:
    ticker: str
    t_us: int
    side: str            # "yes" | "no"
    limit: Decimal       # decision-time ask for that side
    qty: int
    p_yes: float
    edge: float
    S: float
    K: float
    tau_s: float
    sigma: float
    fee_multiplier: float


@dataclass
class Execution:
    status: str          # filled | partial | no_liquidity_at_limit | missed_no_eligible_snapshot
    fills: list = field(default_factory=list)   # [(qty int, price Decimal)]
    snapshot_recv_us: object = None
    skipped_snapshots: int = 0

    @property
    def qty(self):
        return sum(q for q, _ in self.fills)


def execute(quotes, quote_times, d, close_us, latency_s, max_wait_s, max_content_age_s,
            worse_tick=Decimal(0), size_fraction=Decimal(1)):
    a = d.t_us + int(round(latency_s * S_US))
    wait_end = min(a + int(round(max_wait_s * S_US)), close_us)
    skipped = 0
    for i in range(bisect.bisect_left(quote_times, a), len(quotes)):
        snap = quotes[i]
        if snap.recv_us > wait_end or snap.recv_us >= close_us:
            break
        if snap.recv_us - snap.content_us > max_content_age_s * S_US or not snap.levels_json:
            skipped += 1
            continue
        lv = json.loads(snap.levels_json)
        opp = lv.get("no_bids") if d.side == "yes" else lv.get("yes_bids")
        if not opp:
            skipped += 1
            continue
        # first eligible snapshot: this one, and only this one
        asks = sorted((ONE - D(p), D(q)) for p, q in opp)          # buying side's asks, cheapest first
        remaining, fills = d.qty, []
        for ask, size in asks:
            if ask > d.limit or remaining <= 0:
                break
            avail = int((size * size_fraction).to_integral_value(rounding=ROUND_FLOOR))
            take = min(remaining, avail)
            if take > 0:
                fills.append((take, min(ask + worse_tick, MAX_PRICE)))
                remaining -= take
        status = "filled" if remaining == 0 else ("partial" if fills else "no_liquidity_at_limit")
        return Execution(status, fills, snap.recv_us, skipped)
    return Execution("missed_no_eligible_snapshot", [], None, skipped)


def account_order(execution, side, result, fee_multiplier, coefficient, precision, fee_scale=Decimal(1)):
    """Cost and P&L of one order, settled on Kalshi's official result ('yes'/'no')."""
    acc = OrderFeeAccumulator(precision)
    costs = [acc.buy(q, p, fee_multiplier, coefficient, fee_scale) for q, p in execution.fills]
    qty = sum(q for q, _ in execution.fills)
    debit = -sum((c.balance_change for c in costs), Decimal(0))
    notional = sum((D(q) * p for q, p in execution.fills), Decimal(0))
    fees = sum((c.net_fee for c in costs), Decimal(0))
    payout = D(qty) if result == side else Decimal(0)
    return {"qty": qty, "notional": notional, "fees": fees, "debit": debit, "payout": payout,
            "pnl": payout - debit, "gross_pnl": payout - notional, "fills": len(costs),
            "rebates": sum((c.rebate for c in costs), Decimal(0))}


def max_drawdown(equity_points):
    peak, mdd = None, Decimal(0)
    for e in equity_points:
        peak = e if peak is None or e > peak else peak
        mdd = max(mdd, peak - e)
    return mdd
