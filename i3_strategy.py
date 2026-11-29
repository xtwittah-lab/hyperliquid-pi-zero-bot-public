#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
i3_strategy.py - "I3: daily 20-day breakout" for the perp bot sleeve.   I3_V1

Source of truth: I3 daily 20-day breakout scenario (reviewed 2026-11-01)
    "I3: daily 20d-breakout only (+cd)" = engine.py DEFAULT_PARAMS +
    {tf_steps: 96 (daily candles), enable_pullback: False, enable_bb_oversold: False, cooldown_after_loss_h: 4}
This module re-implements exactly the signal math of engine.py (_ind_coin + compute_signals) for ONE moment
(the FORMING UTC daily candle), pure stdlib so it runs on the Pi Zero.

Rules (long only):
  entry  = forming daily close > highest high of the previous 20 COMPLETED daily candles (Donchian 20, shift 1)
           AND close > EMA50 (daily, windowed on the last 220 bars incl. the forming one)
           AND RSI14 (Wilder, forming) < 70
           AND NOT a "dip" setup (bb-oversold / pullback conditions; disabled branches still pre-empt, as in engine)
         (+ the engine's "cascade squeeze" long: |funding| >= 0.004 %/h & volume >= 2x avg & wick below BB-low that
           closed back inside & RSI < 38 & close in upper half of the day's range; stop 2xATR, TP = BB mid)
  stop   = close - 2.2 x ATR14(daily)          (on-chain SL, then trailed: close - 2.2 x ATR, only upwards)
  TP     = close + 2.6 x ATR14(daily)          (on-chain TP)
  TP1    = at entry + 1.5 x ATR: close 75 %, stop -> max(entry +0.08 %, entry + 0.3 x ATR) (existing bot logic)
  filters= coins from i3.coins only (C2: 13 coins, max 2 concurrent positions); no shorts; skip if funding > 0.03 %/h;
           alts vetoed on a BTC daily dump (BTC day return < -0.65 x BTC ATR% or (BTC vs yesterday < -1.2 % and
           breadth < 25 %)); needs >= 221 completed daily candles (warm-up 220 bars).
  risk % = 1.2 (+0.35 if day volume >= 1.3 x avg or funding <= 0) (+0.30 if breadth >= 50 % and BTC day >= -0.1 %),
           capped 2.0; cascade = 2.0. Size = risk$ / stop distance, caps 1.5x per coin / 2x total (bot sleeve equity).
  4 h same-coin cooldown after a losing stop, daily -5 % halt and -15 % kill on the bot sleeve: handled by bot.py.
Evaluation: the backtest evaluates on every 15-minute step on the still-forming daily candle; bot.py does the
same (one evaluation per 15-minute slot).
"""
import math

NAME = "i3_breakout_1d"
# C2 (2026-11-05): 13-coin universe + max concurrent open positions (configurable via config.json i3.coins / i3.max_open_positions)
DEFAULT_COINS = ("BTC", "ETH", "SOL", "HYPE", "XRP", "SUI", "ZEC", "NEAR", "ENA", "BNB", "LINK", "DOGE", "AVAX")
CORE = DEFAULT_COINS  # kept for backward compatibility
LEGACY_CORE = ("BTC", "ETH", "SOL", "HYPE")  # pre-C2 universe (pinned reference for tools/i3_backtest_check.py)
DAY_MS = 86400000

DEFAULTS = {
    "enabled": True,
    "coins": list(DEFAULT_COINS),   # coins outside P["coins"] never trade
    "max_open_positions": 2,       # skip NEW entries when this many perp positions are open (0/None = no cap)
    "lookback_bars": 220, "fetch_days": 500, "eval_every_minutes": 15,
    "atr_period": 14, "rsi_period": 14, "bb_period": 20, "bb_std": 2.0, "donchian_period": 20,
    "ema_fast": 20, "ema_slow": 50,
    "rsi_oversold": 38.0, "rsi_dip_buy": 46.0, "rsi_overbought": 70.0,
    "atr_stop_mult": 2.0, "atr_trail_mult": 2.2, "atr_tp_mult": 2.6,
    "enable_cascade": True, "cascade_fund_hr_pct": 0.004, "cascade_min_vol_ratio": 2.0,
    "btc_impulse_atr_mult": 0.65, "btc_ret_impulse_pct": 1.2, "breadth_bear": 25.0,
    "max_adverse_funding_hr_pct": 0.03,
    "base_risk": 1.2, "max_risk": 2.0,
}

BRANCH = {3: "breakout", 5: "cascade"}


def load_coins(raw):
    """Normalise a configured coin list (upper-case, de-duplicated, order kept); fall back to DEFAULT_COINS."""
    out = []
    if isinstance(raw, str):
        raw = raw.split(",")
    for c in raw or []:
        c = str(c).strip().upper()
        if c and c not in out:
            out.append(c)
    return out or list(DEFAULT_COINS)


def load_max_open(raw):
    try:
        v = int(raw)
    except (TypeError, ValueError):
        return int(DEFAULTS["max_open_positions"])
    return max(0, v)


def at_position_cap(n_open, max_open):
    """True when no new entry may be opened (max_open <= 0 means unlimited)."""
    return int(max_open) > 0 and int(n_open) >= int(max_open)


def merged_cfg(user=None):
    p = dict(DEFAULTS)
    for k, v in (user or {}).items():
        if not str(k).startswith("_"):
            p[k] = v
    p["coins"] = load_coins(p.get("coins"))
    p["max_open_positions"] = load_max_open(p.get("max_open_positions"))
    return p


def _f(x):
    try:
        return float(x)
    except Exception:
        return float("nan")


def parse_candles(raw):
    """Hyperliquid candleSnapshot rows -> sorted list of (t, o, h, l, c, v) floats (t int ms)."""
    out = {}
    for r in raw or []:
        if isinstance(r, dict):
            t = int(r.get("t"))
            out[t] = (t, _f(r.get("o")), _f(r.get("h")), _f(r.get("l")), _f(r.get("c")), _f(r.get("v") or 0))
        else:
            t = int(r[0])
            out[t] = (t, float(r[1]), float(r[2]), float(r[3]), float(r[4]), float(r[5]))
    return [out[k] for k in sorted(out)]


def split_completed(candles, now_ms):
    """-> (completed daily candles, forming candle or None) for the UTC day containing now_ms."""
    day0 = int(now_ms) // DAY_MS * DAY_MS
    done = [c for c in candles if c[0] + DAY_MS <= day0]
    forming = None
    for c in candles:
        if c[0] == day0:
            forming = c
    return done, forming


class DayContext(object):
    """Everything that depends only on COMPLETED daily candles (computed once per UTC day per coin)."""

    def __init__(self, completed, P=None):
        P = merged_cfg(P)
        self.P = P
        self.n = n = len(completed)
        self.day_ms = (int(completed[-1][0]) + DAY_MS) if n else 0
        H = [c[2] for c in completed]
        L = [c[3] for c in completed]
        C = [c[4] for c in completed]
        V = [c[5] for c in completed]
        lb = int(P["lookback_bars"])
        self.warm = n >= lb + 1
        # ATR (Wilder) on completed bars: TR[0] = H-L, seed = mean(TR[0..w-1]) at w-1
        w = int(P["atr_period"])
        self.atr_prev = 0.0
        if n >= w:
            tr = [H[0] - L[0]] + [max(H[i] - L[i], abs(H[i] - C[i - 1]), abs(L[i] - C[i - 1])) for i in range(1, n)]
            a = sum(tr[:w]) / w
            for i in range(w, n):
                a = (a * (w - 1) + tr[i]) / w
            self.atr_prev = a
        # RSI (Wilder, unseeded from 0 like engine.py)
        al = 1.0 / float(P["rsi_period"])
        eu = ed = 0.0
        for i in range(1, n):
            d = C[i] - C[i - 1]
            eu = al * max(d, 0.0) + (1 - al) * eu
            ed = al * max(-d, 0.0) + (1 - al) * ed
        self.up_prev, self.dn_prev = eu, ed
        self.pc = C[-1] if n else float("nan")
        dp = int(P["donchian_period"])
        self.dc_h = max(H[-dp:]) if n >= dp else float("nan")
        bw = int(P["bb_period"])
        tail = C[max(0, n - (bw - 1)):]
        self.bb_s1 = sum(tail)
        self.bb_s2 = sum(x * x for x in tail)
        vt = V[max(0, n - 19):]
        self.vol19 = sum(vt)
        # windowed EMAs: seeded with the close of the first bar of the lb-bar window that ENDS with the forming bar
        s0 = n - (lb - 1)
        self.ema_prev = {}
        for span in (int(P["ema_fast"]), int(P["ema_slow"]), 200):
            if s0 < 0 or lb < span:
                self.ema_prev[span] = float("nan")
                continue
            b = 1.0 - 2.0 / (span + 1)
            g = C[s0]
            for j in range(s0 + 1, n):
                g = b * g + (1 - b) * C[j]
            self.ema_prev[span] = g

    def indicators(self, fo, fh, fl, fc, fv):
        P = self.P
        w = int(P["atr_period"])
        pc = self.pc
        tr_f = max(fh - fl, abs(fh - pc), abs(fl - pc))
        atr = (self.atr_prev * (w - 1) + tr_f) / w
        al = 1.0 / float(P["rsi_period"])
        diff = fc - pc
        eu = al * max(diff, 0.0) + (1 - al) * self.up_prev
        ed = al * max(-diff, 0.0) + (1 - al) * self.dn_prev
        rsi = 100.0 if ed == 0 else 100.0 - 100.0 / (1.0 + eu / ed)
        bw = int(P["bb_period"])
        mean = (self.bb_s1 + fc) / bw
        var = max((self.bb_s2 + fc * fc) / bw - mean * mean, 0.0)
        sd = math.sqrt(var)
        ema = {}
        for span, prev in self.ema_prev.items():
            b = 1.0 - 2.0 / (span + 1)
            ema[span] = b * prev + (1 - b) * fc
        ema_200 = ema[200] if not math.isnan(ema[200]) else ema[int(P["ema_slow"])]
        vma = (self.vol19 + fv) / 20.0
        vol_ratio = fv / vma if vma > 0 else fv
        bar_pos = (fc - fl) / max(fh - fl, 1e-8)
        return {"fo": fo, "fh": fh, "fl": fl, "fc": fc, "atr": atr, "rsi": rsi,
                "bb_l": mean - float(P["bb_std"]) * sd, "bb_m": mean, "bb_h": mean + float(P["bb_std"]) * sd,
                "dc_h": self.dc_h, "ema_f": ema[int(P["ema_fast"])], "ema_s": ema[int(P["ema_slow"])], "ema_200": ema_200,
                "vol_ratio": vol_ratio, "bar_pos": bar_pos, "pc": pc}


def btc_impulse(ind_btc):
    """BTC daily-candle impulse inputs used by the alt veto and the conviction bonus."""
    fc, fo, pc, atr = ind_btc["fc"], ind_btc["fo"], ind_btc["pc"], ind_btc["atr"]
    return {"bar_ret": (fc - fo) / fo * 100.0 if fo else float("nan"),
            "atr_pct": atr / fc * 100.0 if fc else float("nan"),
            "prev_ret": (fc - pc) / pc * 100.0 if pc else float("nan")}


def evaluate(coin, ctx, ind, funding_hr_pct, btc, breadth_pct, P=None):
    """Signal for one coin at one moment. funding_hr_pct in %/hour; btc = btc_impulse(...); breadth 0..100."""
    P = merged_cfg(P) if P is not None else ctx.P
    fc, rsi, atr = ind["fc"], ind["rsi"], ind["atr"]
    nan = float("nan")
    s1 = fc <= ind["bb_l"] * 1.005 and rsi <= float(P["rsi_oversold"])
    pb_trend = fc >= ind["ema_200"] * 0.985 or ind["ema_f"] >= ind["ema_s"] * 0.992
    s2 = (not s1) and fc <= ind["bb_m"] and rsi <= float(P["rsi_dip_buy"]) and pb_trend and (fc >= ind["fo"] or ind["bar_pos"] >= 0.45)
    s3 = (not s1) and (not s2) and fc > ind["dc_h"] and fc > ind["ema_s"] and rsi < float(P["rsi_overbought"])
    sig, stop, tp, br, why = 0, 0.0, 0.0, 0, ""
    if s3:
        sig, br = 1, 3
        stop = fc - float(P["atr_trail_mult"]) * atr
        tp = fc + float(P["atr_tp_mult"]) * atr
        why = "breakout"
    elif fc > ind["dc_h"] and fc > ind["ema_s"] and rsi >= float(P["rsi_overbought"]):
        why = "rsi>=%.0f" % float(P["rsi_overbought"])
    elif fc > ind["dc_h"] and not fc > ind["ema_s"]:
        why = "below EMA50"
    elif s1 or s2:
        why = "dip setup (I3 off)"
    fund = float(funding_hr_pct or 0.0)
    casc = False
    if P.get("enable_cascade", True):
        pre = abs(fund) >= float(P["cascade_fund_hr_pct"]) and ind["vol_ratio"] >= float(P["cascade_min_vol_ratio"]) and atr > 0
        if pre and ind["fl"] <= ind["bb_l"] and fc > ind["bb_l"] and rsi < 38 and ind["bar_pos"] >= 0.5:
            sig, br, casc = 1, 5, True
            stop = fc - float(P["atr_stop_mult"]) * atr
            tp = ind["bb_m"]
            why = "cascade"
    bar_ret = btc.get("bar_ret", nan)
    if coin != "BTC" and sig == 1:
        veto = (bar_ret < -float(P["btc_impulse_atr_mult"]) * btc.get("atr_pct", nan)) or \
               (btc.get("prev_ret", nan) < -float(P["btc_ret_impulse_pct"]) and breadth_pct < float(P["breadth_bear"]))
        if veto:
            sig, why = 0, "BTC dump veto"
    if coin not in (P.get("coins") or CORE) and sig == 1:
        sig, why = 0, "satellite"
    if sig == 1 and fund > float(P["max_adverse_funding_hr_pct"]):
        sig, why = 0, "funding"
    if not ctx.warm:
        sig, why = 0, "warm-up"
    if not (atr > 0):
        sig, why = 0, "no ATR"
    risk = float(P["base_risk"])
    if ind["vol_ratio"] >= 1.3 or fund <= 0.0:
        risk += 0.35
    if breadth_pct >= 50 and bar_ret >= -0.1:
        risk += 0.30
    risk = min(max(risk, float(P["base_risk"])), float(P["max_risk"]))
    if casc:
        risk = float(P["max_risk"])
    if sig != 1:
        stop = tp = 0.0
    return {"signal": sig, "stop": stop, "tp": tp, "branch": br, "risk": round(risk, 4), "atr": atr, "why": why or "no breakout"}


def coin_signal(coin, ctx, forming, funding_hr_pct, btc, breadth_pct, mid=None):
    """Convenience for bot.py: forming=(t,o,h,l,c,v) daily candle; mid (if given) replaces the close."""
    t, fo, fh, fl, fc, fv = forming
    if mid and mid > 0:
        fc = float(mid)
        fh, fl = max(fh, fc), min(fl, fc)
    ind = ctx.indicators(fo, fh, fl, fc, fv)
    res = evaluate(coin, ctx, ind, funding_hr_pct, btc, breadth_pct)
    res["ind"] = ind
    return res
