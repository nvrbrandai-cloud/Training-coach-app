"""Contract C. Network outage 22:20:20-22:20:50, HTTP 500 on the book at 22:21:10,
empty YES side 22:21:30-22:21:35, HTTP 429 on the list at 22:21:50."""
import json
import unittest

from jkl.replay import compute_gaps, replay, summarize
from tests.helpers import at, load, us

C = "KXBTC15M-26DEC011730-30"


class StaleMissingTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.conn = load("stale_missing")

    def kinds(self, kind):
        return [dict(r) for r in self.conn.execute("SELECT * FROM quality_events WHERE kind=? ORDER BY qe_id", (kind,))]

    def test_no_quotes_invented_during_outage(self):
        n = self.conn.execute("SELECT COUNT(*) FROM quotes WHERE recv_us > ? AND recv_us < ?",
                              (us("2026-12-01T22:20:18.040Z"), us("2026-12-01T22:20:50.040Z"))).fetchone()[0]
        self.assertEqual(n, 0)

    def test_quote_goes_stale_and_is_not_refreshed(self):
        v = at(self.conn, "2026-12-01T22:20:28Z")
        self.assertEqual(v.flags, ())                       # 9.96 s old: not yet stale (limit 10 s)
        v = at(self.conn, "2026-12-01T22:20:40Z")
        self.assertEqual(v.flags, ("QUOTE_STALE",))
        self.assertEqual(v.quote.recv_us, us("2026-12-01T22:20:18.040Z"))  # still the last real quote
        self.assertAlmostEqual(v.quote_age_s, 21.96)
        v = at(self.conn, "2026-12-01T22:20:50.080Z")
        self.assertEqual(v.flags, ())

    def test_gap_logged_live_and_recomputed_in_replay(self):
        g = self.kinds("gap")
        self.assertEqual(len(g), 1)
        self.assertEqual((g[0]["start_us"], g[0]["end_us"]),
                         (us("2026-12-01T22:20:18.040Z"), us("2026-12-01T22:20:50.040Z")))
        self.assertEqual(compute_gaps(self.conn), [{"ticker": C, "start": "2026-12-01T22:20:18.040000Z",
                                                    "end": "2026-12-01T22:20:50.080000Z", "seconds": 32.04}])
        # 15 failed cycles: 15 orderbook + 3 list attempts (list cadence 10 s), plus 15 proxy attempts
        ends = [json.loads(e["detail_json"])["endpoint"] for e in self.kinds("poll_error")]
        self.assertEqual((ends.count("book"), ends.count("list"), ends.count("proxy")), (15, 3, 15))

    def test_http_500_produces_no_quote(self):
        e = self.kinds("http_error")
        self.assertEqual(len(e), 1)
        self.assertEqual(json.loads(e[0]["detail_json"])["status"], 500)
        raw = self.conn.execute("SELECT raw_id FROM raw_responses WHERE http_status=500").fetchone()[0]
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM quotes WHERE raw_id=?", (raw,)).fetchone()[0], 0)
        v = at(self.conn, "2026-12-01T22:21:11Z")
        self.assertEqual(v.quote.recv_us, us("2026-12-01T22:21:08.040Z"))

    def test_one_sided_book_is_flagged_not_filled(self):
        v = at(self.conn, "2026-12-01T22:21:31Z")
        self.assertIsNone(v.quote.yes_bid)
        self.assertIsNone(v.quote.yes_bid_size)
        self.assertIsNotNone(v.quote.yes_ask)
        self.assertEqual(v.flags, ("YES_BID_MISSING",))

    def test_rate_limit_backoff_is_per_endpoint(self):
        self.assertEqual(len(self.kinds("rate_limited")), 1)   # the list got a 429 with Retry-After: 3
        books = self.conn.execute("SELECT COUNT(*) FROM quotes WHERE source='orderbook' AND recv_us > ? AND recv_us < ?",
                                  (us("2026-12-01T22:21:50.040Z"), us("2026-12-01T22:21:53.040Z"))).fetchone()[0]
        self.assertEqual(books, 2)                                              # orderbook polling continued

    def test_summary_counts(self):
        s, _ = summarize(self.conn, list(replay(self.conn)))
        self.assertEqual(s["flag_counts"]["QUOTE_STALE"], 22)
        self.assertEqual(s["flag_counts"]["YES_BID_MISSING"], 6)


def tearDownModule():
    from tests.helpers import close_all
    close_all()


if __name__ == "__main__":
    unittest.main()
