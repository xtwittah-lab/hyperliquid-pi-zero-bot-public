# -*- coding: utf-8 -*-
"""TOUCH_CAL_V1 tests: tap median sampling, calibration fit (all 8 orientations), config save, App flow."""
import json
import os
import random
import shutil
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
import tft_hud  # noqa: E402

W, H = tft_hud.W, tft_hud.H


def fake_raw(x, y, swap, ix, iy, rng=(300, 3750, 500, 3650)):
    """inverse of TouchReader.map for a given orientation"""
    fx, fy = x / float(W), y / float(H)
    if ix:
        fx = 1 - fx
    if iy:
        fy = 1 - fy
    a = rng[0] + fx * (rng[1] - rng[0])
    b = rng[2] + fy * (rng[3] - rng[2])
    return (b, a) if swap else (a, b)


def events(points, down_noise=None):
    """evdev stream of one press with the given raw samples, ads7846 order"""
    ev = [(1, 330, 1)]
    for (a, b) in points:
        ev += [(3, 0, int(a)), (3, 1, int(b)), (3, 24, 100), (0, 0, 0)]
    ev += [(1, 330, 0), (3, 24, 0), (0, 0, 0)]
    return ev


class TestCalibration(unittest.TestCase):
    def test_all_orientations(self):
        tg = tft_hud.cal_targets()
        r = random.Random(1)
        for swap in (False, True):
            for ix in (False, True):
                for iy in (False, True):
                    raws = []
                    for (x, y) in tg:
                        a, b = fake_raw(x, y, swap, ix, iy)
                        raws.append((a + r.uniform(-15, 15), b + r.uniform(-15, 15)))
                    cfg, err = tft_hud.compute_calibration(raws, tg)
                    self.assertEqual((cfg["swap_xy"], cfg["invert_x"], cfg["invert_y"]), (swap, ix, iy))
                    self.assertLess(err, 5)
                    tr = tft_hud.TouchReader([], cfg)
                    for (x, y) in [(160, 120), (5, 5), (300, 200)]:
                        mx, my = tr.map(*fake_raw(x, y, swap, ix, iy))
                        self.assertLessEqual(abs(mx - x), 3)
                        self.assertLessEqual(abs(my - y), 3)

    def test_rejects_bad(self):
        tg = tft_hud.cal_targets()
        with self.assertRaises(ValueError):  # same spot four times
            tft_hud.compute_calibration([(2000, 2000)] * 4, tg)
        raws = [fake_raw(x, y, False, False, True) for (x, y) in tg]
        raws[2] = raws[0]  # one tap at the wrong corner
        with self.assertRaises(ValueError):
            tft_hud.compute_calibration(raws, tg)

    def test_save_only_touch(self):
        d = tempfile.mkdtemp()
        try:
            root = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
            src = os.path.join(root, "config.json")
            if not os.path.isfile(src):
                src = os.path.join(root, "config.example.json")
            p = os.path.join(d, "config.json")
            shutil.copy(src, p)
            before = json.load(open(p, encoding="utf-8"))
            cal = {"x_min": 1, "x_max": 2, "y_min": 3, "y_max": 4, "swap_xy": True, "invert_x": True,
                   "invert_y": False}
            tft_hud.save_touch_cal(cal, p)
            after = json.load(open(p, encoding="utf-8"))
            t = after["tft"].pop("touch")
            before["tft"].pop("touch")
            self.assertEqual(before, after)  # nothing else changed
            for k, v in cal.items():
                self.assertEqual(t[k], v)
            self.assertIn("calibrated_at", t)
        finally:
            shutil.rmtree(d)


class TestTouchReader(unittest.TestCase):
    CAL = {"x_min": 0, "x_max": 3200, "y_min": 0, "y_max": 2400, "swap_xy": False, "invert_x": False,
           "invert_y": False}

    def feed(self, tr, evs):
        out = []
        for e in evs:
            t = tr.feed(*e)
            if t is not None:
                out.append(t)
        return out

    def test_tap_median_ignores_first_outlier(self):
        tr = tft_hud.TouchReader([], self.CAL)
        out = self.feed(tr, events([(3000, 100), (1000, 1000), (1010, 1005), (1020, 990), (1000, 1000)]))
        self.assertEqual(len(out), 1)  # one tap per press
        self.assertEqual(out[0], (101, 100))

    def test_short_tap(self):
        tr = tft_hud.TouchReader([], self.CAL)
        self.assertEqual(self.feed(tr, events([(1600, 1200)])), [(160, 120)])

    def test_raw_mode(self):
        tr = tft_hud.TouchReader([], self.CAL)
        tr.raw_mode = True
        pts = [(100, 100), (900, 900)] + [(2000 + i, 1500 - i) for i in range(7)]
        self.assertEqual(self.feed(tr, events(pts)), [(2003, 1497)])
        self.assertEqual(self.feed(tr, events([(5, 5), (6, 6)])), [])  # too short for calibration


class TestAppCal(unittest.TestCase):
    def test_flow(self):
        clock = [1000.0]
        app = tft_hud.App(now_fn=lambda: clock[0])
        app.key(3)
        app.key_hold(3)
        self.assertEqual(app.screen, "home")
        app.cal_start()
        self.assertTrue(app.cal_active)
        saved = []
        tg = tft_hud.cal_targets()
        for i, (x, y) in enumerate(tg):
            clock[0] += 2
            tft_hud.render("cal", None, app.ui)  # every step renders
            r = app.cal_point(*fake_raw(x, y, False, False, True), on_done=lambda c, e: saved.append(c))
        self.assertIsNotNone(r)
        self.assertEqual(saved[0]["invert_y"], True)
        self.assertFalse(app.cal_active)
        self.assertEqual(app.ui["cal"]["msg"], "Έτοιμο")
        tft_hud.render("cal", None, app.ui)
        clock[0] += 3
        app.cal_tick()
        self.assertEqual(app.screen, "home")
        self.assertNotIn("cal", app.ui)

    def test_cancel_timeout_retry(self):
        clock = [0.0]
        app = tft_hud.App(now_fn=lambda: clock[0])
        app.cal_start()
        app.key(1)
        self.assertEqual(app.ui["cal"]["msg"], "Ακυρώθηκε")
        self.assertFalse(app.cal_active)
        clock[0] += 2
        app.cal_tick()
        self.assertEqual(app.screen, "home")
        app.cal_start()
        clock[0] += 31
        app.cal_tick()
        self.assertEqual(app.ui["cal"]["msg"], "Λήξη χρόνου")
        app.cal_start()
        for _ in range(4):
            app.cal_point(2000, 2000, on_done=lambda c, e: self.fail("must not save"))
        self.assertTrue(app.cal_active)
        self.assertEqual(app.ui["cal"]["step"], 0)
        self.assertIn("retry", app.ui["cal"])
        tft_hud.render("cal", None, app.ui)
        self.assertEqual(tft_hud._one_press_states(app), [])

    def test_rotate180_targets(self):
        app = tft_hud.App(now_fn=lambda: 5.0)
        app.cal_start()
        saved = []
        for (x, y) in tft_hud.cal_targets():
            px, py = W - 1 - x, H - 1 - y
            app.cal_point(*fake_raw(px, py, False, False, True), rotate=180, on_done=lambda c, e: saved.append(c))
        self.assertEqual(saved[0]["invert_y"], True)
        self.assertEqual(saved[0]["invert_x"], False)


if __name__ == "__main__":
    unittest.main()
