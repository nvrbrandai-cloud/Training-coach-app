"""Milestone 2: frozen rule_v1 on a $250 PAPER bankroll vs cash. Fake money only.

  freeze(rules_dir)        writes rules/FROZEN.json: frozen_at + sha256 of the rule, the fee file and
                           the code that implements them. Refuses to overwrite an existing freeze.
  evaluate(conn, ...)      mode "holdout": only rounds that OPENED at/after frozen_at, and only if every
                           frozen hash still matches. Mode "diagnostic": rounds that opened BEFORE
                           frozen_at; labeled diagnostic and never counted as results.

Settlement comes only from Kalshi's official result (settlements table, Kalshi-host raw evidence).
Each contract uses its own recorded fee regime; unknown regimes are skipped and counted.
"""
import bisect
import hashlib
import json
import math
import os
from collections import Counter
from decimal import Decimal

from . import config
from .fees import PRECISIONS, D
from .paper import Decision, account_order, execute, max_drawdown
from .replay import ReplayData, view_at
from .rule_v1 import edges, p_yes, sigma_at
from .timeutil import now_us, us_to_iso

S_US = 1_000_000
PKG = os.path.dirname(os.path.abspath(__file__))
FROZEN_CODE = ["config.py", "replay.py", "fees.py", "rule_v1.py", "paper.py", "evaluate.py"]


# ----------------------------------------------------------------------------- freeze
def _sha(path):
    with open(path, "rb") as f:
        return hashlib.sha256(f.read().replace(b"\r\n", b"\n")).hexdigest()   # CRLF-safe across OSes


def current_hashes(rules_dir):
    h = {f"rules/{n}": _sha(os.path.join(rules_dir, n)) for n in ("rule_v1.json", "fees_verified.json")
         if os.path.exists(os.path.join(rules_dir, n))}
    h.update({f"jkl/{n}": _sha(os.path.join(PKG, n)) for n in FROZEN_CODE})
    return h


def freeze(rules_dir, at_us=None):
    path = os.path.join(rules_dir, "FROZEN.json")
    if os.path.exists(path):
        raise RuntimeError(f"{path} exists: rule_v1 is already frozen. A change needs rule_v2 and a new holdout.")
    if not os.path.exists(os.path.join(rules_dir, "fees_verified.json")):
        raise RuntimeError("fees_verified.json is required before freezing")
    at = at_us if at_us is not None else now_us()
    rec = {"rule": "rule_v1", "frozen_at_utc": us_to_iso(at), "frozen_at_us": at, "sha256": current_hashes(rules_dir),
           "holdout": "rounds whose open_time >= frozen_at; earlier rounds are diagnostic only"}
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        json.dump(rec, f, indent=2, sort_keys=True)
        f.write("\n")
    return rec


def check_frozen(rules_dir):
    path = os.path.join(rules_dir, "FROZEN.json")
    if not os.path.exists(path):
        return None, ["not frozen"]
    with open(path, encoding="utf-8") as f:
        fr = json.load(f)
    cur = current_hashes(rules_dir)
    bad = sorted(k for k, v in fr["sha256"].items() if cur.get(k) != v)
    return fr, bad


def _load(rules_dir, name):
    p = os.path.join(rules_dir, name)
    if not os.path.exists(p):
        return None
    with open(p, encoding="utf-8") as f:
        return json.load(f)


# ----------------------------------------------------------------------------- fee regime
def fee_regime(conn, ticker, event_ticker, close_us):
    """(multiplier, None) or (None, reason). Only the standard quadratic taker regime is supported."""
    s = conn.execute("SELECT fee_type, fee_multiplier FROM fee_observations WHERE scope='series' AND key=? "
                     "AND recv_us <= ? ORDER BY recv_us DESC, fo_id DESC LIMIT 1",
                     (config.SERIES_TICKER, close_us)).fetchone()
    if s is None:
        return None, "fee_regime_unknown:no_series_observation_before_cutoff"
    if s[0] != "quadratic" or s[1] is None:
        return None, f"fee_regime_unknown:fee_type={s[0]}"
    sc = conn.execute("SELECT changes_json FROM fee_observations WHERE scope='series_fee_changes' AND key=? "
                      "AND recv_us <= ? ORDER BY recv_us DESC, fo_id DESC LIMIT 1",
                      (config.SERIES_TICKER, close_us)).fetchone()
    if sc is None or json.loads(sc[0] or "null") != []:
        return None, "fee_regime_unknown:series_fee_changes_" + ("unobserved" if sc is None else "listed")
    ev = conn.execute("SELECT changes_json FROM fee_observations WHERE scope='event_fee_changes' AND key=? "
                      "ORDER BY recv_us DESC, fo_id DESC LIMIT 1", (event_ticker,)).fetchone()
    if ev is None or json.loads(ev[0] or "null") != []:
        return None, "fee_regime_unknown:event_fee_changes_" + ("unobserved" if ev is None else "listed")
    return float(s[1]), None


# ----------------------------------------------------------------------------- evaluation
def _cfg(rule):
    f = rule["freshness"]
    return config.Config(stale_after_s=f["quote_stale_after_s"], proxy_stale_s=f["proxy_accept_max_source_age_s"],
                         proxy_decision_stale_s=f["proxy_decision_max_source_age_s"])


def _official_settlements(conn):
    rows = conn.execute("SELECT s.ticker, s.result, s.first_observed_us, r.host FROM settlements s "
                        "JOIN raw_responses r USING(raw_id)").fetchall()
    return {r[0]: {"result": r[1], "first_observed_us": r[2]} for r in rows if r[3] == config.KALSHI_HOST}


def evaluate(conn, rules_dir, mode="holdout", record=True, at_us=None):
    rule, fees_file = _load(rules_dir, "rule_v1.json"), _load(rules_dir, "fees_verified.json")
    frozen, mismatched = check_frozen(rules_dir)
    if mode == "holdout":
        if frozen is None:
            raise RuntimeError("holdout evaluation refused: rule_v1 is not frozen (run `freeze` first)")
        if mismatched:
            raise RuntimeError(f"holdout evaluation refused: frozen files changed since the freeze: {mismatched}")
    cfg, sig, ex = _cfg(rule), dict(rule["signal"]), rule["execution"]
    sig["_proxy_decision_max_age_us"] = int(rule["freshness"]["proxy_decision_max_source_age_s"] * S_US)
    coef = fees_file["coefficient"] if fees_file else None
    data = ReplayData(conn, "orderbook")
    settled = _official_settlements(conn)
    frozen_at = frozen["frozen_at_us"] if frozen else None
    data_end = data.data_end_us or 0
    meta = {r["ticker"]: dict(r) for r in conn.execute("SELECT ticker, event_ticker FROM contracts")}

    # ---- round selection
    rounds, not_complete = [], []
    for c in data.contracts:
        if mode == "holdout" and c["open_time_us"] < frozen_at:
            continue
        if mode == "diagnostic" and frozen_at is not None and c["open_time_us"] >= frozen_at:
            continue          # diagnostic = opened before the freeze (incl. the round in progress at freeze time)
        if c["close_time_us"] > data_end:
            not_complete.append(c["ticker"])
            continue
        if data.data_start_us is not None and c["close_time_us"] - rule["signal"]["entry_tau_max_s"] * S_US < data.data_start_us:
            not_complete.append(c["ticker"])      # recording began after this round's entry window opened
            continue
        rounds.append(c)

    # ---- decide, round by round (chronological); equity uses realized cent P&L visible at decision time
    realized = []        # (visible_us, pnl_cent)
    results, decisions, checkpoints = [], [], []
    step = int(rule["signal"]["decision_step_s"] * S_US)
    for c in rounds:
        tk, close = c["ticker"], c["close_time_us"]
        rec = {"ticker": tk, "open": us_to_iso(c["open_time_us"]), "close": us_to_iso(close)}
        results.append(rec)
        st = settled.get(tk)
        if st is None or st["result"] not in ("yes", "no"):
            rec.update(status="skipped", reason="no_official_settlement_observed")
            continue
        rec["official_result"] = st["result"]
        mult, why = fee_regime(conn, tk, meta[tk]["event_ticker"], close)
        if why:
            rec.update(status="skipped", reason=why)
            continue
        rec["fee_multiplier"] = mult
        reasons, decision, eligible = Counter(), None, 0
        t = close - rule["signal"]["entry_tau_max_s"] * S_US
        t_end = close - rule["signal"]["entry_tau_min_s"] * S_US
        cps = set(rule["probability_checkpoints_tau_s"])
        while t <= t_end:
            tau = (close - t) / S_US
            want_cp = int(round(tau)) in cps and abs(tau - round(tau)) < 1e-9
            if decision is not None and not want_cp:
                t += step
                continue
            v = view_at(data, t, t, cfg)
            if v.ticker != tk:
                reasons["contract_not_yet_listed"] += 1
            elif "TARGET_UNKNOWN" in v.flags:
                reasons["target_unknown"] += 1
            elif {"QUOTE_MISSING", "QUOTE_STALE"} & set(v.flags):
                reasons["quote_missing_or_stale"] += 1
            elif v.proxy_flags:
                reasons["proxy_missing_or_stale"] += 1
            else:
                sigma, _n = sigma_at(data.proxy, data.proxy_times, t, sig)
                if sigma is None:
                    reasons["sigma_insufficient_history"] += 1
                else:
                    q = v.quote
                    p = p_yes(v.proxy_price, v.target, tau, sigma, sig)
                    if want_cp and q.yes_bid is not None and q.yes_ask is not None:
                        checkpoints.append({"ticker": tk, "tau_s": int(round(tau)), "p_yes": p,
                                            "yes_bid": q.yes_bid, "yes_ask": q.yes_ask, "result": st["result"]})
                    if decision is None:
                        eligible += 1
                        yes_ask = q.yes_ask
                        no_ask = round(1 - q.yes_bid, 4) if q.yes_bid is not None else None
                        e_yes, e_no = edges(p, yes_ask, no_ask, mult, coef or "0.07")
                        side, e, ask = max([("yes", e_yes, yes_ask), ("no", e_no, no_ask)],
                                           key=lambda x: -9 if x[1] is None else x[1])
                        if e is None or e < float(rule["signal"]["edge_threshold_usd"]):
                            reasons["no_edge"] += 1
                        else:
                            eq = Decimal(rule["bankroll_usd"]) + sum((x[1] for x in realized if x[0] <= t), Decimal(0))
                            cap = min(D(rule["sizing"]["max_cost_usd"]),
                                      D(rule["sizing"]["max_cost_fraction_of_equity"]) * eq)
                            limit = D(ask)
                            qty = int(cap / limit) if limit > 0 else 0
                            if qty < 1:
                                reasons["size_below_one_contract"] += 1
                            else:
                                decision = Decision(tk, t, side, limit, qty, p, e, v.proxy_price, v.target, tau,
                                                    sigma, mult)
            t += step
        rec["eligible_decision_steps"] = eligible
        rec["step_reasons"] = dict(sorted(reasons.items()))
        if decision is None:
            rec.update(status="evaluated_no_signal" if eligible else "skipped",
                       reason=None if eligible else "no_eligible_decision_step")
            continue
        decisions.append((decision, c, st))
        exe = execute(data.quotes.get(tk, []), data.quote_times.get(tk, []), decision, close,
                      ex["latency_s"], ex["max_wait_after_arrival_s"],
                      rule["freshness"]["execution_snapshot_max_content_age_s"])
        acct = account_order(exe, decision.side, st["result"], mult, coef or "0.07", "cent")
        if exe.qty:
            realized.append((st["first_observed_us"], acct["pnl"]))
        rec.update(status="traded" if exe.qty else "order_not_filled", decision={
            "t": us_to_iso(decision.t_us), "side": decision.side, "limit": str(decision.limit), "qty": decision.qty,
            "p_yes": round(decision.p_yes, 4), "edge": round(decision.edge, 4), "S_proxy": decision.S,
            "K": decision.K, "tau_s": decision.tau_s, "sigma": decision.sigma},
            execution={"status": exe.status, "fills": [[q, str(p)] for q, p in exe.fills],
                       "snapshot_recv": us_to_iso(exe.snapshot_recv_us), "skipped_ineligible": exe.skipped_snapshots})

    # ---- money: base at both precisions, stresses at cents
    st_cfg = rule["stress"]
    scenarios = {
        "base": dict(latency=ex["latency_s"], tick=Decimal(0), fee=Decimal(1), size=Decimal(1)),
        "S1_worse_tick": dict(latency=ex["latency_s"], tick=D(st_cfg["S1_worse_tick_usd"]), fee=Decimal(1), size=Decimal(1)),
        "S2_latency": dict(latency=st_cfg["S2_latency_s"], tick=Decimal(0), fee=Decimal(1), size=Decimal(1)),
        "S3_fees_x1.5": dict(latency=ex["latency_s"], tick=Decimal(0), fee=D(st_cfg["S3_fee_scale"]), size=Decimal(1)),
        "S4_half_size": dict(latency=ex["latency_s"], tick=Decimal(0), fee=Decimal(1), size=D(st_cfg["S4_size_fraction"])),
    }
    scenarios["S5_all"] = dict(latency=st_cfg["S2_latency_s"], tick=scenarios["S1_worse_tick"]["tick"],
                               fee=scenarios["S3_fees_x1.5"]["fee"], size=scenarios["S4_half_size"]["size"])

    def run(sc, precision):
        orders, pts, eq = [], [], D(rule["bankroll_usd"])
        for d, c, st in decisions:
            exe = execute(data.quotes.get(d.ticker, []), data.quote_times.get(d.ticker, []), d, c["close_time_us"],
                          sc["latency"], ex["max_wait_after_arrival_s"],
                          rule["freshness"]["execution_snapshot_max_content_age_s"], sc["tick"], sc["size"])
            a = account_order(exe, d.side, st["result"], d.fee_multiplier, coef, precision, sc["fee"])
            a.update(status=exe.status, ticker=d.ticker)
            orders.append(a)
            if exe.qty:
                eq += a["pnl"]
                pts.append(eq)
        filled = [o for o in orders if o["qty"]]
        net = sum((o["pnl"] for o in filled), Decimal(0))
        return {"orders": len(orders), "orders_filled": sum(1 for o in orders if o["status"] == "filled"),
                "orders_partial": sum(1 for o in orders if o["status"] == "partial"),
                "orders_unfilled": sum(1 for o in orders if not o["qty"]),
                "fills": sum(o["fills"] for o in filled), "contracts": sum(o["qty"] for o in filled),
                "wins": sum(1 for o in filled if o["payout"] > 0), "losses": sum(1 for o in filled if o["payout"] == 0),
                "gross_pnl": str(sum((o["gross_pnl"] for o in filled), Decimal(0))),
                "fees_net": str(sum((o["fees"] for o in filled), Decimal(0))),
                "rounding_rebates": str(sum((o["rebates"] for o in filled), Decimal(0))),
                "net_pnl": str(net), "vs_cash": str(net - 0),
                "return_on_250_pct": str((net / D(rule["bankroll_usd"]) * 100).quantize(Decimal("0.01"))),
                "ending_equity": str(D(rule["bankroll_usd"]) + net),
                "max_drawdown": str(max_drawdown([D(rule["bankroll_usd"])] + pts))}

    money = None
    if coef is not None:
        money = {"base_cent_precision (reported)": run(scenarios["base"], "cent"),
                 "base_0.0001_precision (secondary)": run(scenarios["base"], "direct_0.0001"),
                 "stress_cent_precision": {k: run(v, "cent") for k, v in scenarios.items() if k != "base"}}
        stress_ok = {k: Decimal(v["net_pnl"]) > 0 for k, v in money["stress_cent_precision"].items() if k != "S5_all"}
        money["survives_worse_fills"] = (all(stress_ok.values()) and Decimal(money["base_cent_precision (reported)"]["net_pnl"]) > 0) if decisions else None
        money["survives_by_scenario"] = stress_ok

    # ---- probability
    def score(rows, key):
        if not rows:
            return None
        br = sum((r[key] - (1.0 if r["result"] == "yes" else 0.0)) ** 2 for r in rows) / len(rows)
        ll = -sum(math.log(max(1e-6, r[key] if r["result"] == "yes" else 1 - r[key])) for r in rows) / len(rows)
        return {"brier": round(br, 4), "log_loss": round(ll, 4)}
    for r in checkpoints:
        r["market_mid_scoring_only"] = round((r["yes_bid"] + r["yes_ask"]) / 2, 4)
        r["outside_book"] = not (r["yes_bid"] <= r["p_yes"] <= r["yes_ask"])
    prob = {"samples": len(checkpoints), "rule": score(checkpoints, "p_yes"),
            "market_mid_scoring_only": score(checkpoints, "market_mid_scoring_only"),
            "share_outside_bid_ask": round(sum(r["outside_book"] for r in checkpoints) / len(checkpoints), 4) if checkpoints else None}

    status = Counter(r["status"] for r in results)
    skipped = Counter(r.get("reason") for r in results if r["status"] == "skipped")
    days = sorted({us_to_iso(d.t_us)[:10] for d, _, _ in decisions})
    base = money["base_cent_precision (reported)"] if money else None
    report = {
        "mode": mode,
        "label": "HOLDOUT (post-freeze rounds)" if mode == "holdout" else "DIAGNOSTIC ONLY (pre-freeze rounds; not a result)",
        "paper_only": "fake money; no orders were or can be placed",
        "frozen": {"frozen_at": frozen["frozen_at_utc"] if frozen else None, "hash_mismatches": mismatched},
        "data_span": [us_to_iso(data.data_start_us), us_to_iso(data_end)],
        "rounds": {"in_window_complete": len(results), "not_complete_excluded": len(not_complete),
                   "skipped": sum(skipped.values()), "skipped_by_reason": dict(sorted(skipped.items())),
                   "evaluated_no_signal": status.get("evaluated_no_signal", 0),
                   "orders": len(decisions), "traded": status.get("traded", 0),
                   "order_not_filled": status.get("order_not_filled", 0)},
        "pnl": money if money else "WITHHELD: fees_verified.json missing",
        "probability": prob,
        "first_checkpoint": {"fills": base["fills"] if base else 0, "distinct_utc_days_with_orders": len(days),
                             "required": rule["first_checkpoint"],
                             "met": bool(base and base["fills"] >= rule["first_checkpoint"]["min_fills"]
                                         and len(days) >= rule["first_checkpoint"]["min_distinct_utc_days"])},
        "round_detail": results,
    }
    if record:
        prior = conn.execute("SELECT COUNT(*) FROM evaluations WHERE mode='holdout'").fetchone()[0]
        report["prior_holdout_evaluations_on_this_db"] = prior
        conn.execute("INSERT INTO evaluations(at_us, mode, frozen_at_us, hashes_json, summary_json) VALUES (?,?,?,?,?)",
                     (at_us if at_us is not None else now_us(), mode, frozen_at,
                      json.dumps(frozen["sha256"] if frozen else {}, sort_keys=True),
                      json.dumps({k: report[k] for k in ("rounds", "pnl")}, sort_keys=True, default=str)))
        conn.commit()
    return report
