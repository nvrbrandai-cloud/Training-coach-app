"""Per-run operational report, computed from the recorded rows (deterministic, read-only).

  * requests / 200s / 429s / other errors per endpoint kind (list, book, market, fees, proxy)
  * for each contract that opened during the run: open time -> first listed (ticker detection)
    -> target first seen -> first orderbook quote -> first USABLE quote
    (usable = orderbook quote received before cutoff, both YES bid and YES ask present, content age <= stale limit)
  * backoff isolation: after each 429, did OTHER endpoints keep succeeding inside that endpoint's backoff
    window (isolation exercised), and did the limited endpoint stay quiet (backoff respected)?
  * proxy acceptance and rejections by reason, fee-regime observations
"""
import json

from . import config
from .collector import endpoint_kind
from .timeutil import us_to_iso

S = 1_000_000


def _pct(xs, p):
    xs = sorted(xs)
    return xs[min(len(xs) - 1, int(len(xs) * p))] if xs else None


def run_report(conn, run_id=None, cfg=config.DEFAULT):
    if run_id is None:
        row = conn.execute("SELECT run_id FROM runs WHERE mode='live' ORDER BY run_id DESC LIMIT 1").fetchone() \
            or conn.execute("SELECT run_id FROM runs ORDER BY run_id DESC LIMIT 1").fetchone()
        run_id = row[0]
    run = dict(conn.execute("SELECT * FROM runs WHERE run_id=?", (run_id,)).fetchone())
    raws = [dict(r) for r in conn.execute(
        "SELECT raw_id, host, path, sent_us, recv_us, http_status, error, latency_ms FROM raw_responses "
        "WHERE run_id=? ORDER BY recv_us, raw_id", (run_id,))]
    for r in raws:
        r["kind"] = endpoint_kind(r["path"], r["host"])
    span = (raws[0]["sent_us"], raws[-1]["recv_us"]) if raws else (None, None)

    # ---- endpoints
    endpoints = {}
    for r in raws:
        e = endpoints.setdefault(r["kind"], {"requests": 0, "ok_200": 0, "rate_limited_429": 0, "other_errors": 0,
                                             "latency_ms": []})
        e["requests"] += 1
        if r["http_status"] == 200:
            e["ok_200"] += 1
            e["latency_ms"].append(r["latency_ms"])
        elif r["http_status"] == 429:
            e["rate_limited_429"] += 1
        else:
            e["other_errors"] += 1
    for e in endpoints.values():
        lat = e.pop("latency_ms")
        e["latency_ms_p50"] = round(_pct(lat, 0.5), 1) if lat else None
        e["latency_ms_p95"] = round(_pct(lat, 0.95), 1) if lat else None

    # ---- rollovers: detection vs first usable quote
    rollovers = []
    if raws:
        for c in conn.execute("SELECT * FROM contracts WHERE open_time_us >= ? AND open_time_us <= ? "
                              "ORDER BY open_time_us", span):
            tk, op, close = c["ticker"], c["open_time_us"], c["close_time_us"]
            tg = conn.execute("SELECT first_seen_us FROM targets WHERE ticker=?", (tk,)).fetchone()
            fb = conn.execute("SELECT MIN(recv_us) FROM quotes WHERE ticker=? AND source='orderbook'", (tk,)).fetchone()[0]
            fu = conn.execute(
                "SELECT MIN(recv_us) FROM quotes WHERE ticker=? AND source='orderbook' AND yes_bid IS NOT NULL "
                "AND yes_ask IS NOT NULL AND recv_us < ? AND recv_us - content_us <= ?",
                (tk, close, int(cfg.stale_after_s * S))).fetchone()[0]

            def rel(x):
                return round((x - op) / S, 3) if x is not None else None
            rollovers.append({
                "ticker": tk, "open": us_to_iso(op),
                "ticker_first_detected_s_after_open": rel(c["first_seen_us"]),
                "target_first_seen_s_after_open": rel(tg[0] if tg else None),
                "first_orderbook_quote_s_after_open": rel(fb),
                "first_usable_quote_s_after_open": rel(fu),
            })

    # ---- backoff isolation
    events = []
    for q in conn.execute("SELECT detected_us, detail_json FROM quality_events WHERE run_id=? AND kind='rate_limited' "
                          "ORDER BY detected_us, qe_id", (run_id,)):
        d = json.loads(q["detail_json"])
        k = d.get("endpoint") or endpoint_kind(d.get("path", ""))
        t0, t1 = q["detected_us"], q["detected_us"] + int(d.get("wait_s", cfg.rate_limit_backoff_s) * S)
        # count only requests SENT after the 429 arrived, so in-flight responses can't masquerade as isolation
        others_ok = sum(1 for r in raws if r["kind"] != k and t0 < r["sent_us"] < t1 and r["http_status"] == 200)
        same_sent = sum(1 for r in raws if r["kind"] == k and t0 < r["sent_us"] < t1)
        events.append({"at": us_to_iso(t0), "endpoint": k, "wait_s": d.get("wait_s"),
                       "other_endpoints_ok_during_backoff": others_ok,
                       "same_endpoint_requests_during_backoff": same_sent})
    isolation = {
        "rate_limit_events": len(events),
        "isolation_exercised_live": any(e["other_endpoints_ok_during_backoff"] > 0 for e in events),
        "events_with_other_endpoints_ok": sum(1 for e in events if e["other_endpoints_ok_during_backoff"] > 0),
        "backoff_respected": all(e["same_endpoint_requests_during_backoff"] == 0 for e in events),
        "events": events,
    } if run["mode"] == "live" else {
        "rate_limit_events": len(events), "note": f"run mode is '{run['mode']}', not live",
        "isolation_exercised_live": False,
        "events_with_other_endpoints_ok": sum(1 for e in events if e["other_endpoints_ok_during_backoff"] > 0),
        "backoff_respected": all(e["same_endpoint_requests_during_backoff"] == 0 for e in events),
        "events": events}

    # ---- proxy
    acc = [r[0] for r in conn.execute(
        "SELECT p.source_age_ms FROM spot_proxy p JOIN raw_responses r USING(raw_id) WHERE r.run_id=?", (run_id,))]
    rej = {}
    for q in conn.execute("SELECT detail_json FROM quality_events WHERE run_id=? AND kind='proxy_rejected'", (run_id,)):
        reason = json.loads(q[0]).get("reason")
        rej[reason] = rej.get(reason, 0) + 1
    proxy = {"accepted": len(acc), "rejected_by_reason": dict(sorted(rej.items())),
             "source_age_ms_p50": round(_pct(acc, 0.5), 1) if acc else None,
             "source_age_ms_p95": round(_pct(acc, 0.95), 1) if acc else None,
             "proxy_gaps": conn.execute("SELECT COUNT(*) FROM quality_events WHERE run_id=? AND kind='proxy_gap'",
                                        (run_id,)).fetchone()[0]}

    fees = [dict(r) for r in conn.execute(
        "SELECT f.scope, f.key, f.fee_type, f.fee_multiplier, f.changes_json FROM fee_observations f "
        "JOIN raw_responses r USING(raw_id) WHERE r.run_id=? ORDER BY f.recv_us, f.fo_id", (run_id,))]
    qe = {r[0]: r[1] for r in conn.execute(
        "SELECT kind, COUNT(*) FROM quality_events WHERE run_id=? GROUP BY kind ORDER BY kind", (run_id,))}
    return {
        "run_id": run_id, "mode": run["mode"],
        "span": [us_to_iso(span[0]), us_to_iso(span[1])],
        "endpoints": dict(sorted(endpoints.items())),
        "rollovers": rollovers,
        "backoff_isolation": isolation,
        "proxy": proxy,
        "fee_observations": fees,
        "quality_events": qe,
    }
