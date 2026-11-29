#!/usr/bin/env python3
"""SLEEP_V1 / EARN_V1 tests for the TFT HUD (stdlib only)."""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import tft_hud  # noqa: E402


class Clock(object):
    def __init__(self, t=1000.0):
        self.t = t

    def __call__(self):
        return self.t


class TestSleep(unittest.TestCase):
    def setUp(self):
        self.clk = Clock()
        self.app = tft_hud.App(now_fn=self.clk)

    def test_sleeps_after_idle_and_not_before(self):
        self.clk.t += 119
        self.assertFalse(self.app.idle_check(60, 120))
        self.assertEqual(self.app.screen, "home")
        self.clk.t += 2
        self.assertEqual(self.app.idle_check(60, 120), "sleep")
        self.assertEqual(self.app.screen, "off")
        self.clk.t += 500
        self.assertFalse(self.app.idle_check(60, 120))  # stays off, no flapping

    def test_zero_disables_sleep(self):
        self.clk.t += 10000
        self.assertFalse(self.app.idle_check(60, 0))
        self.assertEqual(self.app.screen, "home")

    def test_idle_home_still_works_before_sleep(self):
        self.app.key(2)
        self.assertEqual(self.app.screen, "wx")
        self.clk.t += 61
        self.assertTrue(self.app.idle_check(60, 120))
        self.assertEqual(self.app.screen, "home")
        self.clk.t += 60
        self.assertEqual(self.app.idle_check(60, 120), "sleep")

    def test_waking_key_only_wakes(self):
        self.clk.t += 121
        self.app.idle_check(60, 120)
        for n in (1, 2, 3):
            self.app.go("off")
            self.app.key(n)
            self.assertEqual(self.app.screen, "home")  # not perf / wx / instr
            self.assertEqual(self.app.ui.get("tab"), "money")
        self.app.key(2)  # next press acts normally
        self.assertEqual(self.app.screen, "wx")

    def test_no_sleep_during_calibration(self):
        self.app.cal_start()
        self.clk.t += 25
        self.assertFalse(self.app.idle_check(60, 20))
        self.assertEqual(self.app.screen, "cal")

    def test_no_flash_while_off(self):
        s = tft_hud.Screen()
        s.fb = "/nonexistent-fb"
        s.frame = bytes(tft_hud.W * tft_hud.H * 2)
        s.screen = "off"
        s.flash(10, 10, 50, 50)  # would raise/write if not skipped
        self.assertIsNone(s.flash_rows)

    def test_backlight_falls_back_to_black_frame(self):
        b = tft_hud.Backlight()
        b._paths = lambda fb: [("/nonexistent/blank", "0", "4")]
        self.assertEqual(b.set(False, "/dev/fb9"), "black frame")
        self.assertIn("/nonexistent/blank", b.dead)
        self.assertEqual(b.set(True, "/dev/fb9"), "black frame")


class TestBacklightGpio(unittest.TestCase):
    def test_refuses_key_and_lcd_pins(self):
        for g in (18, 23, 24, 26, 21, 20, 22, 27, 8, 17):
            self.assertIsNone(tft_hud.Backlight(g).gpio)
        self.assertEqual(tft_hud.Backlight(13).gpio, 13)
        self.assertIsNone(tft_hud.Backlight(None).gpio)

    def test_gpio_levels(self):
        calls = []
        orig = tft_hud.subprocess.run
        tft_hud.subprocess.run = lambda a, **k: calls.append(a)
        try:
            b = tft_hud.Backlight(13)
            self.assertEqual(b.set(False), "gpio13")
            self.assertEqual(b.set(True), "gpio13")
            b2 = tft_hud.Backlight(13, active_high=False)
            b2.set(False)
        finally:
            tft_hud.subprocess.run = orig
        self.assertEqual(calls, [["pinctrl", "set", "13", "op", "dl"], ["pinctrl", "set", "13", "op", "dh"],
                                 ["pinctrl", "set", "13", "op", "dh"]])


class TestEarnRows(unittest.TestCase):
    def model(self, earn=85.01):
        money = [{"key": "perp", "label": "Perp", "usd": 100.0, "note": "", "target_pct": 25.0, "actual_pct": 23.0},
                 {"key": "spot_btc", "label": "BTC", "usd": 0.0, "note": "", "target_pct": 22.5, "actual_pct": 20.6},
                 {"key": "spot_usdc", "label": "USDC", "usd": 5.2, "note": "", "target_pct": None, "actual_pct": 1.2},
                 {"key": "earn", "label": "Earn USDC (τόκος)", "usd": earn, "note": "βάση $85.00", "target_pct": None, "actual_pct": 19.4},
                 {"key": "hlp", "label": "HLP", "usd": 137.25, "note": "", "target_pct": 30.0, "actual_pct": 31.4},
                 {"key": "growi", "label": "Growi", "usd": 109.3, "note": "", "target_pct": 22.5, "actual_pct": 25.0},
                 {"key": "dip", "label": "Dip", "usd": 0.0, "note": "", "target_pct": None, "actual_pct": 0.0}]
        z = {"pnl": 0.0, "pct": 0.0}
        perf = {k: {"value": v, "day": z, "month": z, "year": z, "all": z}
                for k, v in (("bot", 100), ("core", 5.2), ("earn", earn), ("hlp", 137), ("growi", 109),
                             ("dip_BTC", 0), ("dip_ETH", 0), ("total", 437))}
        return {"ui": {"money": money, "total": 437.0, "perp": {"free": 99}, "signals": {}}, "perf": perf,
                "equity": {"total": 437.0}, "updated_ts": 0, "items": [], "todo": [], "info_new": [],
                "bot": {"risk": "", "positions": 0}}

    def test_render_money_perf_home_with_earn(self):
        m = self.model()
        for tab in ("money", "perf"):
            c, regs = tft_hud.render("perf", m, {"tab": tab})
            self.assertIsNotNone(c)
        c, regs = tft_hud.render("home", m, {})
        self.assertIsNotNone(c)



class TestClosedGrowiParkedPerp(unittest.TestCase):
    """CLOSE_GROWI_V1 / PERP_PARKED_V1: no Growi on the TFT, perp shown as parked (not a deviation)"""
    def model(self):
        money = [{"key": "perp", "label": "Perp", "usd": 0.0, "note": "παρκαρισμένο στο HLP", "target_pct": None,
                  "actual_pct": 0.0, "parked": True},
                 {"key": "spot_btc", "label": "BTC", "usd": 0.0, "note": "", "target_pct": 22.5, "actual_pct": 1.2},
                 {"key": "spot_usdc", "label": "USDC", "usd": 5.2, "note": "", "target_pct": None, "actual_pct": 1.2},
                 {"key": "earn", "label": "Earn", "usd": 85.0, "note": "", "target_pct": None, "actual_pct": 20.0},
                 {"key": "hlp", "label": "HLP", "usd": 335.0, "note": "", "target_pct": 77.5, "actual_pct": 78.0},
                 {"key": "dip", "label": "Dip", "usd": 0.0, "note": "", "target_pct": None, "actual_pct": 0.0}]
        z = {"pnl": 0.0, "pct": 0.0}
        perf = {k: {"value": v, "day": z, "month": z, "year": z, "all": {"pnl": -23.3, "pct": -19.2} if k == "growi" else z}
                for k, v in (("bot", 0), ("core", 5.2), ("earn", 85), ("hlp", 335), ("growi", 0), ("total", 425))}
        return {"ui": {"money": money, "total": 425.0, "perp": {"free": 0}, "signals": {}, "perp_parked": True,
                       "closed_sleeves": ["growi"]}, "perf": perf,
                "equity": {"total": 425.0}, "updated_ts": 0, "items": [], "todo": [], "info_new": [],
                "bot": {"risk": "", "positions": 0}}

    def texts(self, screen, tab):
        seen = []
        orig = tft_hud.tft_gfx.Canvas.text

        def rec(self_c, x, y, txt, *a, **k):
            seen.append(str(txt))
            return orig(self_c, x, y, txt, *a, **k)
        tft_hud.tft_gfx.Canvas.text = rec
        try:
            tft_hud.render(screen, self.model(), {"tab": tab} if tab else {})
        finally:
            tft_hud.tft_gfx.Canvas.text = orig
        return seen

    def test_no_growi_and_parked_label(self):
        for screen, tab in (("perf", "money"), ("perf", "perf"), ("home", None)):
            t = self.texts(screen, tab)
            self.assertFalse(any("Growi" in x for x in t), (screen, tab, t))
        self.assertTrue(any("παρκ" in x for x in self.texts("perf", "money")))
        self.assertTrue(any("παρκ" in x for x in self.texts("home", None)))


if __name__ == "__main__":
    unittest.main()
