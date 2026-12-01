"""Deterministic fake exchange + fixture builder. SYNTHETIC DATA ONLY.

The simulator answers the same paths as Kalshi, in the response shapes observed live, and
drives the real Collector through a virtual clock. The captured responses become the JSONL
fixtures in tests/fixtures/. Same inputs -> byte-identical fixtures on any OS.
"""
import json
import random
import re
import urllib.parse
from dataclasses import dataclass, field

from . import config
from .collector import Collector, response_to_record
from .db import connect
from .kalshi_client import KalshiPublicClient
from .timeutil import iso_to_us, us_to_http_date, us_to_iso

S = 1_000_000


class SimClock:
    def __init__(self, t_us):
        self.t = int(t_us)

    def __call__(self):
        return self.t

    def sleep(self, seconds):
        self.t += int(round(seconds * S))


@dataclass
class SimContract:
    close_utc: str
    target: object                 # float or None (never published)
    target_visible_utc: str = None  # None -> visible from open
    result: str = None             # 'yes' / 'no' / None (never settles)
    settle_visible_utc: str = None  # when the API starts returning the result
    settlement_ts_utc: str = None   # what Kalshi claims as settlement time
    expiration_value: float = None
    open_us: int = field(init=False)
    close_us: int = field(init=False)

    def __post_init__(self):
        self.close_us = iso_to_us(self.close_utc)
        self.open_us = self.close_us - 15 * 60 * S

    @property
    def ticker(self):
        # Kalshi encodes US-Eastern wall time in the ticker; the sim uses fixed UTC-5.
        import datetime as dt
        et = dt.datetime.fromtimestamp(self.close_us // S, dt.timezone.utc) - dt.timedelta(hours=5)
        return f"KXBTC15M-{et:%y}{et:%b}{et:%d%H%M}".upper() + f"-{et:%M}"

    @property
    def event_ticker(self):
        return self.ticker.rsplit("-", 1)[0]

    def mid_cents(self, t_us):
        """Deterministic random walk of the YES fair price, one step per second."""
        rng = random.Random(f"walk|{self.ticker}")
        n = max(0, min(900, (t_us - self.open_us) // S))
        mid = 50
        for _ in range(n + 1):
            mid = max(4, min(96, mid + rng.choice((-1, 0, 1))))
        return mid


@dataclass
class Outage:
    start_utc: str
    end_utc: str
    kind: str              # 'network' | 'http500' | 'empty_yes' | 'http429'
    path_regex: str = ".*"

    def active(self, t_us, path):
        return iso_to_us(self.start_utc) <= t_us < iso_to_us(self.end_utc) and re.search(self.path_regex, path)


class SimExchange:
    def __init__(self, contracts, clock, outages=(), latency_ms=40):
        self.contracts = {c.ticker: c for c in contracts}
        self.clock, self.outages, self.latency_us = clock, list(outages), latency_ms * 1000

    def _outage(self, t, path, kind):
        return any(o.kind == kind and o.active(t, path) for o in self.outages)

    def transport(self, url, headers, timeout_s):
        assert set(headers) == {"Accept", "User-Agent"}
        u = urllib.parse.urlsplit(url)
        path = u.path.split("/trade-api/v2", 1)[1]
        q = dict(urllib.parse.parse_qsl(u.query))
        self.clock.t += self.latency_us // 2
        t = self.clock.t
        self.clock.t += self.latency_us - self.latency_us // 2
        if self._outage(t, path, "network"):
            raise OSError("simulated network outage")
        hdr = {"date": us_to_http_date(t), "content-type": "application/json"}
        if self._outage(t, path, "http429"):
            return 429, dict(hdr, **{"retry-after": "3"}), b'{"error":{"code":"too_many_requests"}}'
        if self._outage(t, path, "http500"):
            return 500, hdr, b'{"error":{"code":"internal_server_error","message":"simulated"}}'
        if path == "/markets":
            ms = [self._market(c, t) for c in sorted(self.contracts.values(), key=lambda c: c.close_us)
                  if self._status(c, t) == "active" and q.get("status") == "open"]
            body = {"cursor": "", "markets": ms}
        elif path.endswith("/orderbook"):
            c = self.contracts.get(path.split("/")[2])
            if c is None:
                return 404, hdr, b'{"error":{"code":"not_found","message":"not found"}}'
            body = self._book(c, t, path)
        elif path.startswith("/markets/"):
            c = self.contracts.get(path.split("/")[2])
            if c is None:
                return 404, hdr, b'{"error":{"code":"not_found","message":"not found"}}'
            body = {"market": self._market(c, t)}
        else:
            return 404, hdr, b'{"error":{"code":"not_found","message":"not found"}}'
        return 200, hdr, json.dumps(body, separators=(",", ":"), sort_keys=True).encode()

    def _status(self, c, t):
        if t < c.open_us:
            return "initialized"
        if t < c.close_us:
            return "active"
        if c.result and c.settle_visible_utc and t >= iso_to_us(c.settle_visible_utc):
            return "finalized"
        return "closed"

    def _market(self, c, t):
        st = self._status(c, t)
        tv = iso_to_us(c.target_visible_utc) if c.target_visible_utc else c.open_us
        target = c.target if (c.target is not None and t >= tv) else None
        m = {
            "ticker": c.ticker, "event_ticker": c.event_ticker, "status": st, "market_type": "binary",
            "open_time": us_to_iso(c.open_us)[:19] + "Z", "close_time": us_to_iso(c.close_us)[:19] + "Z",
            "expected_expiration_time": us_to_iso(c.close_us + 300 * S)[:19] + "Z",
            "latest_expiration_time": us_to_iso(c.close_us + 7 * 86400 * S)[:19] + "Z",
            "strike_type": "greater_or_equal", "floor_strike": target,
            "updated_time": us_to_iso(c.open_us + 500_000), "result": "", "expiration_value": "",
            "title": "BTC price up in next 15 mins? (SYNTHETIC)",
        }
        if st == "active":
            mid = c.mid_cents(t)
            rng = random.Random(f"sz|{c.ticker}|{t // S}")
            m.update({"yes_bid_dollars": f"{(mid - 1) / 100:.4f}", "yes_ask_dollars": f"{(mid + 1) / 100:.4f}",
                      "no_bid_dollars": f"{(99 - mid) / 100:.4f}", "no_ask_dollars": f"{(101 - mid) / 100:.4f}",
                      "yes_bid_size_fp": f"{rng.randint(50, 5000)}.00",
                      "yes_ask_size_fp": f"{rng.randint(50, 5000)}.00",
                      "last_price_dollars": f"{mid / 100:.4f}"})
        else:
            m.update({"yes_bid_dollars": "0.0000", "yes_ask_dollars": "1.0000", "no_bid_dollars": "0.0000",
                      "no_ask_dollars": "1.0000", "yes_bid_size_fp": "0.00", "yes_ask_size_fp": "0.00"})
        if st == "finalized":
            m.update({"result": c.result, "settlement_value_dollars": "1.0000" if c.result == "yes" else "0.0000",
                      "expiration_value": f"{c.expiration_value:.2f}", "settlement_ts": c.settlement_ts_utc,
                      "updated_time": c.settle_visible_utc})
        return m

    def _book(self, c, t, path):
        if self._status(c, t) != "active":
            return {"orderbook_fp": {"yes_dollars": [], "no_dollars": []}}
        mid = c.mid_cents(t)
        rng = random.Random(f"book|{c.ticker}|{t // S}")
        yes = [[f"{(mid - k) / 100:.4f}", f"{rng.randint(20, 3000)}.00"] for k in (3, 2, 1) if mid - k > 0]
        no = [[f"{(100 - mid - k) / 100:.4f}", f"{rng.randint(20, 3000)}.00"] for k in (3, 2, 1) if 100 - mid - k > 0]
        if self._outage(t, path, "empty_yes"):
            yes = []
        return {"orderbook_fp": {"no_dollars": no, "yes_dollars": yes}}  # ascending, as Kalshi returns


class RecordingClient(KalshiPublicClient):
    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        self.records = []

    def get(self, path, params=None):
        r = super().get(path, params)
        self.records.append(response_to_record(r))
        return r


# ---------------------------------------------------------------------------- scenarios
def scenarios():
    A = SimContract("2026-12-01T22:00:00Z", 60267.12, result="yes", settle_visible_utc="2026-12-01T22:00:06Z",
                    settlement_ts_utc="2026-12-01T22:00:05.900000Z", expiration_value=60315.38)
    B = SimContract("2026-12-01T22:15:00Z", 60315.38, target_visible_utc="2026-12-01T22:00:03Z")
    C = SimContract("2026-12-01T22:30:00Z", 60301.10)
    D = SimContract("2026-12-01T22:45:00Z", 60402.55, result="no", settle_visible_utc="2026-12-01T22:52:00Z",
                    settlement_ts_utc="2026-12-01T22:45:06.000000Z", expiration_value=60380.01)
    E = SimContract("2026-12-01T23:00:00Z", 60380.01)
    return {
        # A -> B rollover at 22:00:00; B's target published 3 s after open; A settles on time.
        "rollover": dict(contracts=[A, B], start="2026-12-01T21:59:50Z", seconds=40, poll=2.0, outages=[]),
        # 30 s network outage, one HTTP 500 on the orderbook, a one-sided book, a 429.
        "stale_missing": dict(contracts=[C], start="2026-12-01T22:20:00Z", seconds=120, poll=2.0, outages=[
            Outage("2026-12-01T22:20:20Z", "2026-12-01T22:20:50Z", "network"),
            Outage("2026-12-01T22:21:10Z", "2026-12-01T22:21:11Z", "http500", r"/orderbook$"),
            Outage("2026-12-01T22:21:30Z", "2026-12-01T22:21:35Z", "empty_yes", r"/orderbook$"),
            Outage("2026-12-01T22:21:50Z", "2026-12-01T22:21:51Z", "http429", r"^/markets$"),
        ]),
        # D closes 22:45, Kalshi stamps settlement 22:45:06 but the API only shows it at 22:52:00.
        "late_settlement": dict(contracts=[D, E], start="2026-12-01T22:44:50Z", seconds=460, poll=5.0, outages=[]),
    }


def build(name, cfg=None):
    sc = scenarios()[name]
    cfg = cfg or config.Config(poll_interval_s=sc["poll"])
    clock = SimClock(iso_to_us(sc["start"]))
    ex = SimExchange(sc["contracts"], clock, sc["outages"])
    client = RecordingClient(clock=clock, transport=ex.transport)
    conn = connect(":memory:")
    col = Collector(conn, client, cfg=cfg, mode="sim", clock=clock, sleeper=clock.sleep, log=lambda *_: None,
                    note=f"SYNTHETIC scenario {name}")
    col.run(duration_s=sc["seconds"])
    return client.records, conn, cfg


def write_fixtures(out_dir):
    import os
    paths = []
    for name in scenarios():
        records, _, _ = build(name)
        p = os.path.join(out_dir, f"{name}.jsonl")
        with open(p, "w", encoding="utf-8", newline="\n") as f:
            for r in records:
                f.write(json.dumps(r, sort_keys=True, separators=(",", ":")) + "\n")
        paths.append(p)
    return paths
