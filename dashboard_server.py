import os as _os, sys as _sys
_os.environ["PYTHONUTF8"] = "1"
_os.environ["PYTHONIOENCODING"] = "utf-8"
try:
    if _sys.stdout and hasattr(_sys.stdout, "reconfigure"):
        _sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    if _sys.stderr and hasattr(_sys.stderr, "reconfigure"):
        _sys.stderr.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass
#!/usr/bin/env python3
"""
Hyperliquid Live Visual Trading Dashboard Server (dashboard_server.py)
Zero external web framework dependencies (uses Python standard library `http.server`, `threading`, `json`, `csv`).
Serves a bilingual Greek & English Live Trading Dashboard at http://127.0.0.1:8765
with real-time 5-second auto-refresh via `/api/live`, interactive controls (`/api/check_now`, `/api/toggle_bot`),
full 4-layer Cross-Market & Anti-Fakeout filter status, Behavioral Microstructure intelligence,
and all 5 Execution & Risk Upgrades.
Never reads, logs, or exposes private keys.
"""
import argparse
import csv
import datetime as dt
import json
import os
import platform
import socket
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Dict, Any, List
from urllib.parse import urlparse, parse_qs
import hmac
from http.cookies import SimpleCookie
import pi_telemetry
from pnl_view import PnlCache, PnlUnavailable
try:
    import plan as plan_mod  # PLAN_V2 (read-only + append user actions)
except Exception:  # pragma: no cover
    plan_mod = None

BASE_DIR = Path(__file__).resolve().parent
PNL_CACHE = PnlCache(BASE_DIR)
CONFIG_PATH = BASE_DIR / "config.json"
STATE_PATH = BASE_DIR / "state.json"
SNAPSHOT_PATH = BASE_DIR / "telemetry_snapshot.json"
TRADES_CSV_PATH = BASE_DIR / "trades.csv"
LOG_PATH = BASE_DIR / "bot.log"
PID_PATH = BASE_DIR / "bot.pid"
WORKER_PID_PATH = BASE_DIR / "bot_worker.pid"
PAUSED_FLAG_PATH = BASE_DIR / "paused.flag"
TFT_CTRL_PATH = BASE_DIR / "tft_mode.json"
def _load_capital_config():
    """Read starting capital and later deposits from config.json (never hard-code personal amounts)."""
    cfg = {}
    try:
        cfg = json.loads((BASE_DIR / "config.json").read_text(encoding="utf-8"))
    except Exception:
        pass
    initial = float(cfg.get("paper_initial_equity_usdc") or cfg.get("initial_deposit_usdc") or 0.0)
    extra = []
    for item in cfg.get("extra_deposits") or []:
        try:
            if isinstance(item, dict):
                ts, amt = item.get("ts") or item.get("time"), item.get("amount")
            else:
                ts, amt = item[0], item[1]
            t = dt.datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
            if t.tzinfo is None:
                t = t.replace(tzinfo=dt.timezone.utc)
            extra.append((t, float(amt)))
        except Exception:
            continue
    return initial, extra

# Starting capital and later top-ups (capital, not profit). Set these in config.json.
INITIAL_DEPOSIT_USDC, EXTRA_DEPOSITS = _load_capital_config()
TOTAL_INVESTED_USDC = INITIAL_DEPOSIT_USDC + sum(a for _, a in EXTRA_DEPOSITS)


def _deposits_after(t_ref) -> float:
    if t_ref is None:
        return sum(a for _, a in EXTRA_DEPOSITS)
    return sum(a for (t, a) in EXTRA_DEPOSITS if t > t_ref)


def _compute_period_returns(cur_eq: float, day_start_eq: float) -> Dict[str, Any]:
    now_utc = dt.datetime.now(dt.timezone.utc)
    d_base = day_start_eq if day_start_eq > 0 else INITIAL_DEPOSIT_USDC
    day_pnl = cur_eq - d_base
    day_pct = (day_pnl / d_base * 100.0) if d_base > 0 else 0.0

    eq_points = []
    if TRADES_CSV_PATH.exists():
        try:
            with open(TRADES_CSV_PATH, "r", encoding="utf-8", errors="replace") as f:
                for row in csv.DictReader(f):
                    ts_s = str(row.get("timestamp_utc") or "").strip()
                    eq_s = row.get("equity_after_usdc")
                    if ts_s and eq_s:
                        if ts_s.endswith("Z"):
                            ts_s = ts_s[:-1] + "+00:00"
                        t_dt = dt.datetime.fromisoformat(ts_s)
                        if t_dt.tzinfo is None:
                            t_dt = t_dt.replace(tzinfo=dt.timezone.utc)
                        eq_v = float(eq_s)
                        if eq_v > 0:
                            eq_points.append((t_dt, eq_v))
        except Exception:
            pass

    def ref_since(days: int) -> float:
        cutoff = now_utc - dt.timedelta(days=days)
        before = [(t, eq) for (t, eq) in eq_points if t <= cutoff]
        if before:
            t_ref, eq_ref = before[-1]
            return eq_ref + _deposits_after(t_ref)
        return INITIAL_DEPOSIT_USDC + _deposits_after(None)

    wk_ref = ref_since(7)
    mo_ref = ref_since(30)
    yr_ref = TOTAL_INVESTED_USDC

    return {
        "day": {"pnl_usd": round(day_pnl, 2), "pnl_pct": round(day_pct, 2), "ref_eq": round(d_base, 2)},
        "week": {"pnl_usd": round(cur_eq - wk_ref, 2), "pnl_pct": round((cur_eq - wk_ref) / wk_ref * 100.0, 2) if wk_ref > 0 else 0.0, "ref_eq": round(wk_ref, 2)},
        "month": {"pnl_usd": round(cur_eq - mo_ref, 2), "pnl_pct": round((cur_eq - mo_ref) / mo_ref * 100.0, 2) if mo_ref > 0 else 0.0, "ref_eq": round(mo_ref, 2)},
        "year": {"pnl_usd": round(cur_eq - yr_ref, 2), "pnl_pct": round((cur_eq - yr_ref) / yr_ref * 100.0, 2) if yr_ref > 0 else 0.0, "ref_eq": round(yr_ref, 2)},
    }


def _load_display_timezone() -> str:
    name = "Europe/Athens"
    try:
        cfg = json.loads((BASE_DIR / "config.json").read_text(encoding="utf-8"))
        name = str(cfg.get("timezone") or name).strip() or name
    except Exception:
        pass
    return name


DISPLAY_TZ_NAME = _load_display_timezone()


def _display_tz():
    try:
        from zoneinfo import ZoneInfo
        return ZoneInfo(DISPLAY_TZ_NAME)
    except Exception:
        return dt.timezone(dt.timedelta(hours=2), name="EET")

_check_lock = threading.Lock()

# Every data route (GET /, /index.html, /api/live, /pnl, and all POST routes) requires
# DASHBOARD_TOKEN from the environment or .env. Supply it via X-Dashboard-Token,
# Authorization: Bearer, ?key=, or the dash_key cookie set by visiting /?key=TOKEN once.
# Missing token fails closed. The server binds to 127.0.0.1 unless --host says otherwise.
AUTH_COOKIE = "dash_key"
UNAUTHORIZED_HTML = """<!DOCTYPE html><html lang="en"><head><meta charset="utf-8"><title>Unauthorized</title></head>
<body style="font-family:sans-serif;background:#0f172a;color:#e2e8f0;padding:2rem;">
<h1>Unauthorized</h1>
<p>This dashboard requires <code>DASHBOARD_TOKEN</code> on every page, including this one.</p>
<p>Open <code>/?key=YOUR_TOKEN</code> once, or send header <code>X-Dashboard-Token</code>.</p>
</body></html>"""


def _load_dashboard_token() -> str:
    env = (os.environ.get("DASHBOARD_TOKEN") or "").strip().strip('"').strip("'")
    if env:
        return env
    try:
        for line in (Path(__file__).resolve().parent / ".env").read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line.startswith("DASHBOARD_TOKEN="):
                return line.split("=", 1)[1].strip().strip('"').strip("'")
    except Exception:
        pass
    return ""


DASHBOARD_TOKEN = _load_dashboard_token()


def _token_ok(candidate: str) -> bool:
    if not DASHBOARD_TOKEN or not candidate:
        return False  # fail closed if no token is configured
    return hmac.compare_digest(candidate.encode("utf-8"), DASHBOARD_TOKEN.encode("utf-8"))


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        try:
            import ctypes
            PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
            STILL_ACTIVE = 259
            handle = ctypes.windll.kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
            if not handle:
                return False
            exit_code = ctypes.c_ulong()
            ok = ctypes.windll.kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code))
            ctypes.windll.kernel32.CloseHandle(handle)
            return bool(ok and exit_code.value == STILL_ACTIVE)
        except Exception:
            return False
    try:
        os.kill(pid, 0)
        return True
    except Exception:
        return False


def _to_athens_str(iso_str: str) -> str:
    if not iso_str:
        return "—"
    try:
        s = str(iso_str).strip()
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        d = dt.datetime.fromisoformat(s)
        if d.tzinfo is None:
            d = d.replace(tzinfo=dt.timezone.utc)
        d_local = d.astimezone(_display_tz())
        return d_local.strftime("%Y-%m-%d %H:%M:%S") + " (" + DISPLAY_TZ_NAME + ")"
    except Exception:
        return str(iso_str)


def _explain_log_line_greek(line: str) -> str:
    l = line.strip()
    if "Cycle complete: OK" in l:
        return "✅ Ολοκληρώθηκε ο κύκλος ελέγχου (60s): Όλα τα όρια ρίσκου OK, έλεγχος τιμών & σημάτων σε BTC, ETH, SOL, HYPE."
    if "Starting continuous 24/7 loop" in l:
        return "🚀 Εκκίνηση συνεχούς 24/7 βρόχου (έλεγχος αγοράς κάθε 60 δευτερόλεπτα)."
    if "Configured 2x cross leverage" in l:
        return "⚙️ Ρύθμιση μόχλευσης 2x Cross στο Hyperliquid."
    if "OPEN LONG" in l or "OPEN SHORT" in l:
        return "🎯 ΑΝΟΙΓΜΑ ΝΕΑΣ ΘΕΣΗΣ στο Hyperliquid + τοποθέτηση On-Chain Stop-Loss & Take-Profit!"
    if "CLOSE LONG" in l or "CLOSE SHORT" in l:
        return "💰 ΚΛΕΙΣΙΜΟ ΘΕΣΗΣ και καταγραφή αποτελέσματος στο ιστορικό."
    if "Placed on-chain SL" in l or "Replaced on-chain SL" in l:
        return "🛡️ Ενεργοποιήθηκε/ενημερώθηκε η εντολή Stop-Loss απευθείας πάνω στο blockchain του Hyperliquid."
    if "PARTIAL_TP1" in l or "breakeven" in l.lower():
        return "💎 Κλείδωμα 50% κέρδους (+1.2x ATR) & μετακίνηση του Stop-Loss στο Breakeven (μηδενικό ρίσκο)!"
    if "WATCHDOG" in l or "restarting" in l:
        return "🔄 Αυτόματη αυτο-ίαση (Self-Healing Watchdog): Επανεκκίνηση worker για αδιάλειπτη λειτουργία."
    if "Blocked" in l or "Skipping" in l:
        return "🛑 Το φίλτρο ασφαλείας μπλόκαρε πιθανή παγίδα (Anti-Fakeout / Orderflow Veto)."
    return "📡 Καταγραφή συστήματος πραγματικού χρόνου."


def _read_last_logs(n: int = 40) -> List[Dict[str, str]]:
    if not LOG_PATH.exists():
        return []
    try:
        with open(LOG_PATH, "r", encoding="utf-8", errors="replace") as f:
            lines = f.readlines()[-n:]
        out = []
        for raw in reversed(lines):
            raw_s = raw.strip()
            if not raw_s:
                continue
            out.append({
                "raw": raw_s,
                "greek_hint": _explain_log_line_greek(raw_s),
            })
        return out
    except Exception:
        return []


def _read_trades() -> List[Dict[str, Any]]:
    if not TRADES_CSV_PATH.exists():
        return []
    try:
        rows = []
        with open(TRADES_CSV_PATH, "r", encoding="utf-8", errors="replace") as f:
            reader = csv.DictReader(f)
            for r in reader:
                r["timestamp_athens"] = _to_athens_str(r.get("timestamp_utc", ""))
                rows.append(r)
        rows.reverse()
        return rows
    except Exception:
        return []


def _read_json_file(path: Path, default: Any) -> Any:
    if not path.exists():
        return default
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default


def build_plan_payload() -> Dict[str, Any]:
    """PLAN_V2: sleeves, money location, signals and instructions (read-only; the bot is the only writer)."""
    ps = _read_json_file(BASE_DIR / "plan_state.json", {}) or {}
    if plan_mod is not None:
        instr = plan_mod.load_instructions_view(BASE_DIR)
    else:
        instr = _read_json_file(BASE_DIR / "instructions.json", {"items": []})
    items = instr.get("items") or []
    new = [i for i in items if i.get("status") == "new"]
    new.sort(key=lambda i: (0 if i.get("kind") == "todo" else 1, -float(i.get("created_ts") or 0)))
    old = [i for i in items if i.get("status") != "new"][:15]
    for i in new + old:
        try:
            i["created_athens"] = _to_athens_str(i.get("created", ""))
        except Exception:
            pass
    ui = ps.get("ui") or {}
    return {
        "enabled": bool(ps),
        "updated_athens": _to_athens_str(ps.get("updated", "")) if ps.get("updated") else "—",
        "total": ui.get("total"), "money": ui.get("money") or [], "signals": ui.get("signals") or {},
        "core": ui.get("core") or {}, "perp": ui.get("perp") or {}, "dip_live": ui.get("dip_live"),
        "setup": ui.get("setup"), "perf": ps.get("perf") or {}, "instructions": new + old,
        "pending_todo": len([i for i in new if i.get("kind") == "todo"]),
        "errors": (ps.get("errors") or [])[-5:],
        # CLOSE_GROWI_V1: closed sleeves (frozen record, web dashboard only) + parked perp flag
        "closed": (_read_json_file(BASE_DIR / "closed_sleeves.json", {}) or {}).get("sleeves") or [],
        "closed_keys": ui.get("closed_sleeves") or [],
        "perp_parked": bool(ui.get("perp_parked")),
    }


def build_live_payload() -> Dict[str, Any]:
    cfg = _read_json_file(CONFIG_PATH, {})
    state = _read_json_file(STATE_PATH, {})
    snap = _read_json_file(SNAPSHOT_PATH, {})

    now = time.time()
    state_mtime = STATE_PATH.stat().st_mtime if STATE_PATH.exists() else 0.0
    snap_mtime = SNAPSHOT_PATH.stat().st_mtime if SNAPSHOT_PATH.exists() else 0.0
    log_mtime = LOG_PATH.stat().st_mtime if LOG_PATH.exists() else 0.0
    latest_mtime = max(state_mtime, snap_mtime, log_mtime)
    heartbeat_age_sec = round(max(0.0, now - latest_mtime), 1) if latest_mtime > 0 else 999.0

    poll_interval = int(cfg.get("poll_interval_seconds", 60))
    next_cycle_in_sec = max(0, int(round(poll_interval - (heartbeat_age_sec % poll_interval))))

    worker_pid = 0
    if WORKER_PID_PATH.exists():
        try:
            worker_pid = int(WORKER_PID_PATH.read_text().strip())
        except Exception:
            worker_pid = 0
    daemon_pid = 0
    if PID_PATH.exists():
        try:
            daemon_pid = int(PID_PATH.read_text().strip())
        except Exception:
            daemon_pid = 0

    worker_alive = _pid_alive(worker_pid)
    daemon_alive = _pid_alive(daemon_pid)
    is_paused = PAUSED_FLAG_PATH.exists()
    kill_switch = bool(state.get("kill_switch_triggered") or state.get("daily_kill_switch"))

    if kill_switch:
        bot_status = "KILL_SWITCH"
        bot_status_gr = "🛑 ΔΙΑΚΟΠΗ ΑΣΦΑΛΕΙΑΣ (KILL-SWITCH ΕΝΕΡΓΟ)"
    elif is_paused:
        bot_status = "PAUSED"
        bot_status_gr = "⏸️ ΣΕ ΠΑΥΣΗ (Δεν ανοίγει νέες θέσεις)"
    elif worker_alive or heartbeat_age_sec <= 95:
        bot_status = "RUNNING"
        bot_status_gr = "🟢 ΣΕ ΛΕΙΤΟΥΡΓΙΑ LIVE (24/7 Ενεργό)"
    else:
        bot_status = "IDLE_OR_RESTARTING"
        bot_status_gr = "🟡 ΑΝΑΜΟΝΗ / ΕΠΑΝΕΚΚΙΝΗΣΗ WORKER"

    hostname = socket.gethostname()
    pi_hw = pi_telemetry.get_pi_hardware_telemetry()
    is_windows = os.name == "nt"
    if pi_hw.get("is_raspberry_pi"):
        host_label = f"🍓 Raspberry Pi Zero W ({hostname} • {pi_hw.get('lan_ip')}:8765)"
        host_env = "RASPBERRY_PI_ZERO_W"
    elif is_windows or "DESKTOP" in hostname.upper():
        host_label = f"💻 Τοπικά στο Windows PC σας ({hostname})"
        host_env = "WINDOWS_PC"
    else:
        host_label = f"☁️ Cloud Box ({hostname}) — Έτοιμο και για το Raspberry Pi Zero W"
        host_env = "CLOUD_BOX"

    rg = cfg.get("risk_guards", {})
    sp = cfg.get("strategy_params", {})
    eq = float(state.get("equity_usdc") or snap.get("account", {}).get("equity_usdc") or 1000.0)
    cash = float(state.get("cash_usdc") or snap.get("account", {}).get("withdrawable_usdc") or eq)
    peak = float(state.get("peak_equity_usdc") or snap.get("account", {}).get("peak_equity_usdc") or 0.0)
    day_start = float(state.get("day_start_equity") or snap.get("account", {}).get("day_start_equity_usdc") or eq)

    daily_dd_pct = max(0.0, (day_start - eq) / day_start * 100.0) if day_start > 0 else 0.0
    total_dd_pct = max(0.0, (peak - eq) / peak * 100.0) if peak > 0 else 0.0
    daily_floor = round(day_start * (1.0 - float(rg.get("max_daily_drawdown_pct", 5.0)) / 100.0), 2)
    total_floor = round(peak * (1.0 - float(rg.get("max_total_drawdown_pct", 15.0)) / 100.0), 2)

    last_updated_iso = state.get("updated_at") or snap.get("timestamp_utc") or dt.datetime.now(dt.timezone.utc).isoformat()
    positions = state.get("positions") or snap.get("account", {}).get("open_positions") or {}
    coins_data = snap.get("coins", {})

    # Enrich open positions with live mid_px and unrealized PnL
    enriched_positions = []
    for coin, pos in positions.items():
        c_tele = coins_data.get(coin, {})
        mid_px = float(c_tele.get("mid_px") or c_tele.get("price") or pos.get("entry_px") or 0.0)
        entry_px = float(pos.get("entry_px") or 0.0)
        sz = float(pos.get("size") or 0.0)
        side = str(pos.get("side", "LONG"))
        upnl = (mid_px - entry_px) * sz if side == "LONG" else (entry_px - mid_px) * sz
        upnl_pct = ((mid_px - entry_px) / entry_px * 100.0 * (1 if side == "LONG" else -1)) if entry_px > 0 else 0.0
        enriched_positions.append({
            "coin": coin,
            "side": side,
            "size": sz,
            "entry_px": entry_px,
            "mid_px": mid_px,
            "notional_usd": round(sz * mid_px, 2),
            "unrealized_pnl_usd": round(upnl, 2),
            "unrealized_pnl_pct": round(upnl_pct, 2),
            "stop_px": float(pos.get("stop_px") or 0.0),
            "tp_px": float(pos.get("tp_px") or 0.0),
            "sl_oid": pos.get("sl_oid"),
            "tp_oid": pos.get("tp_oid"),
            "tp1_done": bool(pos.get("tp1_done", False)),
            "strategy": pos.get("strategy", ""),
            "opened_at_athens": _to_athens_str(pos.get("opened_at", "")),
        })

    return {
        "server_time_athens": _to_athens_str(dt.datetime.now(dt.timezone.utc).isoformat()),
        "last_cycle_athens": _to_athens_str(last_updated_iso),
        "heartbeat_age_sec": heartbeat_age_sec,
        "next_cycle_in_sec": next_cycle_in_sec,
        "poll_interval_sec": poll_interval,
        "bot_status": bot_status,
        "bot_status_gr": bot_status_gr,
        "is_paused": is_paused,
        "worker_pid": worker_pid,
        "worker_alive": worker_alive,
        "daemon_pid": daemon_pid,
        "daemon_alive": daemon_alive,
        "host_label": host_label,
        "host_env": host_env,
        "hostname": hostname,
        "pi_hardware": pi_hw,
        "account": {
            "mode": state.get("mode", "testnet"),
            "profile": state.get("profile", "Profile C"),
            "account_address": cfg.get("account_address") or snap.get("account", {}).get("account_address") or "",
            "agent_public_address": snap.get("account", {}).get("agent_public_address") or "",
            "equity_usdc": round(eq, 2),
            "equity_usdc_exact": round(eq, 4),
            "withdrawable_usdc": round(cash, 2),
            "peak_equity_usdc": round(peak, 2),
            "day_start_equity_usdc": round(day_start, 2),
            "daily_dd_pct": round(daily_dd_pct, 2),
            "max_daily_dd_pct": float(rg.get("max_daily_drawdown_pct", 5.0)),
            "daily_dd_floor_usd": daily_floor,
            "total_dd_pct": round(total_dd_pct, 2),
            "max_total_dd_pct": float(rg.get("max_total_drawdown_pct", 15.0)),
            "total_dd_floor_usd": total_floor,
            "onchain_open_orders_count": snap.get("account", {}).get("onchain_open_orders_count", 0),
            "risk_status": snap.get("account", {}).get("risk_status", "OK"),
        },
        "open_positions": enriched_positions,
        "cross_market_regime": snap.get("cross_market_regime", {}),
        "hlp_vault_positioning": snap.get("hlp_vault_positioning", {}),
        "coins": coins_data,
        "config_summary": {
            "coin_strategies": cfg.get("coin_strategies", {}),
            "risk_guards": rg,
            "strategy_params": sp,
        },
        "trades": _read_trades(),
        "logs": _read_last_logs(40),
        "plan": build_plan_payload(),
    }


DASHBOARD_HTML = r"""<!DOCTYPE html>
<html lang="el">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>Hyperliquid Live Trading Dashboard — Πίνακας Ελέγχου Πραγματικού Χρόνου</title>
<style>
  :root {
    --bg: #080c14;
    --bg-card: #101726;
    --bg-card-alt: #151f33;
    --border: #23324d;
    --text: #e6edf7;
    --muted: #8ea0be;
    --green: #10b981;
    --green-bg: rgba(16, 185, 129, 0.14);
    --red: #f43f5e;
    --red-bg: rgba(244, 63, 94, 0.14);
    --yellow: #f59e0b;
    --yellow-bg: rgba(245, 158, 11, 0.15);
    --blue: #3b82f6;
    --blue-bg: rgba(59, 130, 246, 0.15);
    --purple: #8b5cf6;
    --cyan: #06b6d4;
  }
  * { box-sizing: border-box; margin: 0; padding: 0; }
  body {
    background: var(--bg);
    color: var(--text);
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, Helvetica, Arial, sans-serif;
    line-height: 1.5;
    padding: 18px 24px 60px;
  }
  .container { max-width: 1500px; margin: 0 auto; }

  /* Top Status Banner */
  .top-banner {
    display: flex;
    flex-wrap: wrap;
    justify-content: space-between;
    align-items: center;
    gap: 16px;
    background: linear-gradient(135deg, #0f172a 0%, #172554 100%);
    border: 1px solid #2e4372;
    border-radius: 14px;
    padding: 18px 22px;
    margin-bottom: 18px;
    box-shadow: 0 8px 28px rgba(0,0,0,0.45);
  }
  .brand-title {
    display: flex;
    align-items: center;
    gap: 14px;
  }
  .pulse-dot {
    width: 14px;
    height: 14px;
    border-radius: 50%;
    background: var(--green);
    box-shadow: 0 0 12px var(--green);
    animation: pulse 1.8s infinite;
  }
  .pulse-dot.paused { background: var(--yellow); box-shadow: 0 0 12px var(--yellow); animation: none; }
  .pulse-dot.danger { background: var(--red); box-shadow: 0 0 12px var(--red); }
  @keyframes pulse {
    0% { transform: scale(0.95); opacity: 0.85; }
    50% { transform: scale(1.2); opacity: 1; }
    100% { transform: scale(0.95); opacity: 0.85; }
  }
  .brand-title h1 { font-size: 1.35rem; font-weight: 700; letter-spacing: -0.02em; }
  .brand-sub { font-size: 0.86rem; color: var(--muted); margin-top: 2px; }

  .banner-meta {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: 14px;
  }
  .meta-pill {
    background: rgba(15, 23, 42, 0.75);
    border: 1px solid var(--border);
    padding: 8px 13px;
    border-radius: 10px;
    font-size: 0.84rem;
  }
  .meta-pill strong { color: #fff; }

  .btn-group { display: flex; gap: 10px; flex-wrap: wrap; }
  button.ctrl-btn {
    cursor: pointer;
    border: 1px solid #3b82f6;
    background: linear-gradient(135deg, #2563eb, #1d4ed8);
    color: #fff;
    font-weight: 600;
    font-size: 0.88rem;
    padding: 10px 16px;
    border-radius: 10px;
    transition: all 0.15s ease;
    display: inline-flex;
    align-items: center;
    gap: 6px;
  }
  button.ctrl-btn:hover { filter: brightness(1.12); transform: translateY(-1px); }
  button.ctrl-btn:disabled { opacity: 0.55; cursor: wait; }
  button.ctrl-btn.secondary {
    background: #1e293b;
    border-color: #475569;
  }
  button.ctrl-btn.warn {
    background: linear-gradient(135deg, #d97706, #b45309);
    border-color: #f59e0b;
  }
  button.ctrl-btn.success {
    background: linear-gradient(135deg, #059669, #047857);
    border-color: #10b981;
  }

  /* Plain-Greek How It Works Bar */
  .explainer-box {
    background: rgba(59, 130, 246, 0.08);
    border: 1px solid rgba(59, 130, 246, 0.3);
    border-radius: 12px;
    padding: 13px 18px;
    margin-bottom: 18px;
    font-size: 0.9rem;
    color: #dbeafe;
    display: flex;
    flex-wrap: wrap;
    justify-content: space-between;
    align-items: center;
    gap: 10px;
  }

  /* Grid Layouts */
  .grid-5 {
    display: grid;
    grid-template-columns: repeat(auto-fit, minmax(230px, 1fr));
    gap: 14px;
    margin-bottom: 18px;
  }
  .grid-2 {
    display: grid;
    grid-template-columns: repeat(auto-fit, minmax(460px, 1fr));
    gap: 16px;
    margin-bottom: 18px;
  }
  .card {
    background: var(--bg-card);
    border: 1px solid var(--border);
    border-radius: 13px;
    padding: 16px 18px;
    box-shadow: 0 4px 16px rgba(0,0,0,0.28);
  }
  .card-label {
    font-size: 0.8rem;
    text-transform: uppercase;
    letter-spacing: 0.04em;
    color: var(--muted);
    margin-bottom: 6px;
  }
  .card-val {
    font-size: 1.65rem;
    font-weight: 800;
    letter-spacing: -0.02em;
  }
  .card-sub {
    font-size: 0.8rem;
    color: var(--muted);
    margin-top: 6px;
  }

  .section-title {
    font-size: 1.15rem;
    font-weight: 700;
    margin: 22px 0 12px;
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 10px;
    border-bottom: 1px solid var(--border);
    padding-bottom: 8px;
  }
  .section-title span.sub {
    font-size: 0.84rem;
    font-weight: 400;
    color: var(--muted);
  }

  /* Badges */
  .badge {
    display: inline-block;
    padding: 3px 9px;
    border-radius: 6px;
    font-size: 0.76rem;
    font-weight: 700;
    letter-spacing: 0.02em;
  }
  .badge-green { background: var(--green-bg); color: #34d399; border: 1px solid rgba(16,185,129,0.35); }
  .badge-red { background: var(--red-bg); color: #fb7185; border: 1px solid rgba(244,63,94,0.35); }
  .badge-yellow { background: var(--yellow-bg); color: #fbbf24; border: 1px solid rgba(245,158,11,0.35); }
  .badge-blue { background: var(--blue-bg); color: #60a5fa; border: 1px solid rgba(59,130,246,0.35); }
  .badge-purple { background: rgba(139,92,246,0.16); color: #c4b5fd; border: 1px solid rgba(139,92,246,0.35); }

  /* Coin Radar Cards */
  .coin-card {
    background: var(--bg-card);
    border: 1px solid var(--border);
    border-radius: 14px;
    padding: 18px;
    display: flex;
    flex-direction: column;
    gap: 13px;
  }
  .coin-header {
    display: flex;
    justify-content: space-between;
    align-items: flex-start;
    border-bottom: 1px solid var(--border);
    padding-bottom: 11px;
  }
  .coin-title {
    display: flex;
    align-items: center;
    gap: 10px;
  }
  .coin-symbol {
    font-size: 1.45rem;
    font-weight: 800;
    color: #fff;
  }
  .coin-price {
    font-size: 1.45rem;
    font-weight: 800;
    color: #38bdf8;
    text-align: right;
  }
  .metrics-grid {
    display: grid;
    grid-template-columns: repeat(4, 1fr);
    gap: 8px;
  }
  .metric-box {
    background: var(--bg-card-alt);
    border: 1px solid rgba(255,255,255,0.05);
    border-radius: 8px;
    padding: 7px 9px;
  }
  .metric-box .k { font-size: 0.72rem; color: var(--muted); }
  .metric-box .v { font-size: 0.92rem; font-weight: 700; margin-top: 2px; }

  /* Progress / Imbalance Bars */
  .bar-wrap {
    background: #1e293b;
    height: 10px;
    border-radius: 6px;
    overflow: hidden;
    position: relative;
    margin-top: 5px;
  }
  .bar-fill-green { background: linear-gradient(90deg, #059669, #10b981); height: 100%; }
  .bar-fill-red { background: linear-gradient(90deg, #e11d48, #f43f5e); height: 100%; }
  .bar-fill-blue { background: linear-gradient(90deg, #2563eb, #06b6d4); height: 100%; }

  .layer-list {
    display: flex;
    flex-direction: column;
    gap: 7px;
    background: rgba(15, 23, 42, 0.65);
    border: 1px solid var(--border);
    border-radius: 10px;
    padding: 11px 13px;
    font-size: 0.83rem;
  }
  .layer-row {
    display: flex;
    justify-content: space-between;
    align-items: center;
    gap: 8px;
    border-bottom: 1px dashed rgba(255,255,255,0.06);
    padding-bottom: 5px;
  }
  .layer-row:last-child { border-bottom: none; padding-bottom: 0; }

  .trigger-box {
    background: rgba(16, 185, 129, 0.08);
    border: 1px solid rgba(16, 185, 129, 0.28);
    border-radius: 9px;
    padding: 10px 12px;
    font-size: 0.84rem;
  }
  .trigger-box strong { color: #34d399; }

  /* Active Strategies & 5 Upgrades Panel */
  .upgrades-grid {
    display: grid;
    grid-template-columns: repeat(auto-fit, minmax(275px, 1fr));
    gap: 12px;
    margin-bottom: 18px;
  }
  .upgrade-card {
    background: var(--bg-card);
    border: 1px solid var(--border);
    border-left: 4px solid var(--blue);
    border-radius: 10px;
    padding: 13px 15px;
  }
  .upgrade-card h4 { font-size: 0.94rem; margin-bottom: 5px; color: #fff; }
  .upgrade-card p { font-size: 0.82rem; color: var(--muted); }

  /* Tables & Logs */
  table.data-table {
    width: 100%;
    border-collapse: collapse;
    font-size: 0.85rem;
  }
  table.data-table th, table.data-table td {
    padding: 10px 12px;
    text-align: left;
    border-bottom: 1px solid var(--border);
  }
  table.data-table th {
    color: var(--muted);
    font-weight: 600;
    text-transform: uppercase;
    font-size: 0.75rem;
    background: var(--bg-card-alt);
  }
  table.data-table tr:hover { background: rgba(255,255,255,0.02); }

  .log-container {
    max-height: 360px;
    overflow-y: auto;
    font-family: "SFMono-Regular", Consolas, "Liberation Mono", Menlo, monospace;
    font-size: 0.8rem;
    display: flex;
    flex-direction: column;
    gap: 6px;
  }
  .log-item {
    background: var(--bg-card-alt);
    border: 1px solid rgba(255,255,255,0.05);
    border-radius: 8px;
    padding: 8px 11px;
  }
  .log-item .gr {
    color: #93c5fd;
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
    font-weight: 600;
    margin-bottom: 3px;
    font-size: 0.83rem;
  }
  .log-item .raw { color: var(--muted); word-break: break-all; }

  .toast {
    position: fixed;
    bottom: 22px;
    right: 22px;
    background: #1e293b;
    border: 1px solid #3b82f6;
    color: #fff;
    padding: 12px 18px;
    border-radius: 10px;
    box-shadow: 0 10px 25px rgba(0,0,0,0.5);
    display: none;
    z-index: 9999;
    font-size: 0.9rem;
  }
  .plan-table { width:100%; border-collapse:collapse; font-size:0.86rem; }
  .plan-table th, .plan-table td { padding:6px 8px; border-bottom:1px solid rgba(148,163,184,0.15); text-align:right; }
  .plan-table th:first-child, .plan-table td:first-child { text-align:left; }
  .pos { color:#34d399; } .neg { color:#fb7185; } .muted { color:#94a3b8; font-size:0.78rem; }
  .instr { border:1px solid rgba(148,163,184,0.25); border-radius:10px; padding:10px 12px; margin-bottom:10px; }
  .instr.todo { border-color:rgba(251,191,36,0.6); background:rgba(251,191,36,0.06); }
  .instr.oldi { opacity:0.55; }
  .instr ol { margin:6px 0 6px 18px; padding:0; font-size:0.85rem; }
  .pill { display:inline-block; padding:2px 9px; border-radius:999px; font-size:0.75rem; font-weight:700; color:#0b1220; }
</style>
</head>
<body>
<div class="container">

  <!-- TOP BANNER -->
  <div class="top-banner">
    <div class="brand-title">
      <div id="statusDot" class="pulse-dot"></div>
      <div>
        <h1>HYPERLIQUID MAINNET — LIVE TRADING DASHBOARD</h1>
        <div class="brand-sub" id="statusBannerSub">Φόρτωση δεδομένων πραγματικού χρόνου...</div>
      </div>
    </div>

    <div class="banner-meta">
      <div class="meta-pill">Κατάσταση: <strong id="botStatusText">—</strong></div>
      <div class="meta-pill">Πού τρέχει: <strong id="hostLabel">—</strong></div>
      <div class="meta-pill">Τελευταίος Έλεγχος: <strong id="lastCycleTime">—</strong></div>
      <div class="meta-pill">Επόμενος Κύκλος (60s): <strong id="nextCycleCountdown">—</strong></div>
    </div>

    <div class="btn-group">
      <button class="ctrl-btn" id="btnCheckNow" onclick="triggerCheckNow()">🔄 Ανανέωση Τώρα (Run Check Now)</button>
      <button class="ctrl-btn warn" id="btnToggleBot" onclick="toggleBotPause()">⏸️ Παύση / ▶️ Εκκίνηση Bot</button>
    </div>
  </div>

  <!-- RASPBERRY PI ZERO W HARDWARE & RPI CONNECT TELEMETRY BAR -->
  <div id="piHwBanner" class="explainer-box" style="background: rgba(16, 185, 129, 0.09); border-color: rgba(16, 185, 129, 0.35);">
    <div style="display:flex; flex-wrap:wrap; align-items:center; gap:14px;">
      <span>🍓 <strong>Τηλεμετρία Raspberry Pi Zero W (24/7 Headless):</strong></span>
      <span class="badge badge-green" id="piTempBadge">🌡️ CPU: —°C</span>
      <span class="badge badge-blue" id="piRamBadge">🧠 RAM: — / — MB</span>
      <span class="badge badge-purple" id="piUptimeBadge">⏱️ Uptime: —</span>
      <span class="badge badge-yellow" id="piWifiBadge">📶 Wi-Fi: — dBm (Power-Save OFF)</span>
      <span class="badge badge-blue" id="piLanBadge">🌐 LAN: —</span>
    </div>
    <div id="rpiConnectBox" style="font-size:0.84rem;"></div>
  </div>

  <!-- PLAIN GREEK EXPLAINER -->
  <div class="explainer-box">
    <div>
      <strong>💡 Πώς λειτουργεί σε απλά Ελληνικά:</strong>
      Το Bot είναι <strong>100% αυτόνομο πρόγραμμα Python (Zero-Agent, $0 κόστος AI)</strong>. Κάθε <strong>60 δευτερόλεπτα</strong> συνδέεται στο <strong>Hyperliquid</strong> (testnet από προεπιλογή· το <code>mode</code> στο config ορίζει το δίκτυο) και στα Coinbase/OKX για διασταύρωση τιμών, αναλύει τεχνικούς δείκτες + βιβλίο εντολών (L2 Orderbook) + ροή συναλλαγών (CVD) + το HLP Vault, και αν βρει ευκαιρία που περνάει και τα 4 φίλτρα ασφαλείας, ανοίγει θέση με <strong>αυτόματο On-Chain Stop-Loss & Take-Profit</strong>.
    </div>
    <div style="font-size:0.82rem; color:#93c5fd;">
      Αυτόματη ανανέωση οθόνης κάθε <strong>5 δευτερόλεπτα</strong>
    </div>
  </div>

  <!-- PLAN_V2: 4-sleeve plan -->
  <div id="planSection">
    <div class="section-title"><div>🧭 Πλάνο: Bot / BTC / HLP + Dip</div><div class="sub" id="planUpdated">—</div></div>
    <div class="grid-2">
      <div class="card"><div class="card-label">💼 Πού είναι τα λεφτά</div><div id="planMoney">—</div></div>
      <div class="card"><div class="card-label">📈 Επιδόσεις (με αφαίρεση καταθέσεων)</div><div id="planPerf">—</div></div>
    </div>
    <div class="grid-2" style="margin-top:12px;">
      <div class="card"><div class="card-label">🎯 Σήματα πάτου (Dip ladder) & BTC πυρήνας</div><div id="planSignals">—</div></div>
      <div class="card"><div class="card-label">📝 Οδηγίες για σένα <span id="planPending"></span></div><div id="planInstr">—</div></div>
    </div>
    <div class="card" id="planClosedCard" style="margin-top:12px; display:none;"><div class="card-label">🗄️ Αρχείο: κλειστές θέσεις (μετράνε στο συνολικό P&amp;L)</div><div id="planClosed">—</div></div>
  </div>

  <!-- 5 ACCOUNT & RISK CARDS -->
  <div class="grid-5">
    <div class="card">
      <div class="card-label">💰 Κεφαλαιο Bot (perp sleeve)</div>
      <div class="card-val" id="eqVal" style="color:#34d399;">$—</div>
      <div class="card-sub">Διαθέσιμο προς ανάληψη: <strong id="cashVal">$—</strong></div>
    </div>
    <div class="card">
      <div class="card-label">🏆 Κορυφη Bot sleeve (χωρις μεταφορες)</div>
      <div class="card-val" id="peakVal">$—</div>
      <div class="card-sub">Αρχή Ημέρας (UTC): <strong id="dayStartVal">$—</strong></div>
    </div>
    <div class="card">
      <div class="card-label">🛡️ Ημερησιο Οριο Drawdown (5%)</div>
      <div class="card-val" id="dailyFloorVal" style="color:#fbbf24;">$—</div>
      <div class="card-sub">Τρέχον Ημερήσιο DD: <strong id="dailyDdPct">0.00%</strong> / 5.0%</div>
    </div>
    <div class="card">
      <div class="card-label">🚨 Τελικη Ασπιδα Κεφαλαιου (15% Floor)</div>
      <div class="card-val" id="totalFloorVal" style="color:#fb7185;">$—</div>
      <div class="card-sub">Τρέχον Συνολικό DD: <strong id="totalDdPct">0.00%</strong> / 15.0%</div>
    </div>
    <div class="card">
      <div class="card-label">🌐 Συνολικη Εικονα Αγορας (Cross-Market)</div>
      <div class="card-val" id="breadthVal" style="color:#38bdf8;">—% Bull</div>
      <div class="card-sub" id="btcRegimeSub">BTC 1h: — | HLP Vault: —</div>
    </div>
  </div>

  <!-- EQUITY EVOLUTION: DAY / WEEK / MONTH / YEAR & 3.2" TFT CONTROLS -->
  <div class="section-title">
    <div>📈 Εξέλιξη Κεφαλαίου (Ημέρα / Εβδομάδα / Μήνας / Έτος) & Οθόνη 3.2" Pi</div>
    <div style="display:flex; gap:6px; flex-wrap:wrap;">
      <button class="ctrl-btn" style="padding:5px 10px; font-size:0.78rem;" onclick="setTftMode(1)">🖥️ 1: Αρχική οθόνη</button>
      <button class="ctrl-btn" style="padding:5px 10px; font-size:0.78rem;" onclick="setTftMode(2)">🌤️ 2: Καιρός</button>
      <button class="ctrl-btn warn" style="padding:5px 10px; font-size:0.78rem;" onclick="setTftMode(3)">🌙 3: Οθόνη OFF</button>
      <button class="ctrl-btn" style="padding:5px 10px; font-size:0.78rem;" onclick="setTftRotate()">🔄 Περιστροφή 180°</button>
    </div>
  </div>
  <div class="grid-4" style="display:grid; grid-template-columns:repeat(auto-fit, minmax(200px, 1fr)); gap:12px; margin-bottom:18px;">
    <div class="card">
      <div class="card-label">📅 ΗΜΕΡΑ (24 ΩΡΕΣ)</div>
      <div class="card-val" id="perfDayVal">$—</div>
      <div class="card-sub">Βάση Ημέρας: <strong id="perfDayRef">$—</strong></div>
    </div>
    <div class="card">
      <div class="card-label">📆 ΕΒΔΟΜΑΔΑ (7 ΗΜΕΡΕΣ)</div>
      <div class="card-val" id="perfWeekVal">$—</div>
      <div class="card-sub">Βάση 7ημέρου: <strong id="perfWeekRef">$—</strong></div>
    </div>
    <div class="card">
      <div class="card-label">🗓️ ΜΗΝΑΣ (30 ΗΜΕΡΕΣ)</div>
      <div class="card-val" id="perfMonthVal">$—</div>
      <div class="card-sub">Βάση 30ημέρου: <strong id="perfMonthRef">$—</strong></div>
    </div>
    <div class="card">
      <div class="card-label">🏆 ΕΤΟΣ / ΣΥΝΟΛΟ (ALL-TIME)</div>
      <div class="card-val" id="perfYearVal">$—</div>
      <div class="card-sub">Κεφάλαιο που μπήκε: <strong id="perfYearRef">$419.60</strong></div>
    </div>
  </div>

  <!-- OPEN POSITIONS & ON-CHAIN STOPS -->
  <div class="section-title">
    <div>📌 Ανοιχτές Θέσεις & On-Chain Προστασία (Stop-Loss / Take-Profit στο Hyperliquid)</div>
    <span class="sub" id="openPosCountBadge">0 Ανοιχτές Θέσεις</span>
  </div>
  <div id="openPositionsContainer" style="margin-bottom: 18px;"></div>

  <!-- 4 COINS LIVE RADAR -->
  <div class="section-title">
    <div>📡 Ζωντανό Ραντάρ 4 Νομισμάτων (SOL, ETH, BTC, HYPE) — Στρατηγικές, Δείκτες & 4 Επίπεδα Φίλτρων</div>
    <span class="sub">Ζωντανές τιμές, Orderbook Imbalance (OBI), Taker Flow, HLP Vault & Επόμενο Σήμα Εισόδου</span>
  </div>
  <div class="grid-2" id="coinsRadarGrid"></div>

  <!-- ALL 5 ACTIVE STRATEGIES & RISK UPGRADES -->
  <div class="section-title">
    <div>🛡️ Ενεργές Στρατηγικές & Οι 5 Ασπίδες Εκτέλεσης / Διαχείρισης Ρίσκου (Ενσωματωμένες στο Bot)</div>
    <span class="sub">Όλα όσα συζητήσαμε είναι ενεργά στον κώδικα 24/7</span>
  </div>
  <div class="upgrades-grid">
    <div class="upgrade-card" style="border-left-color: #10b981;">
      <h4>1. Εξειδικευμένη Στρατηγική ανά Νόμισμα (Per-Coin Regime)</h4>
      <p><strong>SOL:</strong> Hybrid Regime (Donchian Breakout όταν ADX≥25, αλλιώς Bollinger+RSI) • <strong>ETH:</strong> Donchian(20) Breakout + ATR Trailing • <strong>BTC & HYPE:</strong> Bollinger Bands + RSI Mean-Reversion (αγορά σε υπερπωλημένα, πώληση σε υπεραγορασμένα).</p>
    </div>
    <div class="upgrade-card" style="border-left-color: #3b82f6;">
      <h4>2. Maker-First Post-Only (Alo) Είσοδος</h4>
      <p>Προσπαθεί πρώτα είσοδο ως <strong>Maker (Post-Only Alo)</strong> για προμήθεια μόλις <strong>0.015% (1.5 bps)</strong> αντί 0.045% Taker, με αυτόματο fallback μετά από 10s ώστε να μη χάνεται δυνατή κίνηση.</p>
    </div>
    <div class="upgrade-card" style="border-left-color: #8b5cf6;">
      <h4>3. Partial Take-Profit (50%) & Αυτόματο Breakeven</h4>
      <p>Μόλις η θέση κερδίσει <strong>+1.2x ATR</strong>, το bot κλείνει αυτόματα το <strong>50% της θέσης</strong> (κλειδώνει κέρδος) και μετακινεί το On-Chain Stop-Loss στο <strong>Breakeven (+0.06% προμήθειες)</strong> για μηδενικό ρίσκο!</p>
    </div>
    <div class="upgrade-card" style="border-left-color: #f59e0b;">
      <h4>4. Δυναμικό Μέγεθος Θέσης (Dynamic Conviction 1.0%–2.0%)</h4>
      <p>Κλιμακώνει το ρίσκο ανά συναλλαγή από <strong>1.0% έως 2.0% του κεφαλαίου</strong> όταν ευθυγραμμίζονται: CEX Basis (+0.35%), Όγκος/Funding (+0.35%), Market Breadth (+0.30%) και Behavioral Score (+0.35%).</p>
    </div>
    <div class="upgrade-card" style="border-left-color: #06b6d4;">
      <h4>5. Cascade Liquidation & Behavioral Squeeze Catcher</h4>
      <p>Ανιχνεύει μαζικά liquidations (πτώση OI ≥1% με όγκο ≥2x) και παγίδες Retail (Behavioral Score ≥52 στα άκρα Bollinger) + τοποθετεί <strong>Native On-Chain Stop-Loss & Take-Profit</strong> απευθείας στο Hyperliquid.</p>
    </div>
  </div>

  <!-- TRADE HISTORY & LIVE LOGS -->
  <div class="grid-2">
    <div class="card">
      <div class="section-title" style="margin-top:0;">
        <div>📜 Ιστορικό Συναλλαγών (trades.csv)</div>
        <span class="sub" id="tradesCountLabel">0 εγγραφές</span>
      </div>
      <div style="overflow-x:auto;">
        <table class="data-table">
          <thead>
            <tr>
              <th>Τοπική ώρα</th>
              <th>Νόμισμα</th>
              <th>Ενέργεια</th>
              <th>Τιμή ($)</th>
              <th>Μέγεθος</th>
              <th>Καθαρό PnL</th>
              <th>Αιτία / Στρατηγική</th>
            </tr>
          </thead>
          <tbody id="tradesTableBody"></tbody>
        </table>
      </div>
    </div>

    <div class="card">
      <div class="section-title" style="margin-top:0;">
        <div>⚡ Ζωντανή Ροή Ενεργειών Bot (bot.log — Τελευταίες 40 γραμμές)</div>
        <span class="sub">Με αυτόματη επεξήγηση στα Ελληνικά</span>
      </div>
      <div class="log-container" id="logFeedContainer"></div>
    </div>
  </div>

</div>

<div id="toastBox" class="toast"></div>

<script>
const STRATEGY_NAMES_GR = {
  "hybrid_regime": "Υβριδική (Trend Breakout όταν ADX≥25 / αλλιώς BB+RSI)",
  "donchian_atr": "Donchian(20) Κανάλι Breakout + ATR Trailing Stop",
  "bb_rsi_mr": "Bollinger Bands + RSI Mean-Reversion (Επιστροφή στον Μέσο Όρο)",
  "i3_breakout_1d": "I3: Ημερήσιο breakout 20 ημερών (LONG πάνω από το υψηλό 20 ημερών & EMA50, SL 2.2×ATR με trailing, TP 2.6×ATR)",
  "smart_vault_dip": "Παλιά 1h στρατηγική (μόνο διαχείριση ανοιχτών θέσεων, χωρίς νέες εισόδους)"
};

const BEH_STATE_GR = {
  "BULLISH_ABSORPTION": { label: "🟢 ΑΠΟΡΡΟΦΗΣΗ ΑΓΟΡΑΣΤΩΝ (BULLISH ABSORPTION)", cls: "badge-green" },
  "RETAIL_SHORT_TRAP": { label: "🟢 ΠΑΓΙΔΑ SHORT / ΠΙΘΑΝΟ SQUEEZE ΑΝΟΔΟΥ", cls: "badge-green" },
  "BEARISH_DISTRIBUTION": { label: "🔴 ΔΙΑΝΟΜΗ ΠΩΛΗΤΩΝ (BEARISH DISTRIBUTION)", cls: "badge-red" },
  "RETAIL_LONG_TRAP": { label: "🔴 ΠΑΓΙΔΑ LONG (RETAIL LONG TRAP — ΠΡΟΣΟΧΗ!)", cls: "badge-red" },
  "NEUTRAL": { label: "⚪ ΟΥΔΕΤΕΡΗ ΡΟΗ ΕΝΤΟΛΩΝ (NEUTRAL)", cls: "badge-blue" }
};

function escH(s) { return String(s === undefined || s === null ? "" : s).replace(/[&<>"']/g, c => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c])); }
function sgnPct(v) { const x = Number(v || 0); return `<span class="${x > 0.004 ? "pos" : (x < -0.004 ? "neg" : "")}">${x >= 0 ? "+" : ""}${x.toFixed(2)}%</span>`; }
function sgnUsd(v) { const x = Number(v || 0); return `${x >= 0 ? "+" : "-"}$${Math.abs(x).toFixed(2)}`; }
const DIP_COL = {off:"#64748b", near:"#fb923c", ready:"#fbbf24", buy:"#34d399", wait:"#a78bfa"};
function renderPlan(p) {
  const sec = document.getElementById("planSection");
  if (!p || !p.enabled) { sec.style.display = "none"; return; }
  sec.style.display = "";
  document.getElementById("planUpdated").textContent = `ενημέρωση ${p.updated_athens || "—"}`;
  let h = `<table class="plan-table"><tr><th></th><th>ποσό</th><th>πραγμ.</th><th>στόχος</th></tr>`;
  for (const r of (p.money || [])) {
    const off = !r.parked && r.target_pct !== null && r.target_pct !== undefined && Math.abs(r.actual_pct - r.target_pct) > 5;
    h += `<tr><td>${escH(r.label)}<div class="muted">${escH(r.note)}</div></td><td>$${Number(r.usd || 0).toFixed(2)}</td>` +
         `<td style="color:${off ? "#fb923c" : "inherit"}">${Number(r.actual_pct || 0).toFixed(1)}%</td><td>${r.parked ? "παρκαρισμένο" : (r.target_pct === null || r.target_pct === undefined ? "—" : Number(r.target_pct).toFixed(1) + "%")}</td></tr>`;
  }
  h += `<tr><td><strong>Σύνολο</strong></td><td><strong>$${Number(p.total || 0).toFixed(2)}</strong></td><td colspan="2" class="muted">ελεύθερο perp $${Number((p.perp || {}).free || 0).toFixed(2)}</td></tr></table>`;
  document.getElementById("planMoney").innerHTML = h;
  const closedKeys = p.closed_keys || [];
  const rows = [["bot","Bot (perp)"],["core","BTC πυρήνας"],["earn","Earn USDC"],["hlp","HLP"],["growi","Extra vault"],["dip_BTC","Dip BTC"],["dip_ETH","Dip ETH"],["total","Σύνολο"]].filter(r => !closedKeys.includes(r[0]));
  let g = `<table class="plan-table"><tr><th></th><th>αξία</th><th>ημέρα</th><th>μήνας</th><th>έτος</th><th>συνολικά</th></tr>`;
  for (const [k, lab] of rows) {
    const q = (p.perf || {})[k] || {};
    g += `<tr><td>${k === "total" ? "<strong>" + lab + "</strong>" : lab}</td><td>$${Number(q.value || 0).toFixed(2)}</td>`;
    for (const b of ["day","month","year","all"]) { const c = q[b] || {}; g += `<td>${sgnPct(c.pct)}<div class="muted">${sgnUsd(c.pnl)}</div></td>`; }
    g += `</tr>`;
  }
  g += `</table>`;
  if ((p.perf || {}).net_deposits_all) g += `<div class="muted" style="margin-top:6px;">Καθαρές καταθέσεις από την αρχή: $${Number(p.perf.net_deposits_all).toFixed(2)}</div>`;
  document.getElementById("planPerf").innerHTML = g;
  const cl = p.closed || [];
  const clCard = document.getElementById("planClosedCard");
  if (cl.length) {
    let a = `<table class="plan-table"><tr><th></th><th>άνοιγμα</th><th>κλείσιμο</th><th>κατατέθηκαν</th><th>αποσύρθηκαν</th><th>πραγματοποιημένο</th></tr>`;
    for (const z of cl) {
      a += `<tr><td>${escH(z.name || z.key)}<div class="muted">${escH(z.note || "")}</div></td><td>${escH(z.opened || "—")}</td><td>${escH(z.closed || "—")}</td>` +
           `<td>$${Number(z.basis_usd || 0).toFixed(2)}</td><td>$${Number(z.withdrawn_usd || 0).toFixed(2)}</td>` +
           `<td>${sgnPct(z.realized_pct)}<div class="muted">${sgnUsd(z.realized_pnl_usd)}</div></td></tr>`;
    }
    a += `</table>`;
    clCard.style.display = ""; document.getElementById("planClosed").innerHTML = a;
  } else { clCard.style.display = "none"; }
  let s = "";
  for (const coin of ["BTC","ETH"]) {
    const x = (p.signals || {})[coin] || {};
    s += `<div style="margin-bottom:10px;"><strong>${coin}</strong> $${Number(x.price || 0).toLocaleString("en-US",{maximumFractionDigits:0})} · ` +
         `Βαθμίδα 1 $${Number(x.tranche1 || 0).toLocaleString("en-US",{maximumFractionDigits:0})} (${x.dist_pct === null || x.dist_pct === undefined ? "—" : (x.dist_pct >= 0 ? "+" : "") + Number(x.dist_pct).toFixed(1) + "%"}) ` +
         `<span class="pill" style="background:${DIP_COL[x.status] || "#64748b"}">${escH(x.status_gr || "ανενεργό")}</span>${x.paper ? ' <span class="muted">(δοκιμή)</span>' : ""}` +
         `<div class="muted">Χαμηλό αναφοράς $${Number(x.low_ref || 0).toLocaleString("en-US",{maximumFractionDigits:0})}${x.frozen ? " (παγωμένο)" : ""} · Mayer ${x.mayer ? Number(x.mayer).toFixed(2) : "—"} · 200W MA ${x.wma200 ? "$" + Number(x.wma200).toLocaleString("en-US",{maximumFractionDigits:0}) : "—"} (${x.wma_ratio ? Number(x.wma_ratio).toFixed(2) + "×" : "—"}) · βαθμίδες ${(x.levels || []).map(v => "$" + Number(v).toLocaleString("en-US",{maximumFractionDigits:0})).join(" / ")}</div></div>`;
  }
  const c = p.core || {};
  s += `<div><strong>BTC πυρήνας</strong>: ${escH(c.status_gr || "—")} · κλείσιμο $${Number(c.close || 0).toLocaleString("en-US",{maximumFractionDigits:0})} vs SMA200 $${Number(c.sma200 || 0).toLocaleString("en-US",{maximumFractionDigits:0})} → ${c.regime === "BTC" ? "BTC" : (c.regime === "USDC" ? "USDC" : "—")}</div>`;
  s += `<div class="muted">Dip εντολές: ${p.dip_live ? "ΠΡΑΓΜΑΤΙΚΕΣ" : "δοκιμαστικές (μόνο καταγραφή)"}</div>`;
  document.getElementById("planSignals").innerHTML = s;
  document.getElementById("planPending").textContent = p.pending_todo ? `(⚠ ${p.pending_todo} εκκρεμούν)` : "";
  let ih = "";
  for (const it of (p.instructions || [])) {
    const isNew = it.status === "new";
    ih += `<div class="instr ${isNew && it.kind === "todo" ? "todo" : ""} ${isNew ? "" : "oldi"}"><div><strong>${escH(it.title)}</strong></div>` +
          `<div class="muted">${escH(it.created_athens || "")}${isNew ? "" : " · " + (it.status === "done" ? "✓ έγινε" : "απορρίφθηκε")}</div>` +
          `<ol>${(it.steps || []).map(x => "<li>" + escH(x) + "</li>").join("")}</ol>`;
    if (isNew) ih += `<button class="ctrl-btn" onclick="planAction('${escH(it.id)}','done')">✓ ${it.kind === "todo" ? "Έγινε" : "Το είδα"}</button> ` +
                     (it.kind === "todo" ? `<button class="ctrl-btn warn" onclick="planAction('${escH(it.id)}','dismiss')">✗ Απόρριψη</button>` : "");
    ih += `</div>`;
  }
  document.getElementById("planInstr").innerHTML = ih || `<div class="muted">Δεν υπάρχουν οδηγίες.</div>`;
}
async function planAction(id, action) {
  if (!confirm(action === "done" ? "Σήμανση ως «Έγινε»;" : "Απόρριψη της οδηγίας;")) return;
  try {
    const r = await fetch("/api/plan_action", {method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify({id, action})});
    const j = await r.json();
    showToast(j.message || j.status);
    fetchLiveDashboard();
  } catch (e) { showToast("⚠️ " + e); }
}
function showToast(msg) {
  const el = document.getElementById("toastBox");
  el.textContent = msg;
  el.style.display = "block";
  setTimeout(() => { el.style.display = "none"; }, 4500);
}

function fmtUsd(val, dec=2) {
  if (val === null || val === undefined || isNaN(val)) return "—";
  return "$" + Number(val).toLocaleString("en-US", { minimumFractionDigits: dec, maximumFractionDigits: dec });
}

function fmtPx(coin, val) {
  if (val === null || val === undefined || isNaN(val) || Number(val) === 0) return "—";
  const n = Number(val);
  if (coin === "BTC" || coin === "ETH") return "$" + n.toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 2 });
  return "$" + n.toLocaleString("en-US", { minimumFractionDigits: 3, maximumFractionDigits: 4 });
}

function renderOpenPositions(positions, onchainOrdersCount) {
  const box = document.getElementById("openPositionsContainer");
  const badge = document.getElementById("openPosCountBadge");
  badge.textContent = `${positions.length} Ανοιχτές Θέσεις | ${onchainOrdersCount} Ενεργές On-Chain Εντολές στο Hyperliquid`;

  if (!positions || positions.length === 0) {
    box.innerHTML = `
      <div class="card" style="display:flex; align-items:center; justify-content:space-between; flex-wrap:wrap; gap:12px; background:rgba(16,185,129,0.05); border-color:rgba(16,185,129,0.25);">
        <div>
          <strong style="color:#34d399; font-size:1rem;">✅ 100% σε Μετρητά (USDC) — Καμία Ανοιχτή Θέση αυτή τη στιγμή</strong>
          <div style="color:var(--muted); font-size:0.86rem; margin-top:3px;">
            Το Bot παρακολουθεί SOL, ETH, BTC και HYPE κάθε 60 δευτερόλεπτα. Μόλις ενεργοποιηθεί σήμα που περνάει και τα 4 φίλτρα ασφαλείας, η θέση και τα On-Chain Stop-Loss / Take-Profit θα εμφανιστούν εδώ αμέσως.
          </div>
        </div>
        <span class="badge badge-green">ΚΕΦΑΛΑΙΟ ΠΡΟΣΤΑΤΕΥΜΕΝΟ</span>
      </div>`;
    return;
  }

  let html = `<div class="grid-2">`;
  for (const p of positions) {
    const isLong = p.side === "LONG";
    const pnlColor = p.unrealized_pnl_usd >= 0 ? "#34d399" : "#fb7185";
    html += `
      <div class="card" style="border-left: 5px solid ${isLong ? '#10b981' : '#f43f5e'};">
        <div style="display:flex; justify-content:space-between; align-items:center; margin-bottom:10px;">
          <div>
            <span class="badge ${isLong ? 'badge-green' : 'badge-red'}" style="font-size:0.9rem;">${p.side} ${p.coin}</span>
            <span class="badge badge-blue" style="margin-left:6px;">${p.strategy}</span>
            ${p.tp1_done ? '<span class="badge badge-purple" style="margin-left:6px;">💎 TP1 50% ΚΛΕΙΔΩΜΕΝΟ (BREAKEVEN)</span>' : ''}
          </div>
          <div style="font-size:1.25rem; font-weight:800; color:${pnlColor};">
            ${p.unrealized_pnl_usd >= 0 ? '+' : ''}${fmtUsd(p.unrealized_pnl_usd)} (${p.unrealized_pnl_pct >= 0 ? '+' : ''}${p.unrealized_pnl_pct}%)
          </div>
        </div>
        <div class="metrics-grid">
          <div class="metric-box"><div class="k">Μέγεθος / Αξία</div><div class="v">${p.size} (${fmtUsd(p.notional_usd)})</div></div>
          <div class="metric-box"><div class="k">Τιμή Εισόδου</div><div class="v">${fmtPx(p.coin, p.entry_px)}</div></div>
          <div class="metric-box"><div class="k">Τρέχουσα Τιμή</div><div class="v">${fmtPx(p.coin, p.mid_px)}</div></div>
          <div class="metric-box"><div class="k">🛡️ On-Chain Stop-Loss</div><div class="v" style="color:#fb7185;">${fmtPx(p.coin, p.stop_px)}</div></div>
        </div>
        <div style="margin-top:8px; font-size:0.8rem; color:var(--muted); display:flex; justify-content:space-between;">
          <span>🎯 On-Chain Take-Profit: <strong style="color:#34d399;">${fmtPx(p.coin, p.tp_px)}</strong> (SL OID: ${p.sl_oid || 'Active'})</span>
          <span>Άνοιξε: ${p.opened_at_athens}</span>
        </div>
      </div>`;
  }
  html += `</div>`;
  box.innerHTML = html;
}

function renderCoinsRadar(coins, crossMarket, hlpVault) {
  const grid = document.getElementById("coinsRadarGrid");
  const order = ["SOL", "ETH", "BTC", "HYPE"];
  let html = "";

  for (const sym of order) {
    const c = coins[sym];
    if (!c) continue;

    const px = c.mid_px || c.price;
    const stratGr = STRATEGY_NAMES_GR[c.strategy] || c.strategy;
    const bState = BEH_STATE_GR[c.behavioral_state] || BEH_STATE_GR["NEUTRAL"];
    const bScore = Number(c.behavioral_score || 0);
    const bScoreColor = bScore >= 20 ? "#34d399" : (bScore <= -20 ? "#fb7185" : "#fbbf24");

    const obi15 = Number(c.obi_top15 || 0);
    const obiPct = Math.min(100, Math.max(0, Math.round((obi15 + 1) * 50)));
    const buyPct = Math.round(Number(c.taker_buy_ratio || 0.5) * 100);

    // Layer 1 status
    const extBps = Number(c.external_basis_bps || 0);
    const l1Ok = Math.abs(extBps) <= 12.0;
    // Layer 2 status
    const btcState = crossMarket.btc_impulse_state || "NEUTRAL";
    const breadth = Number(crossMarket.market_breadth_bull_pct || 50);
    // Layer 3 status
    const volRatio = Number(c.vol_ratio_1h_vs_20h || 0);
    const oiDelta = Number(c.oi_delta_pct || 0);

    html += `
      <div class="coin-card">
        <div class="coin-header">
          <div>
            <div class="coin-title">
              <span class="coin-symbol">${sym}</span>
              <span class="badge ${bState.cls}">${bState.label}</span>
            </div>
            <div style="font-size:0.8rem; color:var(--muted); margin-top:4px;">
              Στρατηγική: <strong style="color:#e2e8f0;">${stratGr}</strong>
            </div>
          </div>
          <div>
            <div class="coin-price">${fmtPx(sym, px)}</div>
            <div style="font-size:0.77rem; color:var(--muted); text-align:right;">
              Ρίσκο Πειθούς (Conviction): <strong style="color:#fbbf24;">${c.conviction_risk_pct || 1.0}%</strong>
            </div>
          </div>
        </div>

        <!-- Technical Indicators Grid -->
        <div class="metrics-grid">
          <div class="metric-box">
            <div class="k">RSI (14)</div>
            <div class="v" style="color:${c.rsi < 35 ? '#34d399' : (c.rsi > 65 ? '#fb7185' : '#fff')}">${Number(c.rsi).toFixed(1)}</div>
          </div>
          <div class="metric-box">
            <div class="k">ADX (Δύναμη Τάσης)</div>
            <div class="v">${Number(c.adx).toFixed(1)} ${c.adx >= 25 ? '🔥' : ''}</div>
          </div>
          <div class="metric-box">
            <div class="k">ATR (Μεταβλητότητα)</div>
            <div class="v">${Number(c.atr).toFixed(sym === 'BTC' ? 1 : 3)}</div>
          </div>
          <div class="metric-box">
            <div class="k">Behavioral Score</div>
            <div class="v" style="color:${bScoreColor};">${bScore > 0 ? '+' : ''}${bScore.toFixed(1)} / 100</div>
          </div>
          <div class="metric-box">
            <div class="k">Bollinger (Χαμ / Υψ)</div>
            <div class="v" style="font-size:0.8rem;">${c.bb_low} / ${c.bb_high}</div>
          </div>
          <div class="metric-box">
            <div class="k">Donchian 20 (Χαμ / Υψ)</div>
            <div class="v" style="font-size:0.8rem;">${c.dc_low} / ${c.dc_high}</div>
          </div>
          <div class="metric-box">
            <div class="k">EMA 20 / EMA 50</div>
            <div class="v" style="font-size:0.8rem;">${c.ema20} / ${c.ema50}</div>
          </div>
          <div class="metric-box">
            <div class="k">OI 1h Δ% & Funding/h</div>
            <div class="v" style="font-size:0.8rem;">${oiDelta >= 0 ? '+' : ''}${oiDelta.toFixed(2)}% | ${Number(c.funding_hourly_pct || 0).toFixed(4)}%</div>
          </div>
        </div>

        <!-- Visual Orderflow Bars -->
        <div style="display:grid; grid-template-columns: 1fr 1fr; gap:12px;">
          <div class="metric-box">
            <div style="display:flex; justify-content:space-between; font-size:0.76rem;">
              <span>📊 Βιβλίο Εντολών L2 (OBI Top-15)</span>
              <strong style="color:${obi15 >= 0 ? '#34d399' : '#fb7185'};">${obi15 >= 0 ? '+' : ''}${obi15.toFixed(2)} (Wall ${Number(c.bid_ask_wall_ratio || 1).toFixed(2)}x)</strong>
            </div>
            <div class="bar-wrap">
              <div class="${obi15 >= 0 ? 'bar-fill-green' : 'bar-fill-red'}" style="width:${obiPct}%;"></div>
            </div>
          </div>
          <div class="metric-box">
            <div style="display:flex; justify-content:space-between; font-size:0.76rem;">
              <span>⚡ Taker Αγοραστές (CVD ${fmtUsd(c.cvd_delta_usd, 0)})</span>
              <strong style="color:${buyPct >= 50 ? '#34d399' : '#fb7185'};">${buyPct}% Buy / ${100 - buyPct}% Sell</strong>
            </div>
            <div class="bar-wrap">
              <div class="bar-fill-blue" style="width:${buyPct}%;"></div>
            </div>
          </div>
        </div>

        <!-- 4 Filter Layers Status -->
        <div class="layer-list">
          <div class="layer-row">
            <span><strong>Φίλτρο 1 (Oracle & Coinbase/OKX Basis):</strong> Διαφορά τιμής από Spot/CEX</span>
            <span class="badge ${l1Ok ? 'badge-green' : 'badge-red'}">Oracle: ${c.oracle_basis_bps} bps | CEX: ${extBps} bps</span>
          </div>
          <div class="layer-row">
            <span><strong>Φίλτρο 2 (Market Breadth & BTC Impulse):</strong> Top-20 Αγορά & BTC Lead-Lag</span>
            <span class="badge ${btcState === 'NEUTRAL' ? 'badge-blue' : 'badge-yellow'}">Breadth ${breadth}% Bull | BTC: ${btcState}</span>
          </div>
          <div class="layer-row">
            <span><strong>Φίλτρο 3 (Anti-Fakeout Breakout):</strong> Όγκος 1h/20h & Θέση Κλεισίματος Κεριού</span>
            <span class="badge ${volRatio >= 1.15 ? 'badge-green' : 'badge-blue'}">Όγκος ${volRatio.toFixed(2)}x | Bar Pos: ${Math.round(Number(c.close_pos_in_bar || 0)*100)}%</span>
          </div>
          <div class="layer-row">
            <span><strong>Φίλτρο 4 (HLP Vault & Πορτοφόλια):</strong> HLP Market-Maker & Συγκέντρωση Πορτοφολιών</span>
            <span class="badge ${c.hlp_bias === 'NET_LONG' ? 'badge-green' : (c.hlp_bias === 'NET_SHORT' ? 'badge-red' : 'badge-blue')}">HLP: ${c.hlp_bias} (${fmtUsd(c.hlp_net_notional_usd, 0)}, uPnL ${fmtUsd(c.hlp_unrealized_pnl_usd, 0)}) | ${c.whale_net_dir}</span>
          </div>
          <div class="layer-row">
            <span><strong>Βάθος L2 & Ροή Πορτοφολιών:</strong> Bid/Ask Τοίχοι & Μοναδικοί Αγοραστές/Πωλητές</span>
            <span class="badge badge-purple">OBI5: ${Number(c.obi_top5 || 0).toFixed(2)} | Skew: ${c.wallet_flow_skew || "NEUTRAL"} (${c.unique_buyer_wallets ?? "—"}B / ${c.unique_seller_wallets ?? "—"}S)</span>
          </div>
          <div class="layer-row">
            <span><strong>Ανάλυση Μεγέθους Θέσης (Conviction Sizing):</strong></span>
            <span class="badge badge-yellow">${(c.conviction_breakdown || ["base(1.0%)"]).join(" + ")} = ${c.conviction_risk_pct || 1.0}% Ρίσκο</span>
          </div>
        </div>

        <!-- Plain Language Next Trigger -->
        <div class="trigger-box">
          <div>🎯 <strong>Επόμενη Συνθήκη Εισόδου (Next Trigger):</strong> ${c.next_trigger || 'Αναμονή σήματος'}</div>
          ${c.behavioral_reasons && c.behavioral_reasons.length > 0 ? `<div style="margin-top:4px; color:#93c5fd; font-size:0.79rem;">🔍 <strong>Αιτίες Order-Flow:</strong> ${c.behavioral_reasons.join(' • ')}</div>` : ''}
        </div>
      </div>`;
  }
  grid.innerHTML = html;
}

function renderTrades(trades) {
  const tbody = document.getElementById("tradesTableBody");
  document.getElementById("tradesCountLabel").textContent = `${trades.length} συναλλαγές`;
  if (!trades || trades.length === 0) {
    tbody.innerHTML = `<tr><td colspan="7" style="text-align:center; color:var(--muted);">Δεν υπάρχουν καταγεγραμμένες συναλλαγές.</td></tr>`;
    return;
  }
  let html = "";
  for (const t of trades) {
    const pnl = Number(t.realized_pnl_usdc || 0);
    const isClose = t.action === "CLOSE";
    const pnlStr = isClose ? `<strong style="color:${pnl >= 0 ? '#34d399' : '#fb7185'};">${pnl >= 0 ? '+' : ''}$${pnl.toFixed(2)}</strong>` : "— (Άνοιγμα)";
    const sideBadge = t.side === "LONG" ? "badge-green" : "badge-red";
    html += `
      <tr>
        <td style="font-size:0.78rem;">${t.timestamp_athens || t.timestamp_utc}</td>
        <td><strong>${t.coin}</strong></td>
        <td><span class="badge ${sideBadge}">${t.action} ${t.side}</span></td>
        <td>$${Number(t.price).toFixed(4)}</td>
        <td>${t.size} ($${Number(t.notional_usdc).toFixed(2)})</td>
        <td>${pnlStr}</td>
        <td style="font-size:0.78rem; color:var(--muted);">${t.reason}</td>
      </tr>`;
  }
  tbody.innerHTML = html;
}

function renderLogs(logs) {
  const box = document.getElementById("logFeedContainer");
  if (!logs || logs.length === 0) {
    box.innerHTML = `<div style="color:var(--muted);">Δεν βρέθηκαν γραμμές στο bot.log.</div>`;
    return;
  }
  let html = "";
  for (const item of logs) {
    html += `
      <div class="log-item">
        <div class="gr">${item.greek_hint}</div>
        <div class="raw">${item.raw}</div>
      </div>`;
  }
  box.innerHTML = html;
}

async function fetchLiveDashboard() {
  try {
    const res = await fetch("/api/live", { cache: "no-store" });
    const data = await res.json();
    try { renderPlan(data.plan || {}); } catch (e) { console.log(e); }

    // Raspberry Pi Zero W telemetry bar
    const pihw = data.pi_hardware || {};
    document.getElementById("piTempBadge").textContent = `🌡️ CPU: ${pihw.cpu_temp_c !== null && pihw.cpu_temp_c !== undefined ? pihw.cpu_temp_c + "°C" : "N/A"}`;
    document.getElementById("piRamBadge").textContent = `🧠 RAM: ${pihw.ram_used_mb || 0} / ${pihw.ram_total_mb || 512} MB (${pihw.ram_pct || 0}%)`;
    document.getElementById("piUptimeBadge").textContent = `⏱️ Uptime: ${pihw.uptime_str || "—"} (Load ${pihw.load_1m || 0})`;
    document.getElementById("piWifiBadge").textContent = `📶 Wi-Fi: ${pihw.wifi_signal_dbm !== null && pihw.wifi_signal_dbm !== undefined ? pihw.wifi_signal_dbm + " dBm" : "Active"} (PowerSave OFF)`;
    document.getElementById("piLanBadge").textContent = `🌐 ${pihw.dashboard_lan_url || ""}`;
    const rpiBox = document.getElementById("rpiConnectBox");
    if (pihw.rpi_connect_signin_url && pihw.rpi_connect_signin_url.startsWith("http")) {
      rpiBox.innerHTML = `<a href="${pihw.rpi_connect_signin_url}" target="_blank" style="background:#10b981;color:#fff;padding:6px 12px;border-radius:8px;text-decoration:none;font-weight:700;">🔗 Κλικ εδώ για Σύνδεση Raspberry Pi Connect</a>`;
    } else if (pihw.rpi_connect_status) {
      rpiBox.innerHTML = `<span class="badge badge-green">🔗 RPi Connect: Active</span>`;
    } else {
      rpiBox.innerHTML = `<span style="color:#93c5fd;">🔗 Raspberry Pi Connect: Έτοιμο (rpi-connect-lite)</span>`;
    }

    // Top banner
    document.getElementById("botStatusText").textContent = data.bot_status_gr;
    document.getElementById("hostLabel").textContent = data.host_label;
    document.getElementById("lastCycleTime").textContent = `${data.last_cycle_athens} (πριν ${data.heartbeat_age_sec}s)`;
    document.getElementById("nextCycleCountdown").textContent = `σε ~${data.next_cycle_in_sec} δευτερόλεπτα`;
    document.getElementById("statusBannerSub").textContent =
      `Λογαριασμός ${data.account.mode || "testnet"}: ${data.account.account_address.slice(0, 8)}...${data.account.account_address.slice(-6)} | Προφίλ: ${data.account.profile} (2x Cross Μόχλευση)`;

    const dot = document.getElementById("statusDot");
    dot.className = "pulse-dot" + (data.is_paused ? " paused" : (data.bot_status === "KILL_SWITCH" ? " danger" : ""));

    const btnToggle = document.getElementById("btnToggleBot");
    if (data.is_paused) {
      btnToggle.textContent = "▶️ Εκκίνηση Bot (Resume Trading)";
      btnToggle.className = "ctrl-btn success";
    } else {
      btnToggle.textContent = "⏸️ Παύση Bot (Pause New Entries)";
      btnToggle.className = "ctrl-btn warn";
    }

    // Account cards
    document.getElementById("eqVal").textContent = fmtUsd(data.account.equity_usdc);
    document.getElementById("cashVal").textContent = fmtUsd(data.account.withdrawable_usdc);
    document.getElementById("peakVal").textContent = fmtUsd(data.account.peak_equity_usdc);
    document.getElementById("dayStartVal").textContent = fmtUsd(data.account.day_start_equity_usdc);
    document.getElementById("dailyFloorVal").textContent = fmtUsd(data.account.daily_dd_floor_usd);
    document.getElementById("dailyDdPct").textContent = `${data.account.daily_dd_pct.toFixed(2)}%`;
    document.getElementById("totalFloorVal").textContent = fmtUsd(data.account.total_dd_floor_usd);
    document.getElementById("totalDdPct").textContent = `${data.account.total_dd_pct.toFixed(2)}%`;

    const cm = data.cross_market_regime || {};
    const hlp = data.hlp_vault_positioning || {};
    document.getElementById("breadthVal").textContent = `${cm.market_breadth_bull_pct ?? 50}% Bull (${cm.top20_bull_count ?? 10}/20)`;
    document.getElementById("btcRegimeSub").textContent =
      `BTC 1h: ${cm.btc_1h_ret_pct >= 0 ? '+' : ''}${cm.btc_1h_ret_pct ?? 0}% (${cm.btc_impulse_state || 'NEUTRAL'}) | HLP: ${fmtUsd(hlp.hlp_active_equity_usd, 0)}`;

    renderOpenPositions(data.open_positions || [], data.account.onchain_open_orders_count || 0);
    renderCoinsRadar(data.coins || {}, cm, hlp);
    renderTrades(data.trades || []);
    renderLogs(data.logs || []);
  } catch (err) {
    console.error("Dashboard refresh error:", err);
  }
}

async function renderPeriodReturns(pr) {
  if (!pr) return;
  const map = [
    ["day", "perfDayVal", "perfDayRef"],
    ["week", "perfWeekVal", "perfWeekRef"],
    ["month", "perfMonthVal", "perfMonthRef"],
    ["year", "perfYearVal", "perfYearRef"]
  ];
  for (const [k, valId, refId] of map) {
    const d = pr[k];
    const el = document.getElementById(valId);
    const refEl = document.getElementById(refId);
    if (!d || !el) continue;
    const sign = d.pnl_usd >= 0 ? "+" : "";
    el.textContent = `${sign}$${d.pnl_usd.toFixed(2)} (${sign}${d.pnl_pct.toFixed(2)}%)`;
    el.style.color = d.pnl_usd >= 0 ? "#34d399" : "#fb7185";
    if (refEl) refEl.textContent = `$${(d.ref_eq || 419.60).toFixed(2)}`;
  }
}

async function setTftMode(mode) {
  try {
    const r = await fetch("/api/tft", {method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify({mode})});
    const d = await r.json();
    showToast(d.message || "OK");
  } catch (e) {
    showToast("Σφάλμα επικοινωνίας TFT");
  }
}

async function setTftRotate() {
  try {
    const r = await fetch("/api/tft", {method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify({toggle_rotate: true})});
    const d = await r.json();
    showToast(d.message || "OK");
  } catch (e) {
    showToast("Σφάλμα περιστροφής TFT");
  }
}

async function triggerCheckNow() {
  const btn = document.getElementById("btnCheckNow");
  btn.disabled = true;
  btn.textContent = "⏳ Εκτέλεση Ελέγχου Live...";
  showToast("🔄 Γίνεται άμεσος έλεγχος Hyperliquid & ενημέρωση όλων των δεικτών...");
  try {
    const res = await fetch("/api/check_now", { method: "POST" });
    const out = await res.json();
    await fetchLiveDashboard();
    showToast(out.message || "✅ Ο έλεγχος ολοκληρώθηκε επιτυχώς!");
  } catch (e) {
    showToast("⚠️ Σφάλμα κατά τον έλεγχο: " + e);
  } finally {
    btn.disabled = false;
    btn.textContent = "🔄 Ανανέωση Τώρα (Run Check Now)";
  }
}

async function toggleBotPause() {
  const btn = document.getElementById("btnToggleBot");
  btn.disabled = true;
  try {
    const res = await fetch("/api/toggle_bot", { method: "POST" });
    const out = await res.json();
    await fetchLiveDashboard();
    showToast(out.message || "✅ Η κατάσταση του Bot ενημερώθηκε!");
  } catch (e) {
    showToast("⚠️ Σφάλμα: " + e);
  } finally {
    btn.disabled = false;
  }
}

fetchLiveDashboard();
setInterval(fetchLiveDashboard, 5000);
</script>
</body>
</html>
"""


class DashboardRequestHandler(BaseHTTPRequestHandler):
    def log_message(self, format: str, *args: Any) -> None:
        # Quiet standard HTTP logs
        pass

    def _send_json(self, payload: Dict[str, Any], status: int = 200) -> None:
        raw = json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store, no-cache, must-revalidate")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _send_html(self, html: str, status: int = 200) -> None:
        raw = html.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _presented_tokens(self) -> List[str]:
        out = []
        h = self.headers.get("X-Dashboard-Token", "")
        if h:
            out.append(h.strip())
        a = self.headers.get("Authorization", "")
        if a.lower().startswith("bearer "):
            out.append(a[7:].strip())
        q = parse_qs(urlparse(self.path).query).get("key", [])
        out.extend(v.strip() for v in q)
        try:
            c = SimpleCookie(self.headers.get("Cookie", ""))
            if AUTH_COOKIE in c:
                out.append(c[AUTH_COOKIE].value.strip())
        except Exception:
            pass
        return out

    def _is_authorized(self) -> bool:
        return any(_token_ok(t) for t in self._presented_tokens())

    def _deny(self, parsed) -> None:
        if parsed.path in ("/", "/index.html"):
            self._send_html(UNAUTHORIZED_HTML, status=401)
        else:
            self._send_json({"error": "unauthorized",
                             "message": "DASHBOARD_TOKEN required on every route"}, status=401)

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        if parsed.path in ("/", "/index.html"):
            keys = parse_qs(parsed.query).get("key", [])
            if keys and _token_ok(keys[0].strip()):
                # Valid key in URL: store it in an HttpOnly cookie, then redirect to a clean URL.
                self.send_response(302)
                self.send_header("Set-Cookie", f"{AUTH_COOKIE}={DASHBOARD_TOKEN}; Path=/; Max-Age=31536000; HttpOnly; SameSite=Strict")
                self.send_header("Location", "/")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
        if not self._is_authorized():
            self._deny(parsed)
            return
        if parsed.path in ("/", "/index.html"):
            self._send_html(DASHBOARD_HTML)
        elif parsed.path == "/pnl":
            try:
                self._send_json(PNL_CACHE.get())
            except PnlUnavailable:
                self._send_json({"error": "P&L data unavailable"}, status=503)
        elif parsed.path == "/api/live":
            self._send_json(build_live_payload())
        else:
            self._send_json({"error": "Not found"}, status=404)

    def do_POST(self) -> None:
        parsed = urlparse(self.path)
        if not self._is_authorized():
            # Rejected before reading the body or touching any state.
            self._send_json({"status": "unauthorized",
                             "message": "🔒 Απαιτείται κλειδί πρόσβασης: ανοίξτε μία φορά τον σύνδεσμο με ?key=... (Unauthorized)"},
                            status=401)
            return
        if parsed.path == "/api/check_now":
            if not _check_lock.acquire(blocking=False):
                self._send_json({"status": "busy", "message": "⏳ Ένας έλεγχος εκτελείται ήδη, παρακαλώ περιμένετε..."})
                return
            try:
                import failsafe_monitor
                snap = failsafe_monitor.collect_full_telemetry_and_enforce_sl(auto_restart=not PAUSED_FLAG_PATH.exists())
                self._send_json({
                    "status": "ok",
                    "message": f"✅ Άμεση ανανέωση από Hyperliquid ολοκληρώθηκε σε {snap.get('elapsed_ms', 0)} ms!",
                })
            except Exception as e:
                self._send_json({"status": "error", "message": f"⚠️ Σφάλμα: {e}"}, status=500)
            finally:
                _check_lock.release()
        elif parsed.path == "/api/tft":
            try:
                length = int(self.headers.get("Content-Length", "0"))
                body = json.loads(self.rfile.read(length).decode("utf-8")) if length > 0 else {}
                cur = json.loads(TFT_CTRL_PATH.read_text(encoding="utf-8")) if TFT_CTRL_PATH.exists() else {"mode": 1, "rotate": 0}
                if "mode" in body:
                    cur["mode"] = int(body["mode"])
                if body.get("toggle_rotate"):
                    cur["rotate"] = 180 if int(cur.get("rotate", 0)) == 0 else 0
                cur["updated_at"] = time.time()
                TFT_CTRL_PATH.write_text(json.dumps(cur), encoding="utf-8")
                m_lbl = {1: "1: Αρχική", 2: "2: Καιρός", 3: "3: Οθόνη OFF"}.get(cur["mode"], str(cur["mode"]))
                self._send_json({"status": "ok", "tft_ctrl": cur, "message": f"🖥️ Η οθόνη 3.2\" του Pi γύρισε σε [{m_lbl}] (Περιστροφή: {cur.get('rotate',0)}°)!"})
            except Exception as e:
                self._send_json({"status": "error", "message": f"⚠️ Σφάλμα TFT: {e}"}, status=500)
        elif parsed.path == "/api/plan_action":
            try:
                length = min(int(self.headers.get("Content-Length", "0")), 4096)
                body = json.loads(self.rfile.read(length).decode("utf-8")) if length > 0 else {}
                iid, action = str(body.get("id", ""))[:80], str(body.get("action", ""))
                items = (_read_json_file(BASE_DIR / "instructions.json", {"items": []}) or {}).get("items", [])
                if action not in ("done", "dismiss") or not any(i.get("id") == iid for i in items) or plan_mod is None:
                    self._send_json({"status": "error", "message": "⚠️ Άγνωστη οδηγία ή ενέργεια"}, status=400)
                    return
                plan_mod.append_user_action(BASE_DIR, iid, action, "web")
                self._send_json({"status": "ok", "message": "✅ Καταχωρήθηκε (" + ("Έγινε" if action == "done" else "Απόρριψη") + "). Το bot θα το περάσει στον επόμενο κύκλο."})
            except Exception as e:
                self._send_json({"status": "error", "message": f"⚠️ Σφάλμα: {e}"}, status=500)
        elif parsed.path == "/api/toggle_bot":
            try:
                if PAUSED_FLAG_PATH.exists():
                    PAUSED_FLAG_PATH.unlink()
                    import failsafe_monitor
                    failsafe_monitor.check_and_heal_bot_process(auto_restart=True)
                    msg = "▶️ Το Bot ενεργοποιήθηκε (RUNNING) και συνεχίζει κανονικά τις συναλλαγές 24/7!"
                else:
                    PAUSED_FLAG_PATH.write_text(dt.datetime.now(dt.timezone.utc).isoformat(), encoding="utf-8")
                    msg = "⏸️ Το Bot μπήκε σε Παύση (PAUSED): Συνεχίζει να προστατεύει ανοιχτές θέσεις/Stop-Loss αλλά δεν ανοίγει νέες."
                self._send_json({"status": "ok", "is_paused": PAUSED_FLAG_PATH.exists(), "message": msg})
            except Exception as e:
                self._send_json({"status": "error", "message": f"⚠️ Σφάλμα: {e}"}, status=500)
        else:
            self._send_json({"error": "Not found"}, status=404)


def main() -> None:
    if sys.stdout is None:
        sys.stdout = open(BASE_DIR / "dashboard_server.log", "a", encoding="utf-8")
    if sys.stderr is None:
        sys.stderr = open(BASE_DIR / "dashboard_server.log", "a", encoding="utf-8")
    try:
        (BASE_DIR / "dashboard.pid").write_text(str(os.getpid()), encoding="utf-8")
    except Exception:
        pass
    parser = argparse.ArgumentParser(description="Hyperliquid Live Visual Dashboard Server")
    parser.add_argument("--host", default="127.0.0.1", help="Bind host (default: 127.0.0.1). Pass 0.0.0.0 only to opt in to LAN access; every route still requires DASHBOARD_TOKEN.")
    parser.add_argument("--port", type=int, default=8765, help="Bind port (default: 8765)")
    args = parser.parse_args()

    server = ThreadingHTTPServer((args.host, args.port), DashboardRequestHandler)
    print("=" * 80)
    print(" HYPERLIQUID LIVE VISUAL DASHBOARD SERVER RUNNING")
    print(f" Open in your browser: http://{args.host}:{args.port}")
    print(" Every route requires DASHBOARD_TOKEN. Do not port-forward this port.")
    if args.host in ("0.0.0.0", "::"):
        print(" LAN bind is an explicit opt-in. Keep the token on every request.")
    print("=" * 80)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nShutting down dashboard server...")
        server.server_close()


if __name__ == "__main__":
    main()
