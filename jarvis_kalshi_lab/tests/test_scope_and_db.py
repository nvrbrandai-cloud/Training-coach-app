import os
import re
import sqlite3
import unittest

from jkl.db import connect
from jkl.kalshi_client import KalshiPublicClient, ScopeError, check_scope

PKG = os.path.join(os.path.dirname(__file__), "..", "jkl")


class ScopeTests(unittest.TestCase):
    def test_allowlist(self):
        check_scope("/markets", {"series_ticker": "KXBTC15M", "status": "open", "limit": 10})
        check_scope("/markets/KXBTC15M-26DEC011715-15/orderbook", {"depth": 10})
        check_scope("/markets/KXBTC15M-26DEC011715-15", {})
        for path, params in [
            ("/markets", {"status": "open"}),                           # unfiltered
            ("/markets", {"series_ticker": "KXETH15M"}),                # other series
            ("/markets/KXETH15M-26DEC011715-15/orderbook", {}),         # other series
            ("/portfolio/balance", {}), ("/portfolio/orders", {}),      # authenticated areas
            ("/markets/KXBTC15M-26DEC011715-15/orderbook", {"x": 1}),   # unknown param
            ("/events/KXBTC15M-26DEC011715", {}),
        ]:
            with self.assertRaises(ScopeError, msg=path):
                check_scope(path, params)

    def test_client_sends_bare_get(self):
        seen = {}

        def transport(url, headers, timeout):
            seen.update(url=url, headers=headers)
            return 200, {"date": "Tue, 01 Dec 2026 22:00:00 GMT"}, b"{}"

        r = KalshiPublicClient(transport=transport, clock=lambda: 1).get("/exchange/status")
        self.assertTrue(r.ok)
        self.assertEqual(set(seen["headers"]), {"Accept", "User-Agent"})
        self.assertTrue(seen["url"].startswith("https://api.elections.kalshi.com/trade-api/v2/"))

    def test_network_failure_is_reported_not_raised(self):
        def transport(url, headers, timeout):
            raise TimeoutError("boom")
        r = KalshiPublicClient(transport=transport, clock=lambda: 5).get("/exchange/status")
        self.assertFalse(r.ok)
        self.assertIn("TimeoutError", r.error)

    def test_source_has_no_write_or_auth_paths(self):
        for fn in os.listdir(PKG):
            if fn.endswith(".py"):
                with open(os.path.join(PKG, fn), encoding="utf-8") as f:
                    src = f.read()
                self.assertIsNone(re.search(r"method\s*=\s*[\"'](POST|PUT|DELETE|PATCH)", src), fn)
                self.assertNotIn("KALSHI-ACCESS", src.upper(), fn)
                self.assertNotIn("AUTHORIZATION", src.upper(), fn)
                self.assertNotIn("PRIVATE_KEY", src.upper(), fn)
                self.assertNotIn("/portfolio", src, fn)


class AppendOnlyTests(unittest.TestCase):
    def setUp(self):
        from tests.helpers import load
        self.conn = load("rollover")

    def test_update_delete_refused(self):
        for sql in ["UPDATE quotes SET yes_bid = 0.5", "DELETE FROM quotes", "UPDATE settlements SET result='no'",
                    "DELETE FROM raw_responses", "UPDATE targets SET floor_strike = 1"]:
            with self.assertRaises(sqlite3.IntegrityError, msg=sql):
                self.conn.execute(sql)

    def test_backfill_refused(self):
        r = self.conn.execute("SELECT * FROM quotes WHERE source='orderbook' ORDER BY recv_us DESC LIMIT 1").fetchone()
        with self.assertRaises(sqlite3.IntegrityError):
            self.conn.execute("INSERT INTO quotes(ticker, source, recv_us, raw_id, latency_ms, yes_bid) "
                              "VALUES (?, 'orderbook', ?, ?, 1.0, 0.5)", (r["ticker"], r["recv_us"] - 1, r["raw_id"]))

    def test_spot_proxy_cannot_be_official(self):
        c = connect(":memory:")
        self.addCleanup(c.close)
        c.execute("INSERT INTO runs(mode, started_us, code_version, config_json) VALUES ('sim', 1, 'x', '{}')")
        c.execute("INSERT INTO raw_responses(run_id, host, method, path, params_json, sent_us, recv_us, latency_ms, "
                  "headers_json) VALUES (1, 'api.exchange.coinbase.com', 'GET', '/products/BTC-USD/ticker', '{}', 1, 2, 1, '{}')")
        ins = ("INSERT INTO spot_proxy(source, is_official, price, source_ts_us, recv_us, source_age_ms, raw_id) "
               "VALUES ('coinbase_exchange:BTC-USD:ticker', ?, ?, ?, ?, 0, 1)")
        c.execute(ins, (0, 60000, 10, 20))
        self.assertIn("PROXY", c.execute("SELECT label FROM spot_proxy").fetchone()[0])
        for bad in [(1, 60000, 30, 40),       # marked official
                    (0, 0, 30, 40),           # non-positive price
                    (0, 60000, 30, 19),       # received before the latest stored one (backfill)
                    (0, 60000, 9, 40)]:       # source time older than the latest stored one
            with self.assertRaises(sqlite3.IntegrityError, msg=bad):
                c.execute(ins, bad)
        with self.assertRaises(sqlite3.IntegrityError):
            c.execute("UPDATE spot_proxy SET price = 1")
        with self.assertRaises(sqlite3.IntegrityError):   # only the two allowed hosts can appear in raw evidence
            c.execute("INSERT INTO raw_responses(run_id, host, method, path, params_json, sent_us, recv_us, "
                      "latency_ms, headers_json) VALUES (1, 'example.com', 'GET', '/', '{}', 1, 2, 1, '{}')")

    def test_only_kxbtc15m_contracts(self):
        with self.assertRaises(sqlite3.IntegrityError):
            self.conn.execute("INSERT INTO contracts(ticker, series_ticker, first_seen_us, first_seen_raw_id) "
                              "VALUES ('KXETH15M-X-1', 'KXBTC15M', 1, 1)")


def tearDownModule():
    from tests.helpers import close_all
    close_all()


if __name__ == "__main__":
    unittest.main()
