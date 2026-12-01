"""Read-only client for Kalshi's public market-data endpoints.

Hard guarantees (enforced in code, covered by tests):
  * Only HTTP GET. There is no method parameter and no code path that sends a body.
  * No authentication headers are ever attached. There is nowhere to put a key.
  * Only an allowlist of paths, and only for the KXBTC15M series.
"""
import json
import re
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field

from . import config
from .timeutil import http_date_to_us, now_us

_T = r"KXBTC15M-[A-Z0-9]+-[A-Z0-9]+"
_ALLOWED = [
    (re.compile(r"^/markets$"), {"series_ticker", "status", "limit", "cursor", "min_close_ts", "max_close_ts"}),
    (re.compile(rf"^/markets/{_T}$"), set()),
    (re.compile(rf"^/markets/{_T}/orderbook$"), {"depth"}),
    (re.compile(r"^/series/KXBTC15M$"), set()),
    (re.compile(r"^/exchange/status$"), set()),
]


class ScopeError(ValueError):
    """Raised for any request outside the KXBTC15M public-GET allowlist."""


def check_scope(path, params):
    params = params or {}
    for rx, allowed in _ALLOWED:
        if rx.match(path):
            extra = set(params) - allowed
            if extra:
                raise ScopeError(f"params not allowed for {path}: {sorted(extra)}")
            if path == "/markets" and params.get("series_ticker") != config.SERIES_TICKER:
                raise ScopeError("/markets must be filtered to series_ticker=KXBTC15M")
            return
    raise ScopeError(f"path not in allowlist: {path}")


@dataclass
class Response:
    path: str
    params: dict
    status: object            # int, or None on network failure
    body_text: object         # str or None
    sent_us: int
    recv_us: int              # UTC receipt time (after the full body arrived)
    http_date_us: object = None
    headers: dict = field(default_factory=dict)
    error: object = None

    @property
    def ok(self):
        return self.status == 200 and self.error is None and self.body_text is not None

    @property
    def from_cache(self):
        return "hit" in (self.headers.get("x-cache") or "").lower() or "age" in self.headers

    @property
    def content_us(self):
        """Conservative time the content was generated: never later than receipt, and never later than
        the server Date header (+1 s for its resolution). A CDN cache hit therefore ages the quote."""
        t = self.recv_us
        if self.http_date_us is not None:
            t = min(t, self.http_date_us + 1_000_000)
        age = self.headers.get("age")
        if age and age.isdigit():
            t = min(t, self.recv_us - int(age) * 1_000_000)
        return t

    @property
    def latency_ms(self):
        return (self.recv_us - self.sent_us) / 1000.0

    def json(self):
        if self.body_text is None:
            return None
        try:
            return json.loads(self.body_text)
        except ValueError:
            return None


_KEEP_HEADERS = ("date", "age", "x-cache", "cache-control", "retry-after", "x-ratelimit-limit", "x-ratelimit-cost",
                 "x-ratelimit-remaining")


def urllib_transport(url, headers, timeout_s):
    """Returns (status, headers_dict, body_bytes). Raises OSError-family on network failure."""
    req = urllib.request.Request(url, method="GET", headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout_s) as r:
            return r.status, {k.lower(): v for k, v in r.headers.items()}, r.read()
    except urllib.error.HTTPError as e:
        return e.code, {k.lower(): v for k, v in (e.headers or {}).items()}, e.read()


class KalshiPublicClient:
    def __init__(self, base_url=config.BASE_URL, timeout_s=10.0, clock=now_us, transport=urllib_transport):
        self.base_url = base_url.rstrip("/")
        self.timeout_s = timeout_s
        self.clock = clock
        self.transport = transport

    def request_headers(self):
        # Deliberately minimal: no authentication header of any kind exists in this codebase.
        return {"Accept": "application/json", "User-Agent": config.USER_AGENT}

    def get(self, path, params=None):
        params = dict(params or {})
        check_scope(path, params)
        url = self.base_url + path
        if params:
            url += "?" + urllib.parse.urlencode(sorted(params.items()))
        sent = self.clock()
        status, hdrs, body, err = None, {}, None, None
        try:
            status, hdrs, raw = self.transport(url, self.request_headers(), self.timeout_s)
            body = raw.decode("utf-8", errors="replace") if raw is not None else None
        except Exception as e:  # network down, DNS, timeout, TLS ...
            err = f"{type(e).__name__}: {e}"
        recv = self.clock()
        kept = {k: v for k, v in hdrs.items() if k in _KEEP_HEADERS}
        return Response(path=path, params=params, status=status, body_text=body, sent_us=sent,
                        recv_us=recv, http_date_us=http_date_to_us(hdrs.get("date")),
                        headers=kept, error=err)
