#!/usr/bin/env python3
"""I3 (daily 20-day breakout) signal rules + bot routing + backtest sanity check. stdlib only
(bot routing tests need the bot's SDK deps; the optional backtest check needs HL_BACKTEST_DIR; skipped otherwise)."""
import json
import math
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
import i3_strategy as I3  # noqa: E402

DAY = I3.DAY_MS
C2_COINS = ["BTC", "ETH", "SOL", "HYPE", "XRP", "SUI", "ZEC", "NEAR", "ENA", "BNB", "LINK", "DOGE", "AVAX"]


def make_days(n=260, base=100.0, amp=3.0, period=9, vol=1000.0, t0=1700006400000 // DAY * DAY):
    out = []
    for i in range(n):
        c = base + amp * math.sin(i * 2 * math.pi / period)
        o = base + amp * math.sin((i - 1) * 2 * math.pi / period)
        out.append((t0 + i * DAY, o, max(o, c) + 1.0, min(o, c) - 1.0, c, vol))
    return out


NEUTRAL_BTC = {"bar_ret": 0.5, "atr_pct": 3.0, "prev_ret": 0.5}


def sig_for(days, fc, coin="ETH", fund=0.001, btc=None, breadth=60.0, fo=None, fh=None, fl=None, fv=500.0):
    ctx = I3.DayContext(days)
    pc = days[-1][4]
    fo = pc if fo is None else fo
    fh = max(fo, fc) if fh is None else fh
    fl = min(fo, fc) if fl is None else fl
    ind = ctx.indicators(fo, fh, fl, fc, fv)
    return I3.evaluate(coin, ctx, ind, fund, btc or NEUTRAL_BTC, breadth), ind, ctx


class TestI3Signal(unittest.TestCase):
    def test_breakout_above_20d_high_and_ema50(self):
        days = make_days()
        hi20 = max(d[2] for d in days[-20:])
        r, ind, ctx = sig_for(days, hi20 + 0.5)
        self.assertTrue(ctx.warm)
        self.assertAlmostEqual(ind["dc_h"], hi20)
        self.assertLess(ind["rsi"], 70)
        self.assertEqual(r["signal"], 1, r)
        self.assertEqual(r["branch"], 3)
        self.assertAlmostEqual(r["stop"], ind["fc"] - 2.2 * ind["atr"])
        self.assertAlmostEqual(r["tp"], ind["fc"] + 2.6 * ind["atr"])

    def test_no_signal_at_or_below_20d_high(self):
        days = make_days()
        hi20 = max(d[2] for d in days[-20:])
        r, _, _ = sig_for(days, hi20)  # equal is not a breakout (strict >)
        self.assertEqual(r["signal"], 0)
        r, _, _ = sig_for(days, hi20 - 1)
        self.assertEqual(r["signal"], 0)

    def test_rsi_overbought_blocks(self):
        days = make_days(amp=0.2)
        days = days[:-6] + [(d[0], d[4], d[4] + 3 * k + 0.5, d[4] - 0.1, d[4] + 3 * k, d[5]) for k, d in enumerate(days[-6:], 1)]
        r, ind, _ = sig_for(days, days[-1][2] + 3)
        self.assertGreaterEqual(ind["rsi"], 70)
        self.assertEqual(r["signal"], 0)

    def test_below_ema50_blocks(self):
        # long downtrend then a bounce above the (low) 20d high but still below EMA50
        days = []
        t0 = 1700006400000 // DAY * DAY
        for i in range(260):
            c = 300 - i if i < 230 else 70 + 0.2 * math.sin(i)
            days.append((t0 + i * DAY, c + 0.1, c + 0.5, c - 0.5, c, 1000.0))
        hi20 = max(d[2] for d in days[-20:])
        r, ind, _ = sig_for(days, hi20 + 0.3)
        self.assertLess(ind["fc"], ind["ema_s"])
        self.assertEqual(r["signal"], 0)

    def test_warmup_needs_221_completed_days(self):
        days = make_days(n=220)
        hi20 = max(d[2] for d in days[-20:])
        r, _, ctx = sig_for(days, hi20 + 0.5)
        self.assertFalse(ctx.warm)
        self.assertEqual(r["signal"], 0)
        r, _, ctx = sig_for(make_days(n=221), hi20 + 0.5)
        self.assertTrue(ctx.warm)

    def test_btc_dump_vetoes_alts_not_btc(self):
        days = make_days()
        hi20 = max(d[2] for d in days[-20:])
        dump = {"bar_ret": -3.0, "atr_pct": 3.0, "prev_ret": -3.0}
        self.assertEqual(sig_for(days, hi20 + 0.5, coin="SOL", btc=dump)[0]["signal"], 0)
        self.assertEqual(sig_for(days, hi20 + 0.5, coin="BTC", btc=dump)[0]["signal"], 1)
        weak = {"bar_ret": -0.5, "atr_pct": 3.0, "prev_ret": -1.5}  # second leg needs breadth < 25 %
        self.assertEqual(sig_for(days, hi20 + 0.5, coin="ETH", btc=weak, breadth=20)[0]["signal"], 0)
        self.assertEqual(sig_for(days, hi20 + 0.5, coin="ETH", btc=weak, breadth=40)[0]["signal"], 1)

    def test_satellites_never_and_funding_filter(self):
        days = make_days()
        hi20 = max(d[2] for d in days[-20:])
        self.assertEqual(sig_for(days, hi20 + 0.5, coin="OP")[0]["signal"], 0)  # not in i3.coins
        self.assertEqual(sig_for(days, hi20 + 0.5, fund=0.031)[0]["signal"], 0)
        self.assertEqual(sig_for(days, hi20 + 0.5, fund=0.03)[0]["signal"], 1)

    def test_conviction_risk(self):
        days = make_days()
        hi20 = max(d[2] for d in days[-20:])
        r = sig_for(days, hi20 + 0.5, fund=0.001, breadth=40, fv=100)[0]
        self.assertAlmostEqual(r["risk"], 1.2)
        r = sig_for(days, hi20 + 0.5, fund=-0.001, breadth=40, fv=100)[0]
        self.assertAlmostEqual(r["risk"], 1.55)
        r = sig_for(days, hi20 + 0.5, fund=0.001, breadth=60, fv=5000)[0]
        self.assertAlmostEqual(r["risk"], 1.85)

    def test_mid_replaces_close_and_split(self):
        days = make_days(n=262)
        now = days[-1][0] + 3600 * 1000 * 5
        done, forming = I3.split_completed(days, now)
        self.assertEqual(len(done), 261)
        self.assertEqual(forming, days[-1])
        raw = [{"t": d[0], "o": str(d[1]), "h": str(d[2]), "l": str(d[3]), "c": str(d[4]), "v": str(d[5])} for d in days]
        self.assertEqual(I3.parse_candles(raw)[-1][0], days[-1][0])
        ctx = I3.DayContext(done)
        hi20 = ctx.dc_h
        r = I3.coin_signal("BTC", ctx, forming, 0.001, NEUTRAL_BTC, 60, mid=hi20 + 1)
        self.assertEqual(r["ind"]["fc"], hi20 + 1)
        self.assertGreaterEqual(r["ind"]["fh"], hi20 + 1)
        self.assertEqual(r["signal"], 1)

    def test_indicator_math_matches_reference(self):
        """ATR/RSI/EMA formulas vs a direct re-statement of engine.py's definitions."""
        days = make_days(n=300, amp=5, period=13)
        ctx = I3.DayContext(days)
        C = [d[4] for d in days]
        # windowed EMA50 over the 220-bar window ending with a forming bar of close fc
        fc = 107.0
        win = C[-219:] + [fc]
        e = win[0]
        for x in win[1:]:
            e = e + (2.0 / 51) * (x - e)
        ind = ctx.indicators(C[-1], max(C[-1], fc), min(C[-1], fc), fc, 100.0)
        self.assertAlmostEqual(ind["ema_s"], e, places=9)
        self.assertAlmostEqual(ind["dc_h"], max(d[2] for d in days[-20:]))


class TestI3Backtest(unittest.TestCase):
    PY = os.path.join(os.environ.get("HL_BACKTEST_DIR", ""), ".venv", "bin", "python")

    @unittest.skipUnless(os.path.exists(os.path.join(os.environ.get("HL_BACKTEST_DIR", ""), "engine.py")) and os.path.exists(PY)
                         and (HERE / "tools" / "i3_backtest_check.py").exists(), "hl-backtest not on this machine")
    def test_reproduces_reported_numbers(self):
        out = os.path.join(tempfile.mkdtemp(), "bt.json")
        subprocess.run([self.PY, str(HERE / "tools" / "i3_backtest_check.py"), "--json", out], check=True,
                       stdout=subprocess.DEVNULL, timeout=900)
        with open(out) as f:
            res = json.load(f)
        for c, v in res["compare"].items():
            self.assertEqual(v["only_engine"] + v["only_ours"], 0, (c, v))
        rep = {"30d": (-0.3, 1), "6m": (1.5, 21), "1y": (6.3, 37), "3y": (12.3, 87)}
        for h, (ret, n) in rep.items():
            v = res["horizons"][h]
            self.assertAlmostEqual(v["ours_ret"], ret, delta=0.3, msg=h)
            self.assertLessEqual(abs(v["ours_trades"] - n), 2, h)


try:
    import bot as bot_mod
except Exception:  # pragma: no cover
    bot_mod = None


class FakeInfo(object):
    def __init__(self, days):
        self.days = days
        self.calls = []

    def candles_snapshot(self, coin, interval, start, end):
        self.calls.append((coin, interval, start, end))
        return [{"t": d[0], "o": d[1], "h": d[2], "l": d[3], "c": d[4], "v": d[5]} for d in self.days if start <= d[0] <= end]


@unittest.skipIf(bot_mod is None, "bot deps not installed")
class TestBotI3Routing(unittest.TestCase):
    def make(self):
        b = bot_mod.HyperliquidBot.__new__(bot_mod.HyperliquidBot)
        cfg_path = HERE / "config.json" if (HERE / "config.json").is_file() else HERE / "config.example.json"
        b.cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
        now = int(time.time() * 1000)
        day0 = now // DAY * DAY
        days = make_days(n=300, t0=day0 - 299 * DAY)
        b.info = FakeInfo(days)
        b.mode = "paper_sim"
        b.exchange = None
        b.state = {"positions": {}, "equity_usdc": 100.0, "cash_usdc": 100.0, "bot_sleeve": {"free_margin": 100.0}}
        b.sz_decimals = {"BTC": 5, "ETH": 4, "SOL": 2, "HYPE": 2}
        b._i3_ctx, b._i3_slot, b._i3_last = {}, None, {}
        b.round_px = lambda coin, px: round(px, 4)
        b.round_sz = lambda coin, sz: round(sz, 4)
        b.opened = []
        b.open_position = lambda *a: b.opened.append(a) or b.state["positions"].__setitem__(a[0], {"side": a[1], "size": a[2], "entry_px": a[3], "stop_px": a[4], "tp_px": a[5], "strategy": a[6], "tp1_hit": False})
        b.closed = []
        b.close_position = lambda coin, px, reason: b.closed.append((coin, reason)) or b.state["positions"].pop(coin, None)
        b.stop_cooldown_remaining = lambda coin: 0.0

        class C(object):
            def preempt_for_main_entry(self, *a):
                pass
        b.carry = C()
        bot_mod.save_state = lambda *a, **k: None
        bot_mod.notify_webhook = lambda *a, **k: True
        bot_mod.I3_SIGNALS_PATH = Path(tempfile.mkdtemp()) / "i3_signals.json"
        self.hi20 = max(d[2] for d in days[-21:-1])
        return b

    def test_config_live_and_legacy_entries_off(self):
        b = self.make()
        self.assertTrue(b.i3_enabled())
        self.assertFalse(b.legacy_entries_enabled())
        self.assertEqual(b.i3_cfg()["coins"], C2_COINS)
        self.assertEqual(b.i3_cfg()["max_open_positions"], 2)

    def test_evaluate_uses_mid_and_enters_long(self):
        b = self.make()
        mids = {c: str(self.hi20 + 0.5) for c in ("BTC", "ETH", "SOL", "HYPE")}
        sigs = b.i3_evaluate(mids, {}, 60.0)
        self.assertTrue({"BTC", "HYPE", "ETH", "SOL"} <= set(sigs))
        self.assertEqual(sigs["BTC"]["signal"], 1, sigs["BTC"])
        b.i3_try_entry("BTC", sigs["BTC"], self.hi20 + 0.5, mids)
        self.assertEqual(len(b.opened), 1)
        coin, side, sz, px, stop, tp, strat, reason = b.opened[0]
        self.assertEqual((coin, side, strat), ("BTC", "LONG", I3.NAME))
        self.assertLess(stop, px)
        self.assertGreater(tp, px)
        # sizing: risk% of the bot sleeve ($100) / stop distance, capped 1.5x
        self.assertLessEqual(sz * px, 150.0 + 1e-6)
        # 2nd call: daily history cached, only the forming candle is fetched
        n_calls = len(b.info.calls)
        b.i3_evaluate(mids, {}, 60.0)
        self.assertTrue(all(c[2] >= (int(time.time() * 1000) // DAY - 1) * DAY for c in b.info.calls[n_calls:]))

    def test_cooldown_blocks_entry(self):
        b = self.make()
        b.stop_cooldown_remaining = lambda coin: 3600.0
        mids = {c: str(self.hi20 + 0.5) for c in ("BTC",)}
        sigs = b.i3_evaluate(mids, {}, 60.0)
        b.i3_try_entry("BTC", sigs["BTC"], self.hi20 + 0.5, mids)
        self.assertEqual(b.opened, [])

    def test_manage_trails_only_on_fresh_and_stops(self):
        b = self.make()
        b.check_partial_tp_and_breakeven = lambda coin, mid, atr: False
        b.state["positions"]["ETH"] = {"side": "LONG", "size": 0.1, "entry_px": 100.0, "stop_px": 95.0, "tp_px": 120.0,
                                       "strategy": I3.NAME, "tp1_hit": False}
        pos = b.state["positions"]["ETH"]
        summ = {"trigger_sync": {}}
        b.i3_manage_position("ETH", pos, 110.0, {"atr": 2.0}, False, [], summ)
        self.assertEqual(pos["stop_px"], 95.0)            # not a 15-min evaluation -> no trailing
        b.i3_manage_position("ETH", pos, 110.0, {"atr": 2.0}, True, [], summ)
        self.assertAlmostEqual(pos["stop_px"], 110.0 - 4.4)
        b.i3_manage_position("ETH", pos, 105.0, {"atr": 2.0}, True, [], summ)
        self.assertEqual(b.closed, [("ETH", "STOP_LOSS")])

    def test_step_routing_keeps_legacy_positions_on_old_logic(self):
        """A legacy (1h) position is never handed to I3 management and no 1h entry happens on other coins."""
        b = self.make()
        src = (HERE / "bot.py").read_text(encoding="utf-8")
        self.assertIn('pos0.get("strategy") == i3_strategy.NAME', src)
        self.assertIn("if PAUSED_FLAG_PATH.exists() or not legacy_entries:", src)
        self.assertIn("elif not legacy_entries and pos0 is None:", src)


if __name__ == "__main__":
    unittest.main(verbosity=2)
