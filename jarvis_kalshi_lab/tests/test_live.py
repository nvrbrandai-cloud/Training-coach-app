"""Hits the real Kalshi public API. Skipped unless JKL_LIVE=1 is set."""
import os
import unittest

from jkl.collector import Collector
from jkl.db import connect
from jkl.kalshi_client import CoinbaseTickerClient, KalshiPublicClient


@unittest.skipUnless(os.environ.get("JKL_LIVE") == "1", "set JKL_LIVE=1 to run the live smoke test")
class LiveSmokeTest(unittest.TestCase):
    def test_three_cycles(self):
        conn = connect(":memory:")
        col = Collector(conn, KalshiPublicClient(), log=lambda *_: None, mode="live", note="live smoke test",
                        proxy_client=CoinbaseTickerClient())
        col.run(max_cycles=3)
        ok = conn.execute("SELECT COUNT(*) FROM raw_responses WHERE http_status=200").fetchone()[0]
        bad = [dict(r) for r in conn.execute(
            "SELECT path, http_status, error, headers_json FROM raw_responses WHERE http_status IS NOT 200")]
        self.assertGreaterEqual(ok, 3, f"non-200 responses: {bad}")
        c = conn.execute("SELECT * FROM contracts").fetchall()
        self.assertGreaterEqual(len(c), 1, "no open KXBTC15M contract seen")
        q = conn.execute("SELECT * FROM quotes WHERE source='orderbook' ORDER BY recv_us DESC LIMIT 1").fetchone()
        self.assertIsNotNone(q)
        for k in ("yes_bid", "yes_ask"):
            if q[k] is not None:
                self.assertTrue(0 < q[k] < 1, k)
        if q["yes_bid"] is not None and q["yes_ask"] is not None:
            self.assertLess(q["yes_bid"], q["yes_ask"])
        # proxy: every response either stored (fresh) or rejected with a reason - never silently dropped
        px_ok = conn.execute("SELECT COUNT(*) FROM raw_responses WHERE host='api.exchange.coinbase.com' "
                             "AND http_status=200").fetchone()[0]
        stored = conn.execute("SELECT COUNT(*) FROM spot_proxy").fetchone()[0]
        rejected = conn.execute("SELECT COUNT(*) FROM quality_events WHERE kind='proxy_rejected'").fetchone()[0]
        self.assertEqual(px_ok, stored + rejected)
        self.assertGreaterEqual(stored, 1, "no fresh proxy observation stored")
        fee = conn.execute("SELECT fee_type, fee_multiplier FROM fee_observations WHERE scope='series'").fetchone()
        self.assertEqual(tuple(fee), ("quadratic", 1.0), "KXBTC15M fee regime changed - re-verify fees")
        print("\nLIVE:", col.status_line())
        print("LIVE quality events:", [r["kind"] for r in conn.execute("SELECT kind FROM quality_events")])


if __name__ == "__main__":
    unittest.main()
