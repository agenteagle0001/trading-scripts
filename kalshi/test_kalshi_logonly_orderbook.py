"""Unit tests for get_kalshi_orderbook/parse_kalshi_orderbook and --log-only safety."""
import unittest
from unittest.mock import MagicMock, patch

import executor
import live_trader


class TestKalshiOrderbookAndLogOnly(unittest.TestCase):
    def tearDown(self):
        live_trader._LOG_ONLY_ACTIVE = False

    def test_parse_orderbook_ascending_ladder(self):
        ob = {
            "yes_dollars": [["0.0100", "500"], ["0.5500", "100"], ["0.6000", "50"]],
            "no_dollars": [["0.0100", "500"], ["0.3500", "80"], ["0.3800", "40"]],
        }
        res = executor.parse_kalshi_orderbook(ob)
        self.assertAlmostEqual(res["yes_bid"], 0.60, places=6)
        self.assertAlmostEqual(res["no_bid"], 0.38, places=6)
        self.assertAlmostEqual(res["yes_ask"], 0.62, places=6)
        self.assertAlmostEqual(res["no_ask"], 0.40, places=6)
        self.assertAlmostEqual(res["yes_spread"], 0.02, places=6)
        self.assertAlmostEqual(res["no_spread"], 0.02, places=6)
        self.assertAlmostEqual(res["total_yes_depth"], 650.0, places=6)
        self.assertAlmostEqual(res["total_no_depth"], 620.0, places=6)
        self.assertAlmostEqual(res["yes_depth_ratio"], 650.0 / 620.0, places=6)

    def test_parse_orderbook_descending_and_unsorted_ladders(self):
        ob_desc = {
            "yes_dollars": [["0.6000", "50"], ["0.5500", "100"], ["0.0100", "500"]],
            "no_dollars": [["0.3800", "40"], ["0.3500", "80"], ["0.0100", "500"]],
        }
        ob_unsorted = {
            "yes_dollars": [["0.5500", "100"], ["0.6000", "50"], ["0.0100", "500"]],
            "no_dollars": [["0.0100", "500"], ["0.3800", "40"], ["0.3500", "80"]],
        }
        for ob in (ob_desc, ob_unsorted):
            res = executor.parse_kalshi_orderbook(ob)
            self.assertAlmostEqual(res["yes_bid"], 0.60, places=6)
            self.assertAlmostEqual(res["yes_ask"], 0.62, places=6)
            self.assertAlmostEqual(res["yes_spread"], 0.02, places=6)
            self.assertAlmostEqual(res["no_bid"], 0.38, places=6)
            self.assertAlmostEqual(res["no_ask"], 0.40, places=6)

    def test_parse_orderbook_clamps_negative_spread_and_handles_one_sided(self):
        crossed = {
            "yes_dollars": [["0.62", "10"]],
            "no_dollars": [["0.40", "10"]],  # implied yes_ask = 0.60 < 0.62
        }
        res_c = executor.parse_kalshi_orderbook(crossed)
        self.assertEqual(res_c["yes_spread"], 0.0)
        self.assertEqual(res_c["no_spread"], 0.0)

        one_sided = {
            "yes_dollars": [],
            "no_dollars": [["0.0010", "1000"], ["0.9990", "5000"]],
        }
        res_o = executor.parse_kalshi_orderbook(one_sided)
        self.assertEqual(res_o["yes_bid"], 0.0)
        self.assertAlmostEqual(res_o["yes_ask"], 0.001, places=6)
        self.assertAlmostEqual(res_o["yes_spread"], 0.001, places=6)
        self.assertAlmostEqual(res_o["no_bid"], 0.999, places=6)
        self.assertAlmostEqual(res_o["no_ask"], 1.0, places=6)

    def test_parse_orderbook_ignores_zero_qty_levels(self):
        ob = {
            "yes_dollars": [["0.60", "10"], ["0.70", "0"]],
            "no_dollars": [["0.38", "10"], ["0.45", "0"]],
        }
        res = executor.parse_kalshi_orderbook(ob)
        self.assertAlmostEqual(res["yes_bid"], 0.60, places=6)
        self.assertAlmostEqual(res["yes_ask"], 0.62, places=6)
        self.assertAlmostEqual(res["yes_spread"], 0.02, places=6)

    def test_log_only_never_submits_order_even_on_high_confidence_tradeable_signal(self):
        fake_signals = {
            "ticker": "KXBTC15M-TEST",
            "btc": 90000.0,
            "strike": 89500.0,
            "fair": 0.90,
            "kalshi": 0.65,
            "tte_minutes": 10.0,
            "mispricing": 0.25,
            "momentum_15min": 0.005,
            "momentum_45min": 0.010,
            "btc_direction": "UP",
            "ml_direction": "YES",
            "ml_confidence": 0.95,
            "ml_direction_v2": "YES",
            "ml_confidence_v2": 0.95,
            "kraken_ofi": 0.4,
            "kraken_depth_ratio": 1.3,
            "kalshi_yes_spread": 0.01,
            "kalshi_yes_depth_ratio": 1.2,
            "price_ranges": [],
            "price_level_structure": "tapered_deci_cent",
            "yes_bid": 0.64,
            "yes_ask": 0.65,
        }
        mock_exec = MagicMock(side_effect=AssertionError("execute_trade must NOT be called in --log-only mode"))
        mock_build = MagicMock(side_effect=AssertionError("build_order_payload must NOT be called in --log-only mode"))
        mock_snap = MagicMock()

        with patch.object(live_trader, "resolve_trades"), \
             patch.object(live_trader, "check_market_resolutions"), \
             patch.object(live_trader, "get_all_signals", return_value=fake_signals), \
             patch.object(live_trader, "get_ml_signal_v2", return_value=("YES", 0.95)), \
             patch.object(live_trader, "get_entry_decision", return_value=(True, "TRADE YES (high conf)", "yes")), \
             patch.object(live_trader, "log_market_snapshot", mock_snap), \
             patch.object(live_trader, "build_order_payload", mock_build), \
             patch.object(live_trader, "execute_trade", mock_exec):
            live_trader.main(argv=["--once", "--log-only"])

        mock_snap.assert_called_once_with("KXBTC15M-TEST", fake_signals, traded=False)
        mock_build.assert_not_called()
        mock_exec.assert_not_called()

    def test_submit_order_hard_guard_blocks_in_log_only_mode(self):
        mock_exec = MagicMock()
        with patch.object(live_trader, "execute_trade", mock_exec):
            with self.assertRaisesRegex(RuntimeError, "log-only"):
                live_trader._submit_order_guarded("KXBTC15M-TEST", "yes", 0.65, log_only=True)
        mock_exec.assert_not_called()


class TestSignalFetchOrder(unittest.TestCase):
    """get_all_signals() must fetch all Kraken data BEFORE the Kalshi quote/orderbook,
    so the logged Kalshi prices have no lookahead versus the Kraken features."""

    def _run(self, fail_first_market=False):
        calls = []
        market = {
            "ticker": "KXBTC15M-26DEC211300-00",
            "floor_strike": 90000.0,
            "yes_bid_dollars": "0.60",
            "yes_ask_dollars": "0.62",
            "price_ranges": [],
        }
        state = {"market_attempts": 0}

        def fake_get(url, *a, **k):
            resp = MagicMock()
            if "kraken.com" in url and "Ticker" in url:
                calls.append("kraken_btc_ticker")
                resp.json.return_value = {"result": {"XXBTZUSD": {"c": ["90500.0"]}}}
            elif "kalshi.com" in url and "/markets?" in url:
                state["market_attempts"] += 1
                calls.append("kalshi_market_quote")
                if fail_first_market and state["market_attempts"] == 1:
                    resp.json.return_value = {"markets": []}
                else:
                    resp.json.return_value = {"markets": [market]}
            else:
                calls.append("other:" + url)
                resp.json.return_value = {}
            return resp

        def kraken(name, ret):
            def f(*a, **k):
                calls.append(name)
                return ret
            return f

        logged = []
        with patch.object(executor.requests, "get", side_effect=fake_get), \
             patch.object(executor.time, "sleep"), \
             patch.object(executor, "get_realized_vol", side_effect=kraken("kraken_realized_vol", 0.5)), \
             patch.object(executor, "get_btc_momentum", side_effect=kraken(
                 "kraken_momentum", {"momentum_15min": 0.001, "momentum_45min": 0.002, "btc_direction": 1, "btc_change": 0.001})), \
             patch.object(executor, "get_kraken_ofi", side_effect=kraken(
                 "kraken_ofi", {"ofi": 0.1, "depth_ratio": 1.1, "mid": 90500.0, "spread_bps": 1.0})), \
             patch.object(executor, "get_kalshi_orderbook", side_effect=kraken(
                 "kalshi_orderbook", {"yes_spread": 0.02, "no_spread": 0.02, "yes_depth_ratio": 1.0,
                                      "total_yes_depth": 1.0, "total_no_depth": 1.0,
                                      "yes_bid": 0.60, "yes_ask": 0.62, "no_bid": 0.38, "no_ask": 0.40})), \
             patch.object(executor, "log_signal", side_effect=lambda d: logged.append(d)):
            signals = executor.get_all_signals()
        return calls, signals, logged

    def _assert_kraken_before_kalshi(self, calls):
        kraken_idx = [i for i, c in enumerate(calls) if c.startswith("kraken_")]
        kalshi_idx = [i for i, c in enumerate(calls) if c.startswith("kalshi_")]
        self.assertTrue(kraken_idx, calls)
        self.assertTrue(kalshi_idx, calls)
        self.assertLess(max(kraken_idx), min(kalshi_idx), f"Kraken fetch after Kalshi fetch: {calls}")
        for name in ("kraken_btc_ticker", "kraken_realized_vol", "kraken_momentum", "kraken_ofi"):
            self.assertIn(name, calls)
        # Orderbook must come after the fresh market quote
        self.assertLess(calls.index("kalshi_market_quote"), calls.index("kalshi_orderbook"), calls)
        self.assertFalse([c for c in calls if c.startswith("other:")], calls)

    def test_kraken_fetches_run_before_kalshi_quote_and_orderbook(self):
        calls, signals, logged = self._run()
        self._assert_kraken_before_kalshi(calls)
        self.assertEqual(calls.count("kalshi_market_quote"), 1)
        self.assertAlmostEqual(signals["kalshi"], 0.61, places=6)
        self.assertAlmostEqual(signals["yes_bid"], 0.60, places=6)
        self.assertAlmostEqual(signals["yes_ask"], 0.62, places=6)
        self.assertAlmostEqual(signals["kalshi_yes_spread"], 0.02, places=6)
        self.assertEqual(signals["btc"], 90500.0)
        self.assertEqual(signals["strike"], 90000.0)
        self.assertTrue(0.0 <= signals["fair"] <= 1.0)
        self.assertEqual(len(logged), 1)
        self.assertAlmostEqual(logged[0]["yes_ask"], 0.62, places=6)
        self.assertAlmostEqual(logged[0]["kraken_ofi"], 0.1, places=6)

    def test_order_holds_when_kalshi_market_fetch_retries(self):
        calls, signals, _ = self._run(fail_first_market=True)
        self._assert_kraken_before_kalshi(calls)
        self.assertEqual(calls.count("kalshi_market_quote"), 2)


if __name__ == "__main__":
    unittest.main(verbosity=2)
