"""Recorder. `handle(resp)` is the single entry point that turns an HTTP response into rows,
used identically by the live poller and by fixture ingestion (so tests exercise live code).

Rules it follows:
  * every response is stored raw first, then normalized
  * receipt time (resp.recv_us) is the only timestamp used for visibility
  * a failed poll produces an error/gap event and NO quote row - nothing is carried forward
  * settlement is written once, at first observation; a later disagreement is logged, not applied
  * the Coinbase ticker is a labeled SPOT PROXY: stored only if fresh, never used for settlement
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
                 sleeper=time.sleep, log=print, note=None, proxy_client=None):
        self.conn, self.client, self.cfg, self.clock, self.sleeper, self.log = conn, client, cfg, clock, sleeper, log
        self.proxy_client = proxy_client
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
        row = c.execute("SELECT MAX(recv_us), MAX(source_ts_us) FROM spot_proxy WHERE source=?",
                        (config.PROXY_SOURCE,)).fetchone()
        self.last_proxy_ok_us, self.last_proxy_src_us = row[0], row[1]
        self.event_fee_checked = {r[0] for r in c.execute(
            "SELECT DISTINCT key FROM fee_observations WHERE scope='event_fee_changes'")}
        self.pending_event_fee = set()
        self.last_fee_refresh_us = None
        r = c.execute("SELECT fee_type, fee_multiplier FROM fee_observations WHERE scope='series' "
                      "ORDER BY recv_us DESC LIMIT 1").fetchone()
        self.fee_regime = (r[0], r[1]) if r else None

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
        kind = endpoint_kind(resp.path, resp.host)
        if resp.status == 429:
            ra = resp.headers.get("retry-after")
            wait = float(ra) if ra and ra.replace(".", "", 1).isdigit() else self.cfg.rate_limit_backoff_s
            self.backoff_until_us[kind] = t + int(wait * S)
            self.qe("rate_limited", t, path=resp.path, endpoint=kind, wait_s=wait)
        elif not resp.ok:
            self.qe("http_error" if resp.status else "poll_error", t, ticker=_ticker_from_path(resp.path),
                    path=resp.path, endpoint=kind, status=resp.status, error=resp.error)
        else:
            body = resp.json()
            if body is None:
                self.qe("bad_json", t, path=resp.path, endpoint=kind)
            elif kind == "proxy":
                self._check_skew(resp)
                self._on_proxy(resp, body, raw_id)
            else:
                self._check_skew(resp)
                if resp.path == "/series/KXBTC15M":
                    self._on_series(resp, body, raw_id)
                elif resp.path == "/series/fee_changes":
                    self._on_fee_changes(resp, body, raw_id, "series_fee_changes", config.SERIES_TICKER,
                                         body.get("series_fee_change_arr"))
                elif resp.path == "/events/fee_changes":
                    ev = resp.params.get("event_ticker")
                    self._on_fee_changes(resp, body, raw_id, "event_fee_changes", ev, body.get("event_fee_changes"))
                    self.event_fee_checked.add(ev)
                    self.pending_event_fee.discard(ev)
                elif resp.path == "/markets":
                    self._on_list(resp, body, raw_id)
                elif resp.path.endswith("/orderbook"):
                    self._on_orderbook(resp, body, raw_id)
                elif resp.path.startswith("/markets/"):
                    m = body.get("market")
                    if m:
                        self._observe_market(parse_market(m), resp, raw_id, as_quote=False)
        self._tick(t)
        self.conn.commit()

    # ------------------------------------------------------------------ spot proxy
    def _reject_proxy(self, t, reason, **detail):
        self.qe("proxy_rejected", t, reason=reason, **detail)

    def _on_proxy(self, resp, body, raw_id):
        t, cfg = resp.recv_us, self.cfg
        try:
            price = float(body["price"])
            src = iso_to_us(body["time"])
            bid = float(body["bid"]) if body.get("bid") not in (None, "") else None
            ask = float(body["ask"]) if body.get("ask") not in (None, "") else None
            trade_id = int(body["trade_id"]) if body.get("trade_id") is not None else None
        except (KeyError, TypeError, ValueError) as e:
            return self._reject_proxy(t, "bad_payload", error=f"{type(e).__name__}: {e}")
        if not price > 0 or src is None:
            return self._reject_proxy(t, "bad_payload", price=price)
        age = t - src
        if age < -cfg.proxy_future_tolerance_s * S:
            return self._reject_proxy(t, "source_time_in_future", source_time=us_to_iso(src), age_s=age / S)
        if age > cfg.proxy_stale_s * S:
            return self._reject_proxy(t, "stale", source_time=us_to_iso(src), age_s=round(age / S, 3))
        if self.last_proxy_src_us is not None and src < self.last_proxy_src_us:
            return self._reject_proxy(t, "out_of_order", source_time=us_to_iso(src),
                                      latest_source_time=us_to_iso(self.last_proxy_src_us))
        if self.last_proxy_ok_us is not None and t - self.last_proxy_ok_us > cfg.proxy_gap_after_s * S:
            self.qe("proxy_gap", t, start_us=self.last_proxy_ok_us, end_us=t,
                    seconds=round((t - self.last_proxy_ok_us) / S, 3))
        self.conn.execute(
            "INSERT INTO spot_proxy(source, price, bid, ask, trade_id, source_ts_us, recv_us, source_age_ms, raw_id) "
            "VALUES (?,?,?,?,?,?,?,?,?)",
            (config.PROXY_SOURCE, price, bid, ask, trade_id, src, t, age / 1000.0, raw_id))
        self.last_proxy_ok_us, self.last_proxy_src_us = t, src

    # ------------------------------------------------------------------ fee regime
    def _on_series(self, resp, body, raw_id):
        s = body.get("series") or {}
        regime = (s.get("fee_type"), s.get("fee_multiplier"))
        self.conn.execute("INSERT INTO fee_observations(recv_us, raw_id, scope, key, fee_type, fee_multiplier) "
                          "VALUES (?,?,?,?,?,?)", (resp.recv_us, raw_id, "series", config.SERIES_TICKER, *regime))
        if self.fee_regime is not None and regime != self.fee_regime:
            self.qe("fee_regime_changed", resp.recv_us, before=list(self.fee_regime), now=list(regime))
        if regime != ("quadratic", 1) and regime != ("quadratic", 1.0):
            self.qe("fee_regime_unexpected", resp.recv_us, once=True, fee_type=regime[0], fee_multiplier=regime[1])
        self.fee_regime = regime

    def _on_fee_changes(self, resp, body, raw_id, scope, key, arr):
        self.conn.execute("INSERT INTO fee_observations(recv_us, raw_id, scope, key, changes_json) VALUES (?,?,?,?,?)",
                          (resp.recv_us, raw_id, scope, key, json.dumps(arr, sort_keys=True)))
        if arr:
            self.qe("fee_change_listed", resp.recv_us, ticker=key if scope == "event_fee_changes" else None,
                    scope=scope, changes=arr)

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
            ev = mk["event_ticker"]
            if ev and ev not in self.event_fee_checked:
                self.pending_event_fee.add(ev)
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
        if not self._backing_off("fees"):
            if self.last_fee_refresh_us is None or cycle_start - self.last_fee_refresh_us >= self.cfg.fee_refresh_s * S:
                self.last_fee_refresh_us = cycle_start
                self.handle(self.client.get("/series/KXBTC15M"))
                self.handle(self.client.get("/series/fee_changes", {"series_ticker": config.SERIES_TICKER,
                                                                     "show_historical": "true"}))
            for ev in sorted(self.pending_event_fee):
                if self._backing_off("fees"):
                    break
                self.handle(self.client.get("/events/fee_changes", {"event_ticker": ev}))
        # Spot PROXY last: it never gates Kalshi polling, and lands ~0.1-0.2 s after the orderbook read.
        if self.proxy_client is not None and self.cfg.proxy_enabled and not self._backing_off("proxy"):
            self.handle(self.proxy_client.ticker())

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
        p = c.execute("SELECT price, source_ts_us FROM spot_proxy ORDER BY recv_us DESC LIMIT 1").fetchone()
        if p is not None:
            parts.append(f"PROXY coinbase {p[0]:.2f} (src age {(self.clock() - p[1]) / S:.1f}s)")
        nq = c.execute("SELECT COUNT(*) FROM quality_events WHERE run_id=?", (self.run_id,)).fetchone()[0]
        parts.append(f"pending_settle={len(self.pending_settlements(self.clock()))} quality_events={nq}")
        return " | ".join(parts)


def endpoint_kind(path, host=config.KALSHI_HOST):
    """Rate-limit / reporting bucket for a request."""
    if host == config.COINBASE_HOST:
        return "proxy"
    if path == "/markets":
        return "list"
    if path.endswith("/orderbook"):
        return "book"
    if path.startswith("/markets/"):
        return "market"
    return "fees"


def _ticker_from_path(path):
    parts = path.strip("/").split("/")
    return parts[1] if len(parts) >= 2 and parts[0] == "markets" else None


# ---------------------------------------------------------------------- capture files
def response_to_record(resp):
    return {"host": resp.host, "path": resp.path, "params": resp.params, "status": resp.status, "sent_utc": us_to_iso(resp.sent_us),
            "recv_utc": us_to_iso(resp.recv_us), "headers": resp.headers, "body": resp.body_text,
            "error": resp.error}


def record_to_response(rec):
    from .timeutil import http_date_to_us
    return Response(path=rec["path"], params=rec.get("params") or {}, status=rec.get("status"),
                    body_text=rec.get("body"), sent_us=iso_to_us(rec["sent_utc"]), recv_us=iso_to_us(rec["recv_utc"]),
                    http_date_us=http_date_to_us((rec.get("headers") or {}).get("date")),
                    headers=rec.get("headers") or {}, error=rec.get("error"),
                    host=rec.get("host", config.KALSHI_HOST))


def read_capture(path):
    with open(path, "r", encoding="utf-8") as f:
        return [json.loads(line) for line in f if line.strip()]


def ingest_capture(conn, records, cfg=config.DEFAULT, note=None):
    """Feed recorded responses through the same handler the live poller uses. A change in the optional
    "session" field starts a new collector run, mirroring a real stop/start."""
    first = iso_to_us(records[0]["recv_utc"]) if records else 0
    col, prev, session = None, None, object()
    for rec in records:
        resp = record_to_response(rec)
        if prev is not None and resp.recv_us < prev:
            raise ValueError("capture records must be in receipt-time order")
        if col is None or rec.get("session") != session:
            if col is not None:
                end_run(conn, col.run_id, prev)
            session = rec.get("session")
            col = Collector(conn, client=None, cfg=cfg, mode="fixture", clock=(lambda v: (lambda: v))(resp.sent_us),
                            note=note)
        prev = resp.recv_us
        col.clock = (lambda v: (lambda: v))(resp.recv_us)
        col.handle(resp)
    if col is None:
        col = Collector(conn, client=None, cfg=cfg, mode="fixture", clock=lambda: first, note=note)
    end_run(conn, col.run_id, prev if prev is not None else first)
    return col
