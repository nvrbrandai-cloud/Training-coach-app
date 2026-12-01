import json
import unittest

from jkl import config
from jkl.collector import Collector
from jkl.kalshi_client import KalshiPublicClient
from jkl.sim import SimClock, SimContract, SimExchange
from tests.helpers import load, us


class CollectorRestartTests(unittest.TestCase):
    def test_downtime_between_runs_is_logged_as_gap(self):
        conn = load("rollover")       # last good list poll 22:00:28.040
        clock = SimClock(us("2026-12-01T22:05:00Z"))
        B = SimContract("2026-12-01T22:15:00Z", 60315.38)
        ex = SimExchange([B], clock)
        col = Collector(conn, KalshiPublicClient(clock=clock, transport=ex.transport), clock=clock,
                        sleeper=clock.sleep, log=lambda *_: None, mode="sim")
        col.run(max_cycles=1)
        g = conn.execute("SELECT * FROM quality_events WHERE kind='gap'").fetchall()
        self.assertEqual(len(g), 1)
        self.assertEqual(g[0]["start_us"], us("2026-12-01T22:00:28.040Z"))
        self.assertEqual(g[0]["end_us"], us("2026-12-01T22:05:00.040Z"))

    def test_clock_skew_flag(self):
        conn = load("rollover")
        clock = SimClock(us("2026-12-01T22:01:00Z"))
        B = SimContract("2026-12-01T22:15:00Z", 60315.38)
        ex = SimExchange([B], clock)

        def skewed(url, headers, timeout):
            status, hdr, body = ex.transport(url, headers, timeout)
            return status, dict(hdr, date="Tue, 01 Dec 2026 21:58:00 GMT"), body   # server 3 min behind

        col = Collector(conn, KalshiPublicClient(clock=clock, transport=skewed), clock=clock,
                        sleeper=clock.sleep, log=lambda *_: None, mode="sim")
        col.run(max_cycles=2)
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM quality_events WHERE kind='clock_skew'").fetchone()[0], 1)

    def test_cdn_cached_quote_is_aged_by_its_headers(self):
        """Live finding: /markets is served with cache-control max-age=15. A cache hit's content is older
        than its receipt time; staleness must use the content time, visibility the receipt time."""
        conn = load("rollover")
        clock = SimClock(us("2026-12-01T22:01:00Z"))
        ex = SimExchange([SimContract("2026-12-01T22:15:00Z", 60315.38)], clock)

        def cached(url, headers, timeout):
            status, hdr, body = ex.transport(url, headers, timeout)
            return status, dict(hdr, date="Tue, 01 Dec 2026 22:00:48 GMT", age="12",
                                **{"x-cache": "Hit from cloudfront"}), body

        col = Collector(conn, KalshiPublicClient(clock=clock, transport=cached), clock=clock,
                        sleeper=clock.sleep, log=lambda *_: None, mode="sim")
        col.run(max_cycles=1)
        q = conn.execute("SELECT * FROM quotes WHERE source='orderbook' ORDER BY recv_us DESC LIMIT 1").fetchone()
        self.assertEqual(q["recv_us"], us("2026-12-01T22:01:00.080Z"))
        self.assertEqual(q["content_us"], us("2026-12-01T22:00:48.080Z"))   # recv - Age
        self.assertEqual(q["from_cache"], 1)
        kinds = [r[0] for r in conn.execute("SELECT kind FROM quality_events WHERE run_id=?", (col.run_id,))]
        self.assertIn("cached_response", kinds)
        self.assertNotIn("clock_skew", kinds)
        from tests.helpers import at
        v = at(conn, "2026-12-01T22:01:00.080Z")
        self.assertIn("QUOTE_STALE", v.flags)                     # 12 s old content

    def test_list_poll_uses_fresh_cache_key_and_skips_closed_books(self):
        conn = load("rollover")
        clock = SimClock(us("2026-12-01T22:14:59Z"))
        ex = SimExchange([SimContract("2026-12-01T22:15:00Z", 60315.38)], clock)
        client = KalshiPublicClient(clock=clock, transport=ex.transport)
        col = Collector(conn, client, clock=clock, sleeper=clock.sleep, log=lambda *_: None, mode="sim")
        col.run(max_cycles=1)
        p = json.loads(conn.execute("SELECT params_json FROM raw_responses WHERE path='/markets' "
                                    "ORDER BY raw_id DESC LIMIT 1").fetchone()[0])
        self.assertEqual(p["min_close_ts"], us("2026-12-01T22:14:59Z") // 1_000_000)
        col.open_tickers = {"KXBTC15M-26DEC011715-15"}   # pretend a stale list still showed it
        clock.t = us("2026-12-01T22:15:01Z")
        n0 = conn.execute("SELECT COUNT(*) FROM raw_responses WHERE path LIKE '%/orderbook'").fetchone()[0]
        lists0 = conn.execute("SELECT COUNT(*) FROM raw_responses WHERE path='/markets'").fetchone()[0]
        col.cycle()
        n1 = conn.execute("SELECT COUNT(*) FROM raw_responses WHERE path LIKE '%/orderbook'").fetchone()[0]
        self.assertEqual(n0, n1)
        # only 2 s since the last list poll (< list_interval_s), but a cutoff passed: list is re-polled now
        lists1 = conn.execute("SELECT COUNT(*) FROM raw_responses WHERE path='/markets'").fetchone()[0]
        self.assertEqual(lists1, lists0 + 1)

    def test_list_429_backs_off_list_only(self):
        conn = load("rollover")
        clock = SimClock(us("2026-12-01T22:01:00Z"))
        ex = SimExchange([SimContract("2026-12-01T22:15:00Z", 60315.38)], clock)

        def limited(url, headers, timeout):
            status, hdr, body = ex.transport(url, headers, timeout)
            if "/markets?" in url:
                return 429, dict(hdr, **{"retry-after": "7"}), b'{"error":{"code":"too_many_requests"}}'
            return status, hdr, body

        cfg = config.Config(list_interval_s=2.0)          # list due every cycle unless backing off
        col = Collector(conn, KalshiPublicClient(clock=clock, transport=limited), cfg=cfg, clock=clock,
                        sleeper=clock.sleep, log=lambda *_: None, mode="sim")
        col.open_tickers = {"KXBTC15M-26DEC011715-15"}
        col.run(max_cycles=5)     # cycles at :00 :02 :04 :06 :08
        rows = conn.execute("SELECT recv_us, path FROM raw_responses WHERE run_id=? ORDER BY recv_us",
                            (col.run_id,)).fetchall()
        lists = [r[0] for r in rows if r[1] == "/markets"]
        books = [r[0] for r in rows if r[1].endswith("/orderbook")]
        self.assertEqual(len(books), 5)                                  # every cycle, despite list 429s
        self.assertEqual(len(lists), 2)                                  # :00 (429, wait 7 s), then :08
        self.assertGreaterEqual(lists[1] - lists[0], 7_000_000)

    def test_status_line_runs(self):
        conn = load("rollover")
        col = Collector(conn, None, clock=lambda: us("2026-12-01T22:00:10Z"), mode="fixture")
        col.open_tickers = {"KXBTC15M-26DEC011715-15"}
        line = col.status_line()
        self.assertIn("target=60315.38", line)
        self.assertIn("left=890s", line)


def tearDownModule():
    from tests.helpers import close_all
    close_all()


if __name__ == "__main__":
    unittest.main()
