"""Offline tests for Senja Options Ledger. No network, no keys.

Run: python3 -m unittest test_bot -v
"""

from __future__ import annotations

import re
import unittest
from datetime import datetime, timezone

import bind
import bot


def inst(name: str, expiry_ms: int) -> dict:
    return {"instrument_name": name, "expiration_timestamp": expiry_ms}


JAN29 = int(datetime(2027, 1, 29, 8, tzinfo=timezone.utc).timestamp() * 1000)
JAN08 = int(datetime(2027, 1, 8, 8, tzinfo=timezone.utc).timestamp() * 1000)
MAR26 = int(datetime(2027, 3, 26, 8, tzinfo=timezone.utc).timestamp() * 1000)


class TestNonceAndTag(unittest.TestCase):
    def test_nonce_shape_and_determinism(self) -> None:
        n = bind.bind_nonce("predicted-options-all-week-01", "acct-1", "agt_x")
        self.assertRegex(n, r"^mf1:[a-z2-7]{40}$")
        self.assertEqual(n, bind.bind_nonce(
            "predicted-options-all-week-01", "acct-1", "agt_x"))
        self.assertNotEqual(n, bind.bind_nonce(
            "predicted-options-all-week-01", "acct-1", "agt_y"))

    def test_tag_shape(self) -> None:
        self.assertEqual(bot.tag("abcd1234", 7), "mf1.abcd1234.7")
        self.assertRegex(bot.tag("0123abcd", 1798416010),
                         r"^mf1\.[0-9a-f]{8}\.\d+$")


class TestTrend(unittest.TestCase):
    def test_rising_samples_positive(self) -> None:
        samples = [100.0 + i * 0.2 for i in range(48)]
        self.assertGreater(bot.trend_score(samples, 2.0), bot.TREND_ENTER)

    def test_falling_samples_negative(self) -> None:
        samples = [110.0 - i * 0.2 for i in range(48)]
        self.assertLess(bot.trend_score(samples, -2.0), -bot.TREND_ENTER)

    def test_flat_is_flat_and_first_cycle_uses_24h(self) -> None:
        self.assertAlmostEqual(bot.trend_score([100.0] * 48, 0.0), 0.0, places=6)
        self.assertGreater(bot.trend_score([100.0], 3.0), bot.TREND_ENTER)
        self.assertEqual(bot.trend_score([], None), 0.0)


class TestSizing(unittest.TestCase):
    def test_budget_scales_with_strength_and_caps(self) -> None:
        spec = bot.ASSETS[0]
        weak = bot.budget_for(spec, 100_000, 0.0)
        strong = bot.budget_for(spec, 100_000, 0.05)
        self.assertLess(weak, strong)
        self.assertAlmostEqual(strong, 3_000.0)

    def test_floor_to_step(self) -> None:
        self.assertEqual(bot.floor_to_step(0.037, 0.01, 2), 0.03)
        self.assertEqual(bot.floor_to_step(0.99, 0.1, 1), 0.9)
        self.assertEqual(bot.floor_to_step(0.0, 0.01, 2), 0.0)
        self.assertEqual(bot.qty_text(0.03, 2), "0.03")


class TestContractPick(unittest.TestCase):
    def setUp(self) -> None:
        self.instruments = [
            inst("BTC_USDC-8JAN27-38000-C", JAN08),    # too soon, excluded
            inst("BTC_USDC-29JAN27-35000-C", JAN29),
            inst("BTC_USDC-29JAN27-38000-C", JAN29),
            inst("BTC_USDC-29JAN27-50000-C", JAN29),
            inst("BTC_USDC-29JAN27-60000-P", JAN29),
            inst("BTC_USDC-29JAN27-65000-P", JAN29),
            inst("BTC_USDC-26MAR27-38000-C", MAR26),   # later expiry loses
            inst("ETH_USDC-29JAN27-1200-C", JAN29),
        ]

    def test_call_picks_deep_itm_earliest_expiry(self) -> None:
        # spot 49k -> target strike ~38.2k
        self.assertEqual(
            bot.pick_contract(self.instruments, bot.ASSETS[0], 49_000, "C"),
            "BTC_USDC-29JAN27-38000-C")

    def test_put_picks_deep_itm(self) -> None:
        # spot 49k -> target strike ~62.7k, 65k is closer in log terms
        self.assertEqual(
            bot.pick_contract(self.instruments, bot.ASSETS[0], 49_000, "P"),
            "BTC_USDC-29JAN27-65000-P")

    def test_parse_symbol(self) -> None:
        self.assertEqual(bot.parse_deribit_symbol("ETH_USDC-29JAN27-2d5-C"),
                         ("ETH_USDC-", 2.5, "C"))
        self.assertIsNone(bot.parse_deribit_symbol("F270115C00005000"))


class TestRiskRules(unittest.TestCase):
    def test_leg_action_bands(self) -> None:
        self.assertEqual(bot.leg_action(100, 100), "hold")
        self.assertEqual(bot.leg_action(100, 81), "close")   # -19% stop
        self.assertEqual(bot.leg_action(100, 131), "half")   # +31%
        self.assertEqual(bot.leg_action(100, 156), "close")  # +56%
        self.assertEqual(bot.leg_action(0, 100), "hold")

    def test_spread_frac(self) -> None:
        self.assertAlmostEqual(bot.spread_frac(99, 101), 0.02)
        self.assertIsNone(bot.spread_frac(None, 101))
        self.assertIsNone(bot.spread_frac(101, 99))


class TestNyseClock(unittest.TestCase):
    def test_session_hours(self) -> None:
        # Mon 2026-12-28 15:00 UTC = 10:00 EST, open.
        self.assertTrue(bot.nyse_open(datetime(2026, 12, 28, 15, tzinfo=timezone.utc)))
        # 13:00 UTC = 08:00 EST, closed.
        self.assertFalse(bot.nyse_open(datetime(2026, 12, 28, 13, tzinfo=timezone.utc)))
        # Sat 2027-01-02, closed. Fri 2027-01-01 holiday, closed.
        self.assertFalse(bot.nyse_open(datetime(2027, 1, 2, 15, tzinfo=timezone.utc)))
        self.assertFalse(bot.nyse_open(datetime(2027, 1, 1, 15, tzinfo=timezone.utc)))
        # Mon 2027-01-04 20:30 UTC = 15:30 EST, still open for the US flatten.
        self.assertTrue(bot.nyse_open(datetime(2027, 1, 4, 20, 30, tzinfo=timezone.utc)))


class TestUsFallbacks(unittest.TestCase):
    def test_all_occ_shaped(self) -> None:
        for symbol in bot.US_FALLBACKS:
            self.assertRegex(symbol, bot.OCC_RE)


if __name__ == "__main__":
    unittest.main()
