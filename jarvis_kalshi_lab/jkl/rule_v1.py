"""rule_v1 — pure functions. All constants come from rules/rule_v1.json (frozen).

    p_yes = Phi( ln(S / K) / sqrt(sigma^2 * tau_eff + b^2) )
    tau_eff = (tau - 60) + 20   for tau >= 60      (settlement averages the final 60 s)

S     latest ACCEPTED Coinbase proxy tick received by t (source age at t <= decision limit)
K     the contract's target (Kalshi floor_strike)
sigma RMS of 1-second log returns over the trailing window, on a 1 s grid built by carrying the last
      tick received by each grid time forward (no lookahead); grid points whose tick is too old are invalid
"""
import bisect
import math
from decimal import Decimal

from .fees import ceil_6dp, model_fee

S_US = 1_000_000


def sigma_at(proxy, proxy_times, t_us, sig):
    """proxy: [(recv_us, source_ts_us, price)] sorted by recv. Returns (sigma, valid_points) or (None, n)."""
    window = int(sig["sigma_window_s"])
    max_age = sig["_proxy_decision_max_age_us"]
    prices = []
    for k in range(window, -1, -1):
        u = t_us - k * S_US
        i = bisect.bisect_right(proxy_times, u) - 1
        if i >= 0 and u - proxy[i][1] <= max_age:
            prices.append(proxy[i][2])
        else:
            prices.append(None)
    valid = sum(1 for p in prices if p is not None)
    if valid < sig["sigma_min_valid_points"]:
        return None, valid
    rets = [math.log(b / a) for a, b in zip(prices, prices[1:]) if a is not None and b is not None]
    if not rets:
        return None, valid
    s = math.sqrt(sum(r * r for r in rets) / len(rets))
    return max(s, sig["sigma_floor_per_sqrt_s"]), valid


def p_yes(S, K, tau_s, sigma, sig):
    avg = sig["averaging_window_s"]
    tau_eff = (tau_s - avg) + sig["averaging_equiv_s"]
    if tau_eff <= 0:
        return None
    sd = math.sqrt(sigma * sigma * tau_eff + sig["basis_noise_log"] ** 2)
    z = math.log(S / K) / sd
    return 0.5 * (1.0 + math.erf(z / math.sqrt(2.0)))


def fee_per_contract(ask, multiplier, coefficient):
    return float(ceil_6dp(model_fee(1, Decimal(str(ask)), multiplier, coefficient)))


def edges(p, yes_ask, no_ask, multiplier, coefficient):
    """Edge per contract after the 1-contract fee. None for a side with no ask."""
    e_yes = (p - yes_ask - fee_per_contract(yes_ask, multiplier, coefficient)) if yes_ask is not None else None
    e_no = ((1 - p) - no_ask - fee_per_contract(no_ask, multiplier, coefficient)) if no_ask is not None else None
    return e_yes, e_no
