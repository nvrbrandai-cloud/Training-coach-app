"""holdout2 campaign: separation from the first six rounds, freeze unchanged, profit hidden until the
stop condition, shortfall reporting, and the self-stopping runner. Synthetic data; fake money."""
import json
import os
import shutil
import tempfile
import unittest

from jkl import campaign as cp
from jkl.timeutil import iso_to_us
from tests.m2_builder import T0, scenario

S = 1_000_000
RULES = os.path.join(os.path.dirname(__file__), "..", "rules")
MONEY_WORDS = ("pnl", "net", "win", "loss", "brier", "equity", "drawdown", "profit", "fee")


class CampaignTests(unittest.TestCase):
    def setUp(self):
        self.conn, self.t = scenario()           # rounds open 2026-12-03 (after the 03:30 Dec 2 window start)

    def test_window_starts_after_first_six(self):
        self.assertEqual(cp.WINDOW_START_US, iso_to_us("2026-12-02T03:30:00Z"))
        self.assertGreater(cp.WINDOW_START_US, iso_to_us("2026-12-02T03:15:00Z"))

    def test_guard_refuses_first_six_rounds(self):
        from tests.m2_builder import Builder
        b = Builder()
        b.contract("KXBTC15M-26DEC012115-15", iso_to_us("2026-12-02T02:00:00Z"), 59631.02)   # first-six round
        with self.assertRaises(RuntimeError):
            cp.guard(b.c, RULES)
        cp.guard(self.conn, RULES)                                                          # clean DB passes

    def test_guard_refuses_changed_freeze(self):
        d = tempfile.mkdtemp()
        for n in ("rule_v1.json", "fees_verified.json", "FROZEN.json"):
            shutil.copy(os.path.join(RULES, n), d)
        with open(os.path.join(d, "rule_v1.json"), "a", encoding="utf-8") as f:
            f.write(" ")
        with self.assertRaises(RuntimeError):
            cp.guard(self.conn, d)

    def test_progress_shows_counts_only(self):
        started = cp.init(self.conn, T0)
        p = cp.progress(self.conn, RULES, started, at_us=T0 + 4000 * S)
        self.assertFalse([k for k in p for w in MONEY_WORDS if w in k.lower()], p)
        self.assertNotIn("$", json.dumps(p))
        self.assertEqual((p["filled_orders"], p["missed_orders"], p["rounds_skipped"], p["distinct_utc_days_with_fills"]),
                         (1, 0, 4, 1))     # P, B, C, D skipped (P also opened after 03:30 Dec 2)
        self.assertFalse(p["checkpoint_met"])

    def test_report_refused_before_stop_condition(self):
        cp.init(self.conn, T0)
        with self.assertRaises(RuntimeError) as e:
            cp.report(self.conn, RULES, at_us=T0 + 4000 * S)
        self.assertIn("refused", str(e.exception))
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM evaluations").fetchone()[0], 0)   # nothing looked at

    def test_report_after_seven_days_states_shortfall(self):
        cp.init(self.conn, T0)
        out = cp.report(self.conn, RULES, at_us=T0 + 8 * 86400 * S)
        self.assertEqual(out["stopped_because"], "max_days_reached")
        self.assertEqual(out["shortfall"], {"filled_orders_short_by": 99, "utc_days_with_fills_short_by": 2})
        self.assertEqual(out["pnl_vs_cash"]["base_cent_precision (reported)"]["net_pnl"], "3.97")
        self.assertIn("S2_latency", out["slower_or_worse_fills"])
        self.assertIn("rule", out["predictions_vs_market_same_rounds"])
        self.assertEqual(out["prior_holdout_evaluations_on_this_db"], 0)

    def test_campaign_start_is_write_once(self):
        a = cp.init(self.conn, T0)
        self.assertEqual(cp.init(self.conn, T0 + 86400 * S), a)     # resuming keeps the original 7-day clock

    def test_runner_stops_by_itself_and_writes_report(self):
        conn = self.conn
        clock = {"t": T0}

        class FakeCollector:
            def run(self, duration_s, status_every_s):
                clock["t"] += int(duration_s * S)
                return 1

        d = tempfile.mkdtemp()
        logs = []
        out = cp.run(os.path.join(d, "holdout2.sqlite"), RULES, check_every_s=86400, progress_every_s=86400,
                     log=logs.append, collector_factory=FakeCollector, clock=lambda: clock["t"],
                     sleeper=lambda s: None, connect_fn=lambda p: conn)
        self.assertEqual(out["stopped_because"], "max_days_reached")
        self.assertTrue(os.path.exists(os.path.join(d, "holdout2_report.json")))
        progress_logs = [x for x in logs if x.startswith("[progress")]
        self.assertTrue(progress_logs)
        self.assertFalse([x for x in progress_logs for w in ("pnl", "net_", "win", "brier") if w in x])


if __name__ == "__main__":
    unittest.main()
