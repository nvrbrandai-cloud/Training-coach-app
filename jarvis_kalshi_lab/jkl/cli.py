"""Command line entry point:  python -m jkl <command> ..."""
import argparse
import json
import os
import sys

from . import config
from .db import connect


def _db(args):
    d = os.path.dirname(os.path.abspath(args.db))
    os.makedirs(d, exist_ok=True)
    return connect(args.db)


def cmd_init_db(args):
    _db(args).close()
    print(f"initialized {args.db}")


def cmd_collect(args):
    from .collector import Collector
    from .kalshi_client import CoinbaseTickerClient, KalshiPublicClient
    cfg = config.Config(poll_interval_s=args.interval, proxy_enabled=not args.no_proxy)
    conn = _db(args)
    proxy = None if args.no_proxy else CoinbaseTickerClient(timeout_s=cfg.http_timeout_s)
    col = Collector(conn, KalshiPublicClient(timeout_s=cfg.http_timeout_s), cfg=cfg, mode="live",
                    note="live public GET collector" + ("" if args.no_proxy else " + Coinbase BTC-USD spot proxy"),
                    proxy_client=proxy)
    dur = args.minutes * 60 if args.minutes else None
    print(f"collecting KXBTC15M into {args.db} (run {col.run_id}); Ctrl+C to stop")
    n = col.run(duration_s=dur, max_cycles=args.cycles, status_every_s=args.status_every)
    print(f"done: {n} cycles")
    _print_run_counts(conn, col.run_id)


def _print_run_counts(conn, run_id):
    q = lambda sql: conn.execute(sql, (run_id,)).fetchone()[0]
    print(json.dumps({
        "run_id": run_id,
        "http_responses": q("SELECT COUNT(*) FROM raw_responses WHERE run_id=?"),
        "http_ok": q("SELECT COUNT(*) FROM raw_responses WHERE run_id=? AND http_status=200"),
        "quotes": q("SELECT COUNT(*) FROM quotes q JOIN raw_responses r USING(raw_id) WHERE r.run_id=?"),
        "quality_events": q("SELECT COUNT(*) FROM quality_events WHERE run_id=?"),
    }, indent=2))


def cmd_ingest(args):
    from .collector import ingest_capture, read_capture
    conn = _db(args)
    col = ingest_capture(conn, read_capture(args.fixture), note=f"fixture {os.path.basename(args.fixture)}")
    print(f"ingested {args.fixture} as run {col.run_id}")
    _print_run_counts(conn, col.run_id)


def cmd_replay(args):
    from .replay import parse_time_arg, replay, summarize
    conn = _db(args)
    steps = list(replay(conn, parse_time_arg(args.start), parse_time_arg(args.end), args.step, args.source))
    summary, rows = summarize(conn, steps, args.source)
    if args.out:
        with open(args.out, "w", encoding="utf-8", newline="\n") as f:
            for r in rows:
                f.write(json.dumps(r, sort_keys=True) + "\n")
        summary["steps_written_to"] = args.out
    print(json.dumps(summary, indent=2))


def cmd_quality(args):
    conn = _db(args)
    from .timeutil import us_to_iso
    rows = conn.execute("SELECT * FROM quality_events ORDER BY detected_us, qe_id").fetchall()
    if args.kind:
        rows = [r for r in rows if r["kind"] == args.kind]
    for r in rows[-args.limit:]:
        print(us_to_iso(r["detected_us"]), r["kind"], r["ticker"] or "-", r["detail_json"])
    print(f"({len(rows)} events)")


def cmd_proxy_check(args):
    from .proxycheck import proxy_check
    r = proxy_check(_db(args))
    if not args.rounds:
        r.pop("rounds")
    print(json.dumps(r, indent=2))


def cmd_run_report(args):
    from .report import run_report
    print(json.dumps(run_report(_db(args), args.run_id), indent=2))


def cmd_freeze(args):
    from .evaluate import freeze
    rec = freeze(args.rules)
    print(json.dumps(rec, indent=2))


def cmd_evaluate(args):
    from .evaluate import evaluate
    r = evaluate(_db(args), args.rules, mode=args.mode)
    if not args.rounds:
        r.pop("round_detail")
    print(json.dumps(r, indent=2, default=str))


def cmd_campaign(args):
    from . import campaign as cp
    if args.action == "run":
        try:
            cp.run(args.db, args.rules, check_every_s=args.check_every_min * 60,
                   progress_every_s=args.progress_every_h * 3600)
        except KeyboardInterrupt:
            print("stopped by user (Ctrl+C). Run the same command again to resume this campaign.")
        return
    conn = _db(args)
    started = cp.init(conn)
    cp.guard(conn, args.rules)
    if args.action == "status":
        from .timeutil import now_us
        out = {"campaign": cp.CAMPAIGN, "health_last_hour": cp.health(conn, max(started, now_us() - 3600 * 10**6)),
               "progress_counts_only": cp.progress(conn, args.rules, started)}
        cp._check(conn, "status", out["progress_counts_only"])
        print(json.dumps(out, indent=2))
    else:
        out = cp.report(conn, args.rules)
        if not args.rounds:
            out.pop("round_detail")
        print(json.dumps(out, indent=2, default=str))


def cmd_make_fixtures(args):
    from .sim import write_fixtures
    os.makedirs(args.out, exist_ok=True)
    for p in write_fixtures(args.out):
        print("wrote", p)


def main(argv=None):
    p = argparse.ArgumentParser(prog="jkl", description="Jarvis Kalshi Lab - KXBTC15M recorder (public GET only)")
    sub = p.add_subparsers(dest="cmd", required=True)

    def add(name, fn, db=True):
        sp = sub.add_parser(name)
        if db:
            sp.add_argument("--db", default=os.path.join("data", "kxbtc15m.sqlite"))
        sp.set_defaults(fn=fn)
        return sp

    add("init-db", cmd_init_db)
    sp = add("collect", cmd_collect)
    sp.add_argument("--minutes", type=float, default=None, help="stop after N minutes (default: until Ctrl+C)")
    sp.add_argument("--cycles", type=int, default=None, help="stop after N poll cycles")
    sp.add_argument("--interval", type=float, default=config.DEFAULT.poll_interval_s)
    sp.add_argument("--status-every", type=float, default=30.0)
    sp.add_argument("--no-proxy", action="store_true", help="do not poll the Coinbase BTC-USD spot proxy")
    sp = add("ingest-fixture", cmd_ingest)
    sp.add_argument("--fixture", required=True)
    sp = add("replay", cmd_replay)
    sp.add_argument("--start", help="UTC, e.g. 2026-12-01T22:00:00Z")
    sp.add_argument("--end")
    sp.add_argument("--step", type=float, default=1.0)
    sp.add_argument("--source", choices=["orderbook", "market"], default="orderbook")
    sp.add_argument("--out", help="write every step as JSONL")
    sp = add("quality", cmd_quality)
    sp.add_argument("--kind")
    sp.add_argument("--limit", type=int, default=50)
    sp = add("proxy-check", cmd_proxy_check)
    sp.add_argument("--rounds", action="store_true", help="include every round, not just the summary")
    sp = add("run-report", cmd_run_report)
    sp.add_argument("--run-id", type=int, default=None, help="default: the latest live run")
    sp = add("freeze", cmd_freeze, db=False)
    sp.add_argument("--rules", default="rules")
    sp = add("evaluate", cmd_evaluate)
    sp.add_argument("--rules", default="rules")
    sp.add_argument("--mode", choices=["holdout", "diagnostic"], default="holdout")
    sp.add_argument("--rounds", action="store_true", help="include per-round detail")
    sp = add("campaign", cmd_campaign)
    sp.add_argument("action", choices=["run", "status", "report"],
                    help="run: collect until checkpoint or 7 days, then report; status: health + fill counts only; "
                         "report: final report (refused before the stop condition)")
    sp.add_argument("--rules", default="rules")
    sp.add_argument("--check-every-min", type=float, default=60.0)
    sp.add_argument("--progress-every-h", type=float, default=6.0)
    sp.add_argument("--rounds", action="store_true")
    sp = add("make-fixtures", cmd_make_fixtures, db=False)
    sp.add_argument("--out", default=os.path.join("tests", "fixtures"))
    args = p.parse_args(argv)
    args.fn(args)
    return 0


if __name__ == "__main__":
    sys.exit(main())
