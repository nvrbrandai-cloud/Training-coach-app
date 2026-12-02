"""Hand-built SYNTHETIC database for milestone-2 tests. Every row goes through the real schema and triggers."""
import json
import os
import shutil
import tempfile

from jkl.db import connect
from jkl.timeutil import iso_to_us

S = 1_000_000
KALSHI, COINBASE = "api.elections.kalshi.com", "api.exchange.coinbase.com"
RULES_SRC = os.path.join(os.path.dirname(__file__), "..", "rules")


class Builder:
    def __init__(self):
        self.c = connect(":memory:")
        self.c.execute("INSERT INTO runs(mode, started_us, code_version, config_json) VALUES ('sim', 0, 't', '{}')")

    def raw(self, t, host=KALSHI, path="/markets"):
        return self.c.execute(
            "INSERT INTO raw_responses(run_id, host, method, path, params_json, sent_us, recv_us, http_status, "
            "latency_ms, headers_json) VALUES (1, ?, 'GET', ?, '{}', ?, ?, 200, 1, '{}')", (host, path, t, t)).lastrowid

    def contract(self, ticker, open_us, target, first_seen_us=None):
        fs = first_seen_us if first_seen_us is not None else open_us
        rid = self.raw(fs)
        self.c.execute("INSERT INTO contracts(ticker, series_ticker, event_ticker, open_time_us, close_time_us, "
                       "strike_type, first_seen_us, first_seen_raw_id) VALUES (?, 'KXBTC15M', ?, ?, ?, "
                       "'greater_or_equal', ?, ?)", (ticker, ticker.rsplit("-", 1)[0], open_us, open_us + 900 * S, fs, rid))
        self.c.execute("INSERT INTO targets(ticker, floor_strike, first_seen_us, raw_id) VALUES (?,?,?,?)",
                       (ticker, target, fs, rid))

    def fees(self, t, event, event_changes="[]", fee_type="quadratic", mult=1.0):
        rid = self.raw(t, path="/series/KXBTC15M")
        self.c.execute("INSERT INTO fee_observations(recv_us, raw_id, scope, key, fee_type, fee_multiplier) "
                       "VALUES (?, ?, 'series', 'KXBTC15M', ?, ?)", (t, rid, fee_type, mult))
        self.c.execute("INSERT INTO fee_observations(recv_us, raw_id, scope, key, changes_json) "
                       "VALUES (?, ?, 'series_fee_changes', 'KXBTC15M', '[]')", (t, rid))
        self.c.execute("INSERT INTO fee_observations(recv_us, raw_id, scope, key, changes_json) "
                       "VALUES (?, ?, 'event_fee_changes', ?, ?)", (t, rid, event, event_changes))

    def book(self, ticker, t, yes_bids, no_bids, content_age_s=0.0):
        """yes_bids/no_bids: [(price, size)] (any order)."""
        rid = self.raw(t, path=f"/markets/{ticker}/orderbook")
        yb = sorted(yes_bids, key=lambda x: -x[0])
        nb = sorted(no_bids, key=lambda x: -x[0])
        self.c.execute(
            "INSERT INTO quotes(ticker, source, recv_us, content_us, raw_id, latency_ms, yes_bid, yes_bid_size, "
            "yes_ask, yes_ask_size, levels_json) VALUES (?, 'orderbook', ?, ?, ?, 1, ?, ?, ?, ?, ?)",
            (ticker, t, t - int(content_age_s * S), rid, yb[0][0] if yb else None, yb[0][1] if yb else None,
             round(1 - nb[0][0], 4) if nb else None, nb[0][1] if nb else None,
             json.dumps({"yes_bids": yb, "no_bids": nb})))

    def proxy_series(self, start_us, end_us, center, wiggle):
        """One tick per second, alternating center +/- wiggle (gives a known sigma)."""
        rid = self.raw(start_us, host=COINBASE, path="/products/BTC-USD/ticker")
        t, k = start_us, 0
        while t <= end_us:
            px = center + (wiggle if k % 2 else -wiggle)
            self.c.execute("INSERT INTO spot_proxy(source, price, source_ts_us, recv_us, source_age_ms, raw_id) "
                           "VALUES ('coinbase_exchange:BTC-USD:ticker', ?, ?, ?, 500, ?)", (px, t - 500_000, t, rid))
            t += S
            k += 1

    def settle(self, ticker, t, result, host=KALSHI):
        rid = self.raw(t, host=host, path=f"/markets/{ticker}" if host == KALSHI else "/products/BTC-USD/ticker")
        self.c.execute("INSERT INTO settlements(ticker, result, settlement_value, first_observed_us, raw_id) "
                       "VALUES (?,?,?,?,?)", (ticker, result, 1.0 if result == "yes" else 0.0, t, rid))


def rules_dir(with_fees=True):
    d = tempfile.mkdtemp(prefix="jkl_rules_")
    shutil.copy(os.path.join(RULES_SRC, "rule_v1.json"), d)
    if with_fees:
        shutil.copy(os.path.join(RULES_SRC, "fees_verified.json"), d)
    return d


T0 = iso_to_us("2026-12-03T10:00:00Z")        # round A opens (holdout)


def scenario():
    """Round P (pre-freeze, diagnostic), A (holdout, trades), B (fee regime overridden), C (no settlement),
    D (settled only by a non-Kalshi source -> must be ignored)."""
    b = Builder()
    P, A, B_, C_, D_ = ("KXBTC15M-26DEC030445-45", "KXBTC15M-26DEC030500-00", "KXBTC15M-26DEC030515-15",
                        "KXBTC15M-26DEC030530-30", "KXBTC15M-26DEC030545-45")
    b.proxy_series(T0 - 1800 * S, T0 + 3600 * S, 60100.0, 3.0)
    b.fees(T0 - 1800 * S, P.rsplit("-", 1)[0])
    b.contract(P, T0 - 900 * S, 60000.0)
    b.fees(T0 - 10 * S, A.rsplit("-", 1)[0])
    b.contract(A, T0, 60000.0)
    t = T0 + 60 * S                              # first decision step (tau = 840 s)
    b.book(A, t - 500_000, [(0.45, 100)], [(0.51, 2)])          # decision quote: YES ask 0.49
    b.book(A, t + 500_000, [(0.45, 100)], [(0.60, 100)])        # BEFORE arrival (t+1 s): must be ignored
    b.book(A, t + 1_000_000, [(0.45, 100)], [])                 # at arrival, no NO bids: ineligible
    b.book(A, t + 1_200_000, [(0.45, 100)], [(0.60, 100)], content_age_s=20)   # stale content: ineligible
    b.book(A, t + 1_500_000, [(0.45, 100)], [(0.51, 5), (0.52, 3)])           # FIRST ELIGIBLE: asks 0.48x3, 0.49x5
    b.book(A, t + 2_000_000, [(0.45, 100)], [(0.60, 100)])      # later and deeper: must not be combined
    b.settle(A, T0 + 913 * S, "yes")
    b.fees(T0 + 890 * S, B_.rsplit("-", 1)[0], event_changes='[{"id":"x","fee_multiplier_override":2}]')
    b.contract(B_, T0 + 900 * S, 60000.0)
    b.book(B_, T0 + 960 * S, [(0.45, 100)], [(0.51, 50)])
    b.settle(B_, T0 + 1813 * S, "yes")
    b.fees(T0 + 1790 * S, C_.rsplit("-", 1)[0])
    b.contract(C_, T0 + 1800 * S, 60000.0)
    b.fees(T0 + 2690 * S, D_.rsplit("-", 1)[0])
    b.contract(D_, T0 + 2700 * S, 60000.0)
    b.settle(D_, T0 + 3613 * S, "yes", host=COINBASE)
    b.raw(T0 + 3650 * S)                         # data end
    b.c.commit()
    return b.c, {"P": P, "A": A, "B": B_, "C": C_, "D": D_}
