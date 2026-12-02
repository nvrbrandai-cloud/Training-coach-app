"""Milestone 2: fees (documented rounding + accumulator), one-snapshot paper execution, freeze/holdout
gating, per-contract fee regimes, Kalshi-only settlement. Synthetic data only; fake money only."""
import json
import os
import unittest
from decimal import Decimal

from jkl.evaluate import check_frozen, evaluate, fee_regime, freeze
from jkl.fees import OrderFeeAccumulator, ceil_6dp, model_fee
from jkl.paper import Decision, execute
from jkl.replay import ReplayData
from tests.m2_builder import T0, rules_dir, scenario

S = 1_000_000


class FeeTests(unittest.TestCase):
    def test_user_fixture_049(self):
        """One buy, 1 contract at $0.49, multiplier 1 (from the fee schedule confirmation)."""
        self.assertEqual(model_fee(1, "0.49"), Decimal("0.017493"))
        for prec, debit, rounding in [("direct_0.0001", "0.5075", "0.000007"), ("cent", "0.51", "0.002507")]:
            f = OrderFeeAccumulator(prec).buy(1, "0.49")
            self.assertEqual(f.trade_fee, Decimal("0.017493"))
            self.assertEqual(-f.balance_change, Decimal(debit), prec)
            self.assertEqual(f.rounding_fee, Decimal(rounding), prec)

    def test_docs_fcm_example(self):
        f = OrderFeeAccumulator("cent").settle("-0.055", ceil_6dp(Decimal("0.00363825")))
        self.assertEqual((f.trade_fee, f.balance_change, f.rounding_fee), (Decimal("0.003639"), Decimal("-0.06"),
                                                                            Decimal("0.001361")))
        self.assertEqual(f.trade_fee + f.rounding_fee, Decimal("0.005"))

    def test_docs_accumulator_table(self):
        acc = OrderFeeAccumulator("cent")
        out = [acc.settle("-0.50", "0.006") for _ in range(3)]      # each adds $0.004 of rounding
        self.assertEqual([o.rebate for o in out], [Decimal("0"), Decimal("0"), Decimal("0.01")])
        self.assertEqual(acc.accumulated, Decimal("0.002"))
        self.assertTrue(all(o.net_fee >= 0 for o in out))

    def test_rebate_never_makes_net_fee_negative(self):
        acc = OrderFeeAccumulator("cent")
        acc.accumulated = Decimal("0.05")
        f = acc.settle("-0.50", "0.000001")      # total fee 0.01 -> rebate capped at 0.01, not 0.05
        self.assertEqual((f.rebate, f.net_fee), (Decimal("0.01"), Decimal("0")))
        f = acc.settle("-0.50", "0")             # zero fee: nothing can be rebated
        self.assertEqual((f.rebate, f.net_fee), (Decimal("0"), Decimal("0")))
        self.assertEqual(acc.accumulated, Decimal("0.049999"))

    def test_multiplier_applies(self):
        self.assertEqual(model_fee(10, "0.30", multiplier=2), Decimal("0.07") * 2 * 10 * Decimal("0.30") * Decimal("0.70"))


class RuleTests(unittest.TestCase):
    def test_sigma_and_probability(self):
        from jkl.rule_v1 import p_yes, sigma_at
        with open(os.path.join(os.path.dirname(__file__), "..", "rules", "rule_v1.json"), encoding="utf-8") as f:
            rule = json.load(f)
        sig = dict(rule["signal"], _proxy_decision_max_age_us=5 * S)
        # one tick per second alternating 60097 / 60103 -> |log return| = ln(60103/60097) every second
        proxy = [(k * S, k * S - 500_000, 60100.0 + (3.0 if k % 2 else -3.0)) for k in range(2000)]
        times = [p[0] for p in proxy]
        sigma, n = sigma_at(proxy, times, 1500 * S, sig)
        self.assertEqual(n, 901)
        self.assertAlmostEqual(sigma, 9.983e-05, delta=2e-08)
        # stale proxy: ticks stop 400 s before t -> fewer than 600 valid grid points -> no sigma
        cut = [p for p in proxy if p[0] <= 1100 * S]
        self.assertIsNone(sigma_at(cut, [p[0] for p in cut], 1500 * S, sig)[0])
        p_up = p_yes(60100.0, 60000.0, 840.0, sigma, sig)
        self.assertGreater(p_up, 0.5)
        self.assertAlmostEqual(p_yes(60000.0, 60000.0, 840.0, sigma, sig), 0.5)
        self.assertLess(p_yes(59900.0, 60000.0, 840.0, sigma, sig), 0.5)
        self.assertGreater(p_yes(60100.0, 60000.0, 120.0, sigma, sig), p_up)   # less time left -> more certain


class ExecutionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.conn, cls.t = scenario()
        cls.data = ReplayData(cls.conn, "orderbook")
        cls.A = cls.t["A"]
        cls.d = Decision(cls.A, T0 + 60 * S, "yes", Decimal("0.49"), 20, 0.7, 0.2, 60100.0, 60000.0, 840.0, 1e-4, 1.0)

    def run_exec(self, d=None, **kw):
        d = d or self.d
        args = dict(latency_s=1.0, max_wait_s=10.0, max_content_age_s=10.0)
        args.update(kw)
        return execute(self.data.quotes[self.A], self.data.quote_times[self.A], d, T0 + 900 * S, **args)

    def test_first_eligible_snapshot_only(self):
        e = self.run_exec()
        self.assertEqual(e.snapshot_recv_us, T0 + 61_500_000)     # not t+0.5 (before delay), not t+1.0/1.2 (ineligible)
        self.assertEqual(e.skipped_snapshots, 2)
        self.assertEqual(e.fills, [(3, Decimal("0.48")), (5, Decimal("0.49"))])   # split fill within the limit
        self.assertEqual(e.status, "partial")                    # 8 of 20; the deeper t+2 s book is NOT combined

    def test_limit_respected_and_no_midpoint(self):
        d = Decision(self.A, T0 + 60 * S, "yes", Decimal("0.48"), 20, 0.7, 0.2, 0, 0, 0, 0, 1.0)
        self.assertEqual(self.run_exec(d).fills, [(3, Decimal("0.48"))])

    def test_missed_when_no_eligible_snapshot_in_wait_window(self):
        d = Decision(self.A, T0 + 62 * S, "yes", Decimal("0.49"), 5, 0.7, 0.2, 0, 0, 0, 0, 1.0)  # arrival t+63 s
        e = self.run_exec(d)
        self.assertEqual((e.status, e.fills), ("missed_no_eligible_snapshot", []))

    def test_stress_worse_tick_and_half_size(self):
        e = self.run_exec(worse_tick=Decimal("0.01"), size_fraction=Decimal("0.5"))
        self.assertEqual(e.fills, [(1, Decimal("0.49")), (2, Decimal("0.50"))])   # floor(3/2), floor(5/2); +1 tick

    def test_no_side_buys_from_yes_bids(self):
        d = Decision(self.A, T0 + 60 * S, "no", Decimal("0.55"), 4, 0.3, 0.1, 0, 0, 0, 0, 1.0)
        self.assertEqual(self.run_exec(d).fills, [(4, Decimal("0.55"))])   # 1 - 0.45 YES bid


class EvaluateTests(unittest.TestCase):
    def setUp(self):
        self.conn, self.t = scenario()
        self.rules = rules_dir()

    def test_holdout_refused_until_frozen(self):
        with self.assertRaises(RuntimeError):
            evaluate(self.conn, self.rules, "holdout")

    def test_holdout_refused_if_rule_changed_after_freeze(self):
        freeze(self.rules, at_us=T0 - S)
        p = os.path.join(self.rules, "rule_v1.json")
        with open(p, encoding="utf-8") as f:
            r = json.load(f)
        r["signal"]["edge_threshold_usd"] = "0.03"
        with open(p, "w", encoding="utf-8") as f:
            json.dump(r, f)
        self.assertEqual(check_frozen(self.rules)[1], ["rules/rule_v1.json"])
        with self.assertRaises(RuntimeError):
            evaluate(self.conn, self.rules, "holdout")

    def test_refreeze_refused(self):
        freeze(self.rules, at_us=T0 - S)
        with self.assertRaises(RuntimeError):
            freeze(self.rules, at_us=T0)

    def test_holdout_end_to_end(self):
        freeze(self.rules, at_us=T0 - S)
        r = evaluate(self.conn, self.rules, "holdout", at_us=T0 + 4000 * S)
        rounds = r["rounds"]
        self.assertEqual(rounds["in_window_complete"], 4)          # A, B, C, D; P opened before the freeze
        self.assertEqual(rounds["skipped"], 3)
        self.assertEqual(rounds["skipped_by_reason"], {
            "fee_regime_unknown:event_fee_changes_listed": 1,     # B
            "no_official_settlement_observed": 2})                # C (none), D (non-Kalshi source ignored)
        self.assertEqual((rounds["orders"], rounds["traded"]), (1, 1))
        a = [x for x in r["round_detail"] if x["ticker"] == self.t["A"]][0]
        self.assertEqual(a["decision"]["side"], "yes")
        self.assertEqual(a["decision"]["t"], "2026-12-03T10:01:00.000000Z")
        self.assertEqual(a["execution"]["fills"], [[3, "0.48"], [5, "0.49"]])
        cent = r["pnl"]["base_cent_precision (reported)"]
        self.assertEqual((cent["fills"], cent["contracts"], cent["wins"]), (2, 8, 1))
        # cent: fill 1 debits 1.50; fill 2 raw -2.537465 -> -2.54, accumulator 0.010119 -> rebate 0.01 -> 2.53
        self.assertEqual(cent["net_pnl"], "3.97")
        self.assertEqual(cent["rounding_rebates"], "0.01")
        self.assertEqual(cent["ending_equity"], "253.97")
        direct = r["pnl"]["base_0.0001_precision (secondary)"]
        self.assertEqual(direct["net_pnl"], "3.9701")             # 1.4925 + 2.5374 debit
        self.assertEqual(r["prior_holdout_evaluations_on_this_db"], 0)
        r2 = evaluate(self.conn, self.rules, "holdout", at_us=T0 + 4001 * S)
        self.assertEqual(r2["prior_holdout_evaluations_on_this_db"], 1)   # every look is counted

    def test_pnl_withheld_without_fee_file(self):
        rules = rules_dir(with_fees=False)
        r = evaluate(self.conn, rules, "diagnostic", record=False)
        self.assertTrue(str(r["pnl"]).startswith("WITHHELD"))

    def test_fee_regime_per_contract(self):
        A, B = self.t["A"], self.t["B"]
        self.assertEqual(fee_regime(self.conn, A, A.rsplit("-", 1)[0], T0 + 900 * S), (1.0, None))
        self.assertEqual(fee_regime(self.conn, B, B.rsplit("-", 1)[0], T0 + 1800 * S)[1],
                         "fee_regime_unknown:event_fee_changes_listed")
        self.assertEqual(fee_regime(self.conn, "X", "KXBTC15M-NOPE", T0 + 900 * S)[1],
                         "fee_regime_unknown:event_fee_changes_unobserved")
        self.assertEqual(fee_regime(self.conn, A, A.rsplit("-", 1)[0], T0 - 3600 * S)[1],
                         "fee_regime_unknown:no_series_observation_before_cutoff")

    def test_diagnostic_never_includes_post_freeze_rounds(self):
        freeze(self.rules, at_us=T0 - S)
        r = evaluate(self.conn, self.rules, "diagnostic", record=False)
        self.assertEqual([x["ticker"] for x in r["round_detail"]], [self.t["P"]])
        self.assertIn("DIAGNOSTIC", r["label"])


def tearDownModule():
    pass


if __name__ == "__main__":
    unittest.main()
