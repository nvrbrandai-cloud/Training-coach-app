"""How often does the spot PROXY disagree with Kalshi's OFFICIAL outcome, especially near the target?

Kalshi's settlement is the only source of truth for outcomes. This module only measures the proxy:
for each round Kalshi has settled (and we observed), it averages the proxy over the same 60-second
window the settlement index uses (by the proxy's own source time, [close - 60 s, close)), applies the
contract's rule (strike_type greater_or_equal: average >= target -> "yes"), and compares the result
with Kalshi's official result. Rounds are bucketed by how close the OFFICIAL settlement value landed
to the target, because that is where a proxy is most likely to disagree.

Nothing here is written back to any table; the output is a derived, deterministic report.
"""
import statistics

from . import config
from .timeutil import us_to_iso

S = 1_000_000
BUCKETS = [(0, 10), (10, 25), (25, 50), (50, 100), (100, None)]   # |official value - target| in USD


def _bucket(d):
    if d is None:
        return "unknown"
    a = abs(d)
    for lo, hi in BUCKETS:
        if a >= lo and (hi is None or a < hi):
            return f"${lo}-{hi}" if hi is not None else f">=${lo}"
    return "unknown"


def proxy_check(conn, cfg=config.DEFAULT):
    rounds = []
    q = ("SELECT s.ticker, s.result, s.expiration_value, s.first_observed_us, c.close_time_us, c.strike_type, "
         "t.floor_strike FROM settlements s JOIN contracts c USING(ticker) LEFT JOIN targets t USING(ticker) "
         "ORDER BY c.close_time_us, s.ticker")
    for r in conn.execute(q):
        rec = {"ticker": r["ticker"], "close": us_to_iso(r["close_time_us"]), "target": r["floor_strike"],
               "official_result": r["result"], "official_value": r["expiration_value"],
               "official_first_observed": us_to_iso(r["first_observed_us"])}
        rounds.append(rec)
        if r["floor_strike"] is None:
            rec["status"] = "no_target"
            continue
        if r["strike_type"] != "greater_or_equal":
            rec["status"] = "unsupported_strike_type"
            continue
        if r["result"] not in ("yes", "no"):
            rec["status"] = "non_binary_result"
            continue
        close, lo = r["close_time_us"], r["close_time_us"] - int(cfg.proxy_window_s * S)
        px = [p[0] for p in conn.execute(
            "SELECT price FROM spot_proxy WHERE source=? AND source_ts_us >= ? AND source_ts_us < ? "
            "ORDER BY source_ts_us, sp_id", (config.PROXY_SOURCE, lo, close))]
        rec["proxy_samples"] = len(px)
        if len(px) < cfg.proxy_min_samples:
            rec["status"] = "insufficient_proxy"
            continue
        avg = round(sum(px) / len(px), 2)              # Kalshi rounds the index average to 2 dp
        rec["proxy_avg"] = avg
        rec["proxy_result"] = "yes" if avg >= r["floor_strike"] else "no"
        rec["agree"] = rec["proxy_result"] == r["result"]
        off = r["expiration_value"]
        rec["official_distance"] = round(off - r["floor_strike"], 2) if off is not None else None
        rec["proxy_distance"] = round(avg - r["floor_strike"], 2)
        rec["basis"] = round(avg - off, 2) if off is not None else None   # proxy avg - official value
        rec["bucket"] = _bucket(rec["official_distance"])
        rec["status"] = "scored"

    scored = [x for x in rounds if x["status"] == "scored"]
    by_bucket = {}
    for lo, hi in BUCKETS:
        name = f"${lo}-{hi}" if hi is not None else f">=${lo}"
        by_bucket[name] = {"rounds": 0, "disagree": 0}
    by_bucket["unknown"] = {"rounds": 0, "disagree": 0}
    for x in scored:
        b = by_bucket[x["bucket"]]
        b["rounds"] += 1
        b["disagree"] += 0 if x["agree"] else 1
    for b in by_bucket.values():
        b["disagree_rate"] = round(b["disagree"] / b["rounds"], 4) if b["rounds"] else None
    basis = [x["basis"] for x in scored if x["basis"] is not None]
    excluded = {}
    for x in rounds:
        if x["status"] != "scored":
            excluded[x["status"]] = excluded.get(x["status"], 0) + 1
    return {
        "note": ("Kalshi's official result is the only settlement source. The proxy result below is a "
                 "diagnostic of the proxy, computed from a 60 s average of accepted Coinbase ticks."),
        "proxy_source": config.PROXY_SOURCE,
        "settled_rounds": len(rounds),
        "scored_rounds": len(scored),
        "excluded": dict(sorted(excluded.items())),
        "disagreements": sum(0 if x["agree"] else 1 for x in scored),
        "disagree_rate": round(sum(0 if x["agree"] else 1 for x in scored) / len(scored), 4) if scored else None,
        "by_distance_from_target": by_bucket,
        "basis_usd": {
            "n": len(basis),
            "mean": round(statistics.mean(basis), 2) if basis else None,
            "sd": round(statistics.pstdev(basis), 2) if len(basis) > 1 else None,
            "max_abs": round(max(abs(b) for b in basis), 2) if basis else None,
        },
        "rounds": rounds,
    }
