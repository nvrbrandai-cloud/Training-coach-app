"""All tunables in one place. Values marked UNVERIFIED were not confirmed
against Kalshi's written docs (docs host was unreachable when this was built)."""
from dataclasses import dataclass

SERIES_TICKER = "KXBTC15M"
KALSHI_HOST = "api.elections.kalshi.com"
BASE_URL = f"https://{KALSHI_HOST}/trade-api/v2"
# Spot PROXY only (approved 2026-12-01). Never a settlement source; Kalshi is the only one.
COINBASE_HOST = "api.exchange.coinbase.com"
COINBASE_BASE_URL = f"https://{COINBASE_HOST}"
PROXY_SOURCE = "coinbase_exchange:BTC-USD:ticker"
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
    rate_limit_backoff_s: float = 5.0   # Kalshi docs: 429s carry no Retry-After
    proxy_enabled: bool = True
    proxy_stale_s: float = 3.0          # ACCEPTANCE: reject a tick whose source (last-trade) time is older at receipt
    proxy_decision_stale_s: float = 5.0  # REPLAY/DECISION: the latest accepted tick may be at most this old at time t
                                         # (= acceptance limit + one 2 s poll interval; live: >5 s on 5 of 2699 steps)
    proxy_future_tolerance_s: float = 2.0  # reject a source time this far ahead of our receipt clock
    proxy_gap_after_s: float = 8.0
    proxy_window_s: float = 60.0        # settlement averages the last 60 s of BRTI; proxy check mirrors it
    proxy_min_samples: int = 20         # minimum accepted proxy ticks in that window to score a round
    fee_refresh_s: float = 3600.0       # re-read the series fee regime this often


DEFAULT = Config()
