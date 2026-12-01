import json
import os
import unittest

from jkl.collector import read_capture
from jkl.replay import replay, summarize
from jkl.sim import build, scenarios
from tests.helpers import FIX, load

# Pinned so the same digests must come out on Windows, macOS and Linux.
EXPECTED_DIGESTS = {
    "rollover": "5f6f046f7d6537fbd9e51a8b1d89742f47ad8b76c23572b009c615a0eb433ffa",
    "stale_missing": "70b5f0f9dc5b9f84e28824d7b7bd871ff8ecc7deaf9d16e0a827a1457118f8f3",
    "late_settlement": "ac88f6ddb2e065cc78f4151eb67cf6adba1415d833d6b48fe25d07edea6cf82a",
}

QCOLS = ("ticker, source, recv_us, latency_ms, http_date_us, exch_updated_us, status, yes_bid, yes_bid_size, "
         "yes_ask, yes_ask_size, no_bid, no_bid_size, no_ask, no_ask_size, levels_json")


class DeterminismTests(unittest.TestCase):
    def test_fixtures_regenerate_identically(self):
        for name in scenarios():
            records, c, _ = build(name)
            c.close()
            self.assertEqual(records, read_capture(os.path.join(FIX, f"{name}.jsonl")), name)

    def test_replay_digest_is_stable(self):
        for name in scenarios():
            d1 = summarize(c1 := load(name), list(replay(c1)))[0]["digest_sha256"]
            d2 = summarize(c2 := load(name), list(replay(c2)))[0]["digest_sha256"]
            self.assertEqual(d1, d2, name)
            self.assertEqual(d1, EXPECTED_DIGESTS[name], name)

    def test_ingest_equals_direct_run(self):
        """Rows from replaying a capture == rows written while the collector ran against the simulator."""
        for name in scenarios():
            _, live_conn, _ = build(name)
            self.addCleanup(live_conn.close)
            ing = load(name)
            for table, cols in [("quotes", QCOLS), ("settlements", "*"), ("targets", "*"), ("contracts", "*"),
                                ("quality_events", "detected_us, kind, ticker, start_us, end_us, detail_json")]:
                q = f"SELECT {cols} FROM {table} ORDER BY 1, 2, 3"
                self.assertEqual([tuple(r) for r in live_conn.execute(q)], [tuple(r) for r in ing.execute(q)],
                                 f"{name}:{table}")


def tearDownModule():
    from tests.helpers import close_all
    close_all()


if __name__ == "__main__":
    unittest.main()
