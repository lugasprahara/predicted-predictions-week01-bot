import json
import os
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import bot as bot_mod
import strategy as st
from predicted_client import (
    ApiError, Instrument, KalshiQuotes, PolymarketQuotes, PredictedClient,
    polymarket_symbol,
)

ROOT = Path(__file__).resolve().parent.parent


def inst(symbol, **kw):
    return Instrument(symbol=symbol, tradable=kw.get("tradable", True),
                      close_only=kw.get("close_only", False),
                      price_increment=kw.get("tick", 0.001),
                      raw=kw.get("raw", {}))


class TestPolymarketMatching(unittest.TestCase):
    def test_symbol_reconstruction(self):
        self.assertEqual(
            polymarket_symbol("will-x-happen-in-2026", "YES", "123"),
            "WILL_X_HAPPEN_IN_2026_YES.POLYMARKET")
        long_slug = "-".join(["word"] * 30)
        symbol = polymarket_symbol(long_slug, "NO", "999")
        self.assertLessEqual(len(symbol), 64)
        self.assertTrue(symbol.endswith("_NO.POLYMARKET"))

    def test_gamma_scan_and_clob_books(self):
        def fake_fetch(url, **kw):
            if "gamma-api" in url:
                return [{
                    "slug": "will-x-happen", "question": "Will X happen?",
                    "clobTokenIds": '["111", "222"]',
                    "volume24hr": 9000, "endDate": "2027-01-01T00:00:00Z",
                    "events": [{"slug": "x-event"}],
                }, {
                    "slug": "unrelated-market", "clobTokenIds": ["333", "444"],
                    "volume24hr": 10,
                }]
            if "clob" in url:
                return [{"asset_id": "111",
                         "bids": [{"price": "0.94"}, {"price": "0.945"}],
                         "asks": [{"price": "0.96"}, {"price": "0.95"}]}]
            raise AssertionError(url)

        quotes = PolymarketQuotes(fetch=fake_fetch)
        cands = quotes.candidates([inst("WILL_X_HAPPEN_YES.POLYMARKET")])
        self.assertEqual(len(cands), 1)
        self.assertEqual(cands[0].bid, 0.945)
        self.assertEqual(cands[0].ask, 0.95)
        self.assertEqual(cands[0].event_key, "x-event")
        self.assertEqual(cands[0].match_confidence, 1.0)

    def test_event_id_and_outcome_side_come_from_instrument(self):
        def fake_fetch(url, **kw):
            if "gamma-api" in url:
                return [{
                    "slug": "will-x-happen", "question": "Will X happen?",
                    "clobTokenIds": '["111", "222"]',
                    "volume24hr": 9000, "endDate": "2027-01-01T00:00:00Z",
                    "events": [{"slug": "gamma-event-slug"}],
                }]
            if "clob" in url:
                return [{"asset_id": "222",
                         "bids": [{"price": "0.94"}],
                         "asks": [{"price": "0.95"}]}]
            raise AssertionError(url)

        instrument = inst("WILL_X_HAPPEN_NO.POLYMARKET")
        instrument.outcome_side = "no"
        instrument.event_id = "evt_will_x_happen_2027-01-01"
        cands = PolymarketQuotes(fetch=fake_fetch).candidates([instrument])
        self.assertEqual(len(cands), 1)
        self.assertEqual(cands[0].side, "NO")
        # event_id wins over Gamma's slug so YES/NO/sibling lines of
        # one event de-correlate into a single bucket.
        self.assertEqual(cands[0].event_key,
                         "event:evt_will_x_happen_2027-01-01")
        self.assertEqual(cands[0].min_qty, 5.0)
        self.assertEqual(cands[0].qty_increment, 0.01)

    def test_unmatched_symbol_yields_nothing(self):
        quotes = PolymarketQuotes(fetch=lambda url, **kw: [])
        self.assertEqual(quotes.candidates([inst("NOPE_YES.POLYMARKET")]), [])


class TestKalshiMatching(unittest.TestCase):
    def _quotes(self):
        def fake_fetch(url, **kw):
            return {"cursor": "", "markets": [{
                "ticker": "KXTEST-26DEC31", "event_ticker": "KXTEST",
                "title": "Test market?", "yes_bid": 94, "yes_ask": 95,
                "no_bid": 4, "no_ask": 5, "volume_24h": 3000,
                "close_time": "2027-01-01T00:00:00Z",
            }]}
        return KalshiQuotes(fetch=fake_fetch)

    def test_exact_ticker_match_cents_to_dollars(self):
        cands = self._quotes().candidates(
            [inst("KXTEST_26DEC31_YES.KALSHI", tick=0.01)])
        self.assertEqual(len(cands), 1)
        self.assertEqual((cands[0].bid, cands[0].ask), (0.94, 0.95))
        self.assertEqual(cands[0].event_key, "KXTEST")

    def test_no_side_uses_no_quotes(self):
        cands = self._quotes().candidates(
            [inst("KXTEST_26DEC31_NO.KALSHI", tick=0.01)])
        self.assertEqual((cands[0].bid, cands[0].ask), (0.04, 0.05))

    def test_fuzzy_symbol_never_matched(self):
        cands = self._quotes().candidates(
            [inst("SOMETHING_ELSE_YES.KALSHI", tick=0.01)])
        self.assertEqual(cands, [])


class TestPredictedClient(unittest.TestCase):
    def test_instruments_pagination(self):
        pages = [
            {"items": [{"symbol": "A_YES.POLYMARKET", "tradable": True,
                        "price_increment": "0.001"}],
             "has_more": True, "next_cursor": "cur1"},
            {"items": [{"symbol": "B_NO.KALSHI", "tradable": True,
                        "close_only": True, "tick_size": 0.01}],
             "has_more": False, "next_cursor": None},
        ]
        seen = []

        def fake_fetch(url, **kw):
            seen.append(url)
            return pages[len(seen) - 1]

        client = PredictedClient("k", fetch=fake_fetch)
        rows = client.instruments()
        self.assertEqual([r.symbol for r in rows],
                         ["A_YES.POLYMARKET", "B_NO.KALSHI"])
        self.assertIn("asset_class=prediction", seen[0])
        self.assertIn("resolution_status=open", seen[0])
        self.assertIn("cursor=cur1", seen[1])
        self.assertEqual(rows[1].price_increment, 0.01)
        self.assertTrue(rows[1].close_only)

    def test_instruments_carry_outcome_event_and_qty_metadata(self):
        def fake_fetch(url, **kw):
            return {"items": [{
                "symbol": "FOO_NO.POLYMARKET", "tradable": True,
                "price_increment": "0.001", "outcome_side": "no",
                "event_id": "evt_foo_2027-01-01", "min_qty": "5",
                "qty_increment": "0.01",
            }], "has_more": False, "next_cursor": None}

        rows = PredictedClient("k", fetch=fake_fetch).instruments()
        self.assertEqual(rows[0].side, "NO")
        self.assertEqual(rows[0].event_key, "event:evt_foo_2027-01-01")
        self.assertEqual(rows[0].min_qty, 5.0)
        self.assertEqual(rows[0].qty_increment, 0.01)

    def test_default_base_is_predicted_gg(self):
        from predicted_client import DEFAULT_API_URL
        self.assertEqual(DEFAULT_API_URL, "https://predicted.gg")
        self.assertEqual(PredictedClient("k").base_url,
                         "https://predicted.gg")

    def test_kalshi_path_empty_when_no_kalshi_instruments(self):
        def exploding_fetch(url, **kw):
            raise AssertionError("must not fetch Kalshi with no contracts")

        quotes = KalshiQuotes(fetch=exploding_fetch)
        self.assertEqual(
            quotes.candidates([inst("FOO_YES.POLYMARKET")]), [])

    def test_orders_list_404_is_tolerated(self):
        def fake_fetch(url, **kw):
            raise ApiError(404, url, "not found")
        client = PredictedClient("k", fetch=fake_fetch)
        self.assertIsNone(client.orders())


class TestBotMockCycle(unittest.TestCase):
    def test_mock_cycle_dry_run_places_nothing(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = bot_mod.State(Path(tmp) / "state.json")
            logger = bot_mod.Logger()
            bot = bot_mod.Bot(bot_mod._MockClient(), "abcd1234", state,
                              logger, live=False, poly=bot_mod._MockPoly(),
                              kalshi=bot_mod._MockKalshi())
            when = datetime(2026, 12, 28, tzinfo=timezone.utc)
            summary = bot.cycle(now=when)
            self.assertEqual(summary["exits"], 1)       # held line locks
            self.assertGreater(summary["placed"], 0)    # dry-run entries
            self.assertLessEqual(summary["placed"],
                                 st.MAX_NEW_ORDERS_PER_CYCLE)
            # Every intent is tagged and persisted, none accepted live.
            for intent in state.intents.values():
                self.assertRegex(intent["client_order_id"],
                                 r"^mf1\.abcd1234\.\d+$")
                self.assertEqual(intent["status"], "dry_run")
            # Counter is monotonic across a fresh State on the same file.
            state2 = bot_mod.State(Path(tmp) / "state.json")
            self.assertGreater(state2.next_counter(),
                               state.data["counter"] - 1)

    def test_live_requires_commit8_and_key(self):
        env = dict(os.environ)
        env.pop("MF_COMMIT8", None)
        env.pop("RACE_COMMIT8", None)
        env.pop("PREDICTED_API_KEY", None)
        env.pop("CT_API_KEY", None)
        old = os.environ.copy()
        os.environ.clear()
        os.environ.update(env)
        try:
            self.assertEqual(bot_mod.main(["--live", "--once"]), 2)
        finally:
            os.environ.clear()
            os.environ.update(old)


class TestSandboxEntrypoint(unittest.TestCase):
    def test_main_copies_predicted_json_deterministically(self):
        import main as sandbox_main
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "output"
            old = {k: os.environ.get(k)
                   for k in ("MAKEFUN_BOT_DIR", "MAKEFUN_OUTPUT_DIR")}
            os.environ["MAKEFUN_BOT_DIR"] = str(ROOT)
            os.environ["MAKEFUN_OUTPUT_DIR"] = str(out)
            try:
                self.assertEqual(sandbox_main.main(), 0)
                first = (out / "PREDICTED.json").read_bytes()
                self.assertEqual(sandbox_main.main(), 0)
                second = (out / "PREDICTED.json").read_bytes()
            finally:
                for k, v in old.items():
                    if v is None:
                        os.environ.pop(k, None)
                    else:
                        os.environ[k] = v
            self.assertEqual(first, second)
            self.assertEqual(first, (ROOT / "PREDICTED.json").read_bytes())
            json.loads(first)  # placeholder is valid JSON


if __name__ == "__main__":
    unittest.main()
