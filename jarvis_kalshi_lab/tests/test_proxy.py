"""Coinbase BTC-USD ticker as a labeled SPOT PROXY: freshness rules, separation from Kalshi data,
and the proxy-vs-official-outcome check. Kalshi remains the only settlement source."""
import json
import unittest

from jkl import config
from jkl.collector import Collector
from jkl.kalshi_client import CoinbaseTickerClient, KalshiPublicClient, ScopeError, check_scope
from jkl.proxycheck import proxy_check
from jkl.report import run_report
from jkl.sim import SimClock, SimContract, SimExchange
from tests.helpers import at, load, us


class ProxyScopeTests(unittest.TestCase):
    def test_coinbase_allowlist(self):
        check_scope("/products/BTC-USD/ticker", {}, config.COINBASE_HOST)
        for path, params in [("/products/ETH-USD/ticker", {}), ("/products/BTC-USD/book", {}),
                             ("/orders", {}), ("/accounts", {}), ("/products/BTC-USD/ticker", {"x": 1}),
                             ("/markets", {"series_ticker": "KXBTC15M"})]:
            with self.assertRaises(ScopeError, msg=path):
                check_scope(path, params, config.COINBASE_HOST)
        with self.assertRaises(ScopeError):
            check_scope("/products/BTC-USD/ticker", {}, config.KALSHI_HOST)
        with self.assertRaises(ScopeError):
            check_scope("/products/BTC-USD/ticker", {}, "api.coinbase.com")

    def test_fee_endpoints_scoped_to_kxbtc15m(self):
        check_scope("/series/fee_changes", {"series_ticker": "KXBTC15M", "show_historical": "true"})
        check_scope("/events/fee_changes", {"event_ticker": "KXBTC15M-26DEC011845"})
        for params in [{"series_ticker": "KXETH15M"}, {}]:
            with self.assertRaises(ScopeError):
                check_scope("/series/fee_changes", params)
        with self.assertRaises(ScopeError):
            check_scope("/events/fee_changes", {"event_ticker": "KXETH15M-26DEC011845"})

    def test_coinbase_client_sends_bare_get(self):
        seen = {}

        def transport(url, headers, timeout):
            seen.update(url=url, headers=headers)
            return 200, {}, b"{}"
        r = CoinbaseTickerClient(transport=transport, clock=lambda: 1).ticker()
        self.assertEqual(seen["url"], "https://api.exchange.coinbase.com/products/BTC-USD/ticker")
        self.assertEqual(set(seen["headers"]), {"Accept", "User-Agent"})
        self.assertEqual(r.host, config.COINBASE_HOST)


class ProxyFreshnessTests(unittest.TestCase):
    """stale_missing fixture: 22:21:20-27 feed frozen (last trade 20 s old), 22:21:40 source clock +10 s,
    22:21:44 a tick older than the previous one, 22:21:56 a payload without a price."""

    @classmethod
    def setUpClass(cls):
        cls.conn = load("stale_missing")

    def rejections(self):
        return [json.loads(r[0])["reason"] for r in
                self.conn.execute("SELECT detail_json FROM quality_events WHERE kind='proxy_rejected' ORDER BY qe_id")]

    def test_rejections_by_reason(self):
        self.assertEqual(self.rejections(), ["stale"] * 4 + ["source_time_in_future", "out_of_order", "bad_payload"])

    def test_only_fresh_observations_stored(self):
        n, lo, hi = self.conn.execute("SELECT COUNT(*), MIN(source_age_ms), MAX(source_age_ms) FROM spot_proxy").fetchone()
        self.assertEqual(n, 38)
        self.assertGreaterEqual(lo, -config.DEFAULT.proxy_future_tolerance_s * 1000)
        self.assertLessEqual(hi, config.DEFAULT.proxy_stale_s * 1000)
        n = self.conn.execute("SELECT COUNT(*) FROM spot_proxy WHERE recv_us BETWEEN ? AND ?",
                              (us("2026-12-01T22:21:20Z"), us("2026-12-01T22:21:27Z"))).fetchone()[0]
        self.assertEqual(n, 0)

    def test_both_times_recorded_and_labeled(self):
        r = self.conn.execute("SELECT * FROM spot_proxy ORDER BY sp_id LIMIT 1").fetchone()
        self.assertEqual(r["source"], config.PROXY_SOURCE)
        self.assertEqual(r["is_official"], 0)
        self.assertIn("SPOT PROXY", r["label"])
        self.assertLess(r["source_ts_us"], r["recv_us"])
        self.assertAlmostEqual(r["source_age_ms"], (r["recv_us"] - r["source_ts_us"]) / 1000)

    def test_replay_ages_proxy_from_source_time_and_keeps_flags_separate(self):
        v = at(self.conn, "2026-12-01T22:21:19Z")
        self.assertEqual((v.flags, v.proxy_flags), ((), ()))
        v = at(self.conn, "2026-12-01T22:21:22Z")
        self.assertEqual(v.proxy_flags, ())                  # 4.3 s old: within the 5 s decision limit
        v = at(self.conn, "2026-12-01T22:21:26Z")
        self.assertEqual(v.proxy_flags, ("PROXY_STALE",))   # last good tick, aging; nothing newer was accepted
        self.assertEqual(v.flags, ())                       # Kalshi quote itself is fine
        self.assertAlmostEqual(v.proxy_source_age_s, 8.326744)
        self.assertEqual(at(self.conn, "2026-12-01T21:00:00Z").proxy_flags, ("PROXY_MISSING",))

    def test_proxy_gap_logged(self):
        g = [json.loads(r[0])["seconds"] for r in
             self.conn.execute("SELECT detail_json FROM quality_events WHERE kind='proxy_gap' ORDER BY qe_id")]
        self.assertEqual(g, [32.04, 10.0])


class ProxyVsOfficialTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.conn = load("proxy_check")
        cls.r = proxy_check(cls.conn)

    def test_summary(self):
        r = self.r
        self.assertEqual((r["settled_rounds"], r["scored_rounds"], r["disagreements"]), (4, 3, 1))
        self.assertEqual(r["excluded"], {"insufficient_proxy": 1})
        self.assertEqual(r["by_distance_from_target"]["$0-10"], {"rounds": 2, "disagree": 1, "disagree_rate": 0.5})
        self.assertEqual(r["by_distance_from_target"]["$25-50"], {"rounds": 1, "disagree": 0, "disagree_rate": 0.0})

    def test_near_target_disagreement(self):
        p1 = self.r["rounds"][0]
        self.assertEqual((p1["official_result"], p1["proxy_result"], p1["agree"]), ("yes", "no", False))
        self.assertEqual(p1["official_distance"], 3.0)
        self.assertAlmostEqual(p1["basis"], -5.0, delta=0.5)

    def test_kalshi_is_the_only_settlement_source(self):
        rows = self.conn.execute("SELECT s.ticker, s.result, r.host FROM settlements s JOIN raw_responses r "
                                 "USING(raw_id) ORDER BY s.ticker").fetchall()
        self.assertEqual([x["host"] for x in rows], [config.KALSHI_HOST] * 4)
        # the proxy said "no" for P1; the official (and recorded) result stays "yes"
        self.assertEqual(rows[0]["result"], "yes")

    def test_window_uses_source_time_before_cutoff_only(self):
        p1 = self.r["rounds"][0]
        self.assertEqual(p1["proxy_samples"], 30)   # 60 s window / 2 s polling


class FeeRegimeTests(unittest.TestCase):
    def test_recorded_per_series_and_event(self):
        conn = load("rollover")
        rows = [tuple(r) for r in conn.execute(
            "SELECT scope, key, fee_type, fee_multiplier, changes_json FROM fee_observations ORDER BY fo_id")]
        self.assertEqual(rows, [("series", "KXBTC15M", "quadratic", 1.0, None),
                                ("series_fee_changes", "KXBTC15M", None, None, "[]"),
                                ("event_fee_changes", "KXBTC15M-26DEC011700", None, None, "[]"),
                                ("event_fee_changes", "KXBTC15M-26DEC011715", None, None, "[]")])

    def test_unexpected_regime_flagged(self):
        conn = load("rollover")
        clock = SimClock(us("2026-12-01T22:01:00Z"))
        ex = SimExchange([SimContract("2026-12-01T22:15:00Z", 60315.38)], clock, fee=("quadratic", 2))
        col = Collector(conn, KalshiPublicClient(clock=clock, transport=ex.transport), clock=clock,
                        sleeper=clock.sleep, log=lambda *_: None, mode="sim")
        col.run(max_cycles=1)
        kinds = [r[0] for r in conn.execute("SELECT kind FROM quality_events WHERE run_id=?", (col.run_id,))]
        self.assertIn("fee_regime_changed", kinds)
        self.assertIn("fee_regime_unexpected", kinds)


class RunReportTests(unittest.TestCase):
    def test_detection_vs_first_usable_quote(self):
        rep = run_report(load("rollover"))
        self.assertEqual(rep["rollovers"], [{
            "ticker": "KXBTC15M-26DEC011715-15", "open": "2026-12-01T22:00:00.000000Z",
            "ticker_first_detected_s_after_open": 0.04, "target_first_seen_s_after_open": 4.04,
            "first_orderbook_quote_s_after_open": 0.08, "first_usable_quote_s_after_open": 0.08}])

    def test_backoff_isolation_in_fixture_is_not_called_live(self):
        iso = run_report(load("stale_missing"))["backoff_isolation"]
        self.assertFalse(iso["isolation_exercised_live"])          # fixture, not live
        self.assertEqual(iso["events_with_other_endpoints_ok"], 1)  # but isolation did happen in the fixture
        self.assertTrue(iso["backoff_respected"])
        self.assertEqual(iso["events"][0]["endpoint"], "list")


def tearDownModule():
    from tests.helpers import close_all
    close_all()


if __name__ == "__main__":
    unittest.main()
