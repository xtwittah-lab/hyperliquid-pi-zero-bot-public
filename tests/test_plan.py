#!/usr/bin/env python3
"""Unit tests for plan.py / tft_hud.py (stdlib only): python3 -m unittest discover -s tests -v"""
import json
import os
import shutil
import sys
import tempfile
import time
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
import plan  # noqa: E402

ACCT = "0x1111111111111111111111111111111111111111"
HLP = "0xdfc24b077bc1425ad1dea75bcb6f8158e10df303"
GROWI = "0x2222222222222222222222222222222222222222"
DAY = 86400.0
T0 = 1793500000.0  # 2026-11-01 ~01:46 UTC


class Clock(object):
    def __init__(self, t):
        self.t = t

    def __call__(self):
        return self.t


def daily_candles(now, n, f):
    """n completed daily candles ending yesterday; close = f(i) where i=0 is oldest."""
    day0 = int(now // DAY) * DAY
    return [{"t": int((day0 - (n - i) * DAY) * 1000), "c": str(f(i))} for i in range(n)]


class FakeHL(object):
    def __init__(self, clock):
        self.clock = clock
        self.perp_av, self.withdrawable, self.margin_used = 1000.0, 2.0, 900.0
        self.positions = [("BTC", 0.001), ("SOL", 4.5)]
        self.spot = {"USDC": 0.0}
        self.vaults = {}
        self.ledger = []
        self.mids = {"BTC": "78000", "@142": "78000", "ETH": "2270", "@151": "2270"}
        self.btc = lambda i: 60000 + 60 * i     # uptrend: close > SMA200
        self.eth = lambda i: 1600 + 2 * i
        self.order_status = {}
        self.calls = []
        self.earn = None  # EARN_V1: (supply_value, supply_basis) of USDC in Hyperliquid Earn
        self.earn_fail = False

    def __call__(self, p):
        t = p["type"]
        self.calls.append(t)
        now = self.clock()
        if t == "allMids":
            return dict(self.mids)
        if t == "clearinghouseState":
            return {"marginSummary": {"accountValue": str(self.perp_av), "totalMarginUsed": str(self.margin_used)},
                    "withdrawable": str(self.withdrawable),
                    "assetPositions": [{"position": {"coin": c, "szi": str(s), "unrealizedPnl": "0"}} for c, s in self.positions]}
        if t == "spotClearinghouseState":
            return {"balances": [{"coin": k, "total": str(v), "hold": "0"} for k, v in self.spot.items()]}
        if t == "userVaultEquities":
            return [{"vaultAddress": a, "equity": str(e)} for a, e in self.vaults.items()]
        if t == "userNonFundingLedgerUpdates":
            return [r for r in self.ledger if p["startTime"] <= r["time"] <= p["endTime"]]
        if t == "candleSnapshot":
            f = self.btc if p["req"]["coin"] == "BTC" else self.eth
            return daily_candles(now, 400, f)
        if t == "vaultDetails":
            return {"isClosed": False, "portfolio": []}
        if t == "frontendOpenOrders":
            return []
        if t == "borrowLendUserState":
            if self.earn_fail:
                raise IOError("api down")
            if not self.earn:
                return {"tokenToState": [], "health": "healthy", "healthFactor": None}
            v, b = self.earn
            return {"tokenToState": [[0, {"borrow": {"basis": "0.0", "value": "0.0"},
                                          "supply": {"basis": str(b), "value": str(v)}}]], "health": "healthy"}
        if t == "orderStatus":
            return self.order_status.get(p["oid"], {"status": "unknownOid"})
        raise ValueError(t)

    def deposit(self, amt, dex="perp", h=None):
        d = {"type": "deposit", "usdc": str(amt)} if dex == "perp" else {
            "type": "send", "user": "0x6b9e00000000000000000000000000000000beef", "destination": ACCT,
            "sourceDex": "", "destinationDex": "spot", "token": "USDC", "amount": str(amt), "usdcValue": str(amt)}
        self.ledger.append({"time": int(self.clock() * 1000), "hash": h or ("0x%x" % len(self.ledger)), "delta": d})
        if dex == "perp":
            self.perp_av += amt
            self.withdrawable += amt
        else:
            self.spot["USDC"] = self.spot.get("USDC", 0) + amt


class Orders(object):
    def __init__(self):
        self.sent = []
        self.cancels = []

    def order(self, pair, is_buy, sz, px, tif, cloid):
        self.sent.append((pair, is_buy, sz, px, tif, cloid))
        if tif == "Ioc":
            return {"ok": True, "status": "filled", "oid": len(self.sent), "filled_sz": sz, "avg_px": px, "error": None}
        return {"ok": True, "status": "resting", "oid": len(self.sent), "filled_sz": 0, "avg_px": 0, "error": None}

    def cancel(self, pair, cloid):
        self.cancels.append(cloid)
        return True


def make_engine(tmp, hl, clock, orders=None, plan_over=None, paused=lambda: False, notes=None):
    cfg = {"plan": {"account_address": ACCT}}
    if plan_over:
        cfg["plan"] = plan.deep_merge(cfg["plan"], plan_over)
    io = plan.PlanIO(info=hl, order_fn=orders.order if orders else None, cancel_fn=orders.cancel if orders else None,
                     notify_fn=(lambda e, p: notes.append((e, p))) if notes is not None else None, now_fn=clock,
                     paused_fn=paused)
    return plan.PlanEngine(tmp, cfg, io)


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="plantest_")
        self.clock = Clock(T0)
        self.hl = FakeHL(self.clock)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def items(self):
        with open(os.path.join(self.tmp, "instructions.json"), encoding="utf-8") as f:
            return json.load(f)["items"]


# ------------------------------------------------------------------------------------------ pure math
class TestLadderMath(unittest.TestCase):
    def test_levels(self):
        self.assertEqual(plan.ladder_levels(100.0, [0.9, 0.8, 0.7, 0.6]), [90.0, 80.0, 70.0, 60.0])

    def test_slots_small_budget(self):
        self.assertEqual(plan.ladder_slots(4, 5, 10.5), [])
        self.assertEqual(plan.ladder_slots(4, 12, 10.5), [0])
        self.assertEqual(plan.ladder_slots(4, 25, 10.5), [0, 3])
        self.assertEqual(plan.ladder_slots(4, 50, 10.5), [0, 1, 2, 3])

    def test_sell_ladder_never_below_cost_and_sums(self):
        out = plan.sell_ladder(0.004, 50000.0, [1.35, 1.5, 1.75, 2.0], [], 10.5, 5)
        self.assertTrue(out)
        self.assertAlmostEqual(sum(sz for _, _, sz in out), 0.004, places=8)
        for _, px, _ in out:
            self.assertGreater(px, 50000.0)
        # small position: slices roll forward so every order >= min
        out2 = plan.sell_ladder(0.0003, 50000.0, [1.35, 1.5, 1.75, 2.0], [], 10.5, 5)
        for _, px, sz in out2:
            self.assertGreaterEqual(px * sz, 10.5)

    def test_spot_px_rounding(self):
        self.assertEqual(plan.round_spot_px(52742.7, 5), 52743.0)
        self.assertEqual(plan.round_spot_px(1409.937, 4), 1409.9)

    def test_cloid_format(self):
        c = plan.cloid_for("dipbuy", "BTC-2026-11-01", 0)
        self.assertTrue(c.startswith("0x") and len(c) == 34)
        self.assertNotEqual(c, plan.cloid_for("dipbuy", "BTC-2026-11-01", 1))


class TestFrozenLow(unittest.TestCase):
    def test_window_is_365_to_31_days_and_uses_closes(self):
        today = "2026-11-01"
        base = plan.dt.date(2026, 11, 1)
        closes = []
        for k in range(400, 0, -1):
            d = (base - plan.dt.timedelta(days=k)).isoformat()
            closes.append((d, 100.0 + k))  # older = higher
        # spike lows outside the window must be ignored
        closes[-5] = (closes[-5][0], 1.0)     # 5 days ago (inside last 30 days)
        closes[0] = (closes[0][0], 2.0)       # 400 days ago
        low = plan.prior_year_low(closes, today, 365, 31)
        self.assertEqual(low, 131.0)          # 31 days ago is the most recent day inside the window

    def test_weekly_ma_and_metrics(self):
        base = plan.dt.date(2026, 11, 1)
        closes = [((base - plan.dt.timedelta(days=k)).isoformat(), 100.0) for k in range(1500, 0, -1)]
        m = plan.market_metrics(closes, "2026-11-01", plan.DEFAULT_PLAN_CFG["dip"], price=100.0)
        self.assertAlmostEqual(m["sma200"], 100.0)
        self.assertAlmostEqual(m["mayer"], 1.0)
        self.assertAlmostEqual(m["wma200"], 100.0)
        self.assertAlmostEqual(m["tranche1"], 90.0)


class TestAllocation(unittest.TestCase):
    T = {"bot": 0.25, "core": 0.225, "hlp": 0.30, "growi": 0.225}

    def test_sums_and_goes_to_most_underweight(self):
        vals = {"bot": 97.0, "core": 88.0, "hlp": 117.0, "growi": 30.0}
        a = plan.allocate_new_money(40.0, vals, self.T, 10.0)
        self.assertAlmostEqual(sum(a.values()), 40.0, places=2)
        self.assertEqual(max(a, key=a.get), "growi")

    def test_balanced_split_by_weight(self):
        vals = {"bot": 250, "core": 225, "hlp": 300, "growi": 225}
        a = plan.allocate_new_money(100.0, vals, self.T, 1.0)
        self.assertAlmostEqual(a["hlp"], 30.0, places=1)
        self.assertAlmostEqual(sum(a.values()), 100.0, places=2)

    def test_small_chunks_merged(self):
        vals = {"bot": 97.0, "core": 80.0, "hlp": 117.0, "growi": 88.0}
        a = plan.allocate_new_money(12.0, vals, self.T, 10.0)
        self.assertTrue(all(v >= 10.0 for v in a.values()))
        self.assertAlmostEqual(sum(a.values()), 12.0, places=2)


class TestLedgerClassify(unittest.TestCase):
    def test_kinds_and_perp_flow(self):
        c = plan.classify_ledger({"delta": {"type": "deposit", "usdc": "40"}}, ACCT)
        self.assertEqual((c["kind"], c["amount"], plan.perp_flow(c)), ("external_in", 40.0, 40.0))
        s = {"delta": {"type": "send", "user": ACCT, "destination": ACCT, "sourceDex": "", "destinationDex": "spot",
                       "token": "USDC", "amount": "80", "usdcValue": "80"}}
        c = plan.classify_ledger(s, ACCT)
        self.assertEqual((c["kind"], plan.perp_flow(c)), ("to_spot", -80.0))
        v = plan.classify_ledger({"delta": {"type": "vaultDeposit", "vault": HLP, "usdc": "117"}}, ACCT)
        self.assertEqual((v["kind"], v["vault"], plan.perp_flow(v)), ("vault_in", HLP, -117.0))
        w = plan.classify_ledger({"delta": {"type": "vaultWithdraw", "vault": HLP, "netWithdrawnUsd": "39"}}, ACCT)
        self.assertEqual((w["kind"], plan.perp_flow(w)), ("vault_out", 39.0))
        x = plan.classify_ledger({"delta": {"type": "send", "user": "0xabc", "destination": ACCT, "destinationDex": "spot",
                                            "usdcValue": "15"}}, ACCT)
        self.assertEqual((x["kind"], x["dex"], plan.perp_flow(x)), ("external_in", "spot", 0.0))

    def test_sleeve_index_ignores_transfers(self):
        i = plan.sleeve_index_step(1.0, 100.0, 140.0, 40.0)  # +40 deposit, no P&L
        self.assertAlmostEqual(i, 1.0)
        i = plan.sleeve_index_step(i, 140.0, 23.0, -117.0)  # vault deposit out of perp
        self.assertAlmostEqual(i, 1.0)
        i = plan.sleeve_index_step(i, 23.0, 21.85, 0.0)  # real -5% loss
        self.assertAlmostEqual(i, 0.95)

    def test_perp_free_buffer(self):
        self.assertAlmostEqual(plan.perp_free_usd({"withdrawable": "100", "marginSummary": {"totalMarginUsed": "50"}},
                                                  {"free_buffer_pct_of_margin": 50, "free_buffer_min_usd": 5}), 75.0)
        self.assertEqual(plan.perp_free_usd({"withdrawable": "0.8", "marginSummary": {"totalMarginUsed": "380"}},
                                            {"free_buffer_pct_of_margin": 50, "free_buffer_min_usd": 5}), 0.0)


class TestPerf(unittest.TestCase):
    def test_deposit_not_counted_as_profit(self):
        hist = [{"date": "2026-11-01", "values": {"total": 100.0}, "flows": {}},
                {"date": "2026-11-02", "values": {"total": 150.0}, "flows": {"total": 50.0}}]
        p = plan.period_stats(hist, {"total": 151.5}, {}, T0 + 2 * DAY)
        self.assertAlmostEqual(p["total"]["all"]["pnl"], 1.5, places=2)
        self.assertAlmostEqual(p["total"]["day"]["pnl"], 1.5, places=2)
        self.assertAlmostEqual(p["total"]["day"]["pct"], 1.0, places=2)


# ------------------------------------------------------------------------------------------ engine
class TestSetupAndInstructions(Base):
    def test_go_live_setup_split_and_reserve(self):
        notes = []
        e = make_engine(self.tmp, self.hl, self.clock, notes=notes)
        e.run_cycle()
        ids = [i["id"] for i in self.items()]
        self.assertIn("SETUP-1", ids)
        self.assertIn("WARN-PERP", ids)
        s = next(i for i in self.items() if i["id"] == "SETUP-1")
        tot = 1000.0
        self.assertAlmostEqual(s["amounts"]["hlp"], 0.30 * tot, delta=0.05)
        self.assertAlmostEqual(s["amounts"]["growi"], 0.225 * tot, delta=0.05)
        self.assertAlmostEqual(s["amounts"]["spot"], 0.225 * tot, delta=0.05)
        self.assertAlmostEqual(s["amounts"]["bot_keep"], 0.25 * tot, delta=0.1)
        self.assertTrue(any("ΠΟΤΕ" in x for x in s["steps"]))
        self.assertTrue(any(e_ == "PLAN_INSTRUCTION" for e_, _ in notes))
        e.run_cycle()
        perp = e.state["perp"]
        self.assertAlmostEqual(perp["reserve"], 0.75 * tot, delta=0.2)
        self.assertAlmostEqual(perp["bot_equity"], 0.25 * tot, delta=0.2)

    def test_idempotent_cycles_and_actions(self):
        e = make_engine(self.tmp, self.hl, self.clock)
        e.run_cycle()
        n1 = len(self.items())
        for _ in range(3):
            self.clock.t += 61
            e.run_cycle()
        self.assertEqual(len(self.items()), n1)
        # a new engine instance (restart) must not duplicate either
        e2 = make_engine(self.tmp, self.hl, self.clock)
        e2.run_cycle()
        self.assertEqual(len(self.items()), n1)
        plan.append_user_action(self.tmp, "SETUP-1", "dismiss", "test")
        plan.append_user_action(self.tmp, "SETUP-1", "dismiss", "test")
        view = plan.load_instructions_view(self.tmp)
        self.assertEqual(next(i for i in view["items"] if i["id"] == "SETUP-1")["status"], "dismissed")
        e2.run_cycle()
        st = next(i for i in self.items() if i["id"] == "SETUP-1")["status"]
        self.assertEqual(st, "dismissed")
        self.assertEqual(e2.state["perp"]["reserve"], 0.0)  # dismissed -> no money earmarked anymore
        e2.run_cycle()
        self.assertEqual(e2.consume_actions(), 0)

    def test_deposit_detection_and_split(self):
        e = make_engine(self.tmp, self.hl, self.clock)
        e.run_cycle()
        plan.append_user_action(self.tmp, "SETUP-1", "dismiss", "test")
        self.clock.t += 200
        e.run_cycle()
        # user did the setup moves manually
        self.hl.vaults = {HLP: 117.0, GROWI: 88.0}
        self.hl.spot = {"USDC": 0.0, "UBTC": 88.0 / 78000}
        self.hl.perp_av, self.hl.withdrawable, self.hl.margin_used = 97.0, 10.0, 80.0
        self.clock.t += 700
        e.run_cycle()
        self.hl.deposit(40.0, h="0xdep1")
        self.clock.t += 130
        e.run_cycle()
        deps = [i for i in self.items() if i["type"] == "DEPOSIT"]
        self.assertEqual(len(deps), 1)
        d = deps[0]
        self.assertTrue(d["title"].startswith("Ήρθαν $40.00."))
        self.assertAlmostEqual(sum(d["amounts"]["alloc"].values()), 40.0, places=2)
        # same ledger row again -> no duplicate
        self.clock.t += 130
        e.run_cycle()
        self.assertEqual(len([i for i in self.items() if i["type"] == "DEPOSIT"]), 1)
        self.assertAlmostEqual(e.state["ledger"]["net_deposits_all"], 40.0, places=2)

    def test_deposit_on_spot_goes_to_core_without_user_step(self):
        e = make_engine(self.tmp, self.hl, self.clock)
        e.run_cycle()
        plan.append_user_action(self.tmp, "SETUP-1", "dismiss", "test")
        self.hl.vaults = {HLP: 117.0, GROWI: 88.0}
        self.hl.perp_av = 97.0
        self.hl.spot = {"USDC": 0.0}
        self.clock.t += 700
        e.run_cycle()
        self.hl.deposit(15.0, dex="spot", h="0xdep2")
        self.clock.t += 130
        e.run_cycle()
        d = [i for i in self.items() if i["type"] in ("DEPOSIT",)]
        self.assertEqual(len(d), 1)
        self.assertIn("core", d[0]["amounts"]["alloc"])
        self.assertIn("τα κάνει το bot", d[0]["title"])

    def test_auto_complete_from_ledger_move(self):
        e = make_engine(self.tmp, self.hl, self.clock)
        e.run_cycle()
        self.clock.t += 60
        amt = next(i for i in self.items() if i["id"] == "SETUP-1")["amounts"]
        for kind, a in (("hlp", amt["hlp"]), ("growi", amt["growi"])):
            self.hl.ledger.append({"time": int(self.clock.t * 1000), "hash": "0xv" + kind,
                                   "delta": {"type": "vaultDeposit", "vault": HLP if kind == "hlp" else GROWI, "usdc": str(a)}})
        self.hl.ledger.append({"time": int(self.clock.t * 1000), "hash": "0xs", "delta": {
            "type": "send", "user": ACCT, "destination": ACCT, "sourceDex": "", "destinationDex": "spot",
            "usdcValue": str(amt["spot"]), "amount": str(amt["spot"]), "token": "USDC"}})
        self.clock.t += 200
        e.run_cycle()
        self.assertEqual(next(i for i in self.items() if i["id"] == "SETUP-1")["status"], "done")

    def test_rebalance_suggestion_after_gap(self):
        e = make_engine(self.tmp, self.hl, self.clock)
        e.run_cycle()
        plan.append_user_action(self.tmp, "SETUP-1", "dismiss", "test")
        self.hl.positions = []
        self.hl.withdrawable, self.hl.margin_used = 1000.0, 0.0
        self.clock.t += 4 * DAY
        e.run_cycle()
        rb = [i for i in self.items() if i["type"] == "REBALANCE"]
        self.assertEqual(len(rb), 1)
        self.clock.t += 3700
        e.run_cycle()
        self.assertEqual(len([i for i in self.items() if i["type"] == "REBALANCE"]), 1)  # open one blocks a 2nd


class TestCore(Base):
    def test_core_buys_with_spot_usdc_only_when_above_sma(self):
        o = Orders()
        e = make_engine(self.tmp, self.hl, self.clock, orders=o)
        self.hl.spot = {"USDC": 88.0}
        e.run_cycle()
        buys = [x for x in o.sent if x[0] == "@142" and x[1]]
        self.assertEqual(len(buys), 1)
        pair, is_buy, sz, px, tif, cl = buys[0]
        self.assertEqual(tif, "Ioc")
        self.assertLessEqual(sz * px, 88.0)
        self.assertGreater(sz * px, 80.0)

    def test_core_fill_sends_one_webhook_per_fill(self):
        # WEBHOOK_DEDUP_V1: one PLAN_FILL webhook per fill, no extra PLAN_INSTRUCTION for the fill notice
        o = Orders()
        notes = []
        e = make_engine(self.tmp, self.hl, self.clock, orders=o, notes=notes)
        self.hl.spot = {"USDC": 88.0}
        e.run_cycle()
        fills = [p for ev, p in notes if ev == "PLAN_FILL"]
        self.assertEqual(len(fills), 1)
        self.assertEqual([p for ev, p in notes if ev == "PLAN_INSTRUCTION" and p.get("type") == "PLAN_FILL"], [])
        self.assertEqual(len([i for i in self.items() if i["type"] == "PLAN_FILL"]), 1)
        self.clock.t += 61
        e.run_cycle()
        n_buys = len([x for x in o.sent if x[0] == "@142" and x[1]])
        self.assertEqual(len([p for ev, p in notes if ev == "PLAN_FILL"]), n_buys)
        self.assertEqual([p for ev, p in notes if ev == "PLAN_INSTRUCTION" and p.get("type") == "PLAN_FILL"], [])

    def test_no_buy_when_below_sma_and_no_orders_when_paused(self):
        o = Orders()
        self.hl.btc = lambda i: 90000 - 60 * i  # downtrend -> USDC
        self.hl.spot = {"USDC": 88.0}
        e = make_engine(self.tmp, self.hl, self.clock, orders=o)
        e.run_cycle()
        self.assertEqual(e.state["core"]["regime"], "USDC")
        self.assertEqual(o.sent, [])
        t2 = tempfile.mkdtemp()
        try:
            hl2 = FakeHL(self.clock)
            hl2.spot = {"USDC": 88.0}
            e2 = make_engine(t2, hl2, self.clock, orders=o, paused=lambda: True)
            e2.run_cycle()
            self.assertEqual(o.sent, [])
        finally:
            shutil.rmtree(t2, ignore_errors=True)

    def test_waits_for_capital_without_errors(self):
        o = Orders()
        e = make_engine(self.tmp, self.hl, self.clock, orders=o)
        e.run_cycle()
        self.assertEqual(o.sent, [])
        self.assertEqual(e.state["ui"]["core"]["status_gr"], "αναμένει κεφάλαιο")
        self.assertEqual(e.state["errors"], [])


class TestDip(Base):
    def _crash(self):
        # prior-year closes: min close in the 365..31 window = 60000 -> tranche 1 = 54000
        self.hl.btc = lambda i: 60000 + 60 * i if i < 360 else 60000
        self.hl.mids.update({"BTC": "56000", "@142": "56000"})

    def test_dry_run_arms_but_sends_no_orders(self):
        self._crash()
        o = Orders()
        notes = []
        e = make_engine(self.tmp, self.hl, self.clock, orders=o, notes=notes)
        e.run_cycle()
        d = e.state["dip"]["BTC"]
        self.assertTrue(d["paper"])
        self.assertEqual(d["low_ref"], 60000.0)
        self.assertEqual([x for x in o.sent if x[0] == "@142" and x[4] == "Gtc"], [])
        arm = [i for i in self.items() if i["type"] == "DIP_ARM"]
        self.assertEqual(len(arm), 1)
        self.assertIn("ΔΟΚΙΜΑΣΤΙΚΗ", " ".join(arm[0]["steps"]))
        # paper fill when price touches tranche 1
        self.hl.mids.update({"BTC": "53900", "@142": "53900"})
        self.clock.t += 61
        e.run_cycle()
        self.assertGreater(e.state["dip"]["BTC"]["paper_qty"], 0)
        self.assertTrue(any(ev == "PLAN_FILL" for ev, _ in notes))
        self.assertEqual([x for x in o.sent if x[4] == "Gtc"], [])

    def test_frozen_low_does_not_move_during_episode(self):
        self._crash()
        e = make_engine(self.tmp, self.hl, self.clock)
        e.run_cycle()
        L = e.state["dip"]["BTC"]["low_ref"]
        self.hl.btc = lambda i: 30000 + i  # market history changes a lot
        self.clock.t += DAY
        e.run_cycle(force_daily=True)
        self.assertEqual(e.state["dip"]["BTC"]["low_ref"], L)

    def test_live_orders_have_unique_cloids_and_respect_min(self):
        self._crash()
        o = Orders()
        self.clock.t = 4070865600.0  # 2098-12-31 -> still before live_not_before (2099-01-01)
        e = make_engine(self.tmp, self.hl, self.clock, orders=o, plan_over={"dip": {"dry_run_orders": False}})
        self.assertFalse(e.dip_live())
        shutil.rmtree(self.tmp)
        os.makedirs(self.tmp)
        self.clock.t = 4071556800.0  # 2099-01-08 -> on or after live_not_before
        e = make_engine(self.tmp, self.hl, self.clock, orders=o, plan_over={"dip": {"dry_run_orders": False}})
        self.assertTrue(e.dip_live())
        e.run_cycle()
        d = e.state["dip"]["BTC"]
        self.assertEqual(d["state"], "ARMED_WAIT_FUNDS")
        self.assertEqual(e.state["ui"]["signals"]["BTC"]["status_gr"], "αναμένει κεφάλαιο")
        arm = next(i for i in self.items() if i["type"] == "DIP_ARM")
        self.assertEqual(arm["kind"], "todo")
        budget = d["budget"]
        # user brings the budget to spot
        self.hl.ledger.append({"time": int(self.clock.t * 1000), "hash": "0xw", "delta": {"type": "vaultWithdraw", "vault": HLP, "netWithdrawnUsd": str(budget)}})
        self.hl.spot = {"USDC": budget}
        self.clock.t += 130
        e.run_cycle()
        gtc = [x for x in o.sent if x[4] == "Gtc" and x[0] == "@142"]
        self.assertGreaterEqual(len(gtc), 1)
        self.assertEqual(len(set(x[5] for x in gtc)), len(gtc))
        for x in gtc:
            self.assertGreaterEqual(x[2] * x[3], 10.0)
        # restart: no re-send of the same orders
        n = len(o.sent)
        e2 = make_engine(self.tmp, self.hl, self.clock, orders=o, plan_over={"dip": {"dry_run_orders": False}})
        self.clock.t += 61
        e2.run_cycle()
        self.assertEqual(len([x for x in o.sent[n:] if x[4] == "Gtc" and x[1]]), 0)

    def test_disarm_after_rally(self):
        self._crash()
        e = make_engine(self.tmp, self.hl, self.clock)
        e.run_cycle()
        self.hl.mids.update({"BTC": "70000", "@142": "70000"})  # > 25% above tranche 1 (54000)
        self.clock.t += 61
        e.run_cycle()
        self.assertEqual(e.state["dip"]["BTC"]["state"], "IDLE")


class TestEarn(Base):
    """EARN_V1: Hyperliquid Earn supply is its own sleeve, part of the total, and a spot -> Earn move is not P&L."""

    def _engine(self):
        self.hl.btc = lambda i: 90000 - 60 * i  # below SMA200 -> core holds USDC, no buys
        self.hl.positions = []
        self.hl.perp_av, self.hl.withdrawable, self.hl.margin_used = 100.0, 100.0, 0.0
        self.hl.spot = {"USDC": 90.0}
        return make_engine(self.tmp, self.hl, self.clock, orders=Orders())

    def test_move_to_earn_is_not_pnl_and_counts_in_total(self):
        e = self._engine()
        e.run_cycle()
        tot0 = e.state["equity"]["total"]
        self.assertAlmostEqual(tot0, 190.0, places=2)
        # user supplies $85 of the spot USDC to Earn
        self.hl.spot = {"USDC": 5.0}
        self.hl.earn = (85.0, 85.0)
        self.clock.t += 700  # > vaults_every_s
        e.run_cycle()
        eq = e.state["equity"]
        self.assertAlmostEqual(eq["total"], 190.0, places=2)
        self.assertAlmostEqual(eq["values"]["earn"], 85.0, places=4)
        self.assertAlmostEqual(eq["values"]["core"], 5.0, places=4)
        self.assertAlmostEqual(eq["values"]["other"], 0.0, places=4)
        p = e.state["perf"]
        self.assertAlmostEqual(p["total"]["day"]["pnl"], 0.0, places=2)
        self.assertAlmostEqual(p["earn"]["day"]["pnl"], 0.0, places=2)
        self.assertAlmostEqual(p["other"]["day"]["pnl"], 0.0, places=2)
        self.assertAlmostEqual(p["core"]["day"]["pnl"], 0.0, places=2)
        # interest accrues -> Earn P&L
        self.hl.earn = (85.25, 85.0)
        self.clock.t += 700
        e.run_cycle()
        p = e.state["perf"]
        self.assertAlmostEqual(p["earn"]["day"]["pnl"], 0.25, places=2)
        self.assertAlmostEqual(p["total"]["day"]["pnl"], 0.25, places=2)
        money = {r["key"]: r for r in e.state["ui"]["money"]}
        self.assertAlmostEqual(money["earn"]["usd"], 85.25, places=2)
        self.assertEqual(e.state["errors"], [])
        # withdraw back to spot: again no P&L
        self.hl.earn = None
        self.hl.spot = {"USDC": 90.25}
        self.clock.t += 700
        e.run_cycle()
        p = e.state["perf"]
        self.assertAlmostEqual(e.state["equity"]["total"], 190.25, places=2)
        self.assertAlmostEqual(p["total"]["day"]["pnl"], 0.25, places=2)
        self.assertAlmostEqual(p["earn"]["day"]["pnl"], 0.25, places=2)
        self.assertAlmostEqual(p["other"]["day"]["pnl"], 0.0, places=2)

    def test_api_error_keeps_last_balance(self):
        e = self._engine()
        self.hl.spot = {"USDC": 5.0}
        self.hl.earn = (85.0, 85.0)
        e.run_cycle()
        self.hl.earn_fail = True
        self.clock.t += 700
        e.run_cycle()
        self.assertAlmostEqual(e.state["equity"]["values"]["earn"], 85.0, places=4)
        self.assertAlmostEqual(e.state["equity"]["total"], 190.0, places=2)
        self.assertTrue(any(x["where"] == "earn" for x in e.state["errors"]))

    def test_alloc_counts_earn_as_core(self):
        e = self._engine()
        self.hl.spot = {"USDC": 5.0}
        self.hl.earn = (85.0, 85.0)
        e.run_cycle()
        v = e.state["equity"]["values"]
        res = e.pending_reserve()["by"].get("core", 0.0)
        self.assertAlmostEqual(e.sleeve_values_for_alloc()["core"], v["core"] + v["earn"] + res, places=2)
        self.assertAlmostEqual(v["earn"], 85.0, places=2)


class TestClosedGrowiAndParkedPerp(Base):
    """CLOSE_GROWI_V1 + PERP_PARKED_V1"""
    OVER = {"targets": {"bot": 0.25, "core": 0.225, "hlp": 0.525}, "closed_sleeves": ["growi"],
            "perp_parked": {"enabled": True, "vault": "hlp"}}

    def _engine(self, perp=0.0):
        self.hl.btc = lambda i: 90000 - 60 * i
        self.hl.positions = []
        self.hl.perp_av, self.hl.withdrawable, self.hl.margin_used = perp, perp, 0.0
        self.hl.spot = {"USDC": 5.0}
        self.hl.vaults = {HLP: 335.0}
        return make_engine(self.tmp, self.hl, self.clock, orders=Orders(), plan_over=self.OVER)

    def test_parked_targets_and_rows(self):
        e = self._engine(0.0)
        e.run_cycle()
        self.assertTrue(e.perp_parked())
        t = e._targets()
        self.assertNotIn("growi", t)
        self.assertAlmostEqual(t["bot"], 0.0)
        self.assertAlmostEqual(t["hlp"], 0.775)
        money = {r["key"]: r for r in e.state["ui"]["money"]}
        self.assertNotIn("growi", money)
        self.assertIsNone(money["perp"]["target_pct"])
        self.assertIn("παρκαρισμένο", money["perp"]["note"])
        self.assertAlmostEqual(money["hlp"]["target_pct"], 77.5)
        self.assertTrue(e.state["ui"]["perp_parked"])
        self.assertEqual(e.state["ui"]["btc_bucket_usd"], 0.0)
        self.assertEqual(e.state["ui"]["closed_sleeves"], ["growi"])
        self.assertEqual([i for i in self.items() if i["type"] in ("REBALANCE", "GROWI_EXIT")], [])

    def test_not_parked_when_perp_funded(self):
        e = self._engine(100.0)
        e.run_cycle()
        self.assertFalse(e.perp_parked())
        t = e._targets()
        self.assertAlmostEqual(t["bot"], 0.25)
        self.assertAlmostEqual(t["hlp"], 0.525)
        money = {r["key"]: r for r in e.state["ui"]["money"]}
        self.assertAlmostEqual(money["perp"]["target_pct"], 25.0)
        e.cfg["btc_bucket_usd"], e.cfg["bot_min_usd"] = 90.0, 100.0
        e.run_cycle()
        money = {r["key"]: r for r in e.state["ui"]["money"]}
        self.assertIn("BTC bucket $90.00", money["hlp"]["note"])
        self.assertIn("ελάχ. $100.00", money["perp"]["note"])

    def test_deposit_suggestion_has_no_growi_and_no_perp_while_parked(self):
        e = self._engine(0.0)
        e.run_cycle()
        e.state["setup"]["status"] = "done"
        self.clock.t += 200
        self.hl.deposit(60.0, dex="spot", h="0xdep1")
        e.run_cycle()
        deps = [i for i in self.items() if i["type"] == "DEPOSIT"]
        self.assertEqual(len(deps), 1)
        alloc = deps[0]["amounts"]["alloc"]
        self.assertNotIn("growi", alloc)
        self.assertNotIn("bot", alloc)
        self.assertNotIn("Growi", json.dumps(deps[0], ensure_ascii=False))

    def test_growi_track_silent_when_closed(self):
        e = self._engine(0.0)
        e.state["growi_track"] = {"index": 0.5, "peak": 1.0, "last_value": 100.0, "alerted_peak": None}
        e.state["vaults"] = {"hlp": {"equity": 335.0}, "growi": {"equity": 50.0}}
        e.growi_track()
        self.assertEqual([i for i in (e.instr.get("items") or []) if i["type"] == "GROWI_EXIT"], [])


class TestTft(Base):
    def test_render_all_screens_and_two_tap_confirm(self):
        import tft_hud
        e = make_engine(self.tmp, self.hl, self.clock)
        e.run_cycle()
        m = tft_hud.load_model(self.tmp)
        for scr in ("home", "perf", "wx", "instr", "off"):
            c, regs = tft_hud.render(scr, m, {"tab": "perf", "scroll": 0, "sel": None, "dscroll": 0}, {"name": "Example City"}, {})
            self.assertEqual(len(c.buf), 320 * 240 * 2)
        app = tft_hud.App(self.tmp, now_fn=lambda: self.clock.t)
        app.go("instr")
        app.ui["sel"] = "SETUP-1"
        _, regs = tft_hud.render("instr", m, app.ui)
        hits = [r for r in regs if r[4][0] == "act" and r[4][2] == "done"]
        self.assertEqual(len(hits), 1)
        x, y = hits[0][0] + 5, hits[0][1] + 5
        app.tap(x, y, regs)
        self.assertFalse(os.path.exists(os.path.join(self.tmp, "plan_actions.jsonl")))  # first tap = confirm only
        app.tap(x, y, regs)
        with open(os.path.join(self.tmp, "plan_actions.jsonl"), encoding="utf-8") as f:
            lines = f.read().splitlines()
        self.assertEqual(json.loads(lines[0])["id"], "SETUP-1")
        # home button top-left
        app.go("wx")
        _, regs = tft_hud.render("wx", m, app.ui)
        app.tap(10, 10, regs)
        self.assertEqual(app.screen, "home")
        # idle return
        app.go("perf")
        self.clock.t += 61
        self.assertTrue(app.idle_check(60))
        self.assertEqual(app.screen, "home")


if __name__ == "__main__":
    unittest.main(verbosity=2)
