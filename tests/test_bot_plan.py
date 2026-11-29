#!/usr/bin/env python3
"""bot.py PLAN_V2 risk guards / sizing on the bot's own perp sleeve. Needs the bot's deps (SDK) -> skipped otherwise."""
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
try:
    import bot as bot_mod
except Exception as e:  # pragma: no cover
    bot_mod = None
    IMPORT_ERR = e


class FakeInfo(object):
    def __init__(self):
        self.ledger = []
        self.fail = False

    def post(self, path, payload):
        if self.fail:
            raise IOError("timeout")
        return [r for r in self.ledger if payload["startTime"] <= r["time"] <= payload["endTime"]]

    def user_state(self, a):
        return {"marginSummary": {"accountValue": "0"}}


@unittest.skipIf(bot_mod is None, "bot deps not installed")
class TestBotSleeve(unittest.TestCase):
    def make(self, perp_av=1000.0, withdrawable=100.0):
        b = bot_mod.HyperliquidBot.__new__(bot_mod.HyperliquidBot)
        cfg_path = HERE / "config.json" if (HERE / "config.json").is_file() else HERE / "config.example.json"
        b.cfg = json.load(open(cfg_path, encoding="utf-8"))
        b.account_address = "0x1111111111111111111111111111111111111111"
        b.info = FakeInfo()
        b.state = {"positions": {}}
        b.sz_decimals = {"BTC": 5}
        b.flattened = []
        b._pv = {"perp_av": perp_av, "wd": withdrawable}

        def sync(mids):
            b.state["equity_breakdown"] = {"perp_account_value": b._pv["perp_av"], "total_equity": b._pv["perp_av"] + 300}
            b.state["cash_usdc"] = b._pv["wd"]
            b.state["equity_usdc"] = b._pv["perp_av"] + 300
            return b._pv["perp_av"] + 300
        b.sync_live_equity_and_positions = sync
        b.flatten_all_positions = lambda mids, reason: b.flattened.append(reason)
        self.tmp = tempfile.mkdtemp()
        bot_mod.PLAN_STATE_PATH = Path(self.tmp) / "plan_state.json"
        bot_mod.STATE_PATH = Path(self.tmp) / "state.json"
        bot_mod.notify_webhook = lambda *a, **k: True
        bot_mod.save_state = lambda *a, **k: None  # NEVER touch the real state.json (default arg is bound early)
        return b

    def test_transfers_do_not_trip_kill_switch(self):
        b = self.make()
        ok, msg = b.check_risk_guards({})
        self.assertTrue(ok, msg)
        # user moves $750 out of perp (vault deposits + to spot): perp AV drops 75 %
        now_ms = int(time.time() * 1000)
        b.info.ledger += [
            {"time": now_ms, "hash": "a", "delta": {"type": "vaultDeposit", "vault": "0xdfc24b077bc1425ad1dea75bcb6f8158e10df303", "usdc": "400"}},
            {"time": now_ms, "hash": "b", "delta": {"type": "vaultDeposit", "vault": "0x2222222222222222222222222222222222222222", "usdc": "250"}},
            {"time": now_ms, "hash": "c", "delta": {"type": "send", "user": b.account_address, "destination": b.account_address,
                                                    "sourceDex": "", "destinationDex": "spot", "usdcValue": "100", "token": "USDC"}},
        ]
        b._pv["perp_av"] = 250.0
        ok, msg = b.check_risk_guards({})
        self.assertTrue(ok, msg)
        self.assertAlmostEqual(b.state["bot_sleeve"]["idx"], 1.0, places=6)
        self.assertFalse(b.state.get("daily_kill_switch"))
        self.assertAlmostEqual(b.state["equity_usdc"], 250.0)  # sizing base = bot sleeve, not total equity

    def test_real_loss_trips_daily_then_total_on_sleeve(self):
        b = self.make(perp_av=100.0)
        b.check_risk_guards({})
        b._pv["perp_av"] = 94.0  # -6 % on the sleeve (total portfolio only -1.5 %)
        for _ in range(5):  # ledger-lag hold: unexplained jump waits up to 5 cycles
            ok, msg = b.check_risk_guards({})
            self.assertTrue(ok, msg)
        ok, msg = b.check_risk_guards({})
        self.assertFalse(ok)
        self.assertTrue(b.state["daily_kill_switch"])
        self.assertEqual(b.flattened, [])
        b._pv["perp_av"] = 84.0  # -16 % from the sleeve peak
        for _ in range(6):
            ok, msg = b.check_risk_guards({})
        self.assertFalse(ok)
        self.assertEqual(b.flattened, ["KILL_SWITCH_TOTAL_DD"])

    def test_ledger_failure_holds_index(self):
        b = self.make(perp_av=100.0)
        b.check_risk_guards({})
        b.info.fail = True
        b._pv["perp_av"] = 50.0  # e.g. a transfer we could not see yet
        ok, msg = b.check_risk_guards({})
        self.assertTrue(ok, msg)
        self.assertAlmostEqual(b.state["bot_sleeve"]["idx"], 1.0)

    def test_lagging_ledger_transfer_is_not_a_loss(self):
        b = self.make(perp_av=1000.0)
        b.check_risk_guards({})
        b._pv["perp_av"] = 250.0  # transfer done, ledger not indexed yet
        b.check_risk_guards({})
        b.check_risk_guards({})
        self.assertAlmostEqual(b.state["bot_sleeve"]["idx"], 1.0)
        b.info.ledger.append({"time": int(time.time() * 1000), "hash": "late", "delta": {
            "type": "vaultDeposit", "vault": "0xdfc24b077bc1425ad1dea75bcb6f8158e10df303", "usdc": "750"}})
        ok, msg = b.check_risk_guards({})
        self.assertTrue(ok, msg)
        self.assertAlmostEqual(b.state["bot_sleeve"]["idx"], 1.0, places=6)

    def _parked(self, b, on):
        b.cfg.setdefault("plan", {})["perp_parked"] = {"enabled": on, "vault": "hlp"}

    def test_parked_perp_emptied_without_ledger_is_not_a_loss(self):
        """PERP_PARKED_V1: perp -> HLP, ledger row missed: never a -100 % drawdown, never a kill/alert"""
        b = self.make(perp_av=100.01)
        self._parked(b, True)
        b.check_risk_guards({})
        b._pv["perp_av"] = 0.0
        for _ in range(10):
            ok, msg = b.check_risk_guards({})
            self.assertTrue(ok, msg)
        self.assertAlmostEqual(b.state["bot_sleeve"]["idx"], 1.0, places=6)
        self.assertFalse(b.state.get("daily_kill_switch"))
        self.assertFalse(b.state.get("kill_switch_triggered"))
        self.assertEqual(b.flattened, [])
        self.assertAlmostEqual(b.state["equity_usdc"], 0.0)  # sizing base 0 -> no new positions
        b._pv["perp_av"] = 100.0  # money comes back later (ledger late): still no fake P&L
        for _ in range(3):
            ok, msg = b.check_risk_guards({})
            self.assertTrue(ok, msg)
        self.assertAlmostEqual(b.state["bot_sleeve"]["idx"], 1.0, places=6)

    def test_parked_guard_off_keeps_old_behaviour(self):
        b = self.make(perp_av=100.0)
        self._parked(b, False)
        b.check_risk_guards({})
        b._pv["perp_av"] = 0.0
        for _ in range(6):
            ok, msg = b.check_risk_guards({})
        self.assertFalse(ok)  # unexplained -100 % with the guard off is still treated as a loss (safety)

    def test_parked_guard_ignored_with_open_positions(self):
        b = self.make(perp_av=100.0)
        self._parked(b, True)
        b.check_risk_guards({})
        b.state["positions"] = {"BTC": {"side": "long"}}
        b._pv["perp_av"] = 0.5
        for _ in range(6):
            ok, msg = b.check_risk_guards({})
        self.assertFalse(ok)

    def test_sizing_uses_free_margin_minus_reserve(self):
        b = self.make(perp_av=1000.0, withdrawable=40.0)
        Path(bot_mod.PLAN_STATE_PATH).write_text(json.dumps({"perp": {"reserve": 30.0, "ts": time.time()}}))
        b.check_risk_guards({})
        self.assertAlmostEqual(b.state["bot_sleeve"]["equity"], 970.0)  # perp 1000 minus plan reserve 30
        self.assertAlmostEqual(b.state["bot_sleeve"]["free_margin"], 10.0)
        sz = b.calculate_size("BTC", 78000.0, 76000.0)
        lev = float(b.cfg["risk_guards"]["exchange_leverage_int"])
        self.assertLessEqual(sz * 78000.0, 10.0 * 0.9 * lev + 1e-6)


if __name__ == "__main__":
    unittest.main(verbosity=2)
