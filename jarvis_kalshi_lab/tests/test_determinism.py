import json
import os
import unittest

from jkl.collector import read_capture
from jkl.replay import replay, summarize
from jkl.sim import build, scenarios
from tests.helpers import FIX, load

# Pinned so the same digests must come out on Windows, macOS and Linux.
EXPECTED_DIGESTS = {
    "rollover": "cde574388689367f0ae5c76214ddb17f7240f4cfcc9c0b834466b4bb0f9fb591",
    "stale_missing": "ae8c2eddba75466fb2746243bb83f3dff6342562df24511a22c980659fab6c1f",
    "proxy_check": "52227ce991959a17e8b2233171eb1ea3372e2f7f5c859138c038a80581504eca",
    "late_settlement": "1ae040a176a61ac6dd06db586bb23c1793eb456992ef7aa6d17607bda747bffb",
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
