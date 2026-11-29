#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
hmm_shadow.py - HMM_SHADOW_V1 (20/11/2026). LOG ONLY: never places, blocks or changes any order.

Once per UTC day (systemd timer hyperliquid-hmm-shadow.timer, 00:25 UTC, after the plan's 00:10 UTC daily pass)
it computes the 3-state Gaussian HMM forward filter for BTC on completed daily closes with the fixed params in
hmm_k3_params_shadow.json (box research 17/11/2026, fit cutoff 2026-10-01):
  r  = ln(C_t / C_{t-1});  lv = ln(stdev of the last 10 r, ddof=1);  z = (x - std_mean) / std_std
  alpha_t = normalize((alpha_{t-1} @ A) * N(z_t | mu_k, diag var_k)), alpha_0 from pi.
and appends one row per completed UTC day to logs/hmm_shadow.csv:
  P(bear) (bear_state), would_gate_next_day = P(bear) > 0.7 (rule: block NEW C2 longs on day d+1), and the C2 (I3)
  long signals / entries seen on that day (for the 90-day shadow comparison).
Pure Python, stdlib only, read-only: reads plan_candles.json (BTC closes cached by the bot), falls back to the
public info API candleSnapshot; reads i3_signals.json and trades.csv. Writes only logs/hmm_shadow.csv and
logs/hmm_shadow_state.json. ~1 s CPU on a Pi Zero.
"""
import csv
import datetime as dt
import json
import math
import os
import sys
import time
import urllib.request
from pathlib import Path

BASE = Path(__file__).resolve().parent
PARAMS = BASE / "hmm_k3_params_shadow.json"
LOGDIR = BASE / "logs"
CSV_PATH = LOGDIR / "hmm_shadow.csv"
STATE_PATH = LOGDIR / "hmm_shadow_state.json"
CANDLES = BASE / "plan_candles.json"
I3_PATH = BASE / "i3_signals.json"
TRADES = BASE / "trades.csv"
INFO_URL = "https://api.hyperliquid.xyz/info"
DAY_MS = 86400000
GATE = 0.7
BACKFILL_DAYS = 14
FIELDS = ["date_utc", "btc_close", "r", "lv", "z_r", "z_lv", "p_state0", "p_state1", "p_state2", "p_bear",
          "would_gate_next_day", "gated_day_utc", "c2_long_signals", "c2_entries", "source", "logged_at_athens"]


def utc_date(ms):
    return dt.datetime.fromtimestamp(ms / 1000.0, dt.timezone.utc).strftime("%Y-%m-%d")


def athens_now():
    # EU DST: last Sunday of March 01:00 UTC .. last Sunday of October 01:00 UTC -> UTC+3, else UTC+2
    now = dt.datetime.now(dt.timezone.utc)

    def last_sun(m):
        d = dt.datetime(now.year, m, 31 if m in (3, 10) else 30, 1, tzinfo=dt.timezone.utc)
        return d - dt.timedelta(days=(d.weekday() + 1) % 7)
    off = 3 if last_sun(3) <= now < last_sun(10) else 2
    return (now + dt.timedelta(hours=off)).strftime("%Y-%m-%d %H:%M") + (" EEST" if off == 3 else " EET")


def load_closes(now_ms):
    """[(date_utc, close)] of COMPLETED UTC days, oldest first."""
    rows, src = [], ""
    try:
        cache = json.loads(CANDLES.read_text(encoding="utf-8"))
        rows = [(int(r[0]), float(r[1])) for r in (cache.get("BTC") or [])]
        src = "plan_candles"
    except Exception:
        rows = []
    today0 = now_ms - now_ms % DAY_MS
    rows = [r for r in rows if r[0] + DAY_MS <= today0]
    if not rows or utc_date(rows[-1][0]) < utc_date(today0 - DAY_MS):
        try:
            req = urllib.request.Request(INFO_URL, data=json.dumps({"type": "candleSnapshot", "req": {
                "coin": "BTC", "interval": "1d", "startTime": today0 - 1000 * DAY_MS, "endTime": now_ms}}).encode(),
                headers={"Content-Type": "application/json"})
            with urllib.request.urlopen(req, timeout=30) as r:
                api = json.loads(r.read().decode())
            got = {int(c["t"]): float(c["c"]) for c in api if int(c["t"]) + DAY_MS <= today0}
            merged = dict(rows)
            merged.update(got)
            rows = sorted(merged.items())
            src = (src + "+api") if src else "api"
        except Exception as e:
            sys.stderr.write("hmm_shadow: candleSnapshot failed: %s\n" % e)
    return [(utc_date(t), c) for t, c in rows], src


def features(closes):
    """same rows as the research (models.hmm_features: rows where r, lv(10) and the 20-day momentum all exist)"""
    out = []
    rs = [None] + [math.log(closes[i][1] / closes[i - 1][1]) for i in range(1, len(closes))]
    for i in range(20, len(closes)):
        win = rs[i - 9:i + 1]
        m = sum(win) / 10.0
        sd = math.sqrt(sum((x - m) ** 2 for x in win) / 9.0)
        if sd <= 0:
            continue
        out.append((closes[i][0], closes[i][1], rs[i], math.log(sd)))
    return out


def logpdf(z, mu, var):
    return sum(-0.5 * (math.log(2 * math.pi * v) + (x - m) ** 2 / v) for x, m, v in zip(z, mu, var))


def forward(feats, p):
    mean, std = p["std_mean"], p["std_std"]
    mu, var, A, pi = p["mu"], p["var"], p["A"], p["pi"]
    K = len(mu)
    res, alpha = [], None
    for (d, c, r, lv) in feats:
        z = ((r - mean["r"]) / std["r"], (lv - mean["lv"]) / std["lv"])
        lp = [logpdf(z, mu[k], var[k]) for k in range(K)]
        mx = max(lp)
        b = [math.exp(x - mx) for x in lp]
        prior = list(pi) if alpha is None else [sum(alpha[j] * A[j][k] for j in range(K)) for k in range(K)]
        a = [prior[k] * b[k] for k in range(K)]
        s = sum(a)
        if not (s > 0) or not math.isfinite(s):
            a = [1.0 / K] * K
            s = 1.0
        alpha = [x / s for x in a]
        res.append((d, c, r, lv, z, alpha))
    return res


def c2_for_day(day):
    """C2 (I3 daily breakout) LONG signals / entries on UTC day `day` (best effort, read-only)."""
    sig = set()
    try:
        i3 = json.loads(I3_PATH.read_text(encoding="utf-8"))
        if utc_date(float(i3.get("ts", 0)) * 1000) == day:
            for c, v in (i3.get("coins") or {}).items():
                if int(v.get("signal") or 0) > 0:
                    sig.add(c)
    except Exception:
        pass
    st = STATE_PATH
    try:
        seen = json.loads(st.read_text(encoding="utf-8")).get("signals_seen", {})
        sig |= set(seen.get(day, []))
    except Exception:
        pass
    ent = []
    try:
        with open(TRADES, newline="", encoding="utf-8") as f:
            for row in csv.DictReader(f):
                if str(row.get("timestamp_utc", "")).startswith(day) and "i3" in str(row.get("strategy", "")).lower() \
                        and str(row.get("action", "")).upper() == "OPEN":
                    ent.append("%s %s" % (row.get("coin", "?"), row.get("side", "")))
    except Exception:
        pass
    return sorted(sig), ent


def main():
    now_ms = int(time.time() * 1000)
    p = json.loads(PARAMS.read_text(encoding="utf-8"))
    bear = int(p["bear_state"])
    closes, src = load_closes(now_ms)
    if len(closes) < 60:
        sys.stderr.write("hmm_shadow: not enough closes (%d)\n" % len(closes))
        return 1
    res = forward(features(closes), p)
    LOGDIR.mkdir(exist_ok=True)
    done = set()
    if CSV_PATH.exists():
        with open(CSV_PATH, newline="", encoding="utf-8") as f:
            done = {r["date_utc"] for r in csv.DictReader(f)}
    new = [x for x in res[-BACKFILL_DAYS:] if x[0] not in done]
    write_header = not CSV_PATH.exists()
    with open(CSV_PATH, "a", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=FIELDS)
        if write_header:
            w.writeheader()
        for (d, c, r, lv, z, a) in new:
            sig, ent = c2_for_day(d)
            nxt = (dt.date.fromisoformat(d) + dt.timedelta(days=1)).isoformat()
            w.writerow({"date_utc": d, "btc_close": c, "r": "%.6f" % r, "lv": "%.6f" % lv, "z_r": "%.4f" % z[0],
                        "z_lv": "%.4f" % z[1], "p_state0": "%.4f" % a[0], "p_state1": "%.4f" % a[1],
                        "p_state2": "%.4f" % a[2], "p_bear": "%.4f" % a[bear],
                        "would_gate_next_day": int(a[bear] > GATE), "gated_day_utc": nxt,
                        "c2_long_signals": " ".join(sig), "c2_entries": " ".join(ent),
                        "source": src + ("" if d == res[-1][0] else ";backfill"), "logged_at_athens": athens_now()})
    last = res[-1]
    print("hmm_shadow: %s P(bear)=%.4f gate_next_day=%s rows_added=%d src=%s" % (
        last[0], last[5][bear], last[5][bear] > GATE, len(new), src))
    return 0


def record_signals():
    """--signals: called by the timer every few hours; remembers today's C2 long signals so a signal that
    disappears before the daily row is written is still logged (i3_signals.json only keeps the latest eval)."""
    try:
        i3 = json.loads(I3_PATH.read_text(encoding="utf-8"))
    except Exception:
        return 0
    day = utc_date(float(i3.get("ts", 0)) * 1000)
    sig = [c for c, v in (i3.get("coins") or {}).items() if int(v.get("signal") or 0) > 0]
    if not sig:
        return 0
    LOGDIR.mkdir(exist_ok=True)
    try:
        st = json.loads(STATE_PATH.read_text(encoding="utf-8"))
    except Exception:
        st = {}
    seen = st.setdefault("signals_seen", {})
    seen[day] = sorted(set(seen.get(day, [])) | set(sig))
    for k in sorted(seen)[:-30]:
        seen.pop(k, None)
    tmp = STATE_PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(st), encoding="utf-8")
    os.replace(tmp, STATE_PATH)
    return 0


if __name__ == "__main__":
    try:
        os.nice(10)
    except Exception:
        pass
    sys.exit(record_signals() if "--signals" in sys.argv else main())
