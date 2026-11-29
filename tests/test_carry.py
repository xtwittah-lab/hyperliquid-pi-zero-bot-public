"""
Unit + flow tests for the equity fix and the delta-neutral carry sleeve.
Runs fully offline against tests/fake_hl.py. The bot code is copied into a temp dir first so
tests never touch the real state.json / bot.log / trades.csv.
    python3 -m unittest discover -s tests -v
"""
import importlib
import json
import logging
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
SRC = HERE.parent
TMP = Path(tempfile.mkdtemp(prefix="hl_carry_test_"))
for f in SRC.glob("*.py"):
    shutil.copy(f, TMP / f.name)
cfg_src = SRC / "config.json" if (SRC / "config.json").is_file() else SRC / "config.example.json"
shutil.copy(cfg_src, TMP / "config.json")
sys.path.insert(0, str(TMP))
sys.path.insert(0, str(HERE))

import carry as carry_mod  # noqa: E402
from fake_hl import FakeHL  # noqa: E402

try:
    # Load the temp copy even if another test already imported the source-tree bot.
    # Otherwise STATE_PATH points at the repo and these tests look in TMP.
    _spec = importlib.util.spec_from_file_location("hl_carry_bot_tmp", TMP / "bot.py")
    bot_mod = importlib.util.module_from_spec(_spec)
    sys.modules["hl_carry_bot_tmp"] = bot_mod
    _spec.loader.exec_module(bot_mod)
    HAVE_BOT = True
except Exception as _e:  # pragma: no cover
    HAVE_BOT = False
    bot_mod = None
    _BOT_ERR = _e

ADDR = "0x1111111111111111111111111111111111111111"
CLOCK = [1_800_000_000.0]
carry_mod.now_ts = lambda: CLOCK[0]


def advance(minutes):
    CLOCK[0] += minutes * 60.0


class Recorder:
    def __init__(self):
        self.events = []

    def __call__(self, ev, payload):
        self.events.append((ev, payload))
        return True

    def names(self):
        return [e for e, _ in self.events]


def make_bot(fake, carry_over=None, positions=None, fresh=True):
    cfg = json.loads((TMP / "config.json").read_text(encoding="utf-8"))
    # The example config leaves carry off and the plan/I3 sleeves on. These tests
    # check the carry sleeve and the simple equity kill-switch, so turn those on here.
    cfg["carry"]["enabled"] = True
    cfg.setdefault("plan", {})["enabled"] = False
    cfg["legacy_1h_entries"] = True
    cfg.setdefault("i3", {})["enabled"] = False
    cfg["carry"].update(carry_over or {})
    if fresh:
        for n in ("state.json", "carry_state.json", "carry_trades.csv", "trades.csv"):
            (TMP / n).unlink(missing_ok=True)
    b = object.__new__(bot_mod.HyperliquidBot)
    b.cfg = cfg
    b.mode = "mainnet"
    b.account_address = ADDR
    b.agent_address = "0xagent"
    b.api_url = "http://fake"
    b.info = fake
    b.exchange = fake
    b.meta = {}
    b.sz_decimals = {"BTC": 5, "ETH": 4, "HYPE": 2}
    b.state = bot_mod.load_state(cfg)
    b.state["peak_equity_usdc"] = 1000.00
    b.state["day_start_equity"] = 1000.0
    if positions:
        b.state["positions"] = positions
    rec = Recorder()
    bot_mod.notify_webhook = rec
    b.carry = carry_mod.CarrySleeve(b, notify_fn=rec, logger=logging.getLogger("test"),
                                    state_path=TMP / "carry_state.json", trades_csv_path=TMP / "carry_trades.csv",
                                    save_state_fn=bot_mod.save_state)
    return b, rec


# ------------------------------------------------------------------ pure helpers
class TestEquityMath(unittest.TestCase):
    def test_total_equity_no_double_count(self):
        spot = {"balances": [{"coin": "USDC", "total": "4.5", "hold": "0"}, {"coin": "HYPE", "total": "0.79", "hold": "0", "entryNtl": "74"}]}
        r = carry_mod.compute_total_equity(1000.0, spot, {"@107": "94.0"}, {"HYPE": "@107"})
        self.assertAlmostEqual(r["total_equity"], 1000.0 + 4.5 + 0.79 * 94.0, places=4)
        self.assertAlmostEqual(r["spot_assets_usd"], 74.26, places=2)

    def test_transfer_is_equity_neutral(self):
        before = carry_mod.compute_total_equity(1000.0, {"balances": []}, {}, {})["total_equity"]
        after = carry_mod.compute_total_equity(920.0, {"balances": [{"coin": "USDC", "total": "80"}]}, {}, {})["total_equity"]
        self.assertAlmostEqual(before, after)

    def test_unknown_token_uses_entry_ntl(self):
        r = carry_mod.compute_total_equity(0.0, {"balances": [{"coin": "PURR", "total": "10", "entryNtl": "1.5"}]}, {}, {})
        self.assertAlmostEqual(r["total_equity"], 1.5)
        self.assertEqual(r["spot_assets"]["PURR"]["src"], "entryNtl")

    def test_none_spot_state(self):
        self.assertAlmostEqual(carry_mod.compute_total_equity(100.0, None, {}, {})["total_equity"], 100.0)

    def test_funding_apr(self):
        self.assertAlmostEqual(carry_mod.hourly_rate_to_apr_pct(1.25e-05), 10.95, places=2)
        self.assertIsNone(carry_mod.avg_funding_apr_pct([]))
        self.assertAlmostEqual(carry_mod.avg_funding_apr_pct([{"fundingRate": "1e-5"}, {"fundingRate": "-1e-5"}]), 0.0)

    def test_rounding(self):
        self.assertEqual(carry_mod.floor_to(0.799999, 2), 0.79)
        self.assertEqual(carry_mod.round_px(94.12345, 2, True), 94.123)
        self.assertEqual(carry_mod.round_px(80756.77, 5, False), 80757.0)
        self.assertEqual(carry_mod.round_px(80756.77, 5, True), 80757.0)

    def test_parse_fill(self):
        ok = {"status": "ok", "response": {"data": {"statuses": [{"filled": {"totalSz": "0.79", "avgPx": "94.1", "oid": 7}}]}}}
        self.assertEqual(carry_mod.parse_order_fill(ok)["filled_sz"], 0.79)
        bad = {"status": "ok", "response": {"data": {"statuses": [{"error": "x"}]}}}
        self.assertFalse(carry_mod.parse_order_fill(bad)["ok"])
        self.assertFalse(carry_mod.response_ok(bad))
        self.assertFalse(carry_mod.response_ok({"status": "err", "response": "agent"}))


class TestSleeveSizing(unittest.TestCase):
    cc = dict(carry_mod.DEFAULT_CARRY_CFG)

    def test_manual_no_spot_cash(self):
        p = carry_mod.compute_sleeve_notional(1000, 1000, 0.0, 0.0, self.cc, transfer_possible=False)
        self.assertFalse(p["ok"])

    def test_manual_with_spot_cash(self):
        p = carry_mod.compute_sleeve_notional(1000, 920, 80.0, 0.0, self.cc, transfer_possible=False)
        self.assertTrue(p["ok"])
        self.assertAlmostEqual(p["notional_usd"], 75.0, places=2)   # 150 sleeve = 75 spot + 75 perp margin
        self.assertEqual(p["transfer_needed_usd"], 0.0)

    def test_auto_transfer(self):
        p = carry_mod.compute_sleeve_notional(1000, 1000, 0.0, 0.0, self.cc, transfer_possible=True)
        self.assertAlmostEqual(p["notional_usd"], 75.0, places=2)
        self.assertAlmostEqual(p["transfer_needed_usd"], 75.0 * 1.012, places=1)

    def test_main_position_reduces_idle(self):
        p = carry_mod.compute_sleeve_notional(1000, 920, 80.0, 480.0, self.cc, transfer_possible=False)
        self.assertLess(p["notional_usd"], 25.1)   # 1000 - 500 reserve - 480 margin = 20 idle -> too small
        self.assertFalse(p["ok"])

    def test_drift(self):
        self.assertAlmostEqual(carry_mod.hedge_drift_pct(1.0, 100, 1.0, 100), 0.0)
        self.assertGreater(carry_mod.hedge_drift_pct(1.0, 100, 0.9, 100), 5.0)


# ------------------------------------------------------------------ bot integration
@unittest.skipUnless(HAVE_BOT, "bot.py deps (hyperliquid SDK) not installed")
class TestBotEquity(unittest.TestCase):
    def test_sync_counts_spot_and_ignores_carry_leg(self):
        fake = FakeHL(perp_usdc=925.0, spot={"USDC": 0.5, "HYPE": 0.79})
        fake.leverage["HYPE"] = (1, "isolated")
        fake.order("HYPE", False, 0.79, 90, {"limit": {"tif": "Ioc"}})
        b, _ = make_bot(fake)
        b.carry.cs["status"] = "OPEN"
        b.carry.cs["current"] = b.carry._new_cycle({"perp": "HYPE", "spot_pair": "@107", "spot_token": "HYPE"}, 0.79, 94.1, 0.79, 94.08)
        eq = b.sync_live_equity_and_positions(fake.all_mids())
        self.assertAlmostEqual(eq, fake.total_equity(), places=3)
        self.assertNotIn("HYPE", b.state["positions"])            # carry short NOT adopted by main bot
        self.assertAlmostEqual(b.state["equity_breakdown"]["spot_assets_usd"], 0.79 * 94.08, places=3)
        ok, msg = b.check_risk_guards(fake.all_mids())
        self.assertTrue(ok, msg)

    def test_spot_outage_uses_cache_no_fake_drawdown(self):
        fake = FakeHL(perp_usdc=925.0, spot={"USDC": 75.0})
        b, _ = make_bot(fake)
        eq1 = b.sync_live_equity_and_positions(fake.all_mids())
        fake.spot_state_fail = True
        eq2 = b.sync_live_equity_and_positions(fake.all_mids())
        self.assertAlmostEqual(eq1, 1000.0, places=3)
        self.assertAlmostEqual(eq2, 1000.0, places=3)
        self.assertTrue(b.state["equity_breakdown"]["spot_stale"])

    def test_orphan_carry_hedge_recovered_not_adopted(self):
        fake = FakeHL(perp_usdc=925.0, spot={"USDC": 0.5, "HYPE": 0.79})
        fake.leverage["HYPE"] = (1, "isolated")
        fake.order("HYPE", False, 0.79, 90, {"limit": {"tif": "Ioc"}})
        b, rec = make_bot(fake)    # carry state lost
        b.sync_live_equity_and_positions(fake.all_mids())
        self.assertNotIn("HYPE", b.state["positions"])
        self.assertEqual(b.carry.status, "OPEN")
        self.assertIn("CARRY_RECOVERED", rec.names())

    def test_main_short_on_other_coin_still_adopted(self):
        fake = FakeHL(perp_usdc=1000.0)
        fake.order("ETH", False, 0.01, 2300, {"limit": {"tif": "Ioc"}})
        b, _ = make_bot(fake)
        b.sync_live_equity_and_positions(fake.all_mids())
        self.assertIn("ETH", b.state["positions"])


@unittest.skipUnless(HAVE_BOT, "bot.py deps (hyperliquid SDK) not installed")
class TestCarryFlows(unittest.TestCase):
    def setUp(self):
        CLOCK[0] = 1_800_000_000.0
        # user moved $80 USDC Perp->Spot once by hand (manual transfer mode)
        self.fake = FakeHL(perp_usdc=920.0, spot={"USDC": 80.0})
        self.b, self.rec = make_bot(self.fake)
        self.mids = self.fake.all_mids()
        self.b.sync_live_equity_and_positions(self.mids)
        self.ctx = {"HYPE": {"funding_hourly_pct": 0.00125}, "BTC": {"funding_hourly_pct": 0.00125}}

    def cycle(self, risk_ok=True, paused=False):
        self.mids = self.fake.all_mids()
        self.b.sync_live_equity_and_positions(self.mids)
        return self.b.carry.on_cycle(self.mids, self.ctx, risk_ok=risk_ok, paused=paused)

    def open_ok(self):
        self.cycle()
        self.assertEqual(self.b.carry.status, "OPEN", self.b.carry.cs.get("live_reason"))

    def test_open_hedged_and_equity_neutral(self):
        eq0 = self.fake.total_equity()
        self.open_ok()
        cur = self.b.carry.cs["current"]
        self.assertEqual(cur["perp_coin"], "HYPE")
        self.assertIn(("update_leverage", 1, "HYPE", False), self.fake.calls)        # 1x isolated
        self.assertLess(self.fake.pos["HYPE"]["szi"], 0)
        self.assertAlmostEqual(abs(self.fake.pos["HYPE"]["szi"]), self.fake.spot["HYPE"], delta=0.011)
        self.assertGreater(cur["notional_usd"], 60)
        self.assertLessEqual(cur["notional_usd"], 75.5)
        self.assertNotIn("HYPE", self.b.state["positions"])
        self.assertAlmostEqual(self.fake.total_equity(), eq0, delta=0.2)            # only fees
        self.assertIn("CARRY_OPEN", self.rec.names())
        self.assertTrue((TMP / "carry_trades.csv").exists())
        st = json.loads((TMP / "state.json").read_text())
        self.assertEqual(st["carry"]["status"], "OPEN")
        self.assertIn("opened_at", st["carry"]["current"])
        self.assertTrue(all(c[1] == ADDR.lower() for c in self.fake.calls if c[0] == "spot_user_state"))

    def test_funding_accrual_dedup_and_totals(self):
        self.open_ok()
        cur = self.b.carry.cs["current"]
        t = int(CLOCK[0] * 1000)
        self.fake.funding_rows = [{"time": t + 3600000, "delta": {"coin": "HYPE", "usdc": "0.0009", "szi": "-0.79"}},
                                  {"time": t + 3600000, "delta": {"coin": "ETH", "usdc": "-5"}},
                                  {"time": t + 7200000, "delta": {"coin": "HYPE", "usdc": "0.0011", "szi": "-0.79"}}]
        advance(130)
        self.cycle()
        self.assertAlmostEqual(cur["funding_usd"], 0.002, places=6)
        advance(20)
        self.cycle()
        self.assertAlmostEqual(self.b.carry.cs["current"]["funding_usd"], 0.002, places=6)   # no double count
        live = self.b.carry.cs["live"]
        self.assertAlmostEqual(live["total_funding_usd"], 0.002, places=6)
        self.assertGreater(live["total_fees_usd"], 0)

    def test_preempt_for_main_then_cooldown_reopen(self):
        self.open_ok()
        closed = self.b.carry.preempt_for_main_entry("BTC", 2000.0, self.mids)   # needs more than free margin on a 1000 equity account
        self.assertTrue(closed)
        self.assertEqual(self.b.carry.status, "OFF")
        self.assertNotIn("HYPE", self.fake.pos)
        self.assertLess(self.fake.spot.get("HYPE", 0), 0.01)
        self.assertIn("MAIN_NEEDS_MARGIN", self.b.carry.cs["history"][-1]["close_reason"])
        self.assertEqual(self.b.carry.cs["totals"]["cycles"], 1)
        advance(30)
        self.cycle()
        self.assertEqual(self.b.carry.status, "OFF")                              # cooldown
        advance(31)
        self.cycle()
        self.assertEqual(self.b.carry.status, "OPEN")                             # reopened after 1h

    def test_small_main_entry_does_not_preempt(self):
        self.open_ok()
        self.assertFalse(self.b.carry.preempt_for_main_entry("BTC", 50.0, self.mids))
        self.assertEqual(self.b.carry.status, "OPEN")

    def test_main_entry_same_coin_preempts(self):
        self.open_ok()
        self.assertTrue(self.b.carry.preempt_for_main_entry("HYPE", 20.0, self.mids))
        self.assertNotIn("HYPE", self.fake.pos)

    def test_no_open_on_coin_held_by_main_uses_fallback_btc(self):
        self.b.state["positions"]["HYPE"] = {"side": "LONG", "size": 0.2, "entry_px": 94.0}
        self.fake.pos["HYPE"] = {"szi": 0.2, "entryPx": 94.0, "lev_type": "cross", "lev": 2, "margin": 9.4}
        self.cycle()
        self.assertEqual(self.b.carry.status, "OPEN", self.b.carry.cs.get("live_reason"))
        self.assertEqual(self.b.carry.cs["current"]["perp_coin"], "BTC")
        self.assertGreater(self.fake.spot.get("UBTC", 0), 0)

    def test_negative_funding_exit(self):
        self.open_ok()
        self.fake.funding_rate = -2e-06
        advance(61)  # funding cache refresh
        self.cycle()
        self.assertEqual(self.b.carry.status, "OFF")
        self.assertIn("FUNDING_7D_LOW", self.b.carry.cs["last_close_reason"])
        self.assertNotIn("HYPE", self.fake.pos)
        # does not reopen while funding is bad even after cooldown
        advance(200)
        self.cycle()
        self.assertEqual(self.b.carry.status, "OFF")

    def test_low_positive_funding_exit(self):
        self.open_ok()
        self.fake.funding_rate = 2e-06   # 1.75 %/yr < 3 %
        advance(61)
        self.cycle()
        self.assertEqual(self.b.carry.status, "OFF")

    def test_one_leg_failure_unwinds(self):
        self.fake.fail["HYPE"] = 3        # perp short rejected 3x
        self.cycle()
        self.assertEqual(self.b.carry.status, "OFF")
        self.assertNotIn("HYPE", self.fake.pos)
        self.assertLess(self.fake.spot.get("HYPE", 0), 0.01)                     # spot sold back, no naked long
        self.assertIn("CARRY_LEG_FAILED_UNWIND", self.rec.names())
        self.assertEqual(self.b.carry.cs["history"][-1]["close_reason"], "OPEN_PERP_LEG_FAILED")
        self.assertGreater(self.b.carry.cs["cooldown_until_ts"], CLOCK[0] + 3600)

    def test_spot_buy_failure_nothing_to_unwind(self):
        self.fake.fail["@107"] = 2
        self.cycle()
        self.assertEqual(self.b.carry.status, "OFF")
        self.assertEqual(self.fake.pos, {})
        self.assertIn("CARRY_OPEN_FAILED", self.rec.names())

    def test_close_spot_fail_stays_hedged_then_retries(self):
        self.open_ok()
        self.fake.fail["@107"] = 3
        self.b.carry.close_cycle("TEST", self.mids)
        self.assertEqual(self.b.carry.status, "ERROR")
        self.assertIn("HYPE", self.fake.pos)                                       # perp short kept = still hedged
        self.cycle()
        self.assertEqual(self.b.carry.status, "OFF")
        self.assertNotIn("HYPE", self.fake.pos)

    def test_close_perp_fail_naked_alert_then_retry(self):
        self.open_ok()
        self.fake.fail["HYPE"] = 3
        self.b.carry.close_cycle("TEST", self.mids)
        self.assertEqual(self.b.carry.status, "ERROR")
        self.assertIn("CARRY_NAKED_LEG_ALERT", self.rec.names())
        self.cycle()
        self.assertEqual(self.b.carry.status, "OFF")
        self.assertNotIn("HYPE", self.fake.pos)

    def test_drift_rebalance(self):
        self.open_ok()
        # someone reduces the perp short externally by ~20%
        self.fake.order("HYPE", True, 0.16, 100, {"limit": {"tif": "Ioc"}}, reduce_only=True)
        self.cycle()
        cur = self.b.carry.cs["current"]
        self.assertEqual(self.b.carry.status, "OPEN")
        self.assertLess(carry_mod.hedge_drift_pct(self.fake.spot["HYPE"], 94.08, abs(self.fake.pos["HYPE"]["szi"]), 94.1), 5.0)
        self.assertEqual(cur["rebalances"][-1]["type"], "drift")

    def test_price_move_tops_up_margin(self):
        self.open_ok()
        self.fake.mids.update({"HYPE": "125.0", "@107": "124.95"})
        self.cycle()
        self.assertTrue(any(c[0] == "update_isolated_margin" for c in self.fake.calls))
        self.assertEqual(self.b.carry.status, "OPEN")
        self.assertAlmostEqual(self.b.carry.cs["current"]["ref_px"], 125.0)

    def test_perp_leg_liquidated_spot_sold(self):
        self.open_ok()
        del self.fake.pos["HYPE"]
        self.cycle()
        self.assertEqual(self.b.carry.status, "OFF")
        self.assertLess(self.fake.spot.get("HYPE", 0), 0.01)

    def test_paused_no_orders(self):
        n = len([c for c in self.fake.calls if c[0] == "order"])
        self.cycle(paused=True)
        self.assertEqual(len([c for c in self.fake.calls if c[0] == "order"]), n)
        self.assertEqual(self.b.carry.status, "OFF")

    def test_kill_switch_closes_carry(self):
        self.open_ok()
        self.b.state["peak_equity_usdc"] = 1400.0   # equity 1000 -> about 28.6% DD -> total kill switch
        ok, _ = self.b.check_risk_guards(self.fake.all_mids())
        self.assertFalse(ok)
        self.assertEqual(self.b.carry.status, "OFF")
        self.assertNotIn("HYPE", self.fake.pos)
        self.assertIn("KILL_SWITCH", self.b.carry.cs["last_close_reason"])

    def test_daily_dd_no_new_open(self):
        self.b.state["daily_kill_switch"] = True
        self.cycle(risk_ok=False)
        self.assertEqual(self.b.carry.status, "OFF")

    def test_disabled_in_config_closes(self):
        self.open_ok()
        self.b.carry.cc["enabled"] = False
        self.cycle()
        self.assertEqual(self.b.carry.status, "OFF")

    def test_manual_mode_waiting_notice_when_no_spot_usdc(self):
        fake = FakeHL(perp_usdc=1000.0, spot={})
        b, rec = make_bot(fake)
        m = fake.all_mids()
        b.sync_live_equity_and_positions(m)
        b.carry.on_cycle(m, self.ctx, True, False)
        self.assertEqual(b.carry.status, "OFF")
        self.assertIn("CARRY_WAITING_SPOT_USDC", rec.names())
        self.assertFalse(any(c[0] == "usd_class_transfer" for c in fake.calls))

    def test_auto_transfer_blocked_falls_back(self):
        fake = FakeHL(perp_usdc=1000.0, spot={})
        b, rec = make_bot(fake, carry_over={"transfer_mode": "auto"})
        m = fake.all_mids()
        b.sync_live_equity_and_positions(m)
        b.carry.on_cycle(m, self.ctx, True, False)
        self.assertEqual(b.carry.status, "OFF")
        self.assertIn("CARRY_TRANSFER_BLOCKED", rec.names())
        self.assertFalse(b.carry.transfer_possible())

    def test_auto_transfer_allowed_full_roundtrip(self):
        fake = FakeHL(perp_usdc=1000.0, spot={})
        fake.transfer_allowed = True
        b, rec = make_bot(fake, carry_over={"transfer_mode": "auto"})
        m = fake.all_mids()
        b.sync_live_equity_and_positions(m)
        b.carry.on_cycle(m, self.ctx, True, False)
        self.assertEqual(b.carry.status, "OPEN")
        b.carry.close_cycle("TEST", m)
        self.assertLess(fake.spot.get("USDC", 0), 0.02)    # USDC moved back to perp
        self.assertAlmostEqual(fake.total_equity(), 1000.0, delta=0.3)

    def test_crash_mid_open_recovers(self):
        # simulate: spot bought, process died before perp short
        self.b.carry.ensure_spot_meta("@107", "HYPE")
        self.fake.order("@107", True, 0.79, 95, {"limit": {"tif": "Ioc"}})
        cur = self.b.carry._new_cycle({"perp": "HYPE", "spot_pair": "@107", "spot_token": "HYPE"}, 0.0, 94.1, 0.0, 94.08)
        cur["pre_spot_bal"] = 0.0
        self.b.carry.cs.update(status="OPENING", current=cur)
        self.cycle()
        self.assertEqual(self.b.carry.status, "OFF")
        self.assertLess(self.fake.spot.get("HYPE", 0), 0.01)

    def test_state_persisted_newest_seq_wins(self):
        self.open_ok()
        seq = self.b.carry.cs["seq"]
        st = json.loads((TMP / "state.json").read_text())
        st["carry"]["seq"] = 1                        # failsafe wrote an older copy into state.json
        st["carry"]["status"] = "OFF"
        (TMP / "state.json").write_text(json.dumps(st))
        b2, _ = make_bot(self.fake, fresh=False)
        self.assertEqual(b2.carry.status, "OPEN")
        self.assertGreaterEqual(b2.carry.cs["seq"], seq)

    def test_dry_run_places_no_orders(self):
        fake = FakeHL(perp_usdc=1000.0, spot={})
        b, _ = make_bot(fake, carry_over={"dry_run": True})
        m = fake.all_mids()
        b.sync_live_equity_and_positions(m)
        b.carry.on_cycle(m, self.ctx, True, False)
        self.assertEqual(b.carry.status, "OPEN")
        self.assertFalse(any(c[0] in ("order", "update_leverage", "usd_class_transfer") for c in fake.calls))
        b.carry.close_cycle("TEST", m)
        self.assertEqual(b.carry.cs["totals"]["cycles"], 0)   # dry-run cycles not added to real totals


@unittest.skipUnless(HAVE_BOT, "bot.py deps (hyperliquid SDK) not installed")
class TestStepHook(unittest.TestCase):
    """Main step(): carry is closed BEFORE the main entry, main entry proceeds unchanged."""

    def test_step_preempts_then_main_opens(self):
        CLOCK[0] = 1_800_000_000.0
        fake = FakeHL(perp_usdc=920.0, spot={"USDC": 80.0})
        b, rec = make_bot(fake)
        b.cfg["active_coins"] = ["BTC"]
        order_log = []
        import market_intel, behavioral_intel
        market_intel.enrich_contexts_and_breadth = lambda *a, **k: ({"BTC": {"funding_hourly_pct": 0.00125}, "HYPE": {"funding_hourly_pct": 0.00125}}, {})
        market_intel.fetch_external_cex_prices = lambda *a, **k: {}
        market_intel.compute_btc_impulse = lambda *a, **k: {"market_breadth_bull_pct": 50, "btc_1h_ret_pct": 0, "btc_impulse_state": "NEUTRAL"}
        market_intel.apply_cross_market_and_anti_fakeout_filters = lambda coin, strat, df, sig, *a, **k: sig
        behavioral_intel.fetch_all_behavioral_Snapshots = lambda *a, **k: {}
        b.fetch_candles = lambda *a, **k: None
        sig = {"signal": 0}
        b.compute_signal = lambda coin, df, asset_ctx=None: {"coin": coin, "strategy": "smart_vault_dip", "price": 80756.0, "atr": 500.0,
                                                             "signal": sig["signal"], "stop_px": 79000.0, "tp_px": 82000.0, "reason": "test", "bb_mid": 80000}

        def fake_open(coin, side, size, price, stop_px, tp_px, strategy, reason):
            order_log.append(("MAIN_OPEN", coin, side, size, b.carry.status, "HYPE" in fake.pos))
        b.open_position = fake_open
        b.calculate_size = lambda coin, px, stop, risk_pct_override=None: 0.02   # ~$1600 notional, more than free margin
        b.step()                                     # flat main -> carry opens
        self.assertEqual(b.carry.status, "OPEN", b.carry.cs.get("live_reason"))
        sig["signal"] = 1
        b.step()                                     # main BTC signal needing margin
        self.assertEqual(order_log[0][:4], ("MAIN_OPEN", "BTC", "LONG", 0.02))
        self.assertEqual(order_log[0][4], "OFF")    # carry closed before main entry
        self.assertFalse(order_log[0][5])           # HYPE hedge gone before main order
        snap = json.loads((TMP / "telemetry_snapshot.json").read_text())
        self.assertIn("carry", snap)
        self.assertIn("equity_breakdown", snap["account"])


@unittest.skipUnless(HAVE_BOT, "bot.py deps (hyperliquid SDK) not installed")
class TestRealSdkWire(unittest.TestCase):
    """Uses the real hyperliquid SDK Exchange to sign (locally, throwaway key) a spot order for '@107';
    the HTTP post is intercepted, nothing is sent."""

    def test_spot_order_wire_asset_10107(self):
        import eth_account
        from hyperliquid.exchange import Exchange
        meta = {"universe": [{"name": "BTC", "szDecimals": 5}, {"name": "HYPE", "szDecimals": 2}]}
        ex = Exchange(eth_account.Account.create(), "https://api.hyperliquid.xyz", meta=meta,
                      spot_meta={"universe": [], "tokens": []}, account_address=ADDR)
        sent = []
        ex.post = lambda path, payload=None: sent.append(payload) or {"status": "ok", "response": {"data": {"statuses": [{"filled": {"totalSz": "0.79", "avgPx": "94.1", "oid": 1}}]}}}
        fake = FakeHL()
        b, _ = make_bot(fake)
        b.exchange = ex
        info = b.carry.ensure_spot_meta("@107", "HYPE")
        self.assertEqual(info["asset"], 10107)
        px = carry_mod.round_px(94.0812 * 1.005, 2, True)
        ex.order("@107", True, 0.79, px, {"limit": {"tif": "Ioc"}})
        self.assertEqual(sent[0]["action"]["orders"][0]["a"], 10107)
        self.assertEqual(sent[0]["action"]["orders"][0]["s"], "0.79")
        info2 = b.carry.ensure_spot_meta("@142", "UBTC")
        self.assertEqual(info2["asset"], 10142)


if __name__ == "__main__":
    unittest.main(verbosity=2)
