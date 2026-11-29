#!/usr/bin/env python3
"""C2: 13-coin I3 universe loaded from config + max concurrent open positions cap. stdlib only
(bot-level tests need the bot's SDK deps; skipped otherwise)."""
import json
import math
import sys
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE / "tests"))
import i3_strategy as I3  # noqa: E402

C2 = ["BTC", "ETH", "SOL", "HYPE", "XRP", "SUI", "ZEC", "NEAR", "ENA", "BNB", "LINK", "DOGE", "AVAX"]


class TestCoinLoading(unittest.TestCase):
    def test_defaults(self):
        p = I3.merged_cfg({})
        self.assertEqual(p["coins"], C2)
        self.assertEqual(p["max_open_positions"], 2)

    def test_config_json(self):
        cfg_path = HERE / "config.json" if (HERE / "config.json").is_file() else HERE / "config.example.json"
        cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
        p = I3.merged_cfg(cfg["i3"])
        self.assertEqual(p["coins"], C2)
        self.assertEqual(p["max_open_positions"], 2)
        for c in C2:
            self.assertIn(c, cfg["allowed_coins"])

    def test_normalisation_and_fallback(self):
        self.assertEqual(I3.merged_cfg({"coins": [" btc", "ETH", "BTC", "sol"]})["coins"], ["BTC", "ETH", "SOL"])
        self.assertEqual(I3.merged_cfg({"coins": "btc, eth"})["coins"], ["BTC", "ETH"])
        self.assertEqual(I3.merged_cfg({"coins": []})["coins"], C2)
        self.assertEqual(I3.merged_cfg({"coins": None})["coins"], C2)
        self.assertEqual(I3.merged_cfg({"max_open_positions": "3"})["max_open_positions"], 3)
        self.assertEqual(I3.merged_cfg({"max_open_positions": "x"})["max_open_positions"], 2)
        self.assertEqual(I3.merged_cfg({"max_open_positions": -1})["max_open_positions"], 0)

    def test_new_coin_can_signal_and_outside_coin_cannot(self):
        DAY = I3.DAY_MS
        t0 = 1700006400000 // DAY * DAY
        days = []
        for i in range(260):
            c = 100 + 3 * math.sin(i * 2 * math.pi / 9)
            o = 100 + 3 * math.sin((i - 1) * 2 * math.pi / 9)
            days.append((t0 + i * DAY, o, max(o, c) + 1, min(o, c) - 1, c, 1000.0))
        ctx = I3.DayContext(days)
        fc = max(d[2] for d in days[-20:]) + 0.5
        ind = ctx.indicators(days[-1][4], fc, days[-1][4], fc, 500.0)
        btc = {"bar_ret": 0.5, "atr_pct": 3.0, "prev_ret": 0.5}
        P = I3.merged_cfg({})
        self.assertEqual(I3.evaluate("ZEC", ctx, ind, 0.001, btc, 60.0, P)["signal"], 1)
        self.assertEqual(I3.evaluate("OP", ctx, ind, 0.001, btc, 60.0, P)["signal"], 0)


class TestCap(unittest.TestCase):
    def test_at_position_cap(self):
        self.assertFalse(I3.at_position_cap(0, 2))
        self.assertFalse(I3.at_position_cap(1, 2))
        self.assertTrue(I3.at_position_cap(2, 2))
        self.assertTrue(I3.at_position_cap(3, 2))
        self.assertFalse(I3.at_position_cap(10, 0))


try:
    import test_i3 as _T  # noqa: E402
    _HAVE_BOT = _T.bot_mod is not None
except Exception:  # pragma: no cover
    _T, _HAVE_BOT = None, False


@unittest.skipUnless(_HAVE_BOT, "bot deps not installed")
class TestBotCap(unittest.TestCase):
    def make(self):
        return _T.TestBotI3Routing.make(self)

    def test_entry_skipped_at_cap_and_existing_untouched(self):
        b = self.make()
        mids = {"BTC": str(self.hi20 + 0.5)}
        sigs = b.i3_evaluate(mids, {}, 60.0)
        self.assertEqual(sigs["BTC"]["signal"], 1)
        existing = {"ETH": {"side": "LONG", "size": 0.1, "entry_px": 100.0, "stop_px": 95.0, "tp_px": 120.0,
                            "strategy": I3.NAME, "tp1_hit": False},
                    "SOL": {"side": "LONG", "size": 1.0, "entry_px": 50.0, "stop_px": 45.0, "tp_px": 60.0,
                            "strategy": "legacy", "tp1_hit": False}}
        b.state["positions"].update(json.loads(json.dumps(existing)))
        b.i3_try_entry("BTC", dict(sigs["BTC"]), self.hi20 + 0.5, mids)
        self.assertEqual(b.opened, [])                      # 2/2 open -> skipped
        self.assertEqual(b.state["positions"], existing)    # existing positions / SL / TP untouched
        b.state["positions"].pop("SOL")
        b.i3_try_entry("BTC", dict(sigs["BTC"]), self.hi20 + 0.5, mids)
        self.assertEqual(len(b.opened), 1)                  # 1/2 -> entry allowed
        b.i3_try_entry("BTC", dict(sigs["BTC"]), self.hi20 + 0.5, mids)
        self.assertEqual(len(b.opened), 1)                  # 2/2 again -> skipped

    def test_cap_zero_means_unlimited(self):
        b = self.make()
        b.cfg["i3"]["max_open_positions"] = 0
        mids = {"BTC": str(self.hi20 + 0.5)}
        sigs = b.i3_evaluate(mids, {}, 60.0)
        for c in ("ETH", "SOL", "HYPE"):
            b.state["positions"][c] = {"side": "LONG", "size": 1, "entry_px": 1, "stop_px": 0.5, "tp_px": 2, "strategy": I3.NAME}
        b.i3_try_entry("BTC", dict(sigs["BTC"]), self.hi20 + 0.5, mids)
        self.assertEqual(len(b.opened), 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
