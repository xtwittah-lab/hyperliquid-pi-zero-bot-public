# -*- coding: utf-8 -*-
"""PERF_V1 tests for the TFT HUD: pixel-identical fast gfx, partial framebuffer writes, flash, frame keys."""
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
import tft_gfx  # noqa: E402
import tft_hud  # noqa: E402


class TestGfx(unittest.TestCase):
    def test_text_cache_and_clip(self):
        a = tft_gfx.Canvas()
        a.text(10, 10, "Αρχική 123", (255, 255, 255), (0, 0, 0), "m")
        a.text(10, 10, "Αρχική 123", (255, 255, 255), (0, 0, 0), "m")  # cached path, same pixels
        b = tft_gfx.Canvas()
        b.text(10, 10, "Αρχική 123", (255, 255, 255), (0, 0, 0), "m")
        self.assertEqual(bytes(a.buf), bytes(b.buf))
        self.assertNotEqual(bytes(a.buf), bytes(tft_gfx.Canvas().buf))
        c = tft_gfx.Canvas()
        c.text(-7, -4, "Επιδόσεις", (255, 255, 255), (0, 0, 0), "l")
        c.text(300, 232, "Επιδόσεις", (255, 255, 255), (0, 0, 0), "l")  # clipped: must not raise / wrap
        self.assertEqual(len(c.buf), 320 * 240 * 2)

    def test_round_rect_matches_slow(self):
        for args in ((3, 4, 60, 32, (30, 41, 62), 6, (52, 66, 92)), (-5, 230, 50, 20, (1, 2, 3), 7, None)):
            a = tft_gfx.Canvas()
            a.round_rect(*args)
            b = tft_gfx.Canvas()
            b._round_rect_slow(*args)
            self.assertEqual(bytes(a.buf), bytes(b.buf))

    def test_rotate180(self):
        c = tft_gfx.Canvas()
        c.px(0, 0, (255, 0, 0))
        r = c.rotated180()
        self.assertEqual(bytes(r.buf[-2:]), bytes(c.buf[:2]))
        self.assertEqual(bytes(r.rotated180().buf), bytes(c.buf))


class TestScreen(unittest.TestCase):
    def setUp(self):
        fd, self.fb = tempfile.mkstemp()
        os.write(fd, b"\0" * (320 * 240 * 2))
        os.close(fd)
        self.s = tft_hud.Screen()
        self.s.fb, self.s.bpp = self.fb, 16

    def tearDown(self):
        os.unlink(self.fb)

    def panel(self):
        with open(self.fb, "rb") as f:
            return f.read()

    def test_partial_write_and_flash(self):
        c = tft_gfx.Canvas(320, 240, (10, 14, 23))
        self.assertEqual(self.s.write(c.to_fb()), 240)
        self.assertEqual(self.panel(), c.to_fb())
        c.fill_rect(0, 100, 50, 5, (255, 0, 0))
        self.assertEqual(self.s.write(c.to_fb()), 5)  # only the 5 changed rows
        self.assertEqual(self.panel(), c.to_fb())
        self.s.regs = [(4, 204, 102, 33, ("perf",))]
        self.s.flash_key(1)
        self.assertNotEqual(self.panel(), c.to_fb())
        self.assertEqual(self.s.flash_rows, (204, 237))
        self.s.clear_flash()  # restores exactly the frame
        self.assertEqual(self.panel(), c.to_fb())
        self.assertIsNone(self.s.flash_rows)
        before = self.panel()
        self.s.flash_tap(10, 210)
        self.assertNotEqual(self.panel(), before)  # inverted + framed immediately
        self.assertEqual(self.s.write(c.to_fb()), 33)  # same frame: flash rows rewritten
        self.assertEqual(self.panel(), c.to_fb())


class TestFrameKey(unittest.TestCase):
    def test_deps(self):
        ui = {"tab": "money", "scroll": 0, "sel": None, "dscroll": 0, "confirm": None}
        mt1 = (1, 2, 3, 4, 5, 6, 7)
        mt2 = (1, 2, 3, 99, 5, 98, 97)  # telemetry / state.json / i3 changed only
        k = lambda scr, mt, now=1000.0, u=ui: tft_hud.frame_key(scr, u, mt, 0.0, {"ts": 1}, now, 0)
        self.assertEqual(k("perf", mt1), k("perf", mt2))
        self.assertEqual(k("instr", mt1), k("instr", mt2))
        self.assertNotEqual(k("home", mt1), k("home", mt2))
        bot = dict(ui, tab="bot")
        self.assertNotEqual(k("perf", mt1, u=bot), k("perf", mt2, u=bot))
        self.assertNotEqual(k("home", mt1, 1000.0), k("home", mt1, 1061.0))  # clock minute
        self.assertEqual(k("wx", mt1, 1000.0), k("wx", mt1, 1061.0))

    def test_one_press_states(self):
        app = tft_hud.App(tempfile.mkdtemp())
        st = tft_hud._one_press_states(app)
        self.assertEqual([a.screen for a in st], ["perf", "wx", "instr"])
        self.assertEqual(app.screen, "home")  # original untouched
        app.go("wx")
        self.assertEqual([a.screen for a in tft_hud._one_press_states(app)][0], "home")


class TestKeysV2(unittest.TestCase):
    def test_deterministic_key_map(self):
        app = tft_hud.App(tempfile.mkdtemp())
        app.key(1)
        self.assertEqual((app.screen, app.ui["tab"]), ("perf", "money"))
        app.key(1)
        self.assertEqual(app.ui["tab"], "perf")
        app.key(1)
        self.assertEqual(app.ui["tab"], "bot")
        app.key(1)
        self.assertEqual((app.screen, app.ui["tab"]), ("perf", "stocks"))
        app.key(1)
        self.assertEqual((app.screen, app.ui["tab"]), ("perf", "money"))  # cycles, never home
        app.key(2)
        self.assertEqual(app.screen, "wx")
        app.key(2)
        self.assertEqual(app.screen, "wx")  # pressing again does NOT go home
        app.key(3)
        app.key(3)
        self.assertEqual(app.screen, "instr")
        app.key_hold(3)
        self.assertEqual(app.screen, "home")
        app.key(1)
        self.assertEqual((app.screen, app.ui["tab"]), ("perf", "money"))  # entering screen 1 starts at Λεφτά

    def _run_input(self, samples, period=0.01):
        import queue
        import threading

        class Keys(object):
            fast = True

            def __init__(self):
                self.i = 0

            def read(self):
                v = samples[min(self.i, len(samples) - 1)]
                self.i += 1
                return v

        class Touch(object):
            def read(self, t):
                time.sleep(t)
                return None

        import time
        scr = tft_hud.Screen()
        q = queue.Queue()
        th = tft_hud.InputThread(Touch(), Keys(), scr, q, period)
        th.start()
        time.sleep(period * (len(samples) + 15) + 0.2)
        out = []
        while not q.empty():
            out.append(q.get()[:2])
        return out

    def test_debounce_one_event_per_press(self):
        # bouncy press of KEY2 (1-sample glitches ignored), release, then a clean KEY3 press
        ev = self._run_input([0, 2, 0, 2, 2, 2, 0, 2, 2, 0, 0, 0, 3, 3, 3, 0, 0])
        self.assertEqual(ev, [("key", 2), ("key", 3)])

    def test_hold_goes_home(self):
        old = tft_hud.HOLD_S
        tft_hud.HOLD_S = 0.15
        try:
            ev = self._run_input([1] * 40 + [0] * 5)
        finally:
            tft_hud.HOLD_S = old
        self.assertEqual(ev, [("key", 1), ("hold", 1)])


class TestGpioFallback(unittest.TestCase):
    def test_no_gpiomem_falls_back(self):
        k = tft_hud.GpioKeys("none")
        if not os.path.exists("/dev/gpiomem"):
            self.assertFalse(k.fast)
        self.assertEqual(k.read(), 0)


if __name__ == "__main__":
    unittest.main()
