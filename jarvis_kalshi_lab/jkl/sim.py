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
from .kalshi_client import CoinbaseTickerClient, KalshiPublicClient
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
    # 'network' | 'http500' | 'empty_yes' | 'http429' |
    # proxy faults: 'proxy_stale' | 'proxy_future' | 'proxy_backwards' | 'proxy_bad'
    kind: str
    path_regex: str = ".*"

    def active(self, t_us, path):
        return iso_to_us(self.start_utc) <= t_us < iso_to_us(self.end_utc) and re.search(self.path_regex, path)


class SimProxy:
    """Deterministic BTC-USD last-trade path in integer cents (no floats -> identical on every OS).
    `anchors`: (start_utc, end_utc, center_usd) windows where the price sits at center +/- $0.50."""

    def __init__(self, start_usd=60000.00, anchors=()):
        self.start_cents = int(round(start_usd * 100))
        self.anchors = [(iso_to_us(a), iso_to_us(b), int(round(c * 100))) for a, b, c in anchors]

    def price_cents(self, t_us):
        sec = t_us // S
        for a, b, c in self.anchors:
            if a <= t_us < b:
                return c + random.Random(f"anchor|{sec}").randrange(-50, 51)
        # 30-second drift level plus per-second noise, all integer cents
        return (self.start_cents + random.Random(f"btc|{sec // 30}").randrange(-3000, 3001)
                + random.Random(f"btcs|{sec}").randrange(-200, 201))

    def trade_lag_us(self, t_us):
        return random.Random(f"lag|{t_us // S}").randrange(100_000, 900_000)


class SimExchange:
    def __init__(self, contracts, clock, outages=(), latency_ms=40, proxy=None, fee=("quadratic", 1)):
        self.contracts = {c.ticker: c for c in contracts}
        self.clock, self.outages, self.latency_us = clock, list(outages), latency_ms * 1000
        self.proxy = proxy or SimProxy()
        self.fee = fee

    def _outage(self, t, path, kind):
        return any(o.kind == kind and o.active(t, path) for o in self.outages)

    def transport(self, url, headers, timeout_s):
        assert set(headers) == {"Accept", "User-Agent"}
        u = urllib.parse.urlsplit(url)
        is_proxy = u.netloc == config.COINBASE_HOST
        path = u.path if is_proxy else u.path.split("/trade-api/v2", 1)[1]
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
        if is_proxy:
            if path != "/products/BTC-USD/ticker":
                return 404, hdr, b'{"message":"NotFound"}'
            return 200, dict(hdr, **{"cache-control": "public, max-age=1, must-revalidate", "age": "0"}), \
                self._ticker(t, path)
        if path == "/series/KXBTC15M":
            body = {"series": {"ticker": "KXBTC15M", "title": "BTC 15 min (SYNTHETIC)", "fee_type": self.fee[0],
                               "fee_multiplier": self.fee[1], "frequency": "fifteen_min"}}
        elif path == "/series/fee_changes":
            body = {"series_fee_change_arr": []}
        elif path == "/events/fee_changes":
            body = {"cursor": "", "event_fee_changes": []}
        elif path == "/markets":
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

    def _ticker(self, t, path):
        cents = self.proxy.price_cents(t)
        src = t - self.proxy.trade_lag_us(t)
        if self._outage(t, path, "proxy_stale"):
            src = t - 20 * S                      # feed frozen: last trade 20 s old
        elif self._outage(t, path, "proxy_future"):
            src = t + 10 * S                      # source clock ahead of ours
        elif self._outage(t, path, "proxy_backwards"):
            src = t - 2_900_000                   # fresh enough, but older than the previous tick
        if self._outage(t, path, "proxy_bad"):
            return b'{"message":"simulated partial payload","time":"' + us_to_iso(src).encode() + b'"}'
        body = {"ask": f"{(cents + 1) / 100:.2f}", "bid": f"{cents / 100:.2f}", "price": f"{cents / 100:.2f}",
                "size": "0.01000000", "time": us_to_iso(src), "trade_id": t // 1000, "volume": "1000.00000000"}
        return json.dumps(body, separators=(",", ":"), sort_keys=True).encode()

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


class _Recorder:
    def __init__(self, *a, records=None, session=None, **kw):
        super().__init__(*a, **kw)
        self.records = records if records is not None else []
        self.session = session

    def get(self, path, params=None):
        r = super().get(path, params)
        rec = response_to_record(r)
        if self.session is not None:
            rec["session"] = self.session[0]
        self.records.append(rec)
        return r


class RecordingClient(_Recorder, KalshiPublicClient):
    pass


class RecordingProxyClient(_Recorder, CoinbaseTickerClient):
    pass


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
        # Also proxy faults: frozen feed (stale), source clock ahead, a backwards tick, a malformed payload.
        "stale_missing": dict(contracts=[C], start="2026-12-01T22:20:00Z", seconds=120, poll=2.0, outages=[
            Outage("2026-12-01T22:20:20Z", "2026-12-01T22:20:50Z", "network"),
            Outage("2026-12-01T22:21:10Z", "2026-12-01T22:21:11Z", "http500", r"/orderbook$"),
            Outage("2026-12-01T22:21:30Z", "2026-12-01T22:21:35Z", "empty_yes", r"/orderbook$"),
            Outage("2026-12-01T22:21:50Z", "2026-12-01T22:21:51Z", "http429", r"^/markets$"),
            Outage("2026-12-01T22:21:20Z", "2026-12-01T22:21:27Z", "proxy_stale", r"^/products/"),
            Outage("2026-12-01T22:21:40Z", "2026-12-01T22:21:41Z", "proxy_future", r"^/products/"),
            Outage("2026-12-01T22:21:44Z", "2026-12-01T22:21:45Z", "proxy_backwards", r"^/products/"),
            Outage("2026-12-01T22:21:56Z", "2026-12-01T22:21:57Z", "proxy_bad", r"^/products/"),
        ]),
        # D closes 22:45, Kalshi stamps settlement 22:45:06 but the API only shows it at 22:52:00.
        "late_settlement": dict(contracts=[D, E], start="2026-12-01T22:44:50Z", seconds=460, poll=5.0, outages=[]),
        # Proxy vs OFFICIAL outcome. Four short collector sessions around four cutoffs:
        #   P1 official yes, $3 above target; proxy sits $5 below official -> proxy says no -> DISAGREE ($0-10)
        #   P2 official yes, $27 above;        proxy $5 below official      -> agree          ($25-50)
        #   P3 official no,  $8 below;         proxy $2 above official      -> agree          ($0-10)
        #   P4 official no, $172 below; proxy feed down for 40 s of the window -> insufficient_proxy (excluded)
        "proxy_check": dict(
            contracts=[_pc("23:00", 60000.00, "yes", 60003.00), _pc("23:15", 60003.00, "yes", 60030.00),
                       _pc("23:30", 60030.00, "no", 60022.00), _pc("23:45", 60022.00, "no", 59850.00)],
            sessions=[("2026-12-01T22:58:40Z", 100), ("2026-12-01T23:13:40Z", 100),
                      ("2026-12-01T23:28:40Z", 100), ("2026-12-01T23:43:40Z", 100)],
            poll=2.0, proxy_start=60000.00,
            proxy_anchors=[("2026-12-01T22:58:30Z", "2026-12-01T23:00:10Z", 59998.00),
                           ("2026-12-01T23:13:30Z", "2026-12-01T23:15:10Z", 60025.00),
                           ("2026-12-01T23:28:30Z", "2026-12-01T23:30:10Z", 60024.00),
                           ("2026-12-01T23:43:30Z", "2026-12-01T23:45:10Z", 59845.00)],
            outages=[Outage("2026-12-01T23:44:15Z", "2026-12-01T23:44:55Z", "network", r"^/products/")]),
    }


def _pc(hhmm, target, result, official):
    close = f"2026-12-01T{hhmm}:00Z"
    settle = us_to_iso(iso_to_us(close) + 6 * S)
    return SimContract(close, target, result=result, settle_visible_utc=settle,
                       settlement_ts_utc=us_to_iso(iso_to_us(close) + 5_900_000), expiration_value=official)


def build(name, cfg=None):
    """Run the real Collector against the simulator. Multi-session scenarios restart the collector
    (new run, state reloaded from the DB) exactly as a stop/start would on a real machine."""
    sc = scenarios()[name]
    cfg = cfg or config.Config(poll_interval_s=sc["poll"])
    sessions = sc.get("sessions") or [(sc["start"], sc["seconds"])]
    clock = SimClock(iso_to_us(sessions[0][0]))
    ex = SimExchange(sc["contracts"], clock, sc["outages"],
                     proxy=SimProxy(sc.get("proxy_start", 60000.00), sc.get("proxy_anchors", ())))
    records, tag = [], [None]
    multi = len(sessions) > 1
    client = RecordingClient(clock=clock, transport=ex.transport, records=records, session=tag if multi else None)
    proxy = RecordingProxyClient(clock=clock, transport=ex.transport, records=records, session=tag if multi else None)
    conn = connect(":memory:")
    for i, (start, seconds) in enumerate(sessions, 1):
        tag[0] = i
        clock.t = max(clock.t, iso_to_us(start))
        col = Collector(conn, client, cfg=cfg, mode="sim", clock=clock, sleeper=clock.sleep, log=lambda *_: None,
                        note=f"SYNTHETIC scenario {name}" + (f" session {i}" if multi else ""), proxy_client=proxy)
        col.run(duration_s=seconds)
    return records, conn, cfg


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
