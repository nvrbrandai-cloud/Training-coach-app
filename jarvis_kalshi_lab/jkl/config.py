"""All tunables in one place. Values marked UNVERIFIED were not confirmed
against Kalshi's written docs (docs host was unreachable when this was built)."""
from dataclasses import dataclass

SERIES_TICKER = "KXBTC15M"
BASE_URL = "https://api.elections.kalshi.com/trade-api/v2"
USER_AGENT = "jarvis-kalshi-lab/0.1 (research; public GET only)"


@dataclass(frozen=True)
class Config:
    poll_interval_s: float = 2.0        # orderbook for each open contract every cycle (the quote source)
    list_interval_s: float = 10.0       # /markets list cadence; every cycle near a cutoff or while target unknown
    orderbook_depth: int = 10
    http_timeout_s: float = 10.0
    stale_after_s: float = 10.0         # a quote older than this at decision time is STALE
    gap_after_s: float = 8.0            # no successful list poll / quote for this long => GAP
    settle_poll_s: float = 5.0          # how often to re-check a closed, unsettled contract
    late_settlement_s: float = 120.0    # settlement first seen > this after close => LATE
    settle_give_up_s: float = 6 * 3600  # stop polling and flag UNOBSERVED after this
    clock_skew_warn_s: float = 2.0      # |our UTC - HTTP Date header| beyond this (+1s Date resolution)
    rate_limit_backoff_s: float = 5.0   # used when a 429 carries no Retry-After


DEFAULT = Config()
