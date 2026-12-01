"""Normalize Kalshi JSON into flat records. Pure functions, no I/O.

Field names were taken from live responses observed 2026-12-01 (Trade API v2):
  market:    yes_bid_dollars / yes_ask_dollars / no_bid_dollars / no_ask_dollars (strings),
             yes_bid_size_fp / yes_ask_size_fp (strings), floor_strike (target), close_time,
             updated_time, result, settlement_value_dollars, expiration_value, settlement_ts
  orderbook: {"orderbook_fp": {"yes_dollars": [[price, size], ...], "no_dollars": [...]}}
             Both sides are BIDS. A YES ask is implied by the best NO bid: yes_ask = 1 - no_bid.
Legacy integer-cent fields are accepted as a fallback only when the *_dollars field is absent.

A side with size 0 (e.g. yes_bid 0.0000 size 0.00) is treated as NO QUOTE (None),
never as a tradeable price of 0 or 1.
"""
from .timeutil import iso_to_us


def _num(v, nd):
    if v is None or v == "":
        return None
    return round(float(v), nd)


def _price(m, key):
    v = m.get(f"{key}_dollars")
    if v is None and isinstance(m.get(key), (int, float)):
        return round(m[key] / 100.0, 4)  # legacy cents fallback
    return _num(v, 4)


def _size(m, key):
    v = m.get(f"{key}_size_fp")
    if v is None:
        v = m.get(f"{key}_size")
    return _num(v, 2)


def _side(price, size):
    """Return (price, size) or (None, None) when the side is empty."""
    if price is None or size is None or size <= 0:
        return None, None
    return price, size


def parse_market(m):
    yb, ybs = _side(_price(m, "yes_bid"), _size(m, "yes_bid"))
    ya, yas = _side(_price(m, "yes_ask"), _size(m, "yes_ask"))
    # The market object carries sizes for YES only; NO prices are kept for reference.
    return {
        "ticker": m.get("ticker"),
        "event_ticker": m.get("event_ticker"),
        "status": m.get("status"),
        "open_time_us": iso_to_us(m.get("open_time")),
        "close_time_us": iso_to_us(m.get("close_time")),
        "expected_expiration_us": iso_to_us(m.get("expected_expiration_time")),
        "latest_expiration_us": iso_to_us(m.get("latest_expiration_time")),
        "strike_type": m.get("strike_type"),
        "floor_strike": _num(m.get("floor_strike"), 2),
        "cap_strike": _num(m.get("cap_strike"), 2),
        "yes_bid": yb, "yes_bid_size": ybs,
        "yes_ask": ya, "yes_ask_size": yas,
        "no_bid": _price(m, "no_bid") if yas else None,
        "no_ask": _price(m, "no_ask") if ybs else None,
        "last_price": _price(m, "last_price"),
        "exch_updated_us": iso_to_us(m.get("updated_time")),
        "result": m.get("result") or None,
        "settlement_value": _num(m.get("settlement_value_dollars"), 4),
        "expiration_value": _num(m.get("expiration_value"), 2),
        "settlement_ts_us": iso_to_us(m.get("settlement_ts")),
    }


def _levels(arr, cents):
    out = []
    for lvl in arr or []:
        p, q = lvl[0], lvl[1]
        p = round(float(p) / 100.0, 4) if cents else round(float(p), 4)
        q = round(float(q), 2)
        if q > 0:
            out.append((p, q))
    out.sort(key=lambda x: -x[0])  # best (highest) bid first
    return out


def parse_orderbook(body):
    """Return dict with yes_bids/no_bids (best first) and derived top-of-book."""
    if "orderbook_fp" in body and body["orderbook_fp"] is not None:
        ob = body["orderbook_fp"]
        yes, no = _levels(ob.get("yes_dollars"), False), _levels(ob.get("no_dollars"), False)
    else:
        ob = body.get("orderbook") or {}
        if ob.get("yes_dollars") is not None or ob.get("no_dollars") is not None:
            yes, no = _levels(ob.get("yes_dollars"), False), _levels(ob.get("no_dollars"), False)
        else:
            yes, no = _levels(ob.get("yes"), True), _levels(ob.get("no"), True)
    top = {
        "yes_bid": yes[0][0] if yes else None, "yes_bid_size": yes[0][1] if yes else None,
        "no_bid": no[0][0] if no else None, "no_bid_size": no[0][1] if no else None,
        # implied asks: to BUY yes you hit the best NO bid, and vice versa
        "yes_ask": round(1 - no[0][0], 4) if no else None, "yes_ask_size": no[0][1] if no else None,
        "no_ask": round(1 - yes[0][0], 4) if yes else None, "no_ask_size": yes[0][1] if yes else None,
    }
    return {"yes_bids": yes, "no_bids": no, "top": top}
