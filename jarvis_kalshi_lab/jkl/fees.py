"""Kalshi taker-fee accounting, exactly as documented. Exact decimal arithmetic, no floats.

Fee model (Kalshi fee schedule PDF, page 2, General Trading Fees Table, as confirmed by the user):
    model_fee = 0.07 x fee_multiplier x quantity x price x (1 - price)

Rounding (docs.kalshi.com/getting_started/fee_rounding):
    1. trade_fee      = ceil_6dp(model_fee)
    2. aligned_change = floor_precision(revenue - trade_fee)          revenue < 0 for a buy
    3. rounding_fee   = (revenue - trade_fee) - aligned_change
    4. accumulator   += rounding_fee                                   (per ORDER, across all its fills)
    5. rebate         = accumulated rounding in whole steps of the precision,
                        capped so this fill's net fee cannot go negative
    net_fee = trade_fee + rounding_fee - rebate;  balance change = aligned_change + rebate

Balance precision: $0.0001 for direct members, $0.01 for non-direct members. The account type is
NOT known here, so both are computed and cents is reported as the conservative case.
"""
from dataclasses import dataclass
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal

MICRO = Decimal("0.000001")
PRECISIONS = {"cent": Decimal("0.01"), "direct_0.0001": Decimal("0.0001")}


def D(x):
    return x if isinstance(x, Decimal) else Decimal(str(x))


def ceil_6dp(x):
    return D(x).quantize(MICRO, rounding=ROUND_CEILING)


def floor_to(x, precision):
    return (D(x) / precision).to_integral_value(rounding=ROUND_FLOOR) * precision


def model_fee(quantity, price, multiplier=1, coefficient="0.07"):
    p = D(price)
    return D(coefficient) * D(multiplier) * D(quantity) * p * (Decimal(1) - p)


@dataclass(frozen=True)
class FillCost:
    quantity: Decimal
    price: Decimal
    model_fee: Decimal
    trade_fee: Decimal
    rounding_fee: Decimal
    rebate: Decimal
    net_fee: Decimal
    balance_change: Decimal   # negative for a buy: what actually leaves the balance


class OrderFeeAccumulator:
    """One per order. Feed it the order's fills in execution order."""

    def __init__(self, precision):
        self.precision = PRECISIONS[precision] if isinstance(precision, str) else D(precision)
        self.accumulated = Decimal(0)

    def settle(self, revenue, trade_fee, quantity=Decimal(0), price=Decimal(0), mfee=None):
        revenue, trade_fee = D(revenue), D(trade_fee)
        raw = revenue - trade_fee
        aligned = floor_to(raw, self.precision)
        rounding_fee = raw - aligned
        self.accumulated += rounding_fee
        cap = floor_to(trade_fee + rounding_fee, self.precision)       # net fee must stay >= 0
        rebate = min(floor_to(self.accumulated, self.precision), cap)
        if rebate < 0:
            rebate = Decimal(0)
        self.accumulated -= rebate
        return FillCost(D(quantity), D(price), mfee if mfee is not None else trade_fee, trade_fee, rounding_fee,
                        rebate, trade_fee + rounding_fee - rebate, aligned + rebate)

    def buy(self, quantity, price, multiplier=1, coefficient="0.07", fee_scale=1):
        q, p = D(quantity), D(price)
        mf = model_fee(q, p, multiplier, coefficient) * D(fee_scale)
        return self.settle(-(q * p), ceil_6dp(mf), q, p, mf)
