"""Second paper-only test of the FROZEN rule_v1 ("holdout2"). Fake money; public read-only data; no keys.

  * Uses rule_v1 and its freeze unchanged. Every evaluation goes through jkl.evaluate, which refuses
    to run if any frozen file changed.
  * Rounds: those that OPENED at or after 2026-12-02T03:30:00Z (the first round after 03:15). The first
    six holdout rounds (opened 02:00-03:15) are kept separate: a campaign DB containing any round that
    opened between the freeze and 03:30 is refused.
  * Stops at the checkpoint (>= 100 filled simulated orders over >= 3 distinct UTC days) or after 7 days
    from the campaign start, whichever comes first.
  * While running, only RECORDING HEALTH and FILL COUNTS are shown. Profit, wins/losses and probability
    scores stay hidden until the stop condition is met; `report` refuses before then.
"""
import json
import os
import time
from collections import Counter

from . import config
from .collector import Collector, endpoint_kind
from .evaluate import check_frozen, evaluate
from .timeutil import iso_to_us, now_us, us_to_iso

S_US = 1_000_000
CAMPAIGN = {
    "name": "holdout2",
    "rule": "rule_v1 (frozen 2026-12-02T01:47:41.899704Z, unchanged)",
    "rounds_opened_at_or_after": "2026-12-02T03:30:00Z",
    "kept_separate": "first six holdout rounds (opened 2026-12-02 02:00-03:15 UTC), reported on their own",
    "min_filled_orders": 100,
    "min_distinct_utc_days": 3,
    "max_days": 7,
}
WINDOW_START_US = iso_to_us(CAMPAIGN["rounds_opened_at_or_after"])

_SCHEMA = """
CREATE TABLE IF NOT EXISTS campaign_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS campaign_checks (
  check_id INTEGER PRIMARY KEY, at_us INTEGER NOT NULL, kind TEXT NOT NULL, json TEXT NOT NULL);
CREATE TRIGGER IF NOT EXISTS campaign_checks_no_update BEFORE UPDATE ON campaign_checks
  BEGIN SELECT RAISE(ABORT, 'campaign_checks is append-only'); END;
CREATE TRIGGER IF NOT EXISTS campaign_checks_no_delete BEFORE DELETE ON campaign_checks
  BEGIN SELECT RAISE(ABORT, 'campaign_checks is append-only'); END;
CREATE TRIGGER IF NOT EXISTS campaign_meta_no_update BEFORE UPDATE ON campaign_meta
  BEGIN SELECT RAISE(ABORT, 'campaign_meta is write-once'); END;
"""


def init(conn, at_us=None):
    conn.executescript(_SCHEMA)
    row = conn.execute("SELECT value FROM campaign_meta WHERE key='started_us'").fetchone()
    if row is None:
        start = max(at_us if at_us is not None else now_us(), WINDOW_START_US)
        conn.execute("INSERT INTO campaign_meta VALUES ('started_us', ?)", (str(start),))
        conn.execute("INSERT INTO campaign_meta VALUES ('definition', ?)", (json.dumps(CAMPAIGN, sort_keys=True),))
        conn.commit()
        return start
    return int(row[0])


def guard(conn, rules_dir):
    """Refuse a DB that mixes in the first six rounds, or a changed freeze."""
    frozen, bad = check_frozen(rules_dir)
    if frozen is None or bad:
        raise RuntimeError(f"rule_v1 freeze missing or changed: {bad}")
    mixed = [r[0] for r in conn.execute(
        "SELECT ticker FROM contracts WHERE open_time_us >= ? AND open_time_us < ? ORDER BY open_time_us",
        (frozen["frozen_at_us"], WINDOW_START_US))]
    if mixed:
        raise RuntimeError(f"this DB contains rounds from the first holdout ({mixed}); use a separate DB for holdout2")
    return frozen


def _check(conn, kind, payload, at_us=None):
    conn.execute("INSERT INTO campaign_checks(at_us, kind, json) VALUES (?,?,?)",
                 (at_us if at_us is not None else now_us(), kind, json.dumps(payload, sort_keys=True)))
    conn.commit()


# ----------------------------------------------------------------------------- health (no money)
def health(conn, since_us, until_us=None):
    until_us = until_us if until_us is not None else now_us()
    raws = conn.execute("SELECT host, path, http_status, recv_us FROM raw_responses WHERE recv_us >= ? AND recv_us <= ?",
                        (since_us, until_us)).fetchall()
    by = {}
    for host, path, status, _ in raws:
        k = endpoint_kind(path, host)
        e = by.setdefault(k, {"requests": 0, "ok": 0, "429": 0, "other_errors": 0})
        e["requests"] += 1
        e["ok" if status == 200 else ("429" if status == 429 else "other_errors")] += 1
    q = Counter(r[0] for r in conn.execute(
        "SELECT kind FROM quality_events WHERE detected_us >= ? AND detected_us <= ?", (since_us, until_us)))
    gap_s = sum(r[0] or 0 for r in conn.execute(
        "SELECT (end_us - start_us) / 1e6 FROM quality_events WHERE kind='gap' AND detected_us >= ? AND detected_us <= ?",
        (since_us, until_us)))
    last_book = conn.execute("SELECT MAX(recv_us) FROM raw_responses WHERE path LIKE '%/orderbook' AND http_status=200"
                             ).fetchone()[0]
    closed = conn.execute("SELECT COUNT(*) FROM contracts WHERE close_time_us >= ? AND close_time_us <= ?",
                          (since_us, until_us - 120 * S_US)).fetchone()[0]
    settled = conn.execute("SELECT COUNT(*) FROM contracts c JOIN settlements s USING(ticker) "
                           "WHERE c.close_time_us >= ? AND c.close_time_us <= ?",
                           (since_us, until_us - 120 * S_US)).fetchone()[0]
    span = max(1.0, (until_us - since_us) / S_US)
    book = by.get("book", {"requests": 0, "ok": 0})
    px = by.get("proxy", {"requests": 0, "ok": 0})
    h = {
        "window": [us_to_iso(since_us), us_to_iso(until_us)],
        "endpoints": dict(sorted(by.items())),
        "gap_events": q.get("gap", 0), "gap_seconds": round(gap_s, 1), "gap_share": round(gap_s / span, 4),
        "proxy_rejected": q.get("proxy_rejected", 0), "proxy_gaps": q.get("proxy_gap", 0),
        "seconds_since_last_orderbook": round((until_us - last_book) / S_US, 1) if last_book else None,
        "rounds_closed": closed, "rounds_with_official_settlement": settled,
        "fee_regime_flags": q.get("fee_regime_changed", 0) + q.get("fee_regime_unexpected", 0) + q.get("fee_change_listed", 0),
    }
    warn = []
    if book["requests"] == 0 or book["ok"] / max(1, book["requests"]) < 0.9:
        warn.append("orderbook success rate below 90%")
    if h["gap_share"] > 0.05:
        warn.append("more than 5% of the window inside gaps")
    if px["requests"] and px["ok"] / px["requests"] < 0.9:
        warn.append("proxy success rate below 90%")
    if closed and settled < closed:
        warn.append(f"{closed - settled} closed round(s) without an observed official settlement yet")
    if h["fee_regime_flags"]:
        warn.append("fee regime changed or override listed: affected rounds will be skipped")
    if h["seconds_since_last_orderbook"] is None or h["seconds_since_last_orderbook"] > 60:
        warn.append("no orderbook data in the last 60 s")
    h["status"] = "OK" if not warn else "WARN"
    h["warnings"] = warn
    return h


# ----------------------------------------------------------------------------- progress (counts only)
def progress(conn, rules_dir, started_us, at_us=None):
    """Fill counts toward the checkpoint. Profit, wins/losses and scores are computed by evaluate but
    deliberately dropped here, never printed or stored."""
    r = evaluate(conn, rules_dir, "holdout", record=False)
    rounds = r["rounds"]
    traded_days = sorted({x["decision"]["t"][:10] for x in r["round_detail"] if x["status"] == "traded"})
    filled_orders = rounds["traded"]
    fill_events = (r["pnl"]["base_cent_precision (reported)"]["fills"] if isinstance(r["pnl"], dict) else None)
    now = at_us if at_us is not None else now_us()
    days_elapsed = (now - started_us) / (86400 * S_US)
    met = filled_orders >= CAMPAIGN["min_filled_orders"] and len(traded_days) >= CAMPAIGN["min_distinct_utc_days"]
    out = {
        "rounds_complete": rounds["in_window_complete"], "rounds_skipped": rounds["skipped"],
        "skipped_by_reason": rounds["skipped_by_reason"], "rounds_no_signal": rounds["evaluated_no_signal"],
        "orders": rounds["orders"], "filled_orders": filled_orders, "missed_orders": rounds["order_not_filled"],
        "fill_events": fill_events, "distinct_utc_days_with_fills": len(traded_days),
        "days_elapsed": round(days_elapsed, 3),
        "checkpoint_met": met, "max_days_reached": days_elapsed >= CAMPAIGN["max_days"],
    }
    del r
    return out


# ----------------------------------------------------------------------------- final report
def report(conn, rules_dir, at_us=None):
    started = init(conn)
    guard(conn, rules_dir)
    p = progress(conn, rules_dir, started, at_us)
    if not (p["checkpoint_met"] or p["max_days_reached"]):
        raise RuntimeError("report refused: checkpoint not met and 7 days not elapsed "
                           f"(filled orders {p['filled_orders']}/100, days with fills "
                           f"{p['distinct_utc_days_with_fills']}/3, days elapsed {p['days_elapsed']}/7)")
    r = evaluate(conn, rules_dir, "holdout", record=True, at_us=at_us)
    pnl = r["pnl"]
    base = pnl["base_cent_precision (reported)"] if isinstance(pnl, dict) else None
    out = {
        "campaign": CAMPAIGN,
        "stopped_because": "checkpoint_met" if p["checkpoint_met"] else "max_days_reached",
        "shortfall": None if p["checkpoint_met"] else {
            "filled_orders_short_by": max(0, CAMPAIGN["min_filled_orders"] - p["filled_orders"]),
            "utc_days_with_fills_short_by": max(0, CAMPAIGN["min_distinct_utc_days"] - p["distinct_utc_days_with_fills"])},
        "rounds": r["rounds"],
        "fills_and_misses": p,
        "pnl_vs_cash": pnl,
        "slower_or_worse_fills": (pnl["stress_cent_precision"] if isinstance(pnl, dict) else None),
        "survives_worse_fills": (pnl.get("survives_worse_fills") if isinstance(pnl, dict) else None),
        "predictions_vs_market_same_rounds": r["probability"],
        "max_drawdown_cent": base["max_drawdown"] if base else None,
        "prior_holdout_evaluations_on_this_db": r.get("prior_holdout_evaluations_on_this_db"),
        "round_detail": r["round_detail"],
    }
    _check(conn, "final_report", {"stopped_because": out["stopped_because"]}, at_us)
    return out


# ----------------------------------------------------------------------------- runner
def run(db_path, rules_dir, check_every_s=3600, progress_every_s=6 * 3600, log=print,
        collector_factory=None, clock=now_us, sleeper=time.sleep, connect_fn=None):
    """Collect continuously; health check every hour, fill-count check every 6 h; stop at the
    checkpoint or after 7 days, then write the final report next to the DB. Ctrl+C pauses; rerunning
    the same command resumes the same campaign (the 7-day clock does not restart)."""
    from .db import connect
    from .kalshi_client import CoinbaseTickerClient, KalshiPublicClient
    conn = (connect_fn or connect)(db_path)
    started = init(conn, clock())
    guard(conn, rules_dir)
    log(f"holdout2 campaign: started {us_to_iso(started)}; rounds opened >= {CAMPAIGN['rounds_opened_at_or_after']}; "
        f"stops at >= {CAMPAIGN['min_filled_orders']} filled orders over >= {CAMPAIGN['min_distinct_utc_days']} days "
        f"or after {CAMPAIGN['max_days']} days. Profit stays hidden until then.")
    factory = collector_factory or (lambda: Collector(
        conn, KalshiPublicClient(), mode="live", note="holdout2 campaign", log=log,
        proxy_client=CoinbaseTickerClient()))
    last_progress = None
    while True:
        if (clock() - started) >= CAMPAIGN["max_days"] * 86400 * S_US:
            log("7 days elapsed: stopping.")
            break
        t0 = clock()
        try:
            n = factory().run(duration_s=check_every_s, status_every_s=600)
        except Exception as e:     # keep recording through unexpected errors; they are logged
            log(f"collector error: {type(e).__name__}: {e}; restarting in 30 s")
            _check(conn, "collector_error", {"error": f"{type(e).__name__}: {e}"})
            sleeper(30)
            continue
        if n is not None and clock() - t0 < (check_every_s - 30) * S_US and collector_factory is None:
            log("stopped by user (Ctrl+C). Run the same command again to resume this campaign.")
            return None
        h = health(conn, max(t0, started), clock())
        _check(conn, "health", h)
        log(f"[health {h['status']}] " + json.dumps({k: h[k] for k in ("gap_seconds", "rounds_closed",
            "rounds_with_official_settlement", "seconds_since_last_orderbook", "warnings")}))
        if last_progress is None or clock() - last_progress >= progress_every_s * S_US:
            last_progress = clock()
            p = progress(conn, rules_dir, started, clock())
            _check(conn, "progress", p, clock())
            log("[progress, counts only] " + json.dumps(p))
            if p["checkpoint_met"]:
                log("checkpoint met: stopping.")
                break
    out = report(conn, rules_dir, at_us=clock())
    path = os.path.splitext(os.path.abspath(db_path))[0] + "_report.json"
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        json.dump(out, f, indent=2, default=str)
        f.write("\n")
    log(f"final report written to {path}")
    return out
