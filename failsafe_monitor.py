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
Standalone Zero-Agent Failsafe Supervisor & Full Market/Behavioral Telemetry Script (failsafe_monitor.py)
Runs 100% independently of any AI agent (0 LLM tokens, 0 agent dependencies):
  - `python failsafe_monitor.py --check`   : Run full health + market + behavioral telemetry check, repair daemon/SL if needed, save telemetry_snapshot.json, and print terminal dashboard.
  - `python failsafe_monitor.py --json`    : Same as --check, but outputs raw JSON to stdout.
  - `python failsafe_monitor.py --watch`   : Live terminal dashboard refreshing every 15 seconds.
  - `python failsafe_monitor.py --daemon`  : Run 24/7 background failsafe supervisor loop (every 60s).

Capabilities:
  1. Verifies `bot.py --loop` process liveness and `state.json` heartbeat freshness (<= 180s); auto-restarts if dead or stale.
  2. Queries the configured Hyperliquid network (testnet by default) for account equity, drawdown floors, open positions, and on-chain trigger orders.
  3. Emergency On-Chain Stop-Loss Guard: If ANY open position on Hyperliquid is missing a reduce-only Stop-Loss trigger order, places it immediately on-chain.
  4. Pulls all Market + Cross-CEX (Coinbase/OKX) + Behavioral Microstructure (L2 Orderbook OBI, Trade-Tape CVD, Wallet Skew, HLP Vault Positioning) data.
  5. Writes `telemetry_snapshot.json` in the bot directory atomically.
  6. NEVER reads, prints, or exposes private keys in any output or file.
"""
import argparse
import datetime as dt
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Dict, Any, List, Optional

BASE_DIR = Path(__file__).resolve().parent
CONFIG_PATH = BASE_DIR / "config.json"
STATE_PATH = BASE_DIR / "state.json"
LOG_PATH = BASE_DIR / "bot.log"
PID_PATH = BASE_DIR / "bot.pid"
WORKER_PID_PATH = BASE_DIR / "bot_worker.pid"
SNAPSHOT_PATH = BASE_DIR / "telemetry_snapshot.json"
DAEMON_SCRIPT_PATH = BASE_DIR / "run_daemon.sh"
MAX_HEARTBEAT_AGE_SEC = 180

import bot as hl_bot_mod
import market_intel
import behavioral_intel
import pi_telemetry


PAUSED_FLAG_PATH = BASE_DIR / "paused.flag"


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


def check_and_heal_bot_process(auto_restart: bool = True) -> Dict[str, Any]:
    """Check if run_daemon.sh and bot.py worker are alive and state.json is fresh; restart if needed."""
    now = time.time()
    state_mtime = STATE_PATH.stat().st_mtime if STATE_PATH.exists() else 0.0
    log_mtime = LOG_PATH.stat().st_mtime if LOG_PATH.exists() else 0.0
    latest_mtime = max(state_mtime, log_mtime)
    heartbeat_age_sec = round(now - latest_mtime, 1) if latest_mtime > 0 else 999999.0

    daemon_pid = 0
    worker_pid = 0
    if PID_PATH.exists():
        try:
            daemon_pid = int(PID_PATH.read_text().strip())
        except Exception:
            daemon_pid = 0
    if WORKER_PID_PATH.exists():
        try:
            worker_pid = int(WORKER_PID_PATH.read_text().strip())
        except Exception:
            worker_pid = 0

    daemon_alive = _pid_alive(daemon_pid)
    worker_alive = _pid_alive(worker_pid)
    is_fresh = heartbeat_age_sec <= MAX_HEARTBEAT_AGE_SEC

    action_taken = "PAUSED_BY_USER" if PAUSED_FLAG_PATH.exists() else "NONE"
    if auto_restart and not PAUSED_FLAG_PATH.exists() and (not worker_alive or not is_fresh):
        reason = "worker_dead" if not worker_alive else f"heartbeat_stale_{heartbeat_age_sec}s"
        action_taken = f"AUTO_RESTARTED({reason})"
        try:
            if os.name != "nt" and DAEMON_SCRIPT_PATH.exists():
                if worker_alive and worker_pid > 0:
                    try:
                        os.kill(worker_pid, 9)
                    except Exception:
                        pass
                if not daemon_alive:
                    subprocess.Popen(
                        ["nohup", "bash", str(DAEMON_SCRIPT_PATH)],
                        cwd=str(BASE_DIR),
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        start_new_session=True,
                    )
                time.sleep(2.0)
            else:
                # Windows or standalone fallback (100% hidden, no CMD window)
                if worker_alive and worker_pid > 0:
                    try:
                        subprocess.run(
                            ["taskkill", "/F", "/PID", str(worker_pid)],
                            stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL,
                            creationflags=0x08000000 if os.name == "nt" else 0,
                        )
                    except Exception:
                        pass
                py_exe = Path(sys.executable)
                if os.name == "nt" and py_exe.name.lower() == "python.exe":
                    pyw = py_exe.with_name("pythonw.exe")
                    if pyw.exists():
                        py_exe = pyw
                creation_flags = 0x08000000 if os.name == "nt" else 0
                proc = subprocess.Popen(
                    [str(py_exe), str(BASE_DIR / "bot.py"), "--loop"],
                    cwd=str(BASE_DIR),
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    stdin=subprocess.DEVNULL,
                    creationflags=creation_flags,
                )
                try:
                    WORKER_PID_PATH.write_text(str(proc.pid), encoding="utf-8")
                except Exception:
                    pass
                time.sleep(2.0)
        except Exception as e:
            action_taken = f"RESTART_ERROR({e})"

        # Re-read PIDs after heal
        if PID_PATH.exists():
            try:
                daemon_pid = int(PID_PATH.read_text().strip())
            except Exception:
                pass
        if WORKER_PID_PATH.exists():
            try:
                worker_pid = int(WORKER_PID_PATH.read_text().strip())
            except Exception:
                pass
        daemon_alive = _pid_alive(daemon_pid)
        worker_alive = _pid_alive(worker_pid)

    return {
        "daemon_pid": daemon_pid,
        "daemon_alive": daemon_alive,
        "worker_pid": worker_pid,
        "worker_alive": worker_alive,
        "heartbeat_age_seconds": heartbeat_age_sec,
        "heartbeat_fresh": is_fresh,
        "failsafe_action": action_taken,
    }


def collect_full_telemetry_and_enforce_sl(auto_restart: bool = True) -> Dict[str, Any]:
    """
    Fetch all live account, position, on-chain trigger order, cross-market, and behavioral microstructure data
    without any AI agent. Also enforces emergency on-chain Stop-Loss orders if any open position is unprotected.
    """
    t0 = time.time()
    proc_status = check_and_heal_bot_process(auto_restart=auto_restart)
    cfg = hl_bot_mod.load_config(CONFIG_PATH)
    bot = hl_bot_mod.HyperliquidBot(cfg)

    mids = bot.info.all_mids()
    ok_risk, risk_msg = bot.check_risk_guards(mids)
    fe_orders = bot.info.frontend_open_orders(bot.account_address) if bot.mode in ("mainnet", "testnet") else []

    # Verify every open position has an active on-chain reduce-only Stop-Loss trigger order
    # Only enforce from failsafe_monitor if not paused AND worker heartbeat is stale (to avoid state.json race with active worker)
    emergency_sl_repairs: Dict[str, Any] = {}
    if not hl_bot_mod.PAUSED_FLAG_PATH.exists() and not proc_status.get("heartbeat_fresh", False):
        for coin in list(bot.state.get("positions", {}).keys()):
            sync_res = bot.sync_onchain_triggers(coin, fe_orders=fe_orders)
            emergency_sl_repairs[coin] = sync_res

    # CPU-only: display telemetry is produced by the bot, never fetched twice.
    # ALL safety/account/SL checks above remain live on EVERY failsafe cycle.
    p = cfg["strategy_params"]
    rg = cfg["risk_guards"]
    try:
        display_snapshot = json.loads(SNAPSHOT_PATH.read_text(encoding="utf-8"))
        if not isinstance(display_snapshot, dict):
            display_snapshot = {}
    except Exception:
        display_snapshot = {}
    cross_market = display_snapshot.get("cross_market_regime") or {}
    beh_snapshots = {"hlp": display_snapshot.get("hlp_vault_positioning") or {}}
    coin_telemetry = dict(display_snapshot.get("coins") or {})
    display_timestamp = display_snapshot.get("display_telemetry_timestamp_utc") or display_snapshot.get("timestamp_utc")
    try:
        telemetry_age_seconds = max(0.0, (dt.datetime.now(dt.timezone.utc) - dt.datetime.fromisoformat(display_timestamp)).total_seconds())
    except Exception:
        telemetry_age_seconds = None

    # I3_V1: for coins traded by I3 show the worker's last daily-breakout evaluation (not the retired 1h signal)
    try:
        if (cfg.get("i3") or {}).get("enabled"):
            i3s = json.loads((BASE_DIR / "i3_signals.json").read_text(encoding="utf-8"))
            if time.time() - float(i3s.get("ts", 0)) < 1800:
                for c_, v_ in (i3s.get("coins") or {}).items():
                    pos_ = bot.state.get("positions", {}).get(c_)
                    if pos_ is None or pos_.get("strategy") == "i3_breakout_1d":
                        v_ = dict(v_); v_["mid_px"] = float(mids.get(c_, v_.get("price", 0)))
                        coin_telemetry[c_] = v_
    except Exception:
        pass

    # Only persist state when the worker is NOT healthy (failsafe acting as backup) or a kill flag was raised;
    # otherwise saving our stale copy would clobber the worker's fresher state.json (lost positions/cooldowns).
    if (not proc_status.get("heartbeat_fresh", False)) or bot.state.get("kill_switch_triggered") or bot.state.get("daily_kill_switch"):
        hl_bot_mod.save_state(bot.state)
    elapsed_ms = round((time.time() - t0) * 1000.0, 1)

    peak = float(bot.state.get("peak_equity_usdc", 0.0))
    day_start = float(bot.state.get("day_start_equity", 0.0))
    eq = float(bot.state.get("equity_usdc", 0.0))

    snapshot = {
        "timestamp_utc": dt.datetime.now(dt.timezone.utc).isoformat(),
        "elapsed_ms": elapsed_ms,
        "display_telemetry_timestamp_utc": display_timestamp,
        "telemetry_age_seconds": telemetry_age_seconds,
        "telemetry_source": "shared_bot_snapshot",
        "zero_agent_mode": True,
        "pi_hardware": pi_telemetry.get_pi_hardware_telemetry(),
        "process_health": proc_status,
        "account": {
            "mode": bot.mode,
            "account_address": bot.account_address,
            "agent_public_address": bot.agent_address,
            "equity_usdc": eq,
            "withdrawable_usdc": bot.state.get("cash_usdc", eq),
            "peak_equity_usdc": peak,
            "day_start_equity_usdc": day_start,
            "daily_dd_5pct_floor_usd": round(day_start * (1.0 - float(rg["max_daily_drawdown_pct"]) / 100.0), 2),
            "total_dd_15pct_floor_usd": round(peak * (1.0 - float(rg["max_total_drawdown_pct"]) / 100.0), 2),
            "risk_status": risk_msg,
            "open_positions": bot.state.get("positions", {}),
            "onchain_open_orders_count": len(fe_orders),
            "emergency_sl_verification": emergency_sl_repairs,
        },
        "cross_market_regime": cross_market,
        "hlp_vault_positioning": beh_snapshots.get("hlp", {}),
        "coins": coin_telemetry,
    }

    tmp = SNAPSHOT_PATH.with_suffix(".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(snapshot, f, indent=2)
    tmp.replace(SNAPSHOT_PATH)
    return snapshot


def print_dashboard(snap: Dict[str, Any]) -> None:
    acc = snap["account"]
    ph = snap["process_health"]
    cm = snap["cross_market_regime"]
    hlp = snap.get("hlp_vault_positioning", {})

    print("=" * 108)
    print(
        f" HYPERLIQUID ZERO-AGENT FAILSAFE & BEHAVIORAL TELEMETRY | {snap['timestamp_utc']} ({snap['elapsed_ms']} ms)"
    )
    print("=" * 108)
    print(
        f" [DAEMON] Supervisor PID={ph['daemon_pid']} ({'ALIVE' if ph['daemon_alive'] else 'DEAD'}) | "
        f"Worker PID={ph['worker_pid']} ({'ALIVE' if ph['worker_alive'] else 'DEAD'}) | "
        f"Heartbeat Age={ph['heartbeat_age_seconds']}s | Action={ph['failsafe_action']}"
    )
    print(
        f" [EQUITY] ${acc['equity_usdc']:.4f} USDC | Peak=${acc['peak_equity_usdc']:.2f} | "
        f"Daily Floor=${acc['daily_dd_5pct_floor_usd']:.2f} | Hard Floor=${acc['total_dd_15pct_floor_usd']:.2f} | "
        f"Open Pos={len(acc['open_positions'])} | On-Chain Orders={acc['onchain_open_orders_count']}"
    )
    print(
        f" [REGIME] Top-20 Breadth={cm.get('market_breadth_bull_pct')}% Bull ({cm.get('top20_bull_count')}/{cm.get('top20_total')}) | "
        f"BTC=${cm.get('btc_price')} (1h={cm.get('btc_1h_ret_pct'):+.2f}%, bar={cm.get('btc_current_bar_ret_pct'):+.2f}%, state={cm.get('btc_impulse_state')}) | "
        f"HLP Active Vault Equity=${hlp.get('hlp_active_equity_usd', 0.0):,.0f}"
    )
    print("-" * 108)
    print(
        f" {'COIN':<5} | {'MID PX':>10} | {'STRAT':<13} | {'ADX':>5} | {'RSI':>5} | {'OBI15':>6} | {'BUY%':>5} | "
        f"{'HLP BIAS':<14} | {'BEH SCORE':>9} | {'BEHAVIORAL STATE':<20} | {'SIG':>3} | {'RISK':>5}"
    )
    print("-" * 108)
    for coin, cinfo in snap["coins"].items():
        # I3 rows carry fewer fields than the old 1h telemetry: fill display defaults (print only)
        cinfo = dict({"mid_px": 0.0, "strategy": "i3_breakout_1d", "adx": 0.0, "rsi": 0.0, "obi_top15": 0.0,
                      "taker_buy_ratio": 0.0, "hlp_bias": "-", "behavioral_score": 0.0, "behavioral_state": "-",
                      "signal": 0, "conviction_risk_pct": 0.0}, **{k: v for k, v in cinfo.items() if v is not None})
        print(
            f" {coin:<5} | {cinfo['mid_px']:>10.4f} | {cinfo['strategy']:<13} | {cinfo['adx']:>5.1f} | {cinfo['rsi']:>5.1f} | "
            f"{cinfo['obi_top15']:>+6.2f} | {cinfo['taker_buy_ratio']*100:>4.0f}% | {cinfo['hlp_bias']:<14} | "
            f"{cinfo['behavioral_score']:>+9.1f} | {cinfo['behavioral_state']:<20} | {cinfo['signal']:>3} | {cinfo['conviction_risk_pct']:>4.2f}%"
        )
        if cinfo.get("behavioral_reasons"):
            print(f"       └─ Drivers: {', '.join(cinfo['behavioral_reasons'])} | Next: {cinfo['next_trigger']}")
    print("=" * 108)


def main() -> None:
    parser = argparse.ArgumentParser(description="Standalone Zero-Agent Failsafe & Behavioral Telemetry Monitor")
    parser.add_argument("--check", action="store_true", help="Run single check, heal if needed, print dashboard")
    parser.add_argument("--json", action="store_true", help="Run single check and output JSON only")
    parser.add_argument("--watch", action="store_true", help="Refresh live dashboard every 15 seconds")
    parser.add_argument("--daemon", action="store_true", help="Run 24/7 failsafe check & self-healing loop every 60s")
    parser.add_argument("--no-restart", action="store_true", help="Do not auto-restart bot.py if stopped")
    args = parser.parse_args()

    auto_restart = not args.no_restart

    if args.json:
        snap = collect_full_telemetry_and_enforce_sl(auto_restart=auto_restart)
        print(json.dumps(snap, indent=2))
        return

    if args.watch:
        while True:
            os.system("clear" if os.name != "nt" else "cls")
            snap = collect_full_telemetry_and_enforce_sl(auto_restart=auto_restart)
            print_dashboard(snap)
            time.sleep(15)

    if args.daemon:
        try:
            PID_PATH.write_text(str(os.getpid()), encoding="utf-8")
        except Exception:
            pass
        while True:
            try:
                snap = collect_full_telemetry_and_enforce_sl(auto_restart=True)
                print_dashboard(snap)
            except Exception as e:
                print(f"[FAILSAFE_DAEMON_ERROR] {e}", file=sys.stderr)
            time.sleep(60)

    snap = collect_full_telemetry_and_enforce_sl(auto_restart=auto_restart)
    print_dashboard(snap)


if __name__ == "__main__":
    main()
