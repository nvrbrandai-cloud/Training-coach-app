"""A (21:45-22:00) -> B (22:00-22:15). B's target is published 3 s after open."""
import json
import unittest

from jkl.replay import replay
from tests.helpers import at, load, us

A, B = "KXBTC15M-26DEC011700-00", "KXBTC15M-26DEC011715-15"


class RolloverTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.conn = load("rollover")

    def test_contracts_cutoffs_and_targets_recorded(self):
        rows = {r["ticker"]: r for r in self.conn.execute("SELECT * FROM contracts")}
        self.assertEqual(set(rows), {A, B})
        self.assertEqual(rows[A]["close_time_us"], us("2026-12-01T22:00:00Z"))
        self.assertEqual(rows[B]["close_time_us"], us("2026-12-01T22:15:00Z"))
        t = {r["ticker"]: r for r in self.conn.execute("SELECT * FROM targets")}
        self.assertEqual(t[A]["floor_strike"], 60267.12)
        self.assertEqual(t[B]["floor_strike"], 60315.38)
        self.assertEqual(t[B]["first_seen_us"], us("2026-12-01T22:00:04.040Z"))  # first list after publication

    def test_before_cutoff_uses_old_contract(self):
        v = at(self.conn, "2026-12-01T21:59:59.500Z")
        self.assertEqual(v.ticker, A)
        self.assertAlmostEqual(v.time_left_s, 0.5)
        self.assertEqual(v.quote.recv_us, us("2026-12-01T21:59:58.040Z"))
        self.assertEqual(v.target, 60267.12)

    def test_exact_cutoff_before_new_contract_is_observed(self):
        v = at(self.conn, "2026-12-01T22:00:00Z")
        self.assertIsNone(v.ticker)                 # A is closed, B not yet received
        self.assertIsNone(v.quote)
        self.assertEqual(v.flags, ("NO_CONTRACT",))

    def test_new_contract_never_inherits_old_quote(self):
        v = at(self.conn, "2026-12-01T22:00:00.050Z")   # B listed at .040, first B book at .080
        self.assertEqual(v.ticker, B)
        self.assertIsNone(v.quote)
        self.assertIn("QUOTE_MISSING", v.flags)
        self.assertIn("TARGET_UNKNOWN", v.flags)

    def test_target_unknown_until_first_observed(self):
        v = at(self.conn, "2026-12-01T22:00:04.000Z")
        self.assertIsNotNone(v.quote)
        self.assertEqual(v.flags, ("TARGET_UNKNOWN",))
        v = at(self.conn, "2026-12-01T22:00:04.040Z")
        self.assertEqual(v.target, 60315.38)
        self.assertEqual(v.flags, ())

    def test_no_quotes_stored_for_closed_contract(self):
        n = self.conn.execute("SELECT COUNT(*) FROM quotes WHERE ticker=? AND recv_us >= ?",
                              (A, us("2026-12-01T22:00:00Z"))).fetchone()[0]
        self.assertEqual(n, 0)

    def test_quality_log(self):
        ev = [(r["kind"], r["ticker"], json.loads(r["detail_json"])) for r in
              self.conn.execute("SELECT * FROM quality_events ORDER BY qe_id")]
        self.assertIn(("rollover", None, {"closed": [A], "opened": [B]}), ev)
        self.assertIn(("target_missing", B, {}), [(k, t, d) for k, t, d in ev])

    def test_on_time_settlement_visible_only_after_observation(self):
        before = at(self.conn, "2026-12-01T22:00:06.079Z", "2026-12-01T21:59:00Z")
        self.assertEqual(before.new_settlements, ())
        after = at(self.conn, "2026-12-01T22:00:06.080Z", "2026-12-01T22:00:06.079Z")
        s = dict(after.new_settlements[0])
        self.assertEqual((s["ticker"], s["result"], s["expiration_value"]), (A, "yes", 60315.38))

    def test_next_target_equals_previous_settlement(self):
        # On Kalshi, B's target is A's official expiration value; the fixture mirrors that.
        ev = self.conn.execute("SELECT expiration_value FROM settlements WHERE ticker=?", (A,)).fetchone()[0]
        tg = self.conn.execute("SELECT floor_strike FROM targets WHERE ticker=?", (B,)).fetchone()[0]
        self.assertEqual(ev, tg)

    def test_list_cadence(self):
        """List every 10 s, but every cycle while B's target is unpublished (22:00:02, 22:00:04)."""
        t = [r[0] for r in self.conn.execute("SELECT recv_us FROM raw_responses WHERE path='/markets' ORDER BY recv_us")]
        self.assertEqual(t, [us(x) for x in ("2026-12-01T21:59:50.040Z", "2026-12-01T22:00:00.040Z",
                                             "2026-12-01T22:00:02.040Z", "2026-12-01T22:00:04.040Z",
                                             "2026-12-01T22:00:14.040Z", "2026-12-01T22:00:24.040Z")])

    def test_full_replay_switches_exactly_once(self):
        tickers = [v.ticker for v in replay(self.conn, step_s=0.5)]
        changes = [(a, b) for a, b in zip(tickers, tickers[1:]) if a != b]
        self.assertEqual(changes, [(A, None), (None, B)])


def tearDownModule():
    from tests.helpers import close_all
    close_all()


if __name__ == "__main__":
    unittest.main()
