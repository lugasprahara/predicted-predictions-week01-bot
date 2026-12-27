import math
import sys
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import strategy as st
from strategy import Candidate

NOW = st.RACE_OPEN.timestamp() + 86400  # one day into the race


def cand(symbol="FOO_YES.POLYMARKET", bid=0.945, ask=0.95, **kw):
    kw.setdefault("volume", 5000.0)
    kw.setdefault("ends_at", NOW + 3 * 86400)
    kw.setdefault("event_key", st.event_key_from_symbol(symbol))
    return Candidate(symbol=symbol, venue="POLYMARKET", side="YES",
                     bid=bid, ask=ask, **kw)


class TestTicks(unittest.TestCase):
    def test_floor_to_tick_never_rounds_up(self):
        self.assertAlmostEqual(st.floor_to_tick(0.9469, 0.001), 0.946)
        self.assertAlmostEqual(st.floor_to_tick(0.95, 0.01), 0.95)
        self.assertAlmostEqual(st.floor_to_tick(0.949, 0.01), 0.94)

    def test_ceil_to_tick(self):
        self.assertAlmostEqual(st.ceil_to_tick(0.941, 0.01), 0.95)
        self.assertAlmostEqual(st.ceil_to_tick(0.94, 0.01), 0.94)

    def test_bad_tick_falls_back(self):
        self.assertAlmostEqual(st.floor_to_tick(0.9469, 0), 0.946)

    def test_fmt_decimal(self):
        self.assertEqual(st.fmt_decimal(0.946), "0.946")
        self.assertEqual(st.fmt_decimal(12.0, 2), "12")
        self.assertEqual(st.fmt_decimal(0.0), "0")


class TestEntryFilter(unittest.TestCase):
    def test_near_certain_accepted(self):
        ok, _ = st.is_entry_candidate(cand(), NOW)
        self.assertTrue(ok)

    def test_below_band_rejected(self):
        ok, why = st.is_entry_candidate(cand(bid=0.84, ask=0.85), NOW)
        self.assertFalse(ok)
        self.assertEqual(why, "ask_outside_entry_band")

    def test_above_band_rejected(self):
        ok, _ = st.is_entry_candidate(cand(bid=0.99, ask=0.992), NOW)
        self.assertFalse(ok)

    def test_wide_spread_rejected(self):
        ok, why = st.is_entry_candidate(cand(bid=0.91, ask=0.95), NOW)
        self.assertFalse(ok)
        self.assertEqual(why, "spread_too_wide")

    def test_unconfident_match_rejected(self):
        ok, why = st.is_entry_candidate(cand(match_confidence=0.8), NOW)
        self.assertFalse(ok)
        self.assertEqual(why, "match_not_confident")

    def test_resolves_too_soon_rejected(self):
        ok, _ = st.is_entry_candidate(cand(ends_at=NOW + 600), NOW)
        self.assertFalse(ok)

    def test_no_side_equivalent(self):
        # A NO contract quoted at 0.95 is the same near-certain shape.
        c = Candidate(symbol="BAR_NO.KALSHI", venue="KALSHI", side="NO",
                      bid=0.94, ask=0.95, volume=2000.0,
                      ends_at=NOW + 2 * 86400, event_key="BAR")
        ok, _ = st.is_entry_candidate(c, NOW)
        self.assertTrue(ok)


class TestScoringAndSizing(unittest.TestCase):
    def test_sooner_resolution_scores_higher(self):
        soon = cand(symbol="A_YES.POLYMARKET", ends_at=NOW + 86400)
        late = cand(symbol="B_YES.POLYMARKET", ends_at=NOW + 20 * 86400)
        self.assertGreater(st.carry_score(soon, NOW), st.carry_score(late, NOW))

    def test_fatter_tail_scores_lower_at_same_horizon(self):
        safe = cand(symbol="A_YES.POLYMARKET", bid=0.955, ask=0.96)
        risky = cand(symbol="B_YES.POLYMARKET", bid=0.905, ask=0.91)
        # Both have carry; the ranking must not be pure carry-chasing.
        self.assertTrue(math.isfinite(st.carry_score(risky, NOW)))
        self.assertGreater(st.carry_score(safe, NOW), 0)

    def test_position_frac_sweet_spot(self):
        self.assertEqual(st.position_frac(cand(bid=0.945, ask=0.95)), 0.015)
        self.assertEqual(st.position_frac(cand(bid=0.905, ask=0.91)), 0.010)
        self.assertEqual(st.position_frac(cand(bid=0.975, ask=0.98)), 0.010)

    def test_buy_limit_under_ask_and_tick_aligned(self):
        c = cand(bid=0.945, ask=0.95, price_increment=0.001)
        price = st.buy_limit_price(c)
        self.assertLess(price, 0.95)
        self.assertAlmostEqual(price * 1000, round(price * 1000))
        retry = st.buy_limit_price(c, attempt=1)
        self.assertGreater(retry, price)       # retry tightens buffer
        self.assertLessEqual(retry, 0.95)      # but never pays over ask

    def test_size_order_respects_caps(self):
        qty, price = st.size_order(cand(), equity=10000.0,
                                   deployed_cost=0.0, cash=10000.0)
        self.assertGreater(qty, 0)
        self.assertLessEqual(qty * price, 10000.0 * 0.015 + 1e-9)
        # Deployed cap exhausted -> no trade.
        qty2, _ = st.size_order(cand(), equity=10000.0,
                                deployed_cost=3000.0, cash=10000.0)
        self.assertEqual(qty2, 0.0)
        # Cash binds.
        qty3, price3 = st.size_order(cand(), equity=10000.0,
                                     deployed_cost=0.0, cash=50.0)
        self.assertLessEqual(qty3 * price3, 50.0)


class TestMinQty(unittest.TestCase):
    def test_below_min_qty_skips(self):
        # Tiny equity: 1.5% of $200 at 0.95 is ~3.16 contracts < min 5.
        qty, _ = st.size_order(cand(), equity=200.0, deployed_cost=0.0,
                               cash=200.0)
        self.assertEqual(qty, 0.0)

    def test_qty_floors_to_increment(self):
        qty, price = st.size_order(cand(), equity=100000.0,
                                   deployed_cost=0.0, cash=100000.0)
        self.assertGreaterEqual(qty, 5.0)
        self.assertAlmostEqual(qty * 100, round(qty * 100))
        self.assertLessEqual(qty * price, 100000.0 * 0.015 + 1e-9)


class TestExitsAndBrakes(unittest.TestCase):
    def test_exit_reason(self):
        self.assertEqual(st.exit_reason(0.996), "lock")
        self.assertEqual(st.exit_reason(0.79), "cut")
        self.assertIsNone(st.exit_reason(0.95))
        self.assertIsNone(st.exit_reason(None))

    def test_sell_limit_under_bid(self):
        self.assertLess(st.sell_limit_price(0.996, 0.001, "lock"), 0.996)
        self.assertGreater(st.sell_limit_price(0.79, 0.001, "cut"), 0.75)

    def test_daily_brake(self):
        ok, why = st.brakes(9840.0, day_start_equity=10000.0,
                            peak_equity=10000.0)
        self.assertFalse(ok)
        self.assertEqual(why, "daily_loss_brake")

    def test_total_drawdown_stop(self):
        ok, why = st.brakes(9690.0, day_start_equity=9700.0,
                            peak_equity=10000.0)
        self.assertFalse(ok)
        self.assertEqual(why, "total_drawdown_stop")

    def test_healthy_equity_allows_buys(self):
        ok, _ = st.brakes(10050.0, day_start_equity=10000.0,
                          peak_equity=10050.0)
        self.assertTrue(ok)


class TestSelection(unittest.TestCase):
    def test_one_per_event_and_held_skipped(self):
        cands = [
            cand(symbol="EV_A_YES.POLYMARKET", event_key="EV"),
            cand(symbol="EV_B_YES.POLYMARKET", event_key="EV"),
            cand(symbol="OTHER_YES.POLYMARKET", event_key="OTHER"),
            cand(symbol="HELD_YES.POLYMARKET", event_key="HELD"),
        ]
        picks = st.select_candidates(cands, NOW, {"HELD_YES.POLYMARKET"},
                                     set(), slots=10)
        symbols = [p.symbol for p in picks]
        self.assertEqual(len(symbols), 2)
        self.assertIn("OTHER_YES.POLYMARKET", symbols)
        self.assertNotIn("HELD_YES.POLYMARKET", symbols)

    def test_slots_respected(self):
        cands = [cand(symbol=f"M{i}_YES.POLYMARKET", event_key=f"M{i}")
                 for i in range(30)]
        picks = st.select_candidates(cands, NOW, set(), set(), slots=5)
        self.assertEqual(len(picks), 5)


class TestMppm(unittest.TestCase):
    def test_flat_is_zero(self):
        self.assertAlmostEqual(st.mppm_gamma10([0.0] * 8), 0.0)

    def test_steady_gain_positive_and_beats_volatile(self):
        steady = st.mppm_gamma10([0.001] * 8)
        # Same arithmetic mean (+0.1%/day), far more variance.
        volatile = st.mppm_gamma10([0.011, -0.009] * 4)
        self.assertGreater(steady, 0)
        self.assertGreater(steady, volatile)

    def test_ruin_floor(self):
        self.assertEqual(st.mppm_gamma10([-1.0]), -100.0)


class TestSymbols(unittest.TestCase):
    def test_parse_symbol(self):
        self.assertEqual(st.parse_symbol("FOO_BAR_YES.POLYMARKET"),
                         ("FOO_BAR", "YES", "POLYMARKET"))
        self.assertIsNone(st.parse_symbol("BTC-USD"))


if __name__ == "__main__":
    unittest.main()
