"""Recorder. `handle(resp)` is the single entry point that turns an HTTP response into rows,
used identically by the live poller and by fixture ingestion (so tests exercise live code).

Rules it follows:
  * every response is stored raw first, then normalized
  * receipt time (resp.recv_us) is the only timestamp used for visibility
  * a failed poll produces an error/gap event and NO quote row - nothing is carried forward
  * settlement is written once, at first observation; a later disagreement is logged, not applied
"""
import json
import time
from dataclasses import asdict

from . import __version__, config
from .db import end_run, insert_raw, start_run
from .kalshi_client import Response
from .parse import parse_market, parse_orderbook
from .timeutil import iso_to_us, now_us, us_to_iso

S = 1_000_000


class Collector:
    def __init__(self, conn, client=None, cfg=config.DEFAULT, mode="live", clock=now_us,
                 sleeper=time.sleep, log=print, note=None):
        self.conn, self.client, self.cfg, self.clock, self.sleeper, self.log = conn, client, cfg, clock, sleeper, log
        self.run_id = start_run(conn, mode, clock(), __version__, asdict(cfg), note)
        self._load_state()

    # ------------------------------------------------------------------ state
    def _load_state(self):
        c = self.conn
        self.contracts = {r["ticker"]: dict(r) for r in c.execute("SELECT * FROM contracts")}
        self.targets = {r["ticker"]: r["floor_strike"] for r in c.execute("SELECT ticker, floor_strike FROM targets")}
        self.settled = {r["ticker"]: dict(r) for r in c.execute("SELECT * FROM settlements")}
        self.flagged = {(r["kind"], r["ticker"]) for r in c.execute("SELECT DISTINCT kind, ticker FROM quality_events")}
        row = c.execute("SELECT MAX(recv_us) FROM raw_responses WHERE http_status=200 AND "
                        "(path='/markets' OR path LIKE '%/orderbook')").fetchone()
        self.last_data_ok_us = row[0]
        self.last_list_attempt_us = None
        self.open_tickers = set()
        self.last_settle_poll = {}
        self.last_skew_flag_us = None
        self.last_cache_flag_us = None
        self.backoff_until_us = {}   # endpoint kind -> time; list and orderbook are rate-limited separately

    # ------------------------------------------------------------------ helpers
    def qe(self, kind, at_us, ticker=None, start_us=None, end_us=None, once=False, **detail):
        if once:
            if (kind, ticker) in self.flagged:
                return
        self.flagged.add((kind, ticker))
        self.conn.execute(
            "INSERT INTO quality_events(run_id, detected_us, kind, ticker, start_us, end_us, detail_json) "
            "VALUES (?,?,?,?,?,?,?)",
            (self.run_id, at_us, kind, ticker, start_us, end_us, json.dumps(detail, sort_keys=True)))

    def _check_gap(self, now):
        """Called on every successful list/orderbook response; also catches downtime between runs."""
        last = self.last_data_ok_us
        if last is not None and now - last > self.cfg.gap_after_s * S:
            self.qe("gap", now, start_us=last, end_us=now, seconds=round((now - last) / S, 3),
                    note="no successful market-data response in this interval; no quotes exist for it")
        self.last_data_ok_us = now

    def _check_skew(self, resp):
        if resp.from_cache:
            # A CDN hit carries an old Date header by design; that is staleness, not clock skew.
            if self.last_cache_flag_us is None or resp.recv_us - self.last_cache_flag_us > 60 * S:
                self.last_cache_flag_us = resp.recv_us
                self.qe("cached_response", resp.recv_us, path=resp.path, age=resp.headers.get("age"),
                        x_cache=resp.headers.get("x-cache"))
            return
        if resp.http_date_us is None:
            return
        lo = resp.http_date_us - self.cfg.clock_skew_warn_s * S
        hi = resp.http_date_us + S + self.cfg.clock_skew_warn_s * S + resp.latency_ms * 1000
        if not (lo <= resp.recv_us <= hi):
            if self.last_skew_flag_us is None or resp.recv_us - self.last_skew_flag_us > 60 * S:
                self.last_skew_flag_us = resp.recv_us
                self.qe("clock_skew", resp.recv_us, recv=us_to_iso(resp.recv_us),
                        http_date=us_to_iso(resp.http_date_us))

    # ------------------------------------------------------------------ handling
    def handle(self, resp: Response):
        raw_id = insert_raw(self.conn, self.run_id, resp)
        t = resp.recv_us
        if resp.status == 429:
            ra = resp.headers.get("retry-after")
            wait = float(ra) if ra and ra.replace(".", "", 1).isdigit() else self.cfg.rate_limit_backoff_s
            self.backoff_until_us[_kind(resp.path)] = t + int(wait * S)
            self.qe("rate_limited", t, path=resp.path, wait_s=wait)
        elif not resp.ok:
            self.qe("http_error" if resp.status else "poll_error", t,
                    ticker=_ticker_from_path(resp.path), path=resp.path, status=resp.status, error=resp.error)
        else:
            body = resp.json()
            if body is None:
                self.qe("bad_json", t, path=resp.path)
            else:
                self._check_skew(resp)
                if resp.path == "/markets":
                    self._on_list(resp, body, raw_id)
                elif resp.path.endswith("/orderbook"):
                    self._on_orderbook(resp, body, raw_id)
                elif resp.path.startswith("/markets/"):
                    m = body.get("market")
                    if m:
                        self._observe_market(parse_market(m), resp, raw_id, as_quote=False)
        self._tick(t)
        self.conn.commit()

    def _on_list(self, resp, body, raw_id):
        t = resp.recv_us
        self._check_gap(t)
        seen = set()
        for m in body.get("markets") or []:
            mk = parse_market(m)
            if not (mk["ticker"] or "").startswith(config.SERIES_TICKER + "-"):
                self.qe("foreign_market_ignored", t, ticker=mk["ticker"])
                continue
            self._observe_market(mk, resp, raw_id, as_quote=True)
            if resp.params.get("status") == "open":
                seen.add(mk["ticker"])
        if resp.params.get("status") == "open":
            if seen != self.open_tickers:
                self.qe("rollover", t, opened=sorted(seen - self.open_tickers),
                        closed=sorted(self.open_tickers - seen))
            if not seen:
                self.qe("no_open_contract", t)
            self.open_tickers = seen
        if body.get("cursor") and len(body.get("markets") or []) >= int(resp.params.get("limit", 10**9)):
            self.qe("list_truncated", t, cursor=body.get("cursor"))

    def _observe_market(self, mk, resp, raw_id, as_quote):
        t, tk = resp.recv_us, mk["ticker"]
        if tk not in self.contracts:
            row = dict(ticker=tk, series_ticker=config.SERIES_TICKER, event_ticker=mk["event_ticker"],
                       open_time_us=mk["open_time_us"], close_time_us=mk["close_time_us"],
                       expected_expiration_us=mk["expected_expiration_us"],
                       latest_expiration_us=mk["latest_expiration_us"], strike_type=mk["strike_type"],
                       first_seen_us=t, first_seen_raw_id=raw_id)
            self.conn.execute(f"INSERT INTO contracts({','.join(row)}) VALUES ({','.join('?' * len(row))})",
                              tuple(row.values()))
            self.contracts[tk] = row
        else:
            known = self.contracts[tk]
            for k in ("open_time_us", "close_time_us"):
                if mk[k] is not None and known[k] != mk[k]:
                    self.qe("contract_changed", t, ticker=tk, once=False, field=k,
                            first_seen=us_to_iso(known[k]), now=us_to_iso(mk[k]))
        # target
        if mk["floor_strike"] is None:
            if tk not in self.targets:
                self.qe("target_missing", t, ticker=tk, once=True)
        elif tk not in self.targets:
            self.conn.execute("INSERT INTO targets(ticker, floor_strike, cap_strike, first_seen_us, raw_id) "
                              "VALUES (?,?,?,?,?)", (tk, mk["floor_strike"], mk["cap_strike"], t, raw_id))
            self.targets[tk] = mk["floor_strike"]
        elif self.targets[tk] != mk["floor_strike"]:
            self.qe("target_changed", t, ticker=tk, first=self.targets[tk], now=mk["floor_strike"])
        # quote (only from the open-markets list; post-close snapshots are not tradeable quotes)
        if as_quote and mk["status"] in ("active", "open"):
            self._insert_quote(tk, "market", resp, raw_id, mk, mk["exch_updated_us"], mk["status"], None)
        # settlement
        if mk["result"]:
            self._observe_settlement(mk, resp, raw_id)

    def _observe_settlement(self, mk, resp, raw_id):
        t, tk = resp.recv_us, mk["ticker"]
        if tk in self.settled:
            if self.settled[tk]["result"] != mk["result"]:
                self.qe("settlement_changed", t, ticker=tk, first=self.settled[tk]["result"], now=mk["result"])
            return
        row = dict(ticker=tk, result=mk["result"], settlement_value=mk["settlement_value"],
                   expiration_value=mk["expiration_value"], settlement_ts_us=mk["settlement_ts_us"],
                   status=mk["status"], first_observed_us=t, raw_id=raw_id)
        self.conn.execute(f"INSERT INTO settlements({','.join(row)}) VALUES ({','.join('?' * len(row))})",
                          tuple(row.values()))
        self.settled[tk] = row
        close = self.contracts[tk]["close_time_us"]
        if close is not None and t - close > self.cfg.late_settlement_s * S:
            self.qe("settlement_late", t, ticker=tk, start_us=close, end_us=t,
                    lag_s=round((t - close) / S, 3),
                    exchange_settlement_ts=us_to_iso(mk["settlement_ts_us"]))

    def _on_orderbook(self, resp, body, raw_id):
        self._check_gap(resp.recv_us)
        tk = _ticker_from_path(resp.path)
        if tk not in self.contracts:
            self.qe("orderbook_unknown_contract", resp.recv_us, ticker=tk)
            return
        ob = parse_orderbook(body)
        levels = json.dumps({"yes_bids": ob["yes_bids"], "no_bids": ob["no_bids"]}, separators=(",", ":"))
        self._insert_quote(tk, "orderbook", resp, raw_id, ob["top"], None, None, levels)

    def _insert_quote(self, tk, source, resp, raw_id, top, exch_us, status, levels):
        self.conn.execute(
            "INSERT INTO quotes(ticker, source, recv_us, content_us, from_cache, raw_id, latency_ms, http_date_us,"
            " exch_updated_us, status, yes_bid, yes_bid_size, yes_ask, yes_ask_size, no_bid, no_bid_size, no_ask,"
            " no_ask_size, levels_json) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (tk, source, resp.recv_us, resp.content_us, int(resp.from_cache), raw_id, resp.latency_ms, resp.http_date_us, exch_us, status,
             top.get("yes_bid"), top.get("yes_bid_size"), top.get("yes_ask"), top.get("yes_ask_size"),
             top.get("no_bid"), top.get("no_bid_size"), top.get("no_ask"), top.get("no_ask_size"), levels))

    def _tick(self, now):
        """Time-driven flags that do not depend on a specific response."""
        for tk, c in self.contracts.items():
            close = c["close_time_us"]
            if tk in self.settled or close is None or now < close:
                continue
            if now - close > self.cfg.late_settlement_s * S:
                self.qe("settlement_overdue", now, ticker=tk, once=True, since=us_to_iso(close))
            if now - close > self.cfg.settle_give_up_s * S:
                self.qe("settlement_unobserved", now, ticker=tk, once=True)

    # ------------------------------------------------------------------ live polling
    def pending_settlements(self, now):
        return sorted(tk for tk, c in self.contracts.items()
                      if tk not in self.settled and c["close_time_us"] is not None and c["close_time_us"] <= now
                      and now - c["close_time_us"] <= self.cfg.settle_give_up_s * S)

    def _need_list(self, now):
        """Uncached list calls are rate-limited (seen live), so poll the list only as often as needed."""
        if not self.open_tickers or self.last_list_attempt_us is None:
            return True
        for tk in self.open_tickers:
            close = self.contracts[tk]["close_time_us"]
            if close is None or now >= close or tk not in self.targets:
                return True   # rollover in progress or target not yet published
        return now - self.last_list_attempt_us >= self.cfg.list_interval_s * S

    def _backing_off(self, kind):
        return self.clock() < self.backoff_until_us.get(kind, 0)

    def cycle(self):
        cycle_start = self.clock()   # schedule from the cycle start so request latency doesn't drift cadence
        if self._need_list(self.clock()) and not self._backing_off("list"):
            self.last_list_attempt_us = self.clock()
            # /markets is CDN-cached (max-age=15). min_close_ts is a documented filter; a per-second value
            # both excludes already-closed contracts and gives a fresh cache key so we read origin data.
            self.handle(self.client.get("/markets", {"series_ticker": config.SERIES_TICKER, "status": "open",
                                                     "limit": 10, "min_close_ts": self.clock() // S}))
        for tk in sorted(self.open_tickers):
            if self._backing_off("book"):
                break
            close = self.contracts[tk]["close_time_us"]
            if close is not None and self.clock() >= close:
                continue  # past cutoff: no tradeable quote can exist
            self.handle(self.client.get(f"/markets/{tk}/orderbook", {"depth": self.cfg.orderbook_depth}))
        for tk in self.pending_settlements(self.clock()):
            if cycle_start - self.last_settle_poll.get(tk, 0) >= self.cfg.settle_poll_s * S:
                if self._backing_off("market"):
                    break
                self.last_settle_poll[tk] = cycle_start
                self.handle(self.client.get(f"/markets/{tk}"))

    def run(self, duration_s=None, max_cycles=None, status_every_s=30.0):
        start = self.clock()
        n, last_status = 0, 0
        interval_us = int(self.cfg.poll_interval_s * S)
        try:
            while True:
                t0 = self.clock()
                if duration_s is not None and t0 - start >= duration_s * S:
                    break
                if max_cycles is not None and n >= max_cycles:
                    break
                self.cycle()
                n += 1
                if self.clock() - last_status >= status_every_s * S:
                    last_status = self.clock()
                    self.log(self.status_line())
                sleep_us = interval_us - (self.clock() - t0)
                if sleep_us > 0:
                    self.sleeper(sleep_us / S)
        except KeyboardInterrupt:
            self.log("stopping (Ctrl+C)")
        finally:
            end_run(self.conn, self.run_id, self.clock())
        return n

    def status_line(self):
        c = self.conn
        parts = [us_to_iso(self.clock())]
        for tk in sorted(self.open_tickers):
            q = c.execute("SELECT * FROM quotes WHERE ticker=? AND source='orderbook' ORDER BY recv_us DESC LIMIT 1",
                          (tk,)).fetchone()
            close = self.contracts[tk]["close_time_us"]
            left = (close - self.clock()) / S if close else float("nan")
            bid = f"{q['yes_bid']}x{q['yes_bid_size']}" if q and q["yes_bid"] is not None else "none"
            ask = f"{q['yes_ask']}x{q['yes_ask_size']}" if q and q["yes_ask"] is not None else "none"
            parts.append(f"{tk} target={self.targets.get(tk)} left={left:.0f}s yes bid {bid} / ask {ask}")
        if not self.open_tickers:
            parts.append("no open contract")
        nq = c.execute("SELECT COUNT(*) FROM quality_events WHERE run_id=?", (self.run_id,)).fetchone()[0]
        parts.append(f"pending_settle={len(self.pending_settlements(self.clock()))} quality_events={nq}")
        return " | ".join(parts)


def _kind(path):
    if path == "/markets":
        return "list"
    return "book" if path.endswith("/orderbook") else "market"


def _ticker_from_path(path):
    parts = path.strip("/").split("/")
    return parts[1] if len(parts) >= 2 and parts[0] == "markets" else None


# ---------------------------------------------------------------------- capture files
def response_to_record(resp):
    return {"path": resp.path, "params": resp.params, "status": resp.status, "sent_utc": us_to_iso(resp.sent_us),
            "recv_utc": us_to_iso(resp.recv_us), "headers": resp.headers, "body": resp.body_text,
            "error": resp.error}


def record_to_response(rec):
    from .timeutil import http_date_to_us
    return Response(path=rec["path"], params=rec.get("params") or {}, status=rec.get("status"),
                    body_text=rec.get("body"), sent_us=iso_to_us(rec["sent_utc"]), recv_us=iso_to_us(rec["recv_utc"]),
                    http_date_us=http_date_to_us((rec.get("headers") or {}).get("date")),
                    headers=rec.get("headers") or {}, error=rec.get("error"))


def read_capture(path):
    with open(path, "r", encoding="utf-8") as f:
        return [json.loads(line) for line in f if line.strip()]


def ingest_capture(conn, records, cfg=config.DEFAULT, note=None):
    """Feed recorded responses through the same handler the live poller uses."""
    first = iso_to_us(records[0]["recv_utc"]) if records else 0
    col = Collector(conn, client=None, cfg=cfg, mode="fixture", clock=lambda: first, note=note)
    prev = None
    for rec in records:
        resp = record_to_response(rec)
        if prev is not None and resp.recv_us < prev:
            raise ValueError("capture records must be in receipt-time order")
        prev = resp.recv_us
        col.clock = (lambda v: (lambda: v))(resp.recv_us)
        col.handle(resp)
    end_run(conn, col.run_id, prev if prev is not None else first)
    return col
