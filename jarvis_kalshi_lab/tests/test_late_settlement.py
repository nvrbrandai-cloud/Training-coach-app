"""D closes 22:45. Kalshi's settlement_ts says 22:45:06 but the API returns the result only from 22:52:00."""
import json
import unittest

from jkl.collector import Collector
from jkl.kalshi_client import Response
from jkl.replay import replay
from tests.helpers import at, load, us

D, E = "KXBTC15M-26DEC011745-45", "KXBTC15M-26DEC011800-00"


class LateSettlementTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.conn = load("late_settlement")

    def test_settlement_recorded_at_first_observation(self):
        s = self.conn.execute("SELECT * FROM settlements WHERE ticker=?", (D,)).fetchone()
        self.assertEqual(s["result"], "no")
        self.assertEqual(s["first_observed_us"], us("2026-12-01T22:52:00.120Z"))
        self.assertEqual(s["settlement_ts_us"], us("2026-12-01T22:45:06Z"))  # kept, but not used for visibility

    def test_result_never_visible_early(self):
        seen = []
        for v in replay(self.conn, step_s=1.0):
            for s in v.new_settlements:
                seen.append((v.t_us, dict(s)))
        self.assertEqual(len(seen), 1)
        t, s = seen[0]
        self.assertEqual(s["ticker"], D)
        self.assertGreaterEqual(t, us("2026-12-01T22:52:00.120Z"))
        self.assertEqual(at(self.conn, "2026-12-01T22:52:00.119Z", "2026-12-01T22:44:00Z").new_settlements, ())

    def test_overdue_then_late_flags(self):
        ev = {r["kind"]: dict(r) for r in self.conn.execute("SELECT * FROM quality_events")}
        self.assertEqual(ev["settlement_overdue"]["ticker"], D)
        self.assertLessEqual(ev["settlement_overdue"]["detected_us"], us("2026-12-01T22:47:05Z"))
        late = json.loads(ev["settlement_late"]["detail_json"])
        self.assertEqual(late["lag_s"], 420.12)

    def test_polling_stops_after_settlement(self):
        rows = self.conn.execute("SELECT recv_us FROM raw_responses WHERE path=? ORDER BY recv_us",
                                 (f"/markets/{D}",)).fetchall()
        self.assertGreater(len(rows), 50)
        self.assertEqual(rows[-1][0], us("2026-12-01T22:52:00.120Z"))

    def test_replay_after_cutoff_moves_to_next_contract(self):
        v = at(self.conn, "2026-12-01T22:46:00Z")
        self.assertEqual(v.ticker, E)

    def test_conflicting_later_settlement_is_logged_not_applied(self):
        conn = load("late_settlement")   # private copy: this test writes to the DB
        col = Collector(conn, client=None, mode="fixture", clock=lambda: us("2026-12-01T23:00:00Z"))
        body = {"market": {"ticker": D, "event_ticker": D.rsplit("-", 1)[0], "status": "finalized",
                           "open_time": "2026-12-01T22:30:00Z", "close_time": "2026-12-01T22:45:00Z",
                           "floor_strike": 60402.55, "result": "yes", "settlement_value_dollars": "1.0000"}}
        col.handle(Response(f"/markets/{D}", {}, 200, json.dumps(body), us("2026-12-01T23:00:00Z"),
                            us("2026-12-01T23:00:00.050Z")))
        self.assertEqual(conn.execute("SELECT result FROM settlements WHERE ticker=?", (D,)).fetchone()[0], "no")
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM quality_events WHERE kind='settlement_changed'")
                         .fetchone()[0], 1)


def tearDownModule():
    from tests.helpers import close_all
    close_all()


if __name__ == "__main__":
    unittest.main()
