"""Deterministic, no-lookahead replay over the recorded database.

At replay time t, a fact is visible only if WE RECEIVED it at or before t:
  * contract    -> contracts.first_seen_us  <= t
  * target      -> targets.first_seen_us    <= t
  * quote       -> quotes.recv_us           <= t   (latest one wins; no interpolation, no carry-over
                                                    between contracts, never a later quote)
    staleness is measured from quotes.content_us (Date/Age headers), which is <= recv_us
  * settlement  -> settlements.first_observed_us <= t   (Kalshi's settlement_ts is ignored for visibility)

  * spot proxy  -> spot_proxy.recv_us        <= t   (age measured from the proxy's own source time)

Each step reports quality flags instead of silently patching data:
  flags:       NO_CONTRACT, TARGET_UNKNOWN, QUOTE_MISSING, QUOTE_STALE, YES_BID_MISSING, YES_ASK_MISSING
  proxy_flags: PROXY_MISSING, PROXY_STALE   (kept separate: the proxy is not Kalshi data)
"""
import bisect
import hashlib
import json
from dataclasses import dataclass

from . import config
from .timeutil import iso_to_us, us_to_iso

S = 1_000_000


@dataclass(frozen=True)
class Quote:
    recv_us: int
    content_us: int
    yes_bid: object
    yes_bid_size: object
    yes_ask: object
    yes_ask_size: object
    latency_ms: float
    levels_json: object


@dataclass(frozen=True)
class View:
    t_us: int
    ticker: object
    close_us: object
    time_left_s: object
    target: object
    quote: object             # Quote or None
    quote_age_s: object
    flags: tuple
    new_settlements: tuple    # settlements that became visible in (previous step, t]
    proxy_price: object = None
    proxy_source_age_s: object = None
    proxy_flags: tuple = ()

    def as_dict(self):
        q = self.quote
        return {
            "t": us_to_iso(self.t_us), "ticker": self.ticker,
            "time_left_s": self.time_left_s, "target": self.target,
            "yes_bid": q.yes_bid if q else None, "yes_bid_size": q.yes_bid_size if q else None,
            "yes_ask": q.yes_ask if q else None, "yes_ask_size": q.yes_ask_size if q else None,
            "quote_recv": us_to_iso(q.recv_us) if q else None, "quote_age_s": self.quote_age_s,
            "flags": list(self.flags),
            "proxy_price": self.proxy_price, "proxy_source_age_s": self.proxy_source_age_s,
            "proxy_flags": list(self.proxy_flags),
            "new_settlements": [dict(s) for s in self.new_settlements],
        }


class ReplayData:
    def __init__(self, conn, source="orderbook"):
        self.source = source
        self.contracts = [dict(r) for r in conn.execute(
            "SELECT ticker, open_time_us, close_time_us, first_seen_us FROM contracts ORDER BY open_time_us, ticker")]
        self.targets = {r["ticker"]: (r["first_seen_us"], r["floor_strike"])
                        for r in conn.execute("SELECT * FROM targets")}
        self.quotes = {}
        for r in conn.execute("SELECT * FROM quotes WHERE source=? ORDER BY ticker, recv_us, quote_id", (source,)):
            self.quotes.setdefault(r["ticker"], []).append(Quote(
                r["recv_us"], r["content_us"], r["yes_bid"], r["yes_bid_size"], r["yes_ask"], r["yes_ask_size"],
                r["latency_ms"], r["levels_json"]))
        self.quote_times = {k: [q.recv_us for q in v] for k, v in self.quotes.items()}
        self.settlements = sorted(
            (dict(r) for r in conn.execute(
                "SELECT ticker, result, settlement_value, expiration_value, settlement_ts_us, first_observed_us "
                "FROM settlements")),
            key=lambda s: (s["first_observed_us"], s["ticker"]))
        self.proxy = [(r[0], r[1], r[2]) for r in conn.execute(
            "SELECT recv_us, source_ts_us, price FROM spot_proxy WHERE source=? ORDER BY recv_us, sp_id",
            (config.PROXY_SOURCE,))]
        self.proxy_times = [p[0] for p in self.proxy]
        row = conn.execute("SELECT MIN(recv_us), MAX(recv_us) FROM raw_responses").fetchone()
        self.data_start_us, self.data_end_us = row[0], row[1]

    def contract_at(self, t):
        for c in self.contracts:
            if c["first_seen_us"] <= t and c["open_time_us"] <= t < c["close_time_us"]:
                return c
        return None

    def quote_at(self, ticker, t):
        times = self.quote_times.get(ticker)
        if not times:
            return None
        i = bisect.bisect_right(times, t) - 1
        return self.quotes[ticker][i] if i >= 0 else None

    def target_at(self, ticker, t):
        tg = self.targets.get(ticker)
        return tg[1] if tg and tg[0] <= t else None

    def proxy_at(self, t):
        i = bisect.bisect_right(self.proxy_times, t) - 1
        return self.proxy[i] if i >= 0 else None

    def settlements_between(self, t0_exclusive, t1):
        return tuple(_settle_public(s) for s in self.settlements if t0_exclusive < s["first_observed_us"] <= t1)


def _settle_public(s):
    return tuple(sorted({
        "ticker": s["ticker"], "result": s["result"], "expiration_value": s["expiration_value"],
        "first_observed": us_to_iso(s["first_observed_us"]),
        "exchange_settlement_ts": us_to_iso(s["settlement_ts_us"]),
    }.items()))


def view_at(data, t, prev_t, cfg=config.DEFAULT):
    flags = []
    c = data.contract_at(t)
    ticker = c["ticker"] if c else None
    q = age = target = left = close = None
    if c is None:
        flags.append("NO_CONTRACT")
    else:
        close = c["close_time_us"]
        left = round((close - t) / S, 6)
        target = data.target_at(ticker, t)
        if target is None:
            flags.append("TARGET_UNKNOWN")
        q = data.quote_at(ticker, t)
        if q is None:
            flags.append("QUOTE_MISSING")
        else:
            age = round((t - q.content_us) / S, 6)  # age of the content, not of our receipt
            if age > cfg.stale_after_s:
                flags.append("QUOTE_STALE")
            if q.yes_bid is None:
                flags.append("YES_BID_MISSING")
            if q.yes_ask is None:
                flags.append("YES_ASK_MISSING")
    p = data.proxy_at(t)
    if p is None:
        pprice, page, pflags = None, None, ("PROXY_MISSING",)
    else:
        pprice, page = p[2], round((t - p[1]) / S, 6)
        pflags = ("PROXY_STALE",) if page > cfg.proxy_decision_stale_s else ()
    return View(t, ticker, close, left, target, q, age, tuple(flags), data.settlements_between(prev_t, t),
                pprice, page, pflags)


def replay(conn, start_us=None, end_us=None, step_s=1.0, source="orderbook", cfg=config.DEFAULT, on_step=None):
    """Yield one View per step. Pure function of DB contents + arguments."""
    data = ReplayData(conn, source)
    if data.data_start_us is None:
        return
    step = int(round(step_s * S))
    start = start_us if start_us is not None else -(-data.data_start_us // step) * step  # align up
    end = end_us if end_us is not None else data.data_end_us
    prev, t = -1, start
    while t <= end:
        v = view_at(data, t, prev, cfg)
        if on_step:
            on_step(v)
        yield v
        prev, t = t, t + step


def compute_gaps(conn, source="orderbook", cfg=config.DEFAULT):
    """Intervals inside each contract's open window, within the recorded span, with no quote for > gap_after_s."""
    data = ReplayData(conn, source)
    out, lim = [], cfg.gap_after_s * S
    if data.data_start_us is None:
        return out
    for c in data.contracts:
        lo = max(c["open_time_us"], c["first_seen_us"], data.data_start_us)
        hi = min(c["close_time_us"], data.data_end_us)
        if hi <= lo:
            continue
        pts = [lo] + [x for x in data.quote_times.get(c["ticker"], []) if lo <= x <= hi] + [hi]
        for a, b in zip(pts, pts[1:]):
            if b - a > lim:
                out.append({"ticker": c["ticker"], "start": us_to_iso(a), "end": us_to_iso(b),
                            "seconds": round((b - a) / S, 3)})
    return out


def summarize(conn, steps, source="orderbook", cfg=config.DEFAULT):
    rows = [v.as_dict() for v in steps]
    flag_counts = {}
    for r in rows:
        for f in r["flags"] + r["proxy_flags"]:
            flag_counts[f] = flag_counts.get(f, 0) + 1
    settle = []
    for r in conn.execute("SELECT s.*, c.close_time_us FROM settlements s JOIN contracts c USING(ticker) "
                          "ORDER BY s.first_observed_us, s.ticker"):
        settle.append({"ticker": r["ticker"], "result": r["result"],
                       "close": us_to_iso(r["close_time_us"]),
                       "first_observed": us_to_iso(r["first_observed_us"]),
                       "observed_lag_s": round((r["first_observed_us"] - r["close_time_us"]) / S, 3),
                       "late": (r["first_observed_us"] - r["close_time_us"]) > cfg.late_settlement_s * S})
    qe = {}
    for r in conn.execute("SELECT kind, COUNT(*) n FROM quality_events GROUP BY kind ORDER BY kind"):
        qe[r["kind"]] = r["n"]
    digest = hashlib.sha256(json.dumps(rows, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    return {
        "source": source, "steps": len(rows),
        "first_step": rows[0]["t"] if rows else None, "last_step": rows[-1]["t"] if rows else None,
        "steps_with_usable_quote": sum(1 for r in rows if r["ticker"] and not (
            {"QUOTE_MISSING", "QUOTE_STALE"} & set(r["flags"]))),
        "flag_counts": dict(sorted(flag_counts.items())),
        "contracts_seen": [r["ticker"] for r in conn.execute("SELECT ticker FROM contracts ORDER BY open_time_us")],
        "settlements": settle,
        "gaps": compute_gaps(conn, source, cfg),
        "collector_quality_events": qe,
        "digest_sha256": digest,
    }, rows


def parse_time_arg(s):
    return iso_to_us(s) if s else None
