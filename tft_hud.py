#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
tft_hud.py - Greek touch HUD for the 3.2" 320x240 TFT (fb1 + ADS7846/XPT2046 touch + 3 GPIO keys).  PLAN_V2

Screens: Αρχική (home) | 1 Επιδόσεις (tabs: Λεφτά = "Πού είναι τα λεφτά" / Επιδόσεις / Bot perp = the old
perp-bot HUD) | 2 Καιρός | 3 Οδηγίες.
Physical keys (KEYS_V2, deterministic, no double-press meaning):
  KEY1 short press: open screen 1 at Λεφτά; on screen 1 next tab Λεφτά → Επιδόσεις → Bot perp → Μετοχές → Λεφτά …
  KEY2 short press: Καιρός          KEY3 short press: Οδηγίες
  ANY key held ≥ 0.8 s: Αρχική (the short-press action happens at once on press; the hold then goes home)
  Screen off: any key / tap → Αρχική.  Touch: the 'Αρχ.' button top-left also goes home.
  SLEEP_V1 (20/11/2026): after config tft.sleep_seconds (default 120, 0 = never) without a key/tap the screen goes
  off (backlight off if the HAT exposes one: /sys/class/backlight bl_power or fb blank; this tft9341 HAT's
  backlight is hard-wired, so the panel is drawn black). The press/tap that wakes it ONLY wakes it (→ Αρχική):
  no action, no highlight, and its hold does not count (no calibration from a waking KEY3 hold).
  TOUCH_CAL_V1: KEY3 held ≥ 3 s (keep holding past the 0.8 s 'Αρχική') → touch calibration: tap the 4 corner
  crosshairs («Πάτα τον σταυρό»); swap/invert/ranges are fitted and saved to config.json tft.touch → «Έτοιμο».
  Any key press cancels; 30 s without a touch = timeout.  Taps use the median of the first 3 touch samples.
Low CPU for a Pi Zero: no exchange APIs (reads local plan_state.json / instructions.json / telemetry_snapshot.json
every ~60 s or when they change), weather from Open-Meteo cached ~30 min, redraw ONLY when the rendered
content changes, touch read with select() (sleeps in the kernel), GPIO keys polled every 0.5 s.
PERF_V1: input runs in its own thread (touch select + GPIO keys read from /dev/gpiomem at 25 Hz instead of a
pinctrl subprocess every 0.5 s) and flashes a highlight on the pressed button straight into the framebuffer
(< 50 ms); frames are cached per screen and the one-press-away screens are pre-rendered while idle; only the
changed framebuffer rows are written; the weather fetch runs in a background thread.
The only file it writes besides tft_mode.json / weather cache is one appended line in plan_actions.jsonl
when the user marks an instruction done/dismissed (the bot applies it; single writer of plan files).
Pure Python (no PIL): tft_gfx.Canvas + pre-rendered Greek font tft_font.py.
"""
import datetime as dt
import glob
import copy
import hashlib
import json
import mmap
import os
import queue
import select
import struct
import subprocess
import sys
import threading
import time
import urllib.request
from pathlib import Path
from urllib.parse import quote

BASE_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(BASE_DIR))
import tft_gfx  # noqa: E402
from stocks_status import StocksPoller

try:
    import plan as plan_mod  # only for load_instructions_view / append_user_action / athens time helpers
except Exception:  # pragma: no cover
    plan_mod = None

CONFIG_PATH = BASE_DIR / "config.json"
PLAN_STATE_PATH = BASE_DIR / "plan_state.json"
INSTR_PATH = BASE_DIR / "instructions.json"
ACTIONS_PATH = BASE_DIR / "plan_actions.jsonl"
SNAPSHOT_PATH = BASE_DIR / "telemetry_snapshot.json"
STATE_PATH = BASE_DIR / "state.json"
I3_PATH = BASE_DIR / "i3_signals.json"
TFT_CTRL_PATH = BASE_DIR / "tft_mode.json"
WX_CACHE_PATH = BASE_DIR / "weather_cache.json"

W, H = 320, 240
# colours
BG = (10, 14, 23)
CARD = (22, 30, 46)
CARD2 = (30, 41, 62)
LINE = (52, 66, 92)
FG = (232, 238, 246)
DIM = (140, 152, 172)
GREEN = (72, 214, 120)
RED = (240, 92, 92)
YEL = (250, 204, 64)
BLUE = (88, 160, 250)
ORANGE = (250, 150, 60)
CYAN = (80, 210, 220)
SLEEVE_COL = {"bot": ORANGE, "core": YEL, "hlp": BLUE, "growi": CYAN, "dip": (190, 120, 250), "earn": (150, 225, 120)}
STATUS_COL = {"off": (90, 100, 120), "near": ORANGE, "ready": YEL, "buy": GREEN, "wait": (170, 120, 250)}

# GPIO keys (BCM) on the 3.2" hat: KEY1, KEY2, KEY3 (two variants of the board)
BTN1_PINS = [18, 26]
BTN2_PINS = [23, 21]
BTN3_PINS = [24, 20]
ALL_BTN_PINS = BTN1_PINS + BTN2_PINS + BTN3_PINS

WMO_GR = {0: "Αίθριος", 1: "Κυρίως αίθριος", 2: "Μερική νέφωση", 3: "Συννεφιά", 45: "Ομίχλη", 48: "Ομίχλη",
          51: "Ψιχάλα", 53: "Ψιχάλα", 55: "Πυκνή ψιχάλα", 56: "Παγωμένη ψιχάλα", 57: "Παγωμένη ψιχάλα",
          61: "Ασθενής βροχή", 63: "Βροχή", 65: "Ισχυρή βροχή", 66: "Παγωμένη βροχή", 67: "Παγωμένη βροχή",
          71: "Ασθενές χιόνι", 73: "Χιόνι", 75: "Πυκνό χιόνι", 77: "Χιονόνερο", 80: "Μπόρες", 81: "Μπόρες",
          82: "Ισχυρές μπόρες", 85: "Χιονόπτωση", 86: "Χιονόπτωση", 95: "Καταιγίδα", 96: "Καταιγίδα με χαλάζι",
          99: "Καταιγίδα με χαλάζι"}
DAYS_GR = ["Δευ", "Τρί", "Τετ", "Πέμ", "Παρ", "Σάβ", "Κυρ"]


def wmo_kind(code):
    code = int(code or 0)
    if code in (0, 1):
        return "sun"
    if code in (2,):
        return "partly"
    if code in (3, 45, 48):
        return "cloud"
    if code in (71, 73, 75, 77, 85, 86):
        return "snow"
    if code >= 95:
        return "storm"
    return "rain"


def read_json(p, default):
    try:
        return json.loads(Path(p).read_text(encoding="utf-8"))
    except Exception:
        return default


def load_cfg():
    c = read_json(CONFIG_PATH, {}) or {}
    wx = {"name": "Your city", "lat": None, "lon": None, "cache_minutes": 30,
          "timezone": str(c.get("timezone") or "Europe/Athens")}
    wx.update(c.get("weather") or {})
    wx["timezone"] = str(wx.get("timezone") or c.get("timezone") or "Europe/Athens")
    t = {"touch": {"x_min": 200, "x_max": 3900, "y_min": 200, "y_max": 3900, "swap_xy": False, "invert_x": False,
                   "invert_y": False}, "idle_home_seconds": 60, "refresh_seconds": 60, "button_poll_seconds": 0.5,
         "rotate": 0, "sleep_seconds": 120, "backlight_gpio": None, "backlight_active_high": True}
    tc = c.get("tft") or {}
    t["touch"].update(tc.get("touch") or {})
    for k in ("idle_home_seconds", "refresh_seconds", "button_poll_seconds", "rotate", "sleep_seconds", "backlight_gpio",
              "backlight_active_high"):
        if k in tc:
            t[k] = tc[k]
    return wx, t


def athens_now(ts=None):
    ts = time.time() if ts is None else ts
    if plan_mod is not None:
        return plan_mod.athens_dt(ts)
    return dt.datetime.utcfromtimestamp(ts) + dt.timedelta(hours=2)


def usd(x, dec=2):
    try:
        x = float(x)
    except Exception:
        return "—"
    s = "{:,.{d}f}".format(abs(x), d=dec)
    return ("-$" if x < 0 else "$") + s


def sgn_usd(x):
    try:
        x = round(float(x), 2) + 0.0
    except Exception:
        return "—"
    return ("+" if x >= 0 else "-") + usd(abs(x))


def sgn_pct(x, dec=1):
    try:
        x = round(float(x), dec) + 0.0  # no "-0.0"
    except Exception:
        return "—"
    return ("+" if x >= 0 else "") + ("%.*f%%" % (dec, x))


def pcol(x):
    try:
        return GREEN if float(x) > 0.004 else (RED if float(x) < -0.004 else DIM)
    except Exception:
        return DIM


# ------------------------------------------------------------------------------------------------ data
def load_model(base=BASE_DIR):
    """Everything the screens need, from local files only."""
    ps = read_json(Path(base) / "plan_state.json", {}) or {}
    if plan_mod is not None:
        instr = plan_mod.load_instructions_view(base)
    else:
        instr = read_json(Path(base) / "instructions.json", {"items": []})
    snap = read_json(Path(base) / "telemetry_snapshot.json", {}) or {}
    st = read_json(Path(base) / "state.json", {}) or {}
    i3s = read_json(Path(base) / "i3_signals.json", {}) or {}
    acc = snap.get("account") or {}
    ui = ps.get("ui") or {}
    items = instr.get("items") or []
    return {
        "ui": ui, "perf": ps.get("perf") or {}, "equity": ps.get("equity") or {},
        "updated_ts": float(ui.get("ts") or 0),
        "items": items,
        "todo": [i for i in items if i.get("status") == "new" and i.get("kind") == "todo"],
        "info_new": [i for i in items if i.get("status") == "new" and i.get("kind") != "todo"],
        "bot": {"risk": str(acc.get("risk_status") or ""), "positions": len(acc.get("open_positions") or {}),
                "equity": acc.get("equity_usdc"), "sleeve": acc.get("bot_sleeve") or {}},
        # old perp-bot HUD (tab "Bot perp"): state.json positions + snapshot coins + I3 evaluation
        "perp_hud": {
            "equity": st.get("equity_usdc", acc.get("equity_usdc")), "day_start": st.get("day_start_equity"),
            "positions": st.get("positions") or acc.get("open_positions") or {},
            "coins": snap.get("coins") or {}, "i3": (i3s.get("coins") or {}), "i3_ts": i3s.get("ts"),
            "risk": str(acc.get("risk_status") or ""), "kill": bool(st.get("kill_switch_triggered")),
            "daily_kill": bool(st.get("daily_kill_switch")), "paused": (Path(base) / "paused.flag").exists(),
            "spark": [float((h.get("values") or {}).get("bot") or 0) for h in (ps.get("history") or [])[-20:]
                      if (h.get("values") or {}).get("bot")],
        },
    }


def fetch_weather(wx, force=False):
    """Open-Meteo, cached on disk ~30 min (the only network access of the TFT)."""
    if wx.get("lat") in (None, "") or wx.get("lon") in (None, ""):
        return {}
    cache = read_json(WX_CACHE_PATH, {}) or {}
    age = time.time() - float(cache.get("ts", 0))
    key = "%.3f,%.3f" % (float(wx["lat"]), float(wx["lon"]))
    if not force and cache.get("key") == key and age < float(wx.get("cache_minutes", 30)) * 60:
        return cache
    tz = quote(str(wx.get("timezone") or "Europe/Athens"), safe="")
    url = ("https://api.open-meteo.com/v1/forecast?latitude=%s&longitude=%s"
           "&current=temperature_2m,apparent_temperature,relative_humidity_2m,weather_code,wind_speed_10m,is_day"
           "&daily=weather_code,temperature_2m_max,temperature_2m_min,precipitation_probability_max"
           "&timezone=%s&forecast_days=2" % (wx["lat"], wx["lon"], tz))
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "pi-hud"})
        with urllib.request.urlopen(req, timeout=8) as r:
            d = json.loads(r.read().decode("utf-8"))
        out = {"ts": time.time(), "key": key, "current": d.get("current") or {}, "daily": d.get("daily") or {}}
        tmp = WX_CACHE_PATH.with_suffix(".tmp")
        tmp.write_text(json.dumps(out), encoding="utf-8")
        tmp.replace(WX_CACHE_PATH)
        return out
    except Exception:
        cache.setdefault("error", True)
        if cache:
            cache["ts_try"] = time.time()
        return cache


# ------------------------------------------------------------------------------------------------ drawing helpers
def btn(c, regs, x, y, w, h, label, action, col=CARD2, fg=FG, size="mb", outline=LINE):
    c.round_rect(x, y, w, h, col, 6, outline=outline)
    c.text(x + w // 2, y + (h - c.line_h(size)) // 2, label, fg, col, size, align="c", maxw=w - 6)
    regs.append((x, y, w, h, action))


def house(c, x, y, col):
    c.tri([(x + 9, y), (x, y + 8), (x + 18, y + 8)], col)
    c.fill_rect(x + 3, y + 8, 12, 9, col)
    c.fill_rect(x + 7, y + 11, 4, 6, CARD2)


def home_button(c, regs):
    """'Αρχική' button TOP-LEFT, 60x32, drawn house glyph."""
    c.round_rect(2, 2, 60, 32, CARD2, 6, outline=LINE)
    house(c, 7, 9, FG)
    c.text(27, 10, "Αρχ.", FG, CARD2, "s")
    regs.append((0, 0, 66, 36, ("home",)))


def pill(c, x, y, txt, col, size="s"):
    w = c.text_w(txt, size) + 12
    c.round_rect(x, y, w, 16, col, 7)
    c.text(x + 6, y + 1, txt, (12, 14, 20), col, size)
    return w


def wx_icon(c, kind, cx, cy, r, bg):
    sun, cloud, rain = (250, 200, 50), (200, 208, 222), (90, 160, 250)
    if kind in ("sun", "partly"):
        c.circle(cx - (r // 3 if kind == "partly" else 0), cy - (r // 4 if kind == "partly" else 0), r * 2 // 3, sun)
        if kind == "sun":
            for dx, dy in ((1, 0), (-1, 0), (0, 1), (0, -1), (0.7, 0.7), (-0.7, 0.7), (0.7, -0.7), (-0.7, -0.7)):
                c.line(cx + dx * r * 0.85, cy + dy * r * 0.85, cx + dx * r * 1.15, cy + dy * r * 1.15, sun, 2)
    if kind != "sun":
        c.circle(cx - r // 3, cy + r // 6, r // 2, cloud)
        c.circle(cx + r // 4, cy, r * 3 // 5, cloud)
        c.fill_rect(cx - r * 5 // 6, cy + r // 6, r * 3 // 2 + 2, r // 2, cloud)
    if kind in ("rain", "storm"):
        for i in range(3):
            x = cx - r // 2 + i * r // 2
            c.line(x, cy + r * 3 // 4, x - 3, cy + r * 5 // 4, rain, 2)
    if kind == "storm":
        c.tri([(cx + 2, cy + r // 2), (cx - 5, cy + r), (cx + 1, cy + r)], (250, 220, 60))
    if kind == "snow":
        for i in range(3):
            c.circle(cx - r // 2 + i * r // 2, cy + r, 2, (240, 240, 255))


def bottom_bar(c, regs, active=None):
    labels = [("1 Επιδόσεις", ("perf",)), ("2 Καιρός", ("wx",)), ("3 Οδηγίες", ("instr",))]
    for i, (lab, act) in enumerate(labels):
        x = 4 + i * 105
        btn(c, regs, x, 204, 102, 33, lab, act, col=(36, 52, 84) if active == act[0] else CARD2)


# ------------------------------------------------------------------------------------------------ screens
def render_home(c, m, ui_state, regs):
    eq = m["equity"]
    perf = (m["perf"].get("total") or {})
    total = eq.get("total")
    now = athens_now()
    c.text(8, 2, "Σύνολο χαρτοφυλακίου", DIM, BG, "s")
    c.text(6, 13, usd(total) if total is not None else "—", FG, BG, "xl")
    day = perf.get("day") or {}
    c.text(314, 2, now.strftime("%H:%M") + "  " + DAYS_GR[now.weekday()] + " " + now.strftime("%d/%m"), DIM, BG, "s", align="r")
    c.text(314, 17, "σήμερα", DIM, BG, "s", align="r")
    c.text(314, 29, "%s (%s)" % (sgn_usd(day.get("pnl", 0)), sgn_pct(day.get("pct", 0), 2)), pcol(day.get("pnl", 0)), BG, "mb", align="r")
    stale = m["updated_ts"] and time.time() - m["updated_ts"] > 600
    if not m["updated_ts"] or stale:
        c.text(160, 46, "⚠ δεν υπάρχουν φρέσκα δεδομένα από το bot", RED, BG, "s", align="c")
    # bottom-signal panels
    sig = (m["ui"].get("signals") or {})
    for i, coin in enumerate(("BTC", "ETH")):
        s = sig.get(coin) or {}
        x, y, w, h = 4 + i * 158, 48, 154, 92
        c.round_rect(x, y, w, h, CARD, 7)
        c.text(x + 8, y + 4, coin, FG, CARD, "l")
        c.text(x + w - 8, y + 6, usd(s.get("price"), 0), FG, CARD, "mb", align="r")
        t1 = s.get("tranche1")
        c.text(x + 8, y + 26, "Βαθμίδα 1: %s" % usd(t1, 0), DIM, CARD, "s")
        dist = s.get("dist_pct")
        c.text(x + 8, y + 40, "απόσταση: %s" % (sgn_pct(dist) if dist is not None else "—"), FG, CARD, "s")
        st = s.get("status", "off")
        pill(c, x + 8, y + 55, s.get("status_gr") or "ανενεργό", STATUS_COL.get(st, DIM))
        if s.get("paper") and st in ("ready", "buy"):
            c.text(x + w - 8, y + 56, "δοκιμή", YEL, CARD, "s", align="r")
        c.text(x + 8, y + 75, ("Mayer %.2f" % float(s["mayer"])) if s.get("mayer") else "Mayer —", DIM, CARD, "s")
        c.text(x + w - 8, y + 75, ("200W %.2f×" % float(s["wma_ratio"])) if s.get("wma_ratio") else "200W —", DIM, CARD, "s", align="r")
    # allocation strip: actual vs target
    money = {r["key"]: r for r in (m["ui"].get("money") or [])}
    tot = float(m["ui"].get("total") or 0) or 1.0
    y = 146
    c.text(6, y - 1, "Κατανομή %", DIM, BG, "s")
    closed = set(m["ui"].get("closed_sleeves") or [])  # CLOSE_GROWI_V1
    parts = [x for x in [("bot", "perp"), ("core", "spot_btc"), ("earn", "earn"), ("hlp", "hlp"), ("growi", "growi"), ("dip", "dip")]
             if x[0] not in closed and (x[0] != "growi" or "growi" in money)]
    x0, bw = 66, 248
    xx = x0
    for sk, mk in parts:
        r = money.get(mk) or {}
        v = float(r.get("usd") or 0) + (float((money.get("spot_usdc") or {}).get("usd") or 0) if sk == "core" else 0)
        ww = int(round(bw * max(0.0, v) / tot))
        if ww > 0:
            c.fill_rect(xx, y + 1, min(ww, x0 + bw - xx), 9, SLEEVE_COL[sk])
            xx += ww
    if xx < x0 + bw:
        c.fill_rect(xx, y + 1, x0 + bw - xx, 9, LINE)
    xx = x0
    for sk, mk in [x for x in parts if x[0] not in ("earn", "dip")]:
        tp = (money.get(mk) or {}).get("target_pct") or 0
        ww = int(round(bw * float(tp) / 100.0))
        c.fill_rect(xx, y + 12, ww, 3, SLEEVE_COL[sk])
        xx += ww
    leg = [x for x in [("Bot", "bot", "perp"), ("BTC", "core", "spot_btc"), ("HLP", "hlp", "hlp"), ("Extra", "growi", "growi")]
           if x[1] not in closed and (x[1] != "growi" or "growi" in money)]
    for j, (name, sk, mk) in enumerate(leg):
        r = money.get(mk) or {}
        lx = 4 + j * (79 if len(leg) > 3 else 105)
        if r.get("parked"):
            txt = "Bot παρκ. HLP"  # PERP_PARKED_V1: not a deviation to fix
        else:
            txt = "%s %.0f/%.0f" % (name, float(r.get("actual_pct") or 0), float(r.get("target_pct") or 0))
        c.fill_rect(lx, y + 23, 7, 7, SLEEVE_COL[sk])
        c.text(lx + 10, y + 19, txt, FG, BG, "s", maxw=68 if len(leg) > 3 else 92)
    # badge
    nt, ni = len(m["todo"]), len(m["info_new"])
    if nt:
        c.round_rect(4, 178, 312, 22, (80, 64, 10), 6, outline=YEL)
        c.text(160, 181, "⚠ %d %s — πάτα 3" % (nt, "οδηγία" if nt == 1 else "οδηγίες"), YEL, (80, 64, 10), "mb", align="c")
        regs.append((4, 178, 312, 22, ("instr",)))
    elif ni:
        c.round_rect(4, 178, 312, 22, CARD, 6)
        c.text(160, 182, "• %d %s — πάτα 3" % (ni, "ενημέρωση" if ni == 1 else "ενημερώσεις"), BLUE, CARD, "m", align="c")
        regs.append((4, 178, 312, 22, ("instr",)))
    else:
        risk = m["bot"]["risk"]
        ok = risk.startswith("OK") or not risk
        c.text(160, 182, ("✓ καμία εκκρεμότητα · bot: %s ›" % ("OK" if ok else "σε παύση ορίου")), GREEN if ok else ORANGE, BG, "m", align="c")
        regs.append((4, 178, 312, 22, ("botperp",)))
    bottom_bar(c, regs)


def render_stocks(c, view, regs):
    """Read-only extra KEY1 tab. Never emits instruction/trade actions."""
    data = view.get("data") or {}
    online = bool(view.get("online"))
    sample = bool(view.get("sample"))  # preview-only, never accepted over the wire
    c.text(8, 39, "KRAKEN · ΜΕΤΟΧΕΣ", CYAN, BG, "mb")
    c.text(312, 39, "SAMPLE / PAPER" if sample else ("PAPER" if data else "—"), YEL, BG, "s", align="r")
    if not online:
        c.text(160, 60, "εκτός σύνδεσης", ORANGE, BG, "m", align="c")
    elif view.get("stale"):
        c.text(160, 60, "Παλιό snapshot · >30 λεπτά", ORANGE, BG, "s", align="c")
    elif data.get("stale_or_proxy"):
        c.text(160, 60, "Αποτίμηση: παλιές / proxy τιμές", YEL, BG, "s", align="c")
    else:
        c.text(160, 60, "Μόνο εικονικές αγορές", DIM, BG, "s", align="c")
    fg = FG if online and not view.get("stale") else DIM
    c.round_rect(6, 79, 308, 56, CARD, 5)
    c.text(14, 83, "Εικονική αξία", DIM, CARD, "s")
    c.text(305, 95, usd(data.get("equity")), fg, CARD, "xl", align="r", maxw=280)
    c.text(8, 143, "Μετρητά", DIM, BG, "s")
    c.text(155, 143, usd(data.get("cash")), fg, BG, "mb", align="r")
    c.text(170, 143, "Εισφορές", DIM, BG, "s")
    c.text(312, 143, usd(data.get("contributed")), fg, BG, "mb", align="r")
    c.text(8, 161, "Θέσεις", DIM, BG, "s")
    c.text(155, 161, usd(data.get("holdings_value")), fg, BG, "mb", align="r")
    hs = [h for h in data.get("holdings", []) if float(h["qty"]) > 0]
    c.text(312, 161, "%d μετοχές / ETF" % len(hs) if data else "—", DIM, BG, "s", align="r")
    pnl = data.get("pnl")
    c.text(8, 180, "Κέρδος / ζημιά", DIM, BG, "s")
    c.text(312, 180, sgn_usd(pnl) + "  " + sgn_pct(data.get("return_pct")),
           pcol(pnl) if online and not view.get("stale") else DIM, BG, "mb", align="r", maxw=200)
    stamp = data.get("last_run_at")
    when = athens_now(dt.datetime.fromisoformat(stamp).timestamp()).strftime("%d/%m %H:%M") if stamp else "—"
    c.text(8, 201, "Τελευταίο run: " + when + " Αθήνα", DIM, BG, "s", maxw=305)
    if not online and data:
        c.text(8, 218, "CACHE · παλιές τιμές · πριν %d′" % (view.get("age_minutes") or 0), ORANGE, BG, "s")
    else:
        c.text(8, 218, "1: επόμενη καρτέλα · κράτημα: αρχική", DIM, BG, "s")


def render_perf(c, m, ui_state, regs):
    home_button(c, regs)
    tab = ui_state.get("tab", "money")
    for (tx, tw, lab, key) in ((64, 60, "Λεφτά", "money"), (127, 60, "Επιδ.", "perf"), (190, 60, "Bot perp", "bot"), (253, 65, "Μετοχές", "stocks")):
        btn(c, regs, tx, 2, tw, 32, lab, ("tab", key), col=(36, 52, 84) if tab == key else CARD, size="s",
            outline=YEL if tab == key else LINE)
    if tab == "stocks":
        render_stocks(c, ui_state.get("stocks") or {}, regs)
        return
    if tab == "bot":
        render_perp_hud(c, m, regs)
        return
    if tab == "money":
        rows = [r for r in (m["ui"].get("money") or [])
                if r.get("target_pct") is not None or r.get("parked") or abs(float(r.get("usd") or 0)) >= 0.005]
        step = 27 if len(rows) <= 6 else 24
        y = 40
        c.text(8, y, "Πού είναι τα λεφτά", YEL, BG, "s")
        c.text(226, y, "ποσό", DIM, BG, "s", align="r")
        c.text(314, y, "πραγμ./στόχος", DIM, BG, "s", align="r")
        y += 14
        for r in rows:
            col = SLEEVE_COL.get({"perp": "bot", "spot_btc": "core", "spot_usdc": "core"}.get(r["key"], r["key"]), DIM)
            c.fill_rect(4, y + 3, 4, 22, col)
            c.text(12, y, r.get("label", ""), FG, BG, "m", maxw=150)
            c.text(12, y + 14, r.get("note", ""), DIM, BG, "s", maxw=300)
            c.text(226, y, usd(r.get("usd")), FG, BG, "mb", align="r")
            tp = r.get("target_pct")
            ap = float(r.get("actual_pct") or 0)
            txt = ("%.1f / %.1f%%" % (ap, tp)) if tp is not None else ("%.1f%%" % ap)
            if r.get("parked"):
                txt = "παρκ. HLP"  # PERP_PARKED_V1
            off = (tp is not None) and abs(ap - tp) > 5
            c.text(314, y, txt, ORANGE if off else FG, BG, "m", align="r")
            y += step
        pr = m["ui"].get("perp") or {}
        c.fill_rect(4, y + 1, 312, 1, LINE)
        c.text(8, y + 4, "Σύνολο %s · ελεύθερο perp %s" % (usd(m["ui"].get("total")), usd(pr.get("free"))), FG, BG, "mb", maxw=306)
    else:
        perf = m["perf"]
        cols = [("day", "ημέρα"), ("month", "μήνας"), ("year", "έτος"), ("all", "συνολικά")]
        xs = [128, 190, 252, 314]
        y = 40
        for (k, lab), x in zip(cols, xs):
            c.text(x, y, lab, DIM, BG, "s", align="r")
        y += 14
        rows = [("bot", "Bot (perp)"), ("core", "BTC πυρήνας"), ("earn", "Earn USDC"), ("hlp", "HLP"), ("growi", "Extra vault"),
                ("dip_BTC", "Dip BTC"), ("dip_ETH", "Dip ETH"), ("total", "Σύνολο")]

        def _empty(k):
            p = perf.get(k) or {}
            return k not in ("bot", "core", "hlp", "growi", "total") and abs(float(p.get("value") or 0)) < 0.005 and \
                all(abs(float((p.get(b) or {}).get("pnl") or 0)) < 0.005 for b in ("day", "month", "year", "all"))
        closed_k = set((m.get("ui") or {}).get("closed_sleeves") or [])
        rows = [r for r in rows if not _empty(r[0]) and r[0] not in closed_k]
        rstep = 26 if len(rows) <= 7 else 23
        for k, lab in rows:
            p = perf.get(k) or {}
            if k == "total":
                c.fill_rect(4, y - 1, 312, 1, LINE)
            c.text(6, y + 1, lab, FG, BG, "mb" if k == "total" else "m", maxw=72)
            c.text(6, y + 14, usd(p.get("value"), 0) if p else "—", DIM, BG, "s")
            for (pk, _), x in zip(cols, xs):
                q = p.get(pk) or {}
                c.text(x, y + 1, sgn_pct(q.get("pct", 0)), pcol(q.get("pnl", 0)), BG, "s", align="r")
                c.text(x, y + 13, sgn_usd(q.get("pnl", 0)), DIM, BG, "s", align="r")
            y += rstep


def _fmt_p(v):
    v = float(v or 0)
    if v >= 1000:
        return "%.0f" % v
    if v >= 10:
        return ("%.1f" % v).rstrip("0").rstrip(".")
    if v >= 1:
        return ("%.2f" % v).rstrip("0").rstrip(".")
    return ("%.4f" % v).rstrip("0").rstrip(".")


STRAT_GR = {"i3_breakout_1d": "I3", "smart_vault_dip": "1h"}


def render_perp_hud(c, m, regs):
    """The old perp-bot HUD (mode 1 of the previous tft_hud.py), in Greek, inside screen 1 → tab 'Bot perp':
    status + bot equity, open positions with entry>mid / SL / TP / uPnL + SL→TP progress bar, a scanner row per
    coin without a position (now: I3 distance to the 20-day high), D/M/Y/all performance boxes + sparkline,
    live prices."""
    h = m.get("perp_hud") or {}
    pos = h.get("positions") or {}
    coins = h.get("coins") or {}
    i3 = h.get("i3") or {}
    eq = h.get("equity")
    # 1. status header (38..56)
    c.fill_rect(0, 37, W, 19, (18, 26, 44))
    c.fill_rect(0, 56, W, 1, (45, 70, 110))
    risk = h.get("risk") or ""
    if h.get("paused"):
        st_txt, st_col = "ΠΑΥΣΗ", ORANGE
    elif h.get("kill"):
        st_txt, st_col = "KILL -15%", RED
    elif h.get("daily_kill") or (risk and not risk.startswith("OK")):
        st_txt, st_col = "ΟΡΙΟ ΗΜΕΡΑΣ", ORANGE
    else:
        st_txt, st_col = "LIVE 24/7", GREEN
    c.circle(10, 46, 5, st_col)
    c.text(20, 39, "Bot " + (usd(eq) if eq is not None else "—"), FG, (18, 26, 44), "mb")
    c.text(128, 41, st_txt, st_col, (18, 26, 44), "s")
    try:
        temp = int(open("/sys/class/thermal/thermal_zone0/temp").read().strip()) / 1000.0
        ts = "%.0f°C · " % temp
    except Exception:
        ts = ""
    c.text(316, 41, ts + athens_now().strftime("%H:%M"), DIM, (18, 26, 44), "s", align="r")
    # 2. positions + scanner (58..131)
    c.text(5, 58, "ΑΝΟΙΧΤΕΣ ΘΕΣΕΙΣ (%d) · νέες είσοδοι: I3 breakout 20 ημερών" % len(pos), (110, 165, 255), BG, "xs", maxw=310)
    y = 71
    rows = 0
    for coin, p in list(pos.items())[:4]:
        side = p.get("side", "LONG")
        sz = float(p.get("size") or 0)
        entry = float(p.get("entry_px") or 0)
        sl = float(p.get("stop_px") or 0)
        tp = float(p.get("tp_px") or 0)
        mid = float((coins.get(coin) or {}).get("mid_px") or (i3.get(coin) or {}).get("price") or entry)
        upnl = (mid - entry) * sz if side == "LONG" else (entry - mid) * sz
        upct = ((mid / entry - 1) * 100.0 * (1 if side == "LONG" else -1)) if entry > 0 else 0.0
        bg = (16, 32, 28) if upnl >= 0 else (36, 18, 24)
        c.rect(4, y, W - 8, 15, (40, 120, 80) if upnl >= 0 else (130, 50, 60))
        c.fill_rect(5, y + 1, W - 10, 13, bg)
        pc_ = GREEN if upnl >= 0 else RED
        c.text(7, y + 1, "%s %s" % ("L" if side == "LONG" else "S", coin[:4]), GREEN if side == "LONG" else RED, bg, "xsb")
        tag = STRAT_GR.get(p.get("strategy"), "")
        if tag:
            c.text(47, y + 1, tag, YEL if tag == "1h" else CYAN, bg, "xs")
        c.text(62, y + 1, "%s›%s" % (_fmt_p(entry), _fmt_p(mid)), FG, bg, "xs", maxw=63)
        c.text(128, y + 1, "SL " + _fmt_p(sl), (255, 165, 130), bg, "xs", maxw=50)
        c.text(178, y + 1, "TP " + (_fmt_p(tp) if tp > 0 else "TRL"), (140, 225, 175), bg, "xs", maxw=52)
        c.text(274, y + 1, sgn_usd(upnl), pc_, bg, "xs", align="r")
        c.text(314, y + 1, sgn_pct(upct), pc_, bg, "xs", align="r")
        eff_tp = tp if tp > 0 else (entry * 1.03 if side == "LONG" else entry * 0.97)
        prog = 0.5
        if abs(eff_tp - sl) > 1e-9:
            prog = (mid - sl) / (eff_tp - sl) if side == "LONG" else (sl - mid) / (sl - eff_tp)
        prog = max(0.03, min(0.98, prog))
        c.fill_rect(6, y + 13, int((W - 12) * prog), 2, pc_)
        y += 17
        rows += 1
    for coin in ("BTC", "HYPE", "ETH", "SOL"):
        if rows >= 4:
            break
        if coin in pos:
            continue
        s = i3.get(coin) or coins.get(coin) or {}
        mid = float(s.get("mid_px") or s.get("price") or 0)
        hi = float(s.get("dc_high") or 0)
        dist = s.get("dist_to_20d_high_pct")
        if dist is None and hi > 0 and mid > 0:
            dist = (mid / hi - 1) * 100.0
        rsi = float(s.get("rsi") or 0)
        c.fill_rect(4, y, W - 8, 15, (14, 20, 32))
        if int(s.get("signal") or 0) == 1:
            stt, scol = "BREAKOUT", GREEN
        elif dist is not None and dist > -2.0:
            stt, scol = "ΚΟΝΤΑ", YEL
        elif not s:
            stt, scol = "—", DIM
        else:
            stt, scol = "ΑΝΑΜΟΝΗ", (155, 170, 195)
        c.text(7, y + 1, "%-4s $%s" % (coin, _fmt_p(mid)), (225, 235, 250), (14, 20, 32), "xs", maxw=86)
        c.text(96, y + 1, "υψ.20ημ %s (%s)" % (_fmt_p(hi), sgn_pct(dist) if dist is not None else "—"), DIM, (14, 20, 32), "xs", maxw=128)
        c.text(226, y + 1, "RSI %.0f" % rsi, (215, 215, 140), (14, 20, 32), "xs")
        c.text(314, y + 1, "[%s]" % stt, scol, (14, 20, 32), "xs", align="r")
        y += 17
        rows += 1
    # 3. performance boxes (deposit-aware bot sleeve from the plan) + sparkline
    perf = (m.get("perf") or {}).get("bot") or {}
    c.fill_rect(0, 140, W, 1, (45, 70, 110))
    c.text(5, 142, "ΑΠΟΔΟΣΗ BOT (καθαρή, χωρίς καταθέσεις/μεταφορές)", (255, 210, 90), BG, "xs", maxw=310)
    cw = (W - 10) // 4
    for i, (k, lab) in enumerate((("day", "ΗΜΕΡΑ"), ("month", "ΜΗΝΑΣ"), ("year", "ΕΤΟΣ"), ("all", "ΣΥΝΟΛΟ"))):
        q = perf.get(k) or {}
        pnl, pct = q.get("pnl"), q.get("pct")
        if k == "day" and pnl is None and h.get("day_start") and eq is not None:
            pnl = float(eq) - float(h["day_start"])
            pct = pnl / float(h["day_start"]) * 100.0 if float(h["day_start"]) else 0.0
        x1 = 5 + i * cw
        c.round_rect(x1, 155, cw - 3, 40, (16, 22, 36), 4, outline=(40, 56, 84))
        cv = pcol(pnl or 0)
        c.text(x1 + (cw - 3) // 2, 156, lab, (170, 185, 210), (16, 22, 36), "xs", align="c")
        c.text(x1 + (cw - 3) // 2, 166, sgn_usd(pnl or 0), cv, (16, 22, 36), "mb", align="c", maxw=cw - 6)
        c.text(x1 + (cw - 3) // 2, 182, sgn_pct(pct or 0), cv, (16, 22, 36), "xs", align="c")
    sp = [v for v in (h.get("spark") or []) if v > 0]
    if eq is not None:
        sp = sp + [float(eq)]
    if len(sp) >= 2:
        lo, hi_ = min(sp), max(sp)
        rng = max(hi_ - lo, 0.5)
        pts = [(8 + int(i / float(len(sp) - 1) * (W - 16)), 207 - int((v - lo) / rng * 9)) for i, v in enumerate(sp)]
        for a, b in zip(pts, pts[1:]):
            c.line(a[0], a[1], b[0], b[1], (80, 180, 255), 2)
    else:
        c.text(160, 197, "ιστορικό: θα γεμίσει με τα ημερήσια στιγμιότυπα", DIM, BG, "xs", align="c")
    # 4. live prices (210..240)
    c.fill_rect(0, 210, W, 30, (15, 22, 38))
    c.fill_rect(0, 210, W, 1, (45, 70, 110))
    def px(cn):
        return float((coins.get(cn) or {}).get("mid_px") or (i3.get(cn) or {}).get("price") or 0)
    c.text(5, 213, "BTC %s  ETH %s  SOL %s  HYPE %s" % (_fmt_p(px("BTC")), _fmt_p(px("ETH")), _fmt_p(px("SOL")), _fmt_p(px("HYPE"))),
           (220, 235, 255), (15, 22, 38), "s", maxw=310)
    risk_short = "όρια OK (-5% ημέρα / -15% kill στο bot)" if st_txt == "LIVE 24/7" else ("bot: " + st_txt)
    c.text(5, 227, risk_short, GREEN if st_txt == "LIVE 24/7" else ORANGE, (15, 22, 38), "xs", maxw=230)
    c.text(316, 227, "KEY1: επόμενο", DIM, (15, 22, 38), "xs", align="r")


def render_wx(c, m, ui_state, regs, wx_cfg, wxd):
    home_button(c, regs)
    c.text(72, 8, wx_cfg.get("name") or "Weather", FG, BG, "l")
    cur = (wxd or {}).get("current") or {}
    daily = (wxd or {}).get("daily") or {}
    if not cur:
        c.text(160, 110, "Καιρός: δεν υπάρχουν δεδομένα ακόμη", DIM, BG, "m", align="c")
        return
    code = int(cur.get("weather_code") or 0)
    wx_icon(c, wmo_kind(code), 44, 74, 22, BG)
    c.text(84, 44, "%.0f°C" % float(cur.get("temperature_2m") or 0), FG, BG, "xl")
    c.text(84, 78, WMO_GR.get(code, "—"), FG, BG, "m")
    c.text(8, 102, "αίσθηση %.0f° · άνεμος %.0f km/h · υγρασία %.0f%%" % (
        float(cur.get("apparent_temperature") or 0), float(cur.get("wind_speed_10m") or 0),
        float(cur.get("relative_humidity_2m") or 0)), DIM, BG, "s", maxw=306)
    names = ["Σήμερα", "Αύριο"]
    for i in range(2):
        x, y, w, h = 4 + i * 158, 122, 154, 96
        c.round_rect(x, y, w, h, CARD, 7)
        try:
            dcode = int(daily["weather_code"][i])
            hi, lo = daily["temperature_2m_max"][i], daily["temperature_2m_min"][i]
            pp = (daily.get("precipitation_probability_max") or [None, None])[i]
            day = daily["time"][i]
        except Exception:
            continue
        c.text(x + 8, y + 4, names[i], FG, CARD, "mb")
        try:
            dd = dt.date(int(day[:4]), int(day[5:7]), int(day[8:10]))
            c.text(x + w - 8, y + 6, "%s %02d/%02d" % (DAYS_GR[dd.weekday()], dd.day, dd.month), DIM, CARD, "s", align="r")
        except Exception:
            pass
        wx_icon(c, wmo_kind(dcode), x + 26, y + 46, 14, CARD)
        c.text(x + 52, y + 28, "%.0f° / %.0f°" % (float(hi), float(lo)), FG, CARD, "l")
        c.text(x + 52, y + 50, WMO_GR.get(dcode, "—"), FG, CARD, "s", maxw=w - 56)
        c.text(x + 8, y + 74, "βροχή: %s" % (("%d%%" % int(pp)) if pp is not None else "—"), BLUE, CARD, "s")
    ts = (wxd or {}).get("ts")
    if ts:
        c.text(314, 224, "ενημέρωση %s" % athens_now(ts).strftime("%H:%M"), DIM, BG, "s", align="r")


TYPE_GR = {"SETUP": "Ρύθμιση", "DEPOSIT": "Κατάθεση", "REBALANCE": "Εξισορρόπηση", "DIP_ARM": "Dip", "DIP_DISARM": "Dip",
           "MONTHLY": "Υπενθύμιση", "QUARTERLY": "Έλεγχος", "GROWI_EXIT": "Extra", "HLP_REVIEW": "HLP", "WARNING": "Προσοχή",
           "PLAN_FILL": "Εκτέλεση", "CORE_SWITCH": "BTC", "DIP_GOLIVE": "Dip", "DEPOSIT_INFO": "Κατάθεση"}


def visible_items(m):
    items = m["items"]
    new = [i for i in items if i.get("status") == "new"]
    new.sort(key=lambda i: (0 if i.get("kind") == "todo" else 1, -float(i.get("created_ts") or 0)))
    old = [i for i in items if i.get("status") != "new"][:8]
    return new + old


def render_instr(c, m, ui_state, regs):
    home_button(c, regs)
    sel = ui_state.get("sel")
    items = visible_items(m)
    it = next((i for i in items if i["id"] == sel), None) if sel else None
    if it is None:
        nt = len(m["todo"])
        c.text(72, 4, "Οδηγίες", FG, BG, "l")
        c.text(72, 22, "%d για σένα · %d ενημερώσεις" % (nt, len(m["info_new"])), DIM, BG, "s")
        if not items:
            c.text(160, 110, "Δεν υπάρχουν οδηγίες.", DIM, BG, "m", align="c")
            return
        per = 4
        top = max(0, min(int(ui_state.get("scroll", 0)), max(0, len(items) - per)))
        ui_state["scroll"] = top
        y = 40
        for i in items[top:top + per]:
            new = i.get("status") == "new"
            todo = i.get("kind") == "todo"
            col = CARD if new else BG
            c.round_rect(4, y, 276, 46, col, 6, outline=LINE)
            dot = YEL if (new and todo) else (BLUE if new else DIM)
            c.circle(14, y + 12, 4, dot)
            tag = TYPE_GR.get(i.get("type"), "")
            st = {"done": "✓ έγινε", "dismissed": "απορρίφθηκε"}.get(i.get("status"), "")
            when = ""
            try:
                when = athens_now(float(i.get("created_ts"))).strftime("%d/%m %H:%M")
            except Exception:
                pass
            c.text(24, y + 4, tag, dot, col, "s")
            c.text(274, y + 4, (st + " · " if st else "") + when, DIM, col, "s", align="r")
            lines = c.wrap(i.get("title", ""), "s", 262)
            c.text(10, y + 18, lines[0] if lines else "", FG if new else DIM, col, "s", maxw=264)
            if len(lines) > 1:
                c.text(10, y + 31, " ".join(lines[1:]), FG if new else DIM, col, "s", maxw=264)
            regs.append((4, y, 276, 46, ("open", i["id"])))
            y += 50
        btn(c, regs, 284, 40, 32, 78, "▲", ("scroll", -1))
        btn(c, regs, 284, 122, 32, 78, "▼", ("scroll", 1))
        c.text(300, 204, "%d/%d" % (min(len(items), top + per), len(items)), DIM, BG, "s", align="c")
        return
    # detail view
    btn(c, regs, 66, 2, 58, 32, "‹ Λίστα", ("back",), size="s")
    tl = c.wrap(it.get("title", ""), "mb", 186)
    c.text(130, 2, tl[0] if tl else "", FG, BG, "mb", maxw=188)
    if len(tl) > 1:
        c.text(130, 18, " ".join(tl[1:]), FG, BG, "s", maxw=188)
    lines = []
    for s in it.get("steps") or []:
        lines += c.wrap(s, "s", 270)
    per = 11
    top = max(0, min(int(ui_state.get("dscroll", 0)), max(0, len(lines) - per)))
    ui_state["dscroll"] = top
    y = 38
    for ln in lines[top:top + per]:
        c.text(6, y, ln, FG, BG, "s")
        y += 14
    btn(c, regs, 284, 38, 32, 76, "▲", ("dscroll", -1))
    btn(c, regs, 284, 118, 32, 76, "▼", ("dscroll", 1))
    if it.get("status") == "new":
        conf = ui_state.get("confirm") or {}
        live = conf.get("id") == it["id"] and time.time() - float(conf.get("ts", 0)) < 6
        if it.get("kind") == "todo":
            lab1 = "Σίγουρα; ξανά" if (live and conf.get("action") == "done") else "✓ Έγινε"
            btn(c, regs, 4, 202, 150, 35, lab1, ("act", it["id"], "done"), col=(28, 90, 52))
            lab2 = "Σίγουρα; ξανά" if (live and conf.get("action") == "dismiss") else "✗ Απόρριψη"
            btn(c, regs, 162, 202, 154, 35, lab2, ("act", it["id"], "dismiss"), col=(96, 36, 36))
        else:
            lab = "Σίγουρα; ξανά" if (live and conf.get("action") == "done") else "✓ Το είδα"
            btn(c, regs, 4, 202, 312, 35, lab, ("act", it["id"], "done"), col=(28, 70, 100))
    else:
        c.text(160, 212, {"done": "✓ Ολοκληρώθηκε", "dismissed": "Απορρίφθηκε"}.get(it.get("status"), ""), DIM, BG, "m", align="c")


def render(screen, m, ui_state, wx_cfg=None, wxd=None):
    c = tft_gfx.Canvas(W, H, BG)
    regs = []
    if screen == "off":
        c = tft_gfx.Canvas(W, H, (0, 0, 0))
        regs.append((0, 0, W, H, ("home",)))
    elif screen == "perf":
        render_perf(c, m, ui_state, regs)
    elif screen == "wx":
        render_wx(c, m, ui_state, regs, wx_cfg or {}, wxd)
    elif screen == "instr":
        render_instr(c, m, ui_state, regs)
    elif screen == "cal":
        render_cal(c, ui_state.get("cal") or {})
    else:
        render_home(c, m, ui_state, regs)
    return c, regs


# ------------------------------------------------------------------------------------------------ app state
class App(object):
    def __init__(self, base=BASE_DIR, now_fn=time.time):
        self.base = Path(base)
        self.now = now_fn
        self.screen = "home"
        self.ui = {"tab": "money", "scroll": 0, "sel": None, "dscroll": 0, "confirm": None}
        self.last_input = self.now()

    def go(self, screen):
        if screen != self.screen:
            self.screen = screen
            self.ui.update(sel=None, dscroll=0, confirm=None)
            if screen != "cal":
                self.ui.pop("cal", None)
            if screen == "instr":
                self.ui["scroll"] = 0
            if screen == "perf":
                self.ui["tab"] = "money"

    def key(self, n):
        """KEYS_V2 - physical KEY1..3, one action per press, never 'press again = home':
        KEY1 = screen 1 (enters at Λεφτά, then each press = next tab, cycling); KEY2 = Καιρός; KEY3 = Οδηγίες."""
        self.last_input = self.now()
        if self.screen == "cal":
            self.cal_cancel("Ακυρώθηκε")
            return
        if self.screen == "off":
            self.go("home")
            return
        if n == 1:
            if self.screen == "perf":
                self.ui["tab"] = {"money": "perf", "perf": "bot", "bot": "stocks", "stocks": "money"}.get(self.ui.get("tab"), "money")
            else:
                self.go("perf")
        elif n == 2:
            self.go("wx")
        elif n == 3:
            self.go("instr")

    def key_hold(self, n):
        """any key held >= 0.8 s -> Αρχική (ignored while calibrating: the press already cancelled)"""
        self.last_input = self.now()
        if self.screen == "cal":
            return
        self.go("home")

    # TOUCH_CAL_V1 ----------------------------------------------------------------------------------------
    @property
    def cal_active(self):
        """True while the crosshairs are shown (raw touch wanted)"""
        return self.screen == "cal" and not (self.ui.get("cal") or {}).get("msg")

    def cal_start(self):
        self.go("cal")
        self.ui["cal"] = {"step": 0, "raws": [], "t": self.now()}
        self.last_input = self.now()

    def cal_cancel(self, msg):
        cal = self.ui.get("cal") or {}
        if cal.get("msg"):
            self.go("home")
            return
        self.ui["cal"] = {"msg": msg, "kind": "err", "until": self.now() + 1.5}

    def cal_point(self, rx, ry, rotate=0, on_done=None):
        """one raw press median for the current crosshair. on_done(cfg, err) saves; returns cfg when finished."""
        cal = self.ui.get("cal") or {}
        if self.screen != "cal" or cal.get("msg"):
            return None
        self.last_input = self.now()
        raws = list(cal.get("raws") or []) + [[int(rx), int(ry)]]
        cal = {"step": len(raws), "raws": raws, "t": self.now()}
        self.ui["cal"] = cal
        if len(raws) < 4:
            return None
        tg = cal_targets()
        if rotate == 180:  # TouchReader.map works in panel coordinates; logical = panel rotated 180
            tg = [(W - 1 - x, H - 1 - y) for (x, y) in tg]
        try:
            cfg, err = compute_calibration(raws, tg)
        except ValueError as e:
            self.ui["cal"] = {"step": 0, "raws": [], "t": self.now(), "retry": str(e)}
            return None
        try:
            if on_done:
                on_done(cfg, err)
        except Exception as e:
            self.ui["cal"] = {"msg": "Σφάλμα", "kind": "err", "sub": "δεν σώθηκε: %s" % e,
                              "until": self.now() + 3}
            return None
        self.ui["cal"] = {"msg": "Έτοιμο", "kind": "ok", "sub": "ακρίβεια ±%.0f px · σώθηκε" % err,
                          "until": self.now() + CAL_DONE_S}
        return cfg

    def cal_tick(self):
        """timeouts: crosshair 30 s without a touch -> cancel; message shown -> home after its time"""
        if self.screen != "cal":
            return False
        cal = self.ui.get("cal") or {}
        if cal.get("msg"):
            if self.now() >= float(cal.get("until", 0)):
                self.go("home")
                return True
        elif self.now() - float(cal.get("t", 0)) > CAL_TIMEOUT_S:
            self.cal_cancel("Λήξη χρόνου")
            return True
        return False

    def tap(self, x, y, regs):
        self.last_input = self.now()
        for (rx, ry, rw, rh, act) in reversed(regs):
            if rx <= x < rx + rw and ry <= y < ry + rh:
                return self.action(act)
        return None

    def action(self, act):
        k = act[0]
        if k in ("home", "perf", "wx", "instr"):
            self.go(k)
        elif k == "botperp":
            self.go("perf")
            self.ui["tab"] = "bot"
        elif k == "tab":
            self.ui["tab"] = act[1]
        elif k == "scroll":
            self.ui["scroll"] = max(0, int(self.ui.get("scroll", 0)) + act[1] * 3)
        elif k == "dscroll":
            self.ui["dscroll"] = max(0, int(self.ui.get("dscroll", 0)) + act[1] * 8)
        elif k == "open":
            self.ui.update(sel=act[1], dscroll=0, confirm=None)
        elif k == "back":
            self.ui.update(sel=None, confirm=None)
        elif k == "act":
            iid, what = act[1], act[2]
            conf = self.ui.get("confirm") or {}
            if conf.get("id") == iid and conf.get("action") == what and self.now() - float(conf.get("ts", 0)) < 6:
                self.ui["confirm"] = None
                if plan_mod is not None:
                    plan_mod.append_user_action(self.base, iid, what, "tft")
                else:
                    with open(self.base / "plan_actions.jsonl", "a", encoding="utf-8") as f:
                        f.write(json.dumps({"ts": time.time(), "id": iid, "action": what, "src": "tft"}) + "\n")
                self.ui["sel"] = None
                return ("acted", iid, what)
            self.ui["confirm"] = {"id": iid, "action": what, "ts": self.now()}
        return act

    def idle_check(self, idle_s, sleep_s=0):
        """idle_s without input -> Αρχική; SLEEP_V1: sleep_s (> 0) without input -> screen off (returns "sleep")"""
        idle = self.now() - self.last_input
        if sleep_s and float(sleep_s) > 0 and self.screen not in ("off", "cal") and idle > float(sleep_s):
            self.go("off")
            return "sleep"
        if self.screen not in ("home", "off") and idle > idle_s:
            self.go("home")
            return True
        return False


# ------------------------------------------------------------------------------------------------ hardware
def init_gpio_buttons():
    pins_csv = ",".join(str(p) for p in ALL_BTN_PINS)
    try:
        subprocess.run(["pinctrl", "set", pins_csv, "ip", "pu"], capture_output=True, timeout=3)
        return "pinctrl"
    except Exception:
        pass
    try:
        for p in ALL_BTN_PINS:
            subprocess.run(["raspi-gpio", "set", str(p), "ip", "pu"], capture_output=True, timeout=2)
        return "raspi-gpio"
    except Exception:
        return "none"


def read_gpio_buttons(tool):
    if tool not in ("pinctrl", "raspi-gpio"):
        return 0
    pins_csv = ",".join(str(p) for p in ALL_BTN_PINS)
    try:
        out = subprocess.check_output([tool, "get", pins_csv], timeout=1.5).decode("utf-8", "ignore")
    except Exception:
        return 0
    low = set()
    for line in out.splitlines():
        if tool == "pinctrl" and "| lo" in line:
            n = line.split(":")[0].strip()
            if n.isdigit():
                low.add(int(n))
        elif tool == "raspi-gpio" and "level=0" in line:
            for part in line.replace(":", " ").split():
                if part.isdigit():
                    low.add(int(part))
                    break
    for n, pins in ((1, BTN1_PINS), (2, BTN2_PINS), (3, BTN3_PINS)):
        if any(p in low for p in pins):
            return n
    return 0


def open_touch_devices():
    fds = []
    for ev in sorted(glob.glob("/dev/input/event*")):
        try:
            name_path = "/sys/class/input/%s/device/name" % os.path.basename(ev)
            name = open(name_path).read().strip().lower() if os.path.exists(name_path) else ""
            if any(k in name for k in ("ads7846", "touch", "xpt", "ili", "gpio")) and "key" not in name:
                fds.append(os.open(ev, os.O_RDONLY | os.O_NONBLOCK))
        except Exception:
            pass
    return fds


EV_FMT = "llHHi"  # struct input_event (native long): 16 bytes on 32-bit ARM, 24 on 64-bit
EV_SIZE = struct.calcsize(EV_FMT)


def _median(vals):
    v = sorted(vals)
    n = len(v)
    return v[n // 2] if n % 2 else (v[n // 2 - 1] + v[n // 2]) / 2.0


class TouchReader(object):
    """ADS7846/XPT2046 via evdev. TOUCH_CAL_V1: a tap is the per-axis median of the first TAP_SAMPLES samples of a
    press (the very first ADC sample of a press is often off); in raw_mode (calibration) a press returns the raw
    median of all its samples on release (first 2 dropped as settling)."""
    TAP_SAMPLES = 3

    def __init__(self, fds, cal):
        self.fds = fds
        self.cal = dict(cal)
        self.x = self.y = None
        self.down = False
        self.samples = []
        self.emitted = False
        self.raw_mode = False
        self.last_raw = None

    def set_cal(self, cal):
        self.cal = dict(cal)  # one reference swap: safe vs. the input thread

    def map(self, rx, ry):
        c = self.cal
        if c.get("swap_xy"):
            rx, ry = ry, rx
        fx = (rx - c["x_min"]) / float(max(1, c["x_max"] - c["x_min"]))
        fy = (ry - c["y_min"]) / float(max(1, c["y_max"] - c["y_min"]))
        if c.get("invert_x"):
            fx = 1 - fx
        if c.get("invert_y"):
            fy = 1 - fy
        return int(max(0, min(W - 1, fx * W))), int(max(0, min(H - 1, fy * H)))

    def _raw_median(self, smp):
        return int(round(_median([a for a, _b in smp]))), int(round(_median([b for _a, b in smp])))

    def feed(self, typ, code, val):
        """one evdev event; returns a mapped (x, y) tap, or in raw_mode a raw (rx, ry) median, or None"""
        if typ == 3 and code in (0, 53):
            self.x = val
        elif typ == 3 and code in (1, 54):
            self.y = val
        elif typ == 1 and code == 330:
            if val and not self.down:
                self.down, self.samples, self.emitted = True, [], False
            elif not val and self.down:
                self.down = False
                smp, self.samples = self.samples, []
                if self.emitted or not smp:
                    return None
                self.emitted = True
                if self.raw_mode:
                    if len(smp) < 3:
                        return None  # too short to trust for calibration
                    raw = self._raw_median(smp[2:] if len(smp) >= 6 else smp)
                    self.last_raw = raw
                    return raw
                raw = self._raw_median(smp)
                self.last_raw = raw
                return self.map(*raw)  # very short tap: fewer samples than TAP_SAMPLES
        elif typ == 0 and code == 0 and self.down and self.x is not None and self.y is not None:
            if len(self.samples) < 400:
                self.samples.append((self.x, self.y))
            if not self.raw_mode and not self.emitted and len(self.samples) >= self.TAP_SAMPLES:
                self.emitted = True
                raw = self._raw_median(self.samples[:self.TAP_SAMPLES])
                self.last_raw = raw
                return self.map(*raw)
        return None

    def read(self, timeout):
        """Blocks up to `timeout` s in select(); returns a new tap (see feed()), or None."""
        if not self.fds:
            time.sleep(timeout)
            return None
        r, _, _ = select.select(self.fds, [], [], timeout)
        tap = None
        for fd in r:
            while True:
                try:
                    buf = os.read(fd, EV_SIZE * 32)
                except Exception:
                    break
                if not buf:
                    break
                for off in range(0, len(buf) - EV_SIZE + 1, EV_SIZE):
                    _s, _u, typ, code, val = struct.unpack(EV_FMT, buf[off:off + EV_SIZE])
                    t = self.feed(typ, code, val)
                    if t is not None:
                        tap = t
                if len(buf) < EV_SIZE * 32:
                    break
        return tap


# ------------------------------------------------------------------------------------------------ touch calibration
CAL_INSET = 24
CAL_TIMEOUT_S = 30.0
CAL_HOLD_S = 3.0  # KEY3 held this long -> calibration
CAL_DONE_S = 2.0


def cal_targets(w=W, h=H, inset=CAL_INSET):
    """logical screen points of the 4 crosshairs: TL, TR, BR, BL"""
    return [(inset, inset), (w - 1 - inset, inset), (w - 1 - inset, h - 1 - inset), (inset, h - 1 - inset)]


def _fit(xs, ys):
    """least squares ys = k*xs + c"""
    n = float(len(xs))
    mx, my = sum(xs) / n, sum(ys) / n
    sxx = sum((x - mx) ** 2 for x in xs)
    k = sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / sxx if sxx else 0.0
    return k, my - k * mx


def compute_calibration(raws, targets, w=W, h=H, min_span=600, max_err=30):
    """raws: raw (a, b) ADC medians; targets: the panel (x, y) points they were taken at (>= 3 non-collinear).
    Returns (touch cfg dict for TouchReader.map, max fit error px); raises ValueError(greek reason)."""
    if len(raws) != len(targets) or len(raws) < 3:
        raise ValueError("λίγα σημεία")
    a = [float(r[0]) for r in raws]
    b = [float(r[1]) for r in raws]
    tx = [float(t[0]) for t in targets]
    ty = [float(t[1]) for t in targets]
    sx, sy = max(tx) - min(tx), max(ty) - min(ty)
    ka_x, _ = _fit(tx, a)
    ka_y, _ = _fit(ty, a)
    kb_x, _ = _fit(tx, b)
    kb_y, _ = _fit(ty, b)
    swap = abs(kb_x * sx) + abs(ka_y * sy) > abs(ka_x * sx) + abs(kb_y * sy)
    u, v = (b, a) if swap else (a, b)
    kx, cx = _fit(tx, u)
    ky, cy = _fit(ty, v)
    if abs(kx * sx) < min_span or abs(ky * sy) < min_span:
        raise ValueError("πολύ μικρή διαφορά μεταξύ σημείων")
    err = 0.0
    for ui, vi, xi, yi in zip(u, v, tx, ty):
        err = max(err, abs((ui - cx) / kx - xi), abs((vi - cy) / ky - yi))
    if err > max_err:
        raise ValueError("ασυνεπή σημεία (%.0f px)" % err)
    out = {"swap_xy": bool(swap)}
    for ax, k, c0, size in (("x", kx, cx, w), ("y", ky, cy, h)):
        r0, r1 = c0, k * size + c0  # raw value at panel coordinate 0 and at the far edge
        out[ax + "_min"], out[ax + "_max"] = int(round(min(r0, r1))), int(round(max(r0, r1)))
        out["invert_" + ax] = bool(r0 > r1)
    return out, err


def save_touch_cal(cal, path=None):
    """write ONLY tft.touch in config.json (atomic replace, same owner/mode, same formatting)"""
    path = Path(path or CONFIG_PATH)
    txt = path.read_text(encoding="utf-8")
    c = json.loads(txt)
    tft = c.setdefault("tft", {})
    t = dict(tft.get("touch") or {})
    t.update({k: cal[k] for k in ("x_min", "x_max", "y_min", "y_max", "swap_xy", "invert_x", "invert_y")})
    t["calibrated_at"] = dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    tft["touch"] = t
    st = path.stat()
    tmp = path.with_name(path.name + ".tmp_touchcal")
    tmp.write_text(json.dumps(c, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    try:
        os.chown(str(tmp), st.st_uid, st.st_gid)
    except Exception:
        pass
    os.chmod(str(tmp), st.st_mode & 0o7777)
    os.replace(str(tmp), str(path))
    return t


def render_cal(c, cal):
    c.fill_rect(0, 0, W, H, (0, 0, 0))
    tg = cal_targets()
    step = int(cal.get("step", 0))
    msg = cal.get("msg")
    if msg:
        col = {"ok": GREEN, "err": RED}.get(cal.get("kind"), YEL)
        c.text(W // 2, 86, msg, col, (0, 0, 0), "xl", align="c")
        if cal.get("sub"):
            c.text(W // 2, 136, cal["sub"], DIM, (0, 0, 0), "s", align="c", maxw=W - 20)
        return
    for i, (x, y) in enumerate(tg):
        if i < step:
            c.circle(x, y, 4, GREEN)
        elif i == step:
            c.line(x - 14, y, x + 14, y, YEL, 3)
            c.line(x, y - 14, x, y + 14, YEL, 3)
            c.rect(x - 6, y - 6, 13, 13, RED, 1)
            c.px(x, y, (255, 255, 255))
    c.text(W // 2, 74, "«Πάτα τον σταυρό»", FG, (0, 0, 0), "l", align="c")
    c.text(W // 2, 104, "Σημείο %d/4 - κράτα το δάχτυλο ~1 δευτ." % (step + 1), DIM, (0, 0, 0), "s", align="c")
    if cal.get("retry"):
        c.text(W // 2, 124, "Ξαναδοκίμασε: " + cal["retry"], ORANGE, (0, 0, 0), "s", align="c", maxw=W - 20)
    c.text(W // 2, 150, "Βαθμονόμηση αφής · πλήκτρο = ακύρωση", DIM, (0, 0, 0), "xs", align="c")


def pick_fb():
    env = os.environ.get("FBDEV")
    if env and os.path.exists(env):
        return env
    for n in ("/dev/fb1", "/dev/fb0"):
        try:
            w, h = open("/sys/class/graphics/%s/virtual_size" % os.path.basename(n)).read().split(",")
            if int(w) <= 480:
                return n
        except Exception:
            pass
    return "/dev/fb1" if os.path.exists("/dev/fb1") else None


def fb_info(fb):
    s = "/sys/class/graphics/" + os.path.basename(fb)
    w, h = open(s + "/virtual_size").read().split(",")
    return int(w), int(h), int(open(s + "/bits_per_pixel").read())


def load_ctrl():
    return read_json(TFT_CTRL_PATH, {"mode": 1, "rotate": 0}) or {"mode": 1, "rotate": 0}


def save_ctrl(mode, rotate):
    try:
        TFT_CTRL_PATH.write_text(json.dumps({"mode": mode, "rotate": rotate, "updated_at": time.time()}), encoding="utf-8")
    except Exception:
        pass


def _mtimes():
    out = []
    for p in (PLAN_STATE_PATH, INSTR_PATH, ACTIONS_PATH, SNAPSHOT_PATH, WX_CACHE_PATH, STATE_PATH, I3_PATH):
        try:
            out.append(p.stat().st_mtime)
        except Exception:
            out.append(0)
    return tuple(out)


class GpioKeys(object):
    """PERF_V1: KEY1..3 levels straight from the BCM283x GPLEV0 register via /dev/gpiomem (~10 us per read,
    no root needed: group gpio). Falls back to the old pinctrl/raspi-gpio subprocess if gpiomem is unusable."""

    def __init__(self, tool):
        self.tool = tool
        self.mm = None
        try:
            compat = open("/proc/device-tree/compatible", "rb").read()
            if b"bcm2712" in compat:  # Pi 5 has a different GPIO block
                raise RuntimeError("rp1")
            fd = os.open("/dev/gpiomem", os.O_RDONLY | os.O_SYNC)
            try:
                self.mm = mmap.mmap(fd, 4096, mmap.MAP_SHARED, mmap.PROT_READ)
            finally:
                os.close(fd)
            if tool in ("pinctrl", "raspi-gpio") and read_gpio_buttons(tool) != self._mm_read():
                time.sleep(0.05)  # a key may be held: re-check once before giving up on gpiomem
                if read_gpio_buttons(tool) != self._mm_read():
                    self.mm = None
        except Exception:
            self.mm = None

    def _mm_read(self):
        v = struct.unpack_from("<I", self.mm, 0x34)[0]  # GPLEV0
        for n, pins in ((1, BTN1_PINS), (2, BTN2_PINS), (3, BTN3_PINS)):
            for p in pins:
                if not (v >> p) & 1:
                    return n
        return 0

    @property
    def fast(self):
        return self.mm is not None

    def read(self):
        if self.mm is not None:
            try:
                return self._mm_read()
            except Exception:
                self.mm = None
        return read_gpio_buttons(self.tool)


YEL565 = struct.pack("<H", tft_gfx.rgb565(YEL))
INVERT = bytes(255 - i for i in range(256))
HOLD_S = 0.8


class Screen(object):
    """Framebuffer writer shared by the render loop and the input thread (highlight flash)."""

    def __init__(self):
        self.lock = threading.Lock()
        self.fb = None
        self.bpp = 16
        self.frame = None  # bytes currently on the panel (excluding a flash)
        self.regs = []
        self.screen = "home"
        self.tab = "money"
        self.rotate = 0
        self.flash_rows = None  # (y0, y1) rows dirtied by a highlight
        self.flash_ts = 0.0
        self.cal_active = False  # TOUCH_CAL_V1: input thread delivers raw touch medians

    def write(self, data, force=False):
        """write only the rows that changed (+ rows dirtied by a highlight)"""
        rb = W * self.bpp // 8
        with self.lock:
            prev = self.frame
            fr = self.flash_rows
            if prev is None or len(prev) != len(data) or force:
                y0, y1 = 0, H
            else:
                mv, pv = memoryview(data), memoryview(prev)
                y0 = 0
                while y0 < H and mv[y0 * rb:(y0 + 1) * rb] == pv[y0 * rb:(y0 + 1) * rb]:
                    y0 += 1
                y1 = H
                while y1 > y0 and mv[(y1 - 1) * rb:y1 * rb] == pv[(y1 - 1) * rb:y1 * rb]:
                    y1 -= 1
                if fr:
                    if y1 <= y0:
                        y0, y1 = fr
                    else:
                        y0, y1 = min(y0, fr[0]), max(y1, fr[1])
            if y1 > y0:
                fd = os.open(self.fb, os.O_WRONLY)
                try:
                    os.pwrite(fd, data[y0 * rb:y1 * rb], y0 * rb)
                finally:
                    os.close(fd)
            self.frame = data
            self.flash_rows = None
            return max(0, y1 - y0)

    def clear_flash(self):
        if self.flash_rows and self.frame is not None:
            self.write(self.frame)

    def flash(self, x, y, w, h):
        """yellow 3-px frame around a logical-coordinate rectangle, written straight to the panel"""
        if self.frame is None or self.bpp != 16 or not self.fb or self.screen == "off":
            return  # SLEEP_V1: a press that wakes the screen gets no highlight
        x, y = max(0, int(x)), max(0, int(y))
        w, h = min(W - x, int(w)), min(H - y, int(h))
        if w <= 6 or h <= 6:
            return
        if self.rotate == 180:
            x, y = W - x - w, H - y - h
        rb = W * 2
        with self.lock:
            blk = bytearray(self.frame[y * rb:(y + h) * rb])
            for yy in range(h):  # invert the pressed area (C-speed translate) -> unmistakable "pressed" look
                i0 = yy * rb + x * 2
                blk[i0:i0 + w * 2] = blk[i0:i0 + w * 2].translate(INVERT)
            for t in range(3):
                for yy in (t, h - 1 - t):
                    blk[yy * rb + x * 2:yy * rb + (x + w) * 2] = YEL565 * w
            for yy in range(h):
                for xx in (x, x + 1, x + 2, x + w - 3, x + w - 2, x + w - 1):
                    blk[yy * rb + xx * 2:yy * rb + xx * 2 + 2] = YEL565
            try:
                fd = os.open(self.fb, os.O_WRONLY)
                try:
                    os.pwrite(fd, bytes(blk), y * rb)
                finally:
                    os.close(fd)
            except Exception:
                return
            fr = self.flash_rows
            self.flash_rows = (y, y + h) if not fr else (min(fr[0], y), max(fr[1], y + h))
            self.flash_ts = time.time()

    def flash_tap(self, x, y):
        for (rx, ry, rw, rh, act) in reversed(self.regs):
            if rx <= x < rx + rw and ry <= y < ry + rh:
                self.flash(rx, ry, rw, rh)
                return
        self.flash(x - 8, y - 8, 17, 17)

    def flash_key(self, n):
        """highlight what the key will open: KEY1 on screen 1 -> the next tab button; else its bottom-bar button"""
        hit = []
        if n == 1 and self.screen == "perf":
            nxt = {"money": "perf", "perf": "bot", "bot": "stocks", "stocks": "money"}.get(self.tab, "money")
            hit = [r for r in self.regs if r[4] and r[4][0] == "tab" and len(r[4]) > 1 and r[4][1] == nxt]
        else:
            target = {1: "perf", 2: "wx", 3: "instr"}.get(n)
            hit = [r for r in self.regs if r[4] and r[4][0] == target]
        if hit:
            rx, ry, rw, rh, _a = hit[-1]
            self.flash(rx, ry, rw, rh)
        else:
            self.flash((n - 1) * W // 3 + 2, 0, W // 3 - 4, 10)

    def flash_home(self):
        hit = [r for r in self.regs if r[4] and r[4][0] == "home"]
        if hit:
            rx, ry, rw, rh, _a = hit[-1]
            self.flash(rx, ry, rw, rh)
        else:
            self.flash(2, 2, W - 4, 10)


class Backlight(object):
    """SLEEP_V1: real backlight/panel off when the hardware allows it; otherwise a no-op (black frame only).
    Tries /sys/class/backlight/*/bl_power (0 = on, 4 = off), then /sys/class/graphics/<fb>/blank (0 / 4).
    A path that fails once is never retried (the tft9341 overlay has no backlight GPIO: blank -> EINVAL)."""

    # BL_GPIO_V1: pins that must never be driven (keys, SPI, LCD DC/RST, touch IRQ)
    FORBIDDEN = set(ALL_BTN_PINS) | {7, 8, 9, 10, 11, 17, 22, 27}

    def __init__(self, gpio=None, active_high=True):
        self.dead = set()
        self.state = None
        self.method = "black frame"
        self.gpio = None
        self.active_high = bool(active_high)
        try:
            g = int(gpio) if gpio is not None else None
            if g is not None and 0 <= g <= 27 and g not in self.FORBIDDEN:
                self.gpio = g
            elif g is not None:
                sys.stderr.write("tft: backlight_gpio %s refused (key/SPI/LCD pin)\n" % gpio)
        except Exception:
            self.gpio = None

    def _paths(self, fb):
        out = [(p, "0", "4") for p in sorted(glob.glob("/sys/class/backlight/*/bl_power"))]
        if fb:
            out.append(("/sys/class/graphics/%s/blank" % os.path.basename(fb), "0", "4"))
        return out

    def set(self, on, fb=None):
        if self.state is on:
            return self.method
        self.state = on
        if self.gpio is not None and "gpio" not in self.dead:
            # BL_GPIO_V1: optional backlight-enable pin (config tft.backlight_gpio); only on sleep/wake transitions
            lvl = "dh" if (on == self.active_high) else "dl"
            try:
                subprocess.run(["pinctrl", "set", str(self.gpio), "op", lvl], capture_output=True, timeout=3, check=True)
                self.method = "gpio%d" % self.gpio
                return self.method
            except Exception:
                self.dead.add("gpio")
        for (p, v_on, v_off) in self._paths(fb):
            if p in self.dead:
                continue
            try:
                with open(p, "w") as f:
                    f.write(v_on if on else v_off)
                self.method = p
                return self.method
            except Exception:
                self.dead.add(p)
        self.method = "black frame"
        return self.method


class InputThread(threading.Thread):
    """touch + keys at ~25 Hz, independent of rendering; this thread alone runs at nice -10 (it sleeps >99 %)."""

    def __init__(self, touch, keys, scr, q, period):
        threading.Thread.__init__(self, name="tft-input")
        self.daemon = True
        self.touch, self.keys, self.scr, self.q, self.period = touch, keys, scr, q, period

    def run(self):
        try:
            os.setpriority(os.PRIO_PROCESS, threading.get_native_id(), -10)  # per-thread niceness on Linux
        except Exception:
            pass
        # KEYS_V2 debounce: a press needs 2 equal consecutive samples (~40-80 ms) and is reported ONCE on the press
        # edge; the next press needs a stable release (2 samples at 0). Held >= HOLD_S -> one "hold" event (home).
        stable, cand, cand_n, down_ts, held, cal_fired = 0, 0, 0, 0.0, False, False
        woke = False  # SLEEP_V1: the current press started on a sleeping screen
        while True:
            try:
                cal_on = self.scr.cal_active
                self.touch.raw_mode = cal_on
                tap = self.touch.read(self.period)
                now = time.time()
                if tap is not None and cal_on:
                    self.q.put(("raw", tap[0], tap[1], now))
                    sys.stderr.write("cal raw=%s\n" % (tap,))
                elif tap is not None:
                    x, y = tap
                    if self.scr.rotate == 180:
                        x, y = W - 1 - x, H - 1 - y
                    self.scr.flash_tap(x, y)
                    self.q.put(("tap", x, y, now))
                    # calibration aid (journalctl -u hyperliquid-tft): raw ADC values -> screen point
                    sys.stderr.write("tap raw=%s -> (%d,%d)\n" % (getattr(self.touch, "last_raw", None), x, y))
                k = self.keys.read()
                if k == cand:
                    cand_n += 1
                else:
                    cand, cand_n = k, 1
                need = 2 if self.keys.fast else 1  # subprocess fallback samples are already ~100+ ms apart
                if cand_n >= need and cand != stable:
                    if stable == 0 and cand:  # press edge
                        woke = self.scr.screen == "off"
                        self.scr.flash_key(cand)
                        self.q.put(("key", cand, 0, now))
                        down_ts, held = now, False
                    stable = cand
                if stable == 0:
                    cal_fired = False
                if stable and not held and now - down_ts >= HOLD_S:
                    held = True
                    if not cal_on and not woke:
                        self.scr.flash_home()
                    self.q.put(("hold", stable, 0, now))
                if stable == 3 and held and not cal_fired and now - down_ts >= CAL_HOLD_S:
                    cal_fired = True  # TOUCH_CAL_V1: KEY3 held >= 3 s
                    self.q.put(("calstart", 3, 0, now))
            except Exception as e:  # never die: the HUD would go deaf
                sys.stderr.write("input error: %s\n" % e)
                time.sleep(0.5)


class WxFetcher(object):
    def __init__(self, wx_cfg):
        self.wx_cfg = wx_cfg
        self.result = None
        self.th = None

    def start(self):
        if self.th is not None and self.th.is_alive():
            return
        def job():
            self.result = fetch_weather(self.wx_cfg)
        self.th = threading.Thread(target=job, name="tft-wx", daemon=True)
        self.th.start()


# PERF_V1: which data files each screen depends on (indexes into _mtimes()); None = all
_DEPS = {"perf": (0,), "bot": (0, 3, 5, 6), "wx": (4,), "instr": (0, 1, 2), "off": ()}


def frame_key(app_screen, ui, mt, model_at, wxd, now, rotate):
    """content key of a frame: a frame is only re-rendered when something it shows can have changed"""
    scr = "bot" if app_screen == "perf" and ui.get("tab") == "bot" else app_screen
    deps = _DEPS.get(scr)
    mts = mt if deps is None else tuple(mt[i] for i in deps)
    clock = int(now // 60) if scr in ("home", "bot") else int(now // 600)  # clock screens: per minute
    conf = int(now // 2) if (ui.get("confirm") and app_screen == "instr") else 0  # 6-s confirm window expiry
    return (app_screen, json.dumps(ui, sort_keys=True, default=str), mts, model_at if scr == "home" else 0,
            (wxd or {}).get("ts") if scr == "wx" else 0, clock, conf, rotate)


def main():
    wx_cfg, tcfg = load_cfg()
    app = App()
    gpio = init_gpio_buttons()
    keys = GpioKeys(gpio)
    touch = TouchReader(open_touch_devices(), tcfg["touch"])
    scr = Screen()
    q = queue.Queue()
    ctrl = load_ctrl()
    rotate = int(ctrl.get("rotate", tcfg.get("rotate", 0)) or 0)
    mode = int(ctrl.get("mode", 1))
    # back-compat with the dashboard: mode 1 = HUD (home), 2 = weather, 3 = screen off
    app.go({2: "wx", 3: "off"}.get(mode, "home"))
    period = 0.04 if keys.fast else max(0.1, min(0.5, float(tcfg.get("button_poll_seconds", 0.5))))
    sys.stderr.write("tft: keys via %s, input every %.0f ms\n" % ("gpiomem" if keys.fast else gpio, period * 1000))
    InputThread(touch, keys, scr, q, period).start()
    wxf = WxFetcher(wx_cfg)
    stocks = StocksPoller()
    model, wxd = None, read_json(WX_CACHE_PATH, {}) or None
    model_at = 0.0
    mt = None
    wx_next = 0.0
    last_key_obj = None
    cache = {}  # frame_key -> (fb bytes, regs, screen)
    ctrl_mtime = 0.0
    fb = None
    last_input = 0.0
    light = Backlight(tcfg.get("backlight_gpio"), tcfg.get("backlight_active_high", True))
    sleep_s = float(tcfg.get("sleep_seconds", 120) or 0)
    wake_key = None  # SLEEP_V1: key that woke the screen; its hold / KEY3-calibration hold is ignored
    sys.stderr.write("tft: screen sleep after %s\n" % (("%.0f s idle" % sleep_s) if sleep_s > 0 else "never"))
    while True:
        if fb is None or not os.path.exists(fb):
            fb = pick_fb()
            if not fb:
                time.sleep(5)
                continue
            try:
                w, h, bpp = fb_info(fb)
            except Exception:
                fb = None
                time.sleep(5)
                continue
            scr.fb, scr.bpp, scr.frame = fb, bpp, None
            if (w, h) != (W, H):
                sys.stderr.write("tft: framebuffer %sx%s, expected %sx%s\n" % (w, h, W, H))
                time.sleep(30)
                fb = None
                continue
        # 1) input events (the input thread already flashed the highlight)
        had_input = False
        try:
            ev = q.get(timeout=0.15 if scr.flash_rows else 1.0)
            evs = [ev]
            while True:
                try:
                    evs.append(q.get_nowait())
                except queue.Empty:
                    break
        except queue.Empty:
            evs = []
        for (kind, a, b, ts) in evs:
            had_input = True
            last_input = time.time()
            if kind == "tap":
                if app.screen == "cal":
                    continue  # a mapped tap that raced the switch to calibration
                if app.screen == "off":
                    app.go("home")
                    app.last_input = app.now()
                    if mode == 3:
                        mode = 1
                        save_ctrl(1, rotate)
                    sys.stderr.write("tft: wake by tap (no action)\n")
                else:
                    app.tap(a, b, scr.regs)
            elif kind == "hold":
                if wake_key is not None:
                    continue  # the waking press only wakes
                app.key_hold(a)
            elif kind == "calstart":
                if wake_key is not None:
                    continue
                app.cal_start()
                sys.stderr.write("touch calibration: started (KEY3 hold)\n")
            elif kind == "raw":
                app.cal_point(a, b, rotate, on_done=lambda cfg, err: _apply_cal(touch, cfg, err))
            else:
                if app.screen == "off":
                    wake_key = a
                    sys.stderr.write("tft: wake by KEY%s (no action)\n" % a)
                else:
                    wake_key = None
                app.key(a)
        scr.cal_active = app.cal_active
        if app.screen != "off" and mode == 3:
            mode = 1
            save_ctrl(1, rotate)
        now = time.time()
        stocks.tick(now)
        app.ui["stocks"] = stocks.view(now)
        # 2) data (stat is cheap; files are only parsed when one changed or every refresh_seconds)
        m2 = _mtimes()
        if model is None or now - model_at > float(tcfg["refresh_seconds"]) or m2 != mt:
            try:
                model = load_model()
            except Exception:
                model = model or {"ui": {}, "perf": {}, "equity": {}, "updated_ts": 0, "items": [], "todo": [],
                                  "info_new": [], "bot": {"risk": "", "positions": 0}}
            model_at, mt = now, m2
        if now >= wx_next:
            wxf.start()
            wx_next = now + 60
        if wxf.result is not None:
            wxd, wxf.result = wxf.result, None
            wx_next = time.time() + (60 if not (wxd or {}).get("current") else float(wx_cfg.get("cache_minutes", 30)) * 60)
        # dashboard control file (mode / rotate)
        try:
            cm = TFT_CTRL_PATH.stat().st_mtime
        except Exception:
            cm = 0
        if cm != ctrl_mtime:
            ctrl_mtime = cm
            ctrl = load_ctrl()
            rotate = int(ctrl.get("rotate", rotate) or 0)
            newmode = int(ctrl.get("mode", mode))
            if newmode != mode:
                mode = newmode
                app.go({2: "wx", 3: "off"}.get(mode, "home"))
        app.cal_tick()
        if app.idle_check(float(tcfg["idle_home_seconds"]), sleep_s) == "sleep":
            sys.stderr.write("tft: screen sleep after %.0f s idle\n" % sleep_s)
        if app.screen == "off":
            light.set(False, fb)
        elif light.state is not True:
            m_ = light.set(True, fb)
            if m_ != "black frame":
                sys.stderr.write("tft: backlight on via %s\n" % m_)
        scr.cal_active = app.cal_active
        # 3) show the current frame (from cache if pre-rendered)
        kobj = frame_key(app.screen, app.ui, mt, model_at, wxd, now, rotate)
        if kobj != last_key_obj or (scr.flash_rows and now - scr.flash_ts > 0.15):  # new frame / end of flash
            try:
                hit = cache.get(kobj)
                if hit is None:
                    hit = _render_frame(app.screen, model, app.ui, wx_cfg, wxd, rotate, scr.bpp)
                    cache[kobj] = hit
                data, regs = hit
                scr.regs, scr.screen, scr.tab, scr.rotate = regs, app.screen, app.ui.get("tab"), rotate
                scr.write(data)
                last_key_obj = kobj
            except Exception as e:
                sys.stderr.write("render error: %s\n" % e)
                time.sleep(2)
            # keep only frames that can still be shown (same data / minute)
            if len(cache) > 12:
                for k in list(cache)[:-12]:
                    cache.pop(k, None)
        # 4) idle: pre-render the screens one key press away so a press only costs a framebuffer write
        if q.empty() and not scr.flash_rows and time.time() - last_input > 0.5:
            for cand in _one_press_states(app):
                if not q.empty():
                    break
                ck = frame_key(cand.screen, cand.ui, mt, model_at, wxd, now, rotate)
                if ck not in cache:
                    try:
                        cache[ck] = _render_frame(cand.screen, model, cand.ui, wx_cfg, wxd, rotate, scr.bpp)
                    except Exception:
                        pass
                    break  # at most one pre-render per loop pass -> input stays responsive


def _apply_cal(touch, cfg, err):
    t = save_touch_cal(cfg)
    touch.set_cal(t)
    sys.stderr.write("touch calibration saved: %s (fit ±%.1f px)\n" % (json.dumps(cfg, sort_keys=True), err))


def _render_frame(screen, model, ui, wx_cfg, wxd, rotate, bpp):
    canvas, regs = render(screen, model, ui, wx_cfg, wxd)
    if rotate == 180:
        canvas = canvas.rotated180()
    return canvas.to_fb(bpp), regs


def _one_press_states(app):
    """App states reachable with one physical key press (KEY1..3) or a hold (Αρχική) from the current one."""
    out = []
    if app.screen == "cal":
        return out
    for n in (1, 2, 3):
        a2 = App.__new__(App)
        a2.__dict__.update(copy.deepcopy({k: v for k, v in app.__dict__.items() if k != "now"}))
        a2.now = app.now
        a2.key(n)
        out.append(a2)
    if app.screen != "home":
        a2 = App.__new__(App)
        a2.__dict__.update(copy.deepcopy({k: v for k, v in app.__dict__.items() if k != "now"}))
        a2.now = app.now
        a2.go("home")
        out.insert(0, a2)
    return out


if __name__ == "__main__":
    main()
