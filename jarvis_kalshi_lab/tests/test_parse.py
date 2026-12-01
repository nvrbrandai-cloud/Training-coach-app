import unittest

from jkl.parse import parse_market, parse_orderbook

# Field names and value formats copied from a live GET /markets response (2026-12-01).
LIVE_ACTIVE = {
    "ticker": "KXBTC15M-26DEC011715-15", "event_ticker": "KXBTC15M-26DEC011715", "status": "active",
    "open_time": "2026-12-01T22:00:00Z", "close_time": "2026-12-01T22:15:00Z",
    "expected_expiration_time": "2026-12-01T22:20:00Z", "latest_expiration_time": "2026-12-08T22:15:00Z",
    "strike_type": "greater_or_equal", "floor_strike": 60315.38, "result": "", "expiration_value": "",
    "yes_bid_dollars": "0.2600", "yes_bid_size_fp": "10385.48", "yes_ask_dollars": "0.2700",
    "yes_ask_size_fp": "3225.84", "no_bid_dollars": "0.7300", "no_ask_dollars": "0.7400",
    "last_price_dollars": "0.2700", "updated_time": "2026-12-01T22:00:00.524308Z",
}
LIVE_FINALIZED = dict(LIVE_ACTIVE, ticker="KXBTC15M-26DEC011700-00", status="finalized", result="yes",
                      settlement_value_dollars="1.0000", expiration_value="60315.38",
                      settlement_ts="2026-12-01T22:00:05.981196Z", yes_bid_dollars="0.0000",
                      yes_bid_size_fp="0.00", yes_ask_dollars="1.0000", yes_ask_size_fp="0.00")
LIVE_BOOK = {"orderbook_fp": {
    "no_dollars": [["0.5900", "6687.48"], ["0.6000", "4173.56"], ["0.6100", "4209.38"], ["0.6200", "7942.18"],
                   ["0.6300", "7603.51"]],
    "yes_dollars": [["0.3200", "4035.86"], ["0.3300", "2772.04"], ["0.3400", "1881.48"], ["0.3500", "2193.74"],
                    ["0.3600", "1226.10"]]}}


class ParseTests(unittest.TestCase):
    def test_active_market(self):
        m = parse_market(LIVE_ACTIVE)
        self.assertEqual(m["floor_strike"], 60315.38)
        self.assertEqual((m["yes_bid"], m["yes_bid_size"], m["yes_ask"], m["yes_ask_size"]),
                         (0.26, 10385.48, 0.27, 3225.84))
        self.assertEqual(m["close_time_us"] - m["open_time_us"], 15 * 60 * 1_000_000)
        self.assertEqual(m["exch_updated_us"] % 1_000_000, 524308)
        self.assertIsNone(m["result"])

    def test_finalized_market_has_no_tradeable_quote(self):
        m = parse_market(LIVE_FINALIZED)
        self.assertEqual(m["result"], "yes")
        self.assertEqual(m["expiration_value"], 60315.38)
        self.assertEqual(m["settlement_value"], 1.0)
        # 0.00 bid with size 0 and 1.00 ask with size 0 are "no quote", not prices
        self.assertIsNone(m["yes_bid"]); self.assertIsNone(m["yes_ask"])

    def test_orderbook_bids_only_implied_asks(self):
        ob = parse_orderbook(LIVE_BOOK)["top"]
        self.assertEqual((ob["yes_bid"], ob["yes_bid_size"]), (0.36, 1226.10))
        self.assertEqual((ob["yes_ask"], ob["yes_ask_size"]), (0.37, 7603.51))  # 1 - best NO bid 0.63
        self.assertEqual((ob["no_ask"], ob["no_ask_size"]), (0.64, 1226.10))

    def test_empty_and_one_sided_books(self):
        top = parse_orderbook({"orderbook_fp": {"yes_dollars": [], "no_dollars": None}})["top"]
        self.assertTrue(all(v is None for v in top.values()))
        top = parse_orderbook({"orderbook_fp": {"yes_dollars": [["0.4000", "0.00"]], "no_dollars": [["0.5500", "10.00"]]}})["top"]
        self.assertIsNone(top["yes_bid"])
        self.assertEqual(top["yes_ask"], 0.45)

    def test_legacy_cent_orderbook(self):
        top = parse_orderbook({"orderbook": {"yes": [[40, 5], [41, 7]], "no": [[57, 3]]}})["top"]
        self.assertEqual((top["yes_bid"], top["yes_bid_size"], top["yes_ask"]), (0.41, 7.0, 0.43))

    def test_missing_target(self):
        self.assertIsNone(parse_market(dict(LIVE_ACTIVE, floor_strike=None))["floor_strike"])


if __name__ == "__main__":
    unittest.main()
