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
Hyperliquid Modular Trading Bot (testnet by default / mainnet / paper simulation)
Profile C: 24/7 execution across BTC, ETH, SOL, HYPE with per-coin regime strategies,
zero-AI-cost on-chain Volume/OI/Funding Hype filter, strict drawdown kill-switches,
native on-chain reduce-only trigger Stop-Loss (and Take-Profit) orders on Hyperliquid,
15s HTTP timeouts on every SDK/REST call, and a 45s POSIX SIGALRM cycle watchdog.
Never prints or logs private keys.
"""
import argparse
import csv
import datetime as dt
import json
import logging
import math
import os
import signal
import sys
import time
from pathlib import Path
from typing import Dict, Any, Optional, Tuple, List

from pathlib import Path as _VPath
_vdir = _VPath(__file__).resolve().parent / "vendor"
if _vdir.exists() and str(_vdir) not in sys.path:
    sys.path.insert(0, str(_vdir))
import eth_account
import requests
from dotenv import load_dotenv
from hyperliquid.exchange import Exchange
from hyperliquid.info import Info
from hyperliquid.utils import constants
import strategies
import market_intel
import behavioral_intel
import pi_telemetry
import carry as carry_mod
import plan as plan_mod  # PLAN_V2: 4-sleeve plan (bot perp / BTC core / HLP / Growi + dip ladder)
import i3_strategy  # I3_V1: daily 20-day breakout (replaces the 1h strategy for NEW entries)

BASE_DIR = Path(__file__).resolve().parent
CONFIG_PATH = BASE_DIR / "config.json"
STATE_PATH = BASE_DIR / "state.json"
TRADES_CSV_PATH = BASE_DIR / "trades.csv"
ENV_PATH = BASE_DIR / ".env"
LOG_PATH = BASE_DIR / "bot.log"
SNAPSHOT_PATH = BASE_DIR / "telemetry_snapshot.json"
PAUSED_FLAG_PATH = BASE_DIR / "paused.flag"
WORKER_PID_PATH = BASE_DIR / "bot_worker.pid"

HTTP_TIMEOUT_SECONDS = 15.0
CYCLE_ALARM_SECONDS = 55
PLAN_ALARM_SECONDS = 50  # separate watchdog budget for the plan pass (daily heavy work ~10-20 s on a Pi Zero)
PLAN_STATE_PATH = BASE_DIR / "plan_state.json"
I3_SIGNALS_PATH = BASE_DIR / "i3_signals.json"  # I3_V1: last I3 evaluation (read by TFT/dashboard/failsafe)
TRIGGER_UPDATE_THRESHOLD_PCT = 0.1  # Replace on-chain trigger order only if stop_px/tp_px moves > 0.1%

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[
        logging.FileHandler(LOG_PATH),
        logging.StreamHandler(sys.stdout),
    ],
)
logger = logging.getLogger("hl_bot")


class CycleTimeoutError(TimeoutError):
    """Raised by SIGALRM if a single evaluation cycle exceeds CYCLE_ALARM_SECONDS."""


def _sigalrm_handler(signum: int, frame: Any) -> None:
    raise CycleTimeoutError(f"Bot cycle exceeded {CYCLE_ALARM_SECONDS}s hard timeout")


def _set_alarm(seconds: int) -> None:
    if hasattr(signal, "SIGALRM"):
        signal.alarm(seconds)


def load_config(path: Path = CONFIG_PATH) -> Dict[str, Any]:
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def save_state(state: Dict[str, Any], path: Path = STATE_PATH) -> None:
    state["updated_at"] = dt.datetime.now(dt.timezone.utc).isoformat()
    tmp = path.with_suffix(".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f, indent=2)
    tmp.replace(path)


def load_state(cfg: Dict[str, Any], path: Path = STATE_PATH) -> Dict[str, Any]:
    today_str = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d")
    init_eq = float(cfg.get("paper_initial_equity_usdc", 0.0) or 0.0)
    if path.exists():
        with open(path, "r", encoding="utf-8") as f:
            state = json.load(f)
        state["mode"] = cfg.get("mode", "testnet")
        if state.get("current_day_utc") != today_str:
            state["current_day_utc"] = today_str
            state["day_start_equity"] = state.get("equity_usdc", init_eq)
            state["daily_kill_switch"] = False
        state["day_date"] = state.get("current_day_utc", today_str)
        return state

    state = {
        "mode": cfg.get("mode", "testnet"),
        "profile": cfg.get("profile", "Profile C"),
        "created_at": dt.datetime.now(dt.timezone.utc).isoformat(),
        "updated_at": dt.datetime.now(dt.timezone.utc).isoformat(),
        "current_day_utc": today_str,
        "cash_usdc": init_eq,
        "equity_usdc": init_eq,
        "peak_equity_usdc": init_eq,
        "day_start_equity": init_eq,
        "kill_switch_triggered": False,
        "daily_kill_switch": False,
        "kill_switch_reason": None,
        "positions": {},  # coin -> {side, size, entry_px, stop_px, tp_px, strategy, sl_oid, tp_oid, opened_at}
    }
    save_state(state, path)
    return state


def notify_webhook(event_type: str, payload: Dict[str, Any]) -> bool:
    """
    Send an immediate event notification to the webhook in HL_WEBHOOK_URL
    whenever a trade opens, closes, hits partial TP / breakeven, reconciles an on-chain trigger fill,
    or triggers a drawdown kill-switch.
    Reloads .env dynamically so updates to HL_WEBHOOK_URL / HL_WEBHOOK_SECRET take effect immediately.
    """
    try:
        load_dotenv(ENV_PATH, override=True)
        url = (os.getenv("HL_WEBHOOK_URL") or "").strip()
        secret = (os.getenv("HL_WEBHOOK_SECRET") or "").strip()
        if not url:
            logger.info(f"Webhook event queued ({event_type}), waiting for HL_WEBHOOK_URL in .env")
            return False

        headers = {"Content-Type": "application/json"}
        if secret:
            if secret.lower().startswith("authorization:"):
                _, val = secret.split(":", 1)
                headers["Authorization"] = val.strip()
            elif secret.lower().startswith("bearer "):
                headers["Authorization"] = secret
            else:
                headers["Authorization"] = f"Bearer {secret}"
                headers["X-Webhook-Key"] = secret
                headers["X-Webhook-Secret"] = secret

        body = {
            "event_type": event_type,
            "timestamp_utc": dt.datetime.now(dt.timezone.utc).isoformat(),
            "bot": "Hyperliquid Bot (Profile C)",
            "data": payload,
        }
        resp = requests.post(url, json=body, headers=headers, timeout=10.0)
        logger.info(f"Webhook notification sent ({event_type}): HTTP {resp.status_code}")
        return 200 <= resp.status_code < 300
    except Exception as e:
        logger.warning(f"Webhook notification failed ({event_type}): {e}")
        return False


def append_trade_csv(row: Dict[str, Any], path: Path = TRADES_CSV_PATH) -> None:
    fieldnames = [
        "timestamp_utc",
        "mode",
        "strategy",
        "coin",
        "action",
        "side",
        "size",
        "price",
        "notional_usdc",
        "fee_usdc",
        "realized_pnl_usdc",
        "stop_px",
        "tp_px",
        "reason",
        "equity_after_usdc",
    ]
    # Serialize bot/failsafe writers and deduplicate the on-chain closing OID.
    # No historical CSV rewrite, trading/order/position logic is untouched.
    import fcntl
    import re
    with open(path, "a+", newline="", encoding="utf-8") as f:
        fcntl.flock(f.fileno(), fcntl.LOCK_EX)
        oid = re.search(r"oid=(\d+)", str(row.get("reason", "")))
        if row.get("action") == "CLOSE" and oid:
            f.seek(0)
            for existing in csv.DictReader(f):
                old_oid = re.search(r"oid=(\d+)", str(existing.get("reason", "")))
                if existing.get("action") == "CLOSE" and existing.get("coin") == row.get("coin") and old_oid and old_oid.group(1) == oid.group(1):
                    return
        f.seek(0, 2)
        empty = f.tell() == 0
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        if empty:
            writer.writeheader()
        writer.writerow({k: row.get(k, "") for k in fieldnames})
        f.flush()
    notify_webhook(f"TRADE_{row.get('action', 'EVENT')}", row)


class HyperliquidBot:
    def __init__(self, cfg: Dict[str, Any]):
        load_dotenv(ENV_PATH)
        self.cfg = cfg
        self.mode = cfg.get("mode", "testnet")
        self.account_address = os.getenv("HL_ACCOUNT_ADDRESS") or cfg.get("account_address")
        self.agent_address = os.getenv("HL_AGENT_ADDRESS")
        self._agent_key = os.getenv("HL_AGENT_PRIVATE_KEY")

        self.api_url = (
            constants.TESTNET_API_URL if self.mode == "testnet" else constants.MAINNET_API_URL
        )
        self.info: Info = None  # type: ignore
        self.exchange: Optional[Exchange] = None
        self.meta: Dict[str, Any] = {}
        self.sz_decimals: Dict[str, int] = {}
        self.init_clients()
        self.state = load_state(cfg)
        self._plan = None
        self._i3_ctx: Dict[str, Any] = {}   # I3_V1: coin -> (day_ms, DayContext)
        self._i3_slot = None
        self._i3_last: Dict[str, Any] = {}
        if (cfg.get("i3") or {}).get("enabled"):
            _p = i3_strategy.merged_cfg(cfg.get("i3") or {})
            _miss = [c for c in _p["coins"] if c not in cfg.get("allowed_coins", [])]
            logger.info(f"[I3] C2 universe: {len(_p['coins'])} coins {','.join(_p['coins'])} | max_open_positions={_p['max_open_positions']}"
                        + (f" | NOT in allowed_coins (ignored): {','.join(_miss)}" if _miss else ""))
        if self.plan_enabled() and (cfg.get("carry") or {}).get("enabled"):
            # the carry sleeve also trades UBTC (@142) and would collide with the BTC core sleeve
            logger.error("PLAN_V2: carry sleeve must stay disabled while the plan is enabled -> forcing carry.enabled=false")
            cfg["carry"]["enabled"] = False
        # Delta-neutral carry sleeve (spot long + perp short); main strategy keeps priority
        self.carry = carry_mod.CarrySleeve(self, notify_fn=notify_webhook, logger=logger, save_state_fn=save_state)

    def init_clients(self) -> None:
        """Initialize or re-initialize Info and Exchange HTTP clients with strict 15s timeout and skip_ws=True."""
        try:
            if getattr(self, "info", None) is not None and hasattr(self.info, "session"):
                self.info.session.close()
            if getattr(self, "exchange", None) is not None and hasattr(self.exchange, "session"):
                self.exchange.session.close()
        except Exception:
            pass

        empty_spot_meta = {"universe": [], "tokens": []}
        self.info = Info(
            self.api_url,
            skip_ws=True,
            spot_meta=empty_spot_meta,
            timeout=HTTP_TIMEOUT_SECONDS,
        )
        self.info.timeout = HTTP_TIMEOUT_SECONDS
        self.meta = self.info.meta()
        self.sz_decimals = {
            asset["name"]: int(asset["szDecimals"]) for asset in self.meta.get("universe", [])
        }

        if self.mode in ("mainnet", "testnet"):
            if not self._agent_key or not self.account_address:
                raise RuntimeError("Missing HL_AGENT_PRIVATE_KEY or HL_ACCOUNT_ADDRESS in .env")
            agent_wallet = eth_account.Account.from_key(self._agent_key)
            self.exchange = Exchange(
                agent_wallet,
                self.api_url,
                meta=self.meta,
                spot_meta=empty_spot_meta,
                account_address=self.account_address,
                timeout=HTTP_TIMEOUT_SECONDS,
            )
            self.exchange.timeout = HTTP_TIMEOUT_SECONDS

    def round_px(self, coin: str, px: float) -> float:
        """
        Format a perp price according to Hyperliquid rules:
        5 significant figures and at most (6 - szDecimals) decimal places.
        """
        if px <= 0:
            return 0.0
        sz_dec = self.sz_decimals.get(coin, 4)
        max_dec = max(0, 6 - sz_dec)
        return round(float(f"{px:.5g}"), max_dec)

    def round_sz(self, coin: str, sz: float) -> float:
        sz_dec = self.sz_decimals.get(coin, 4)
        return round(float(sz), sz_dec)

    def cancel_coin_open_orders(self, coin: str, only_oids: Optional[List[int]] = None) -> None:
        """Cancel open orders for `coin` (or specific oids) on Hyperliquid."""
        if self.mode not in ("mainnet", "testnet") or self.exchange is None:
            return
        try:
            fe_orders = self.info.frontend_open_orders(self.account_address)
            for o in fe_orders:
                if o.get("coin") == coin:
                    oid = int(o["oid"])
                    if only_oids is None or oid in only_oids:
                        res = self.exchange.cancel(coin, oid)
                        logger.info(f"[{self.mode}] Canceled order oid={oid} on {coin}: {res}")
        except Exception as e:
            logger.warning(f"Failed canceling open orders for {coin}: {e}")

    def sync_onchain_triggers(self, coin: str, fe_orders: Optional[List[Dict[str, Any]]] = None) -> Dict[str, Any]:
        """
        Ensure the open position in `coin` has a live native reduce-only Stop-Loss trigger order
        (and reduce-only Take-Profit trigger order if tp_px > 0) sitting on the Hyperliquid book.
        If stop_px or tp_px moved by more than TRIGGER_UPDATE_THRESHOLD_PCT (0.1%), replace the order.
        """
        result: Dict[str, Any] = {"coin": coin, "sl_status": "none", "tp_status": "none"}
        if self.mode not in ("mainnet", "testnet") or self.exchange is None or PAUSED_FLAG_PATH.exists():
            return result

        pos = self.state["positions"].get(coin)
        if not pos:
            return result

        if fe_orders is None:
            fe_orders = self.info.frontend_open_orders(self.account_address)

        side = pos["side"]  # "LONG" or "SHORT"
        is_buy_close = (side == "SHORT")
        expected_side_code = "B" if is_buy_close else "A"
        sz = self.round_sz(coin, float(pos["size"]))
        stop_px_raw = float(pos.get("stop_px", 0.0))
        tp_px_raw = float(pos.get("tp_px", 0.0))
        target_sl_px = self.round_px(coin, stop_px_raw) if stop_px_raw > 0 else 0.0
        target_tp_px = self.round_px(coin, tp_px_raw) if tp_px_raw > 0 else 0.0

        coin_orders = [
            o for o in fe_orders
            if o.get("coin") == coin and o.get("reduceOnly") is True and o.get("side") == expected_side_code
        ]

        sl_orders = []
        tp_orders = []
        for o in coin_orders:
            ot = str(o.get("orderType", "")).lower()
            if "stop" in ot:
                sl_orders.append(o)
            elif "take profit" in ot:
                tp_orders.append(o)

        # 1. Reconcile Stop-Loss Trigger Order
        if target_sl_px > 0:
            matched_sl = None
            if len(sl_orders) == 1:
                existing_trig = float(sl_orders[0].get("triggerPx", 0.0))
                existing_sz = float(sl_orders[0].get("sz", 0.0))
                diff_pct = abs(existing_trig - target_sl_px) / target_sl_px * 100.0
                if diff_pct <= TRIGGER_UPDATE_THRESHOLD_PCT and abs(existing_sz - sz) < 1e-6:
                    matched_sl = sl_orders[0]

            if matched_sl is not None:
                pos["sl_oid"] = int(matched_sl["oid"])
                pos["stop_px"] = float(matched_sl["triggerPx"])
                result["sl_status"] = f"kept_existing(oid={matched_sl['oid']},triggerPx={matched_sl['triggerPx']})"
            else:
                if sl_orders:
                    self.cancel_coin_open_orders(coin, [int(o["oid"]) for o in sl_orders])
                limit_px = self.round_px(coin, target_sl_px * (1.05 if is_buy_close else 0.95))
                order_type = {"trigger": {"triggerPx": target_sl_px, "isMarket": True, "tpsl": "sl"}}
                res = self.exchange.order(
                    coin,
                    is_buy_close,
                    sz,
                    limit_px,
                    order_type,
                    reduce_only=True,
                )
                logger.info(
                    f"[{self.mode}] Placed on-chain reduce-only SL trigger for {coin} ({side} sz={sz}, triggerPx={target_sl_px}, limitPx={limit_px}): {res}"
                )
                statuses = res.get("response", {}).get("data", {}).get("statuses", [])
                if statuses and "resting" in statuses[0]:
                    oid = int(statuses[0]["resting"]["oid"])
                    pos["sl_oid"] = oid
                    pos["stop_px"] = target_sl_px
                    result["sl_status"] = f"placed(oid={oid},triggerPx={target_sl_px})"
                else:
                    result["sl_status"] = f"error({res})"

        # 2. Reconcile Take-Profit Trigger Order (if target_tp_px > 0)
        if target_tp_px > 0:
            matched_tp = None
            if len(tp_orders) == 1:
                existing_trig = float(tp_orders[0].get("triggerPx", 0.0))
                existing_sz = float(tp_orders[0].get("sz", 0.0))
                diff_pct = abs(existing_trig - target_tp_px) / target_tp_px * 100.0
                if diff_pct <= TRIGGER_UPDATE_THRESHOLD_PCT and abs(existing_sz - sz) < 1e-6:
                    matched_tp = tp_orders[0]

            if matched_tp is not None:
                pos["tp_oid"] = int(matched_tp["oid"])
                pos["tp_px"] = float(matched_tp["triggerPx"])
                result["tp_status"] = f"kept_existing(oid={matched_tp['oid']},triggerPx={matched_tp['triggerPx']})"
            else:
                if tp_orders:
                    self.cancel_coin_open_orders(coin, [int(o["oid"]) for o in tp_orders])
                limit_px = self.round_px(coin, target_tp_px * (1.05 if is_buy_close else 0.95))
                order_type = {"trigger": {"triggerPx": target_tp_px, "isMarket": True, "tpsl": "tp"}}
                res = self.exchange.order(
                    coin,
                    is_buy_close,
                    sz,
                    limit_px,
                    order_type,
                    reduce_only=True,
                )
                logger.info(
                    f"[{self.mode}] Placed on-chain reduce-only TP trigger for {coin} ({side} sz={sz}, triggerPx={target_tp_px}, limitPx={limit_px}): {res}"
                )
                statuses = res.get("response", {}).get("data", {}).get("statuses", [])
                if statuses and "resting" in statuses[0]:
                    oid = int(statuses[0]["resting"]["oid"])
                    pos["tp_oid"] = oid
                    pos["tp_px"] = target_tp_px
                    result["tp_status"] = f"placed(oid={oid},triggerPx={target_tp_px})"
                else:
                    result["tp_status"] = f"error({res})"
        else:
            if tp_orders:
                self.cancel_coin_open_orders(coin, [int(o["oid"]) for o in tp_orders])
            pos["tp_oid"] = None

        save_state(self.state)
        return result

    def ensure_leverage_configured(self) -> Dict[str, Any]:
        """Set cross leverage on Hyperliquid for all active coins."""
        results = {}
        if self.mode in ("mainnet", "testnet") and self.exchange is not None:
            lev = int(self.cfg["risk_guards"].get("exchange_leverage_int", 2))
            carry_coin = self.carry.current_perp_coin() if getattr(self, "carry", None) is not None and self.carry.is_active() else None
            for coin in self.cfg.get("active_coins", ["SOL", "ETH", "BTC", "HYPE"]):
                if coin == carry_coin:
                    logger.info(f"[{self.mode}] Leaving {coin} leverage untouched (carry sleeve holds 1x isolated hedge)")
                    continue
                try:
                    res = self.exchange.update_leverage(lev, coin, is_cross=True)
                    results[coin] = res
                    logger.info(f"[{self.mode}] Configured {lev}x cross leverage for {coin}: {res}")
                except Exception as e:
                    logger.error(f"Failed setting leverage for {coin}: {e}")
                    results[coin] = {"status": "error", "error": str(e)}
        return results

    def fetch_candles(self, coin: str, interval: str = "1h", lookback_bars: int = 220) -> strategies.CandleFrame:
        interval_ms_map = {
            "15m": 15 * 60 * 1000,
            "1h": 3600 * 1000,
            "4h": 4 * 3600 * 1000,
            "1d": 24 * 3600 * 1000,
        }
        bar_ms = interval_ms_map.get(interval, 3600 * 1000)
        end_ms = int(time.time() * 1000)
        start_ms = end_ms - lookback_bars * bar_ms
        data = self.info.candles_snapshot(coin, interval, start_ms, end_ms)
        return strategies.build_candle_frame(data)

    def fetch_all_asset_contexts(self) -> Dict[str, Dict[str, float]]:
        """
        Single zero-AI-cost REST call to `metaAndAssetCtxs` returning hourly funding %,
        24h USD volume (`dayNtlVlm`), open interest (`openInterest`), and oracle/mark premium for all coins.
        """
        ctxs_map: Dict[str, Dict[str, float]] = {}
        try:
            resp = requests.post(
                f"{self.api_url}/info",
                json={"type": "metaAndAssetCtxs"},
                timeout=HTTP_TIMEOUT_SECONDS,
            ).json()
            universe = resp[0]["universe"]
            ctxs = resp[1]
            for asset, ctx in zip(universe, ctxs):
                name = asset["name"]
                ctxs_map[name] = {
                    "funding_hourly_pct": float(ctx.get("funding") or 0.0) * 100.0,
                    "day_ntl_vlm_usd": float(ctx.get("dayNtlVlm") or 0.0),
                    "open_interest_coins": float(ctx.get("openInterest") or 0.0),
                    "premium_pct": float(ctx.get("premium") or 0.0) * 100.0,
                }
        except Exception as e:
            logger.warning(f"Could not fetch metaAndAssetCtxs: {e}")
        return ctxs_map

    def get_strategy_for_coin(self, coin: str) -> str:
        strat = self.cfg.get("strategy", "hybrid_regime")
        if strat == "per_coin":
            return self.cfg.get("coin_strategies", {}).get(coin, "hybrid_regime")
        return strat

    def compute_signal(self, coin: str, df: strategies.CandleFrame, asset_ctx: Optional[Dict[str, float]] = None) -> Dict[str, Any]:
        p = self.cfg["strategy_params"]
        rg = self.cfg["risk_guards"]
        strat = self.get_strategy_for_coin(coin)
        asset_ctx = asset_ctx or {}

        h_list = df["h"].to_list()
        l_list = df["l"].to_list()
        c_list = df["c"].to_list()
        v_list = df["v"].to_list()

        atr_s = strategies.atr(h_list, l_list, c_list, window=int(p["atr_period"]))
        adx_s = strategies.adx(h_list, l_list, c_list, window=int(p["adx_period"]))
        rsi_s = strategies.rsi(c_list, window=int(p["rsi_period"]))
        bb_l_s, bb_m_s, bb_h_s = strategies.bollinger_bands(c_list, window=int(p["bb_period"]), window_dev=float(p["bb_std"]))
        ema_f_s = strategies.ema(c_list, span=int(p["ema_fast"]))
        ema_s_s = strategies.ema(c_list, span=int(p["ema_slow"]))
        ema_200_s = strategies.ema(c_list, span=200)
        dc_l_s, _, dc_h_s = strategies.donchian_channels(h_list, l_list, window=int(p["donchian_period"]), shift=1)
        vol_ma20_s = strategies.sma(v_list, window=20)

        c = float(c_list[-1])
        atr = float(atr_s[-1])
        adx = float(adx_s[-1])
        rsi = float(rsi_s[-1])
        bb_h = float(bb_h_s[-1])
        bb_l = float(bb_l_s[-1])
        bb_m = float(bb_m_s[-1])
        dc_h = float(dc_h_s[-1])
        dc_l = float(dc_l_s[-1])
        ema_f = float(ema_f_s[-1])
        ema_s = float(ema_s_s[-1])
        ema_200 = float(ema_200_s[-1]) if not math.isnan(float(ema_200_s[-1])) else ema_s
        vol_cur = float(v_list[-1])
        vol_ma20 = float(vol_ma20_s[-1]) if float(vol_ma20_s[-1]) > 0 else 1.0
        vol_ratio = vol_cur / vol_ma20
        funding_hr = float(asset_ctx.get("funding_hourly_pct", 0.0))

        # On-chain Hype / Volume + OI + Funding state classification
        vol_spike_thresh = float(rg.get("hype_vol_spike_ratio", 2.2))
        hype_state = "normal"
        if vol_ratio >= vol_spike_thresh and c > ema_s:
            hype_state = f"bullish_vol_expansion(vol_ratio={vol_ratio:.2f}x)"
        elif vol_ratio >= vol_spike_thresh and c < ema_s:
            hype_state = f"bearish_vol_dump(vol_ratio={vol_ratio:.2f}x)"
        elif funding_hr < -0.005 and c > ema_f:
            hype_state = f"short_squeeze_hype(funding={funding_hr:.4f}%)"

        signal = 0
        reason = "neutral"
        stop_px = 0.0
        tp_px = 0.0
        trigger_desc = ""

        if strat == "hybrid_regime":
            if adx < p["adx_trend_threshold"]:
                trigger_desc = f"Range regime (ADX={adx:.1f}<25): Long if px<{bb_l:.2f} & RSI<33 (now {rsi:.1f}); Short if px>{bb_h:.2f} & RSI>67"
                if c < bb_l and rsi < p["rsi_oversold"]:
                    signal = 1
                    stop_px = c - p["atr_stop_mult"] * atr
                    tp_px = bb_m
                    reason = f"MR_long(adx={adx:.1f},rsi={rsi:.1f},c<bb_low)"
                elif c > bb_h and rsi > p["rsi_overbought"]:
                    signal = -1
                    stop_px = c + p["atr_stop_mult"] * atr
                    tp_px = bb_m
                    reason = f"MR_short(adx={adx:.1f},rsi={rsi:.1f},c>bb_high)"
            else:
                trigger_desc = f"Trend regime (ADX={adx:.1f}>=25): Long if px>{dc_h:.2f} & px>EMA50({ema_s:.2f}); Short if px<{dc_l:.2f} & px<EMA50({ema_s:.2f})"
                if c > dc_h and c > ema_s:
                    signal = 1
                    stop_px = c - p["atr_stop_mult"] * atr
                    tp_px = c + p["atr_tp_mult"] * atr
                    reason = f"Trend_breakout_long(adx={adx:.1f},c>dc_high)"
                elif c < dc_l and c < ema_s:
                    signal = -1
                    stop_px = c + p["atr_stop_mult"] * atr
                    tp_px = c - p["atr_tp_mult"] * atr
                    reason = f"Trend_breakout_short(adx={adx:.1f},c<dc_low)"
        elif strat == "donchian_atr":
            trigger_desc = f"Donchian(20) + EMA200({ema_200:.2f}) Trend Breakout: Long if px>{dc_h:.2f} & >EMA200; Short if px<{dc_l:.2f} & <EMA200"
            if c > dc_h and c > ema_200:
                signal = 1
                stop_px = c - p["atr_trail_mult"] * atr
                tp_px = 0.0
                reason = f"Donchian_long(c={c:.2f}>dc_h={dc_h:.2f},ema200={ema_200:.2f})"
            elif c < dc_l and c < ema_200:
                signal = -1
                stop_px = c + p["atr_trail_mult"] * atr
                tp_px = 0.0
                reason = f"Donchian_short(c={c:.2f}<dc_l={dc_l:.2f},ema200={ema_200:.2f})"
        elif strat == "bb_rsi_mr":
            trigger_desc = f"BB+RSI Mean Reversion: Long if px<{bb_l:.2f} & RSI<33 (now {rsi:.1f}); Short if px>{bb_h:.2f} & RSI>67"
            if c < bb_l and rsi < p["rsi_oversold"]:
                signal = 1
                stop_px = c - p["atr_stop_mult"] * atr
                tp_px = bb_m
                reason = f"BB_RSI_long(rsi={rsi:.1f})"
            elif c > bb_h and rsi > p["rsi_overbought"]:
                signal = -1
                stop_px = c + p["atr_stop_mult"] * atr
                tp_px = bb_m
                reason = f"BB_RSI_short(rsi={rsi:.1f})"
        elif strat == "ema_adx_atr":
            trigger_desc = f"EMA20/50 + ADX>20: Long if EMA20({ema_f:.2f})>EMA50({ema_s:.2f}); Short if EMA20<EMA50"
            if ema_f > ema_s and adx > 20.0:
                signal = 1
                stop_px = c - p["atr_trail_mult"] * atr
                tp_px = 0.0
                reason = f"EMA_ADX_long(adx={adx:.1f})"
            elif ema_f < ema_s and adx > 20.0:
                signal = -1
                stop_px = c + p["atr_trail_mult"] * atr
                tp_px = 0.0
                reason = f"EMA_ADX_short(adx={adx:.1f})"
        elif strat == "smart_vault_dip":
            rsi_dip = float(p.get("rsi_dip_buy", 46.0))
            o_cur = float(df.iloc[-1]["o"])
            bar_rng = max(float(df.iloc[-1]["h"]) - float(df.iloc[-1]["l"]), 1e-8)
            bar_pos = (c - float(df.iloc[-1]["l"])) / bar_rng
            trigger_desc = (
                f"SmartVault+DipLong: Long dip if RSI<{rsi_dip:.0f} (now {rsi:.1f}) & px<=BB_mid({bb_m:.2f}) "
                f"or BB_low({bb_l:.2f}) bounce or >DC_high({dc_h:.2f}); Naked breakdown shorts OFF"
            )
            # 1) Deep oversold Bollinger Band bounce
            if c <= bb_l * 1.005 and rsi <= float(p.get("rsi_oversold", 38.0)):
                signal = 1
                stop_px = c - p["atr_stop_mult"] * atr
                tp_px = max(bb_m, c + 1.8 * atr)
                reason = f"SmartDip_BB_oversold_long(rsi={rsi:.1f},c={c:.2f}<=bb_l={bb_l:.2f})"
            # 2) Uptrend / Range Pullback Dip-Buy in lower half of channel with recovering candle
            elif c <= bb_m and rsi <= rsi_dip and (c >= ema_200 * 0.985 or ema_f >= ema_s * 0.992) and (c >= o_cur or bar_pos >= 0.45):
                signal = 1
                stop_px = c - p["atr_stop_mult"] * atr
                tp_px = max(bb_h * 0.995, c + 1.8 * atr)
                reason = f"SmartDip_pullback_long(rsi={rsi:.1f}<={rsi_dip:.0f},c={c:.2f}<=bb_m={bb_m:.2f})"
            # 3) Confirmed upside breakout above Donchian High + EMA50
            elif c > dc_h and c > ema_s and rsi < float(p.get("rsi_overbought", 70.0)):
                signal = 1
                stop_px = c - p["atr_trail_mult"] * atr
                tp_px = c + p["atr_tp_mult"] * atr
                reason = f"SmartVault_breakout_long(c={c:.2f}>dc_h={dc_h:.2f})"
            # 4) Extreme Overbought Short ONLY if price > BB_high & RSI > 72 (still subject to Elite Vault consensus filter)
            elif c > bb_h * 1.003 and rsi >= float(p.get("rsi_overbought", 70.0)) + 2.0 and c < ema_200:
                signal = -1
                stop_px = c + p["atr_stop_mult"] * atr
                tp_px = bb_m
                reason = f"SmartVault_extreme_ob_short(rsi={rsi:.1f},c>{bb_h:.2f})"

        # Apply Hype / Volume / Squeeze + ADX<=35 filter to prevent fading explosive runaway trends in mean-reversion
        mr_max_adx = float(rg.get("mr_max_adx_threshold", 35.0))
        if strat == "bb_rsi_mr" and signal != 0:
            if adx > mr_max_adx:
                logger.info(f"ADX runaway trend filter blocked counter-trend {signal} on {coin} (ADX={adx:.1f} > {mr_max_adx})")
                signal = 0
                reason = f"blocked_by_high_adx({adx:.1f}>{mr_max_adx})" 
            if signal == -1 and ("bullish_vol_expansion" in hype_state or "short_squeeze_hype" in hype_state):
                logger.info(f"Hype filter blocked counter-trend SHORT on {coin} ({hype_state})")
                signal = 0
                reason = f"blocked_by_{hype_state}"
            elif signal == 1 and "bearish_vol_dump" in hype_state:
                logger.info(f"Hype filter blocked counter-dump LONG on {coin} ({hype_state})")
                signal = 0
                reason = f"blocked_by_{hype_state}"

        return {
            "coin": coin,
            "strategy": strat,
            "price": c,
            "atr": round(atr, 4),
            "adx": round(adx, 2),
            "rsi": round(rsi, 2),
            "bb_low": round(bb_l, 2),
            "bb_mid": round(bb_m, 2),
            "bb_high": round(bb_h, 2),
            "dc_low": round(dc_l, 2),
            "dc_high": round(dc_h, 2),
            "ema20": round(ema_f, 2),
            "ema50": round(ema_s, 2),
            "ema200": round(ema_200, 2),
            "vol_ratio_1h_vs_20h": round(vol_ratio, 2),
            "day_volume_usd": round(float(asset_ctx.get("day_ntl_vlm_usd", 0.0)), 0),
            "open_interest_coins": round(float(asset_ctx.get("open_interest_coins", 0.0)), 2),
            "hype_state": hype_state,
            "signal": signal,
            "stop_px": self.round_px(coin, stop_px) if stop_px > 0 else 0.0,
            "tp_px": self.round_px(coin, tp_px) if tp_px > 0 else 0.0,
            "reason": reason,
            "next_trigger": trigger_desc,
        }

    # ---- same-coin re-entry cooldown after a losing stop ----
    def _stop_cooldown_hours(self) -> float:
        try:
            return float(self.cfg.get("risk_guards", {}).get("stop_reentry_cooldown_hours", 4.0))
        except Exception:
            return 4.0

    def register_stop_cooldown(self, coin: str, net_pnl: Optional[float], close_ts: Optional[float], source: str) -> None:
        """Block new entries on `coin` for N hours after a losing stop. Profitable/flat closes never trigger it."""
        try:
            hours = self._stop_cooldown_hours()
            if hours <= 0 or net_pnl is None or float(net_pnl) >= 0:
                return
            base_ts = float(close_ts) if close_ts else time.time()
            until = base_ts + hours * 3600.0
            cds = self.state.setdefault("stop_cooldowns", {})
            prev = float(cds.get(coin, 0.0) or 0.0)
            if until > prev:
                cds[coin] = round(until, 1)
            if until > time.time():
                until_iso = dt.datetime.fromtimestamp(cds[coin], tz=dt.timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
                logger.warning(
                    f"STOP COOLDOWN set for {coin}: losing stop (net_pnl=${float(net_pnl):.4f}, {source}) -> no new {coin} entries until {until_iso} ({hours:g}h)"
                )
            save_state(self.state)
        except Exception as e:
            logger.warning(f"Could not register stop cooldown for {coin}: {e}")

    def stop_cooldown_remaining(self, coin: str) -> float:
        """Seconds of re-entry cooldown left for coin (0 if none). Expired entries are pruned."""
        cds = self.state.get("stop_cooldowns") or {}
        try:
            until = float(cds.get(coin, 0.0) or 0.0)
        except Exception:
            until = 0.0
        rem = until - time.time()
        if rem <= 0:
            if coin in cds:
                cds.pop(coin, None)
            return 0.0
        return rem

    def _last_close_fill(self, coin: str) -> Tuple[Optional[float], Optional[float]]:
        """(net_pnl, close_ts) summed over the most recent closing order's fills for coin."""
        try:
            fills = self.info.user_fills(self.account_address)
            first_oid = None
            net = 0.0
            ts = None
            for f in fills[:30]:
                if f.get("coin") != coin or "Close" not in str(f.get("dir", "")):
                    continue
                if first_oid is None:
                    first_oid = f.get("oid")
                    ts = int(f.get("time", time.time() * 1000)) / 1000.0
                if f.get("oid") != first_oid:
                    continue
                net += float(f.get("closedPnl", 0.0)) - float(f.get("fee", 0.0))
            if first_oid is None:
                return None, None
            return net, ts
        except Exception as e:
            logger.warning(f"Could not read close fills for {coin}: {e}")
            return None, None

    def reconcile_onchain_close_to_csv(self, coin: str, old_pos: Dict[str, Any], eq_after: float) -> None:
        try:
            fills = self.info.user_fills(self.account_address)
            for f in fills[:15]:
                if f.get("coin") == coin and "Close" in str(f.get("dir", "")):
                    fill_px = float(f.get("px", old_pos.get("entry_px", 0.0)))
                    fill_sz = float(f.get("sz", old_pos.get("size", 0.0)))
                    fee_usdc = float(f.get("fee", 0.0))
                    closed_pnl = float(f.get("closedPnl", 0.0))
                    net_pnl = closed_pnl - fee_usdc
                    oid = f.get("oid")
                    ts_iso = dt.datetime.fromtimestamp(int(f.get("time", time.time() * 1000)) / 1000.0, tz=dt.timezone.utc).isoformat()
                    reason_tag = f"ONCHAIN_TRIGGER_FILL(oid={oid})"
                    try:
                        if TRADES_CSV_PATH.exists() and reason_tag in TRADES_CSV_PATH.read_text(encoding="utf-8", errors="replace"):
                            logger.info(f"On-chain CLOSE for {coin} ({reason_tag}) already in trades.csv; skipping duplicate.")
                            return
                    except Exception:
                        pass
                    append_trade_csv(
                        {
                            "timestamp_utc": ts_iso,
                            "mode": self.mode,
                            "strategy": old_pos.get("strategy", self.get_strategy_for_coin(coin)),
                            "coin": coin,
                            "action": "CLOSE",
                            "side": old_pos.get("side", ""),
                            "size": fill_sz,
                            "price": round(fill_px, 4),
                            "notional_usdc": round(fill_sz * fill_px, 2),
                            "fee_usdc": round(fee_usdc, 4),
                            "realized_pnl_usdc": round(net_pnl, 4),
                            "stop_px": old_pos.get("stop_px", 0.0),
                            "tp_px": old_pos.get("tp_px", 0.0),
                            "reason": reason_tag,
                            "equity_after_usdc": round(eq_after, 2),
                        }
                    )
                    logger.info(
                        f"Reconciled on-chain CLOSE for {coin} into trades.csv: sz={fill_sz} @ {fill_px} (net_pnl=${net_pnl:.4f}, {reason_tag})"
                    )
                    return
        except Exception as e:
            logger.warning(f"Could not reconcile on-chain close fill for {coin}: {e}")

    def compute_equity_breakdown(self, perp_account_value: float, mids: Dict[str, str]) -> Dict[str, Any]:
        """
        Total equity = perp accountValue + spot USDC + spot tokens (HYPE/UBTC/...) at spot mid.
        Used for kill-switch, daily DD, sizing and dashboard. If spotClearinghouseState fails we reuse the
        last known spot balances (valued at current mids) so an API hiccup can never fake a drawdown.
        """
        spot_state = self.carry.fetch_spot_state()
        stale = False
        if spot_state is None:
            cache = self.state.get("spot_balances_cache") or {}
            if not cache.get("ts"):
                # Never seen spot balances yet: refuse to compute equity (would fake a drawdown if USDC sits in spot).
                raise RuntimeError("spotClearinghouseState unavailable and no cached spot balances; skipping cycle")
            spot_state = {"balances": cache.get("balances", [])}
            stale = True
            logger.warning("spotClearinghouseState unavailable; using cached spot balances for equity")
        else:
            self.state["spot_balances_cache"] = {"balances": spot_state.get("balances", []), "ts": time.time()}
        br = carry_mod.compute_total_equity(perp_account_value, spot_state, mids, self.carry.token_to_pair())
        br["spot_stale"] = stale
        return br

    def sync_live_equity_and_positions(self, mids: Dict[str, str]) -> float:
        if self.mode in ("mainnet", "testnet"):
            ustate = self.info.user_state(self.account_address)
            perp_av = float(ustate.get("marginSummary", {}).get("accountValue", 0.0))
            withdrawable = float(ustate.get("withdrawable", perp_av))
            breakdown = self.compute_equity_breakdown(perp_av, mids)
            eq = float(breakdown["total_equity"])
            self.state["equity_usdc"] = round(eq, 4)
            self.state["cash_usdc"] = round(withdrawable, 4)
            self.state["equity_breakdown"] = breakdown

            fe_orders_live = []
            try:
                fe_orders_live = self.info.frontend_open_orders(self.account_address)
            except Exception:
                pass
            onchain_sl_map = {}
            onchain_tp_map = {}
            for o in fe_orders_live:
                c_name = o.get("coin")
                if c_name and o.get("reduceOnly") is True and o.get("triggerPx"):
                    ot = str(o.get("orderType", "")).lower()
                    if "stop" in ot:
                        onchain_sl_map[c_name] = (float(o["triggerPx"]), int(o["oid"]))
                    elif "take profit" in ot:
                        onchain_tp_map[c_name] = (float(o["triggerPx"]), int(o["oid"]))

            live_coins = set()
            for ap in ustate.get("assetPositions", []):
                pos_data = ap.get("position", {})
                coin = pos_data.get("coin")
                szi = float(pos_data.get("szi", 0.0))
                if coin and abs(szi) > 0 and self.carry.owns_perp_position(coin, pos_data):
                    # carry sleeve hedge leg (perp short) - never adopt it as a main-strategy position
                    continue
                if coin and abs(szi) > 0:
                    live_coins.add(coin)
                    side = "LONG" if szi > 0 else "SHORT"
                    entry_px = float(pos_data.get("entryPx", mids.get(coin, 0.0)))
                    if coin not in self.state["positions"]:
                        default_sl = self.round_px(coin, entry_px * (0.975 if side == "LONG" else 1.025))
                        live_sl, live_sl_oid = onchain_sl_map.get(coin, (default_sl, None))
                        live_tp, live_tp_oid = onchain_tp_map.get(coin, (0.0, None))
                        self.state["positions"][coin] = {
                            "side": side,
                            "size": abs(szi),
                            "entry_px": round(entry_px, 6),
                            "stop_px": live_sl,
                            "tp_px": live_tp,
                            "strategy": self.get_strategy_for_coin(coin),
                            "sl_oid": live_sl_oid,
                            "tp_oid": live_tp_oid,
                            "opened_at": dt.datetime.now(dt.timezone.utc).isoformat(),
                            "reason": "adopted_from_exchange",
                        }
                    else:
                        old_entry = float(self.state["positions"][coin].get("entry_px", 0.0))
                        old_side = self.state["positions"][coin].get("side", side)
                        if old_side != side or (old_entry > 0 and abs(entry_px - old_entry) / entry_px > 0.0015) or PAUSED_FLAG_PATH.exists():
                            default_sl = self.round_px(coin, entry_px * (0.975 if side == "LONG" else 1.025))
                            live_sl, live_sl_oid = onchain_sl_map.get(coin, (default_sl, None))
                            live_tp, live_tp_oid = onchain_tp_map.get(coin, (0.0, None))
                            self.state["positions"][coin]["stop_px"] = live_sl
                            self.state["positions"][coin]["sl_oid"] = live_sl_oid
                            self.state["positions"][coin]["tp_px"] = live_tp
                            self.state["positions"][coin]["tp_oid"] = live_tp_oid
                            if old_side != side or (old_entry > 0 and abs(entry_px - old_entry) / entry_px > 0.0015):
                                self.state["positions"][coin]["tp1_hit"] = False
                        self.state["positions"][coin]["size"] = abs(szi)
                        self.state["positions"][coin]["side"] = side
                        self.state["positions"][coin]["entry_px"] = round(entry_px, 6)

            for c_key in list(self.state["positions"].keys()):
                if c_key not in live_coins:
                    old_pos = self.state["positions"][c_key]
                    logger.info(
                        f"Position in {c_key} closed on exchange (e.g. via on-chain trigger order); reconciling fill & cleaning up open orders."
                    )
                    if not PAUSED_FLAG_PATH.exists():
                        self.reconcile_onchain_close_to_csv(c_key, old_pos, eq)
                        self.cancel_coin_open_orders(c_key)
                    cd_pnl, cd_ts = self._last_close_fill(c_key)
                    if cd_ts is not None and (time.time() - cd_ts) > 6 * 3600:
                        cd_pnl = None  # stale fill from an older trade; do not attribute
                    self.register_stop_cooldown(c_key, cd_pnl, cd_ts, "on-chain trigger fill")
                    del self.state["positions"][c_key]
        else:
            unrealized = 0.0
            for coin, pos in self.state["positions"].items():
                px = float(mids.get(coin, pos["entry_px"]))
                sz = float(pos["size"])
                if pos["side"] == "LONG":
                    unrealized += (px - float(pos["entry_px"])) * sz
                else:
                    unrealized += (float(pos["entry_px"]) - px) * sz
            eq = float(self.state["cash_usdc"]) + unrealized
            self.state["equity_usdc"] = round(eq, 4)

        if self.state["equity_usdc"] > self.state.get("peak_equity_usdc", 0.0):
            self.state["peak_equity_usdc"] = self.state["equity_usdc"]
        return self.state["equity_usdc"]

    # ------------------------------------------------------------------ PLAN_V2: bot sleeve accounting
    def plan_enabled(self) -> bool:
        return bool((self.cfg.get("plan") or {}).get("enabled", False))

    def _plan_perp_view(self) -> Dict[str, Any]:
        """plan_state.json['perp'] (written by the plan pass in this same process). Fresh = < 15 min old."""
        try:
            ps = json.loads(PLAN_STATE_PATH.read_text(encoding="utf-8")).get("perp") or {}
            if time.time() - float(ps.get("ts", 0)) < 900:
                return ps
        except Exception:
            pass
        return {}

    def update_bot_sleeve(self, perp_av: float, withdrawable: float) -> Dict[str, Any]:
        """Deposit-aware index of the perp bot sleeve. Transfers in/out of perp (deposits, perp<->spot, vault
        deposits/withdrawals) are read from userNonFundingLedgerUpdates and removed, so moving money never
        looks like profit or drawdown. If the ledger read fails the index is simply not advanced this cycle."""
        bs = self.state.setdefault("bot_sleeve", {})
        now_ms = int(time.time() * 1000)
        acct = str(self.account_address or "").lower()
        if bs.get("last_av") is None:
            bs.update(idx=1.0, peak_idx=1.0, day_idx=1.0, day=None, last_av=perp_av, cursor_ms=now_ms, seen=[],
                      started=dt.datetime.now(dt.timezone.utc).isoformat())
        else:
            try:
                rows = self.info.post("/info", {"type": "userNonFundingLedgerUpdates", "user": self.account_address,
                                                "startTime": int(bs.get("cursor_ms", now_ms)) - 120000, "endTime": now_ms}) or []
                seen = list(bs.get("seen") or [])
                flows = 0.0
                for r in sorted(rows, key=lambda x: int(x.get("time", 0))):
                    h = r.get("hash") or f"{r.get('time')}-{json.dumps(r.get('delta'), sort_keys=True)}"
                    if h in seen:
                        continue
                    seen.append(h)
                    flows += plan_mod.perp_flow(plan_mod.classify_ledger(r, acct))
                old_idx = float(bs.get("idx", 1.0))
                new_idx = plan_mod.sleeve_index_step(old_idx, float(bs.get("last_av") or 0.0), perp_av, flows)
                last_av_f = float(bs.get("last_av") or 0.0)
                parked_cfg = bool(((self.cfg.get("plan") or {}).get("perp_parked") or {}).get("enabled"))
                if parked_cfg and perp_av < 1.0 and last_av_f > 1.0 and not self.state.get("positions") and \
                        abs(perp_av - flows - last_av_f) > 0.5:
                    # PERP_PARKED_V1 (20/11/2026): perp emptied while the bot holds NO positions -> the money was moved
                    # out (e.g. parked in HLP) even if the ledger row is late/missed. Never book it as a drawdown/kill.
                    logger.warning(f"[BOT_SLEEVE] perp emptied with no open positions (${last_av_f:.2f} -> ${perp_av:.2f}): "
                                   f"treated as a transfer, index unchanged")
                    flows = perp_av - last_av_f
                    new_idx = old_idx
                jump = abs(new_idx / old_idx - 1.0) if old_idx > 0 else 0.0
                if jump > 0.03 and abs(flows) < 0.01 and int(bs.get("hold_n", 0)) < 5:
                    # >3 % move in one cycle with no transfer visible yet: the ledger can lag a transfer by a few
                    # seconds -> wait up to 5 cycles before booking it as P&L (on-chain SL/TP protect meanwhile)
                    bs["hold_n"] = int(bs.get("hold_n", 0)) + 1
                    logger.info(f"[BOT_SLEEVE] unexplained perp change {jump*100:.1f}% - waiting for ledger ({bs['hold_n']}/5)")
                    raise RuntimeError("hold: waiting for ledger")
                bs["hold_n"] = 0
                bs["idx"] = new_idx
                bs["last_av"] = perp_av
                bs["cursor_ms"] = now_ms
                bs["seen"] = seen[-120:]
                if abs(flows) > 0.009:
                    bs.setdefault("flows", []).append({"ts": now_ms, "usd": round(flows, 4)})
                    del bs["flows"][:-50]
                    logger.info(f"[BOT_SLEEVE] perp transfers detected: {flows:+.2f} USDC (excluded from P&L/drawdown)")
                bs.pop("ledger_err", None)
            except Exception as e:
                if not str(e).startswith("hold:"):
                    bs["ledger_err"] = str(e)[:120]
                    logger.warning(f"[BOT_SLEEVE] ledger read failed, index not advanced this cycle: {e}")
        today = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d")
        if bs.get("day") != today:
            bs["day"] = today
            bs["day_idx"] = bs["idx"]
        bs["peak_idx"] = max(float(bs.get("peak_idx", 1.0)), float(bs["idx"]))
        pv = self._plan_perp_view()
        reserve = min(perp_av, float(pv.get("reserve", 0.0) or 0.0))
        bs["reserve"] = round(reserve, 2)
        bs["equity"] = round(max(0.0, perp_av - reserve), 4)
        bs["free_margin"] = round(max(0.0, withdrawable - reserve), 4)
        return bs

    def check_risk_guards_plan(self, mids: Dict[str, str]) -> Tuple[bool, str]:
        """PLAN_V2 risk guards: daily -5% and total -15% are measured on the BOT'S OWN perp sleeve
        (deposit/transfer-aware index), never on total equity (spot, BTC core, vaults are other sleeves)."""
        rg = self.cfg["risk_guards"]
        total_eq = self.sync_live_equity_and_positions(mids)  # also syncs positions/triggers bookkeeping
        br = self.state.get("equity_breakdown") or {}
        perp_av = float(br.get("perp_account_value", br.get("perp_av", 0.0)) or 0.0)
        if perp_av <= 0:
            perp_av = float(self.info.user_state(self.account_address).get("marginSummary", {}).get("accountValue", 0.0))
        withdrawable = float(self.state.get("cash_usdc", 0.0))
        bs = self.update_bot_sleeve(perp_av, withdrawable)
        eq = float(bs["equity"])
        idx, peak_idx, day_idx = float(bs["idx"]), float(bs["peak_idx"]), float(bs["day_idx"])
        self.state["total_equity_usdc"] = round(float(total_eq), 4)
        self.state["equity_usdc"] = round(eq, 4)  # sizing base = bot sleeve only
        # equivalent equity levels so the dashboards/TFT floors keep working
        self.state["peak_equity_usdc"] = round(eq * peak_idx / idx, 4) if idx > 0 else eq
        self.state["day_start_equity"] = round(eq * day_idx / idx, 4) if idx > 0 else eq
        today_utc_str = bs["day"]
        if self.state.get("current_day_utc") != today_utc_str:
            was_daily = bool(self.state.get("daily_kill_switch"))
            self.state["daily_kill_switch"] = False
            if not self.state.get("kill_switch_triggered") and (was_daily or "daily" in str(self.state.get("kill_switch_reason") or "").lower()):
                self.state.pop("kill_switch_reason", None)
            self.state["current_day_utc"] = today_utc_str
            self.state["day_date"] = today_utc_str
            logger.info(f"NEW UTC DAY {today_utc_str}: bot-sleeve day start ${self.state['day_start_equity']:.2f}, daily kill cleared")
            save_state(self.state)
        total_dd_pct = (1.0 - idx / peak_idx) * 100.0 if peak_idx > 0 else 0.0
        daily_dd_pct = (1.0 - idx / day_idx) * 100.0 if day_idx > 0 else 0.0
        if self.state.get("kill_switch_triggered"):
            return False, f"Total kill-switch active: {self.state.get('kill_switch_reason')}"
        if total_dd_pct >= float(rg["max_total_drawdown_pct"]):
            reason = f"Bot sleeve max drawdown breached ({total_dd_pct:.2f}% >= {rg['max_total_drawdown_pct']}%, bot equity=${eq:.2f})"
            self.state["kill_switch_triggered"] = True
            self.state["kill_switch_reason"] = reason
            logger.error(f"KILL SWITCH TRIGGERED (bot sleeve): {reason}")
            self.flatten_all_positions(mids, reason="KILL_SWITCH_TOTAL_DD")  # perp/carry only; never spot core or vaults
            notify_webhook("KILL_SWITCH_TOTAL_DD", {"reason": reason, "equity_usdc": eq, "sleeve": "bot"})
            save_state(self.state)
            return False, reason
        if daily_dd_pct >= float(rg["max_daily_drawdown_pct"]):
            reason = f"Bot sleeve daily drawdown breached ({daily_dd_pct:.2f}% >= {rg['max_daily_drawdown_pct']}%, bot equity=${eq:.2f})"
            already = bool(self.state.get("daily_kill_switch"))
            self.state["daily_kill_switch"] = True
            self.state["kill_switch_reason"] = reason
            if not already or self.state.get("daily_ks_notified_day") != today_utc_str:
                logger.warning(f"DAILY KILL SWITCH TRIGGERED (bot sleeve): {reason}")
                notify_webhook("KILL_SWITCH_DAILY_DD", {"reason": reason, "equity_usdc": eq, "sleeve": "bot"})
                self.state["daily_ks_notified_day"] = today_utc_str
            save_state(self.state)
            return False, reason
        if self.state.get("daily_kill_switch"):
            return False, f"Daily kill-switch active for {today_utc_str}"
        return True, (f"OK (bot sleeve=${eq:.2f} [perp ${perp_av:.2f}, reserved ${bs['reserve']:.2f}], daily_dd={daily_dd_pct:.2f}%/"
                      f"{rg['max_daily_drawdown_pct']}%, total_dd={total_dd_pct:.2f}%/{rg['max_total_drawdown_pct']}%, total portfolio=${total_eq:.2f})")

    def check_risk_guards(self, mids: Dict[str, str]) -> Tuple[bool, str]:
        if self.plan_enabled():
            return self.check_risk_guards_plan(mids)
        rg = self.cfg["risk_guards"]
        eq = self.sync_live_equity_and_positions(mids)
        today_utc_str = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d")
        if self.state.get("current_day_utc") != today_utc_str or self.state.get("day_date") != today_utc_str:
            prev_day = self.state.get("current_day_utc")
            was_daily = bool(self.state.get("daily_kill_switch"))
            if prev_day != today_utc_str:
                self.state["day_start_equity"] = round(float(eq), 4)
                self.state["daily_kill_switch"] = False
                ksr = str(self.state.get("kill_switch_reason") or "")
                if not self.state.get("kill_switch_triggered") and (was_daily or "daily" in ksr.lower()):
                    self.state.pop("kill_switch_reason", None)
                logger.info(
                    f"NEW UTC DAY {today_utc_str} (prev={prev_day}): day_start_equity reset to ${float(eq):.2f}, daily_kill_switch cleared (was {was_daily})"
                )
            self.state["current_day_utc"] = today_utc_str
            self.state["day_date"] = today_utc_str
            save_state(self.state)
        peak = max(float(self.state.get("peak_equity_usdc", eq)), 1e-6)
        day_start = max(float(self.state.get("day_start_equity", eq)), 1e-6)

        total_dd_pct = (peak - eq) / peak * 100.0 if peak > 0 else 0.0
        daily_dd_pct = (day_start - eq) / day_start * 100.0 if day_start > 0 else 0.0
        hard_floor_usd = peak * (1.0 - float(rg["max_total_drawdown_pct"]) / 100.0)
        daily_floor_usd = day_start * (1.0 - float(rg["max_daily_drawdown_pct"]) / 100.0)

        if self.state.get("kill_switch_triggered"):
            return False, f"Total kill-switch active: {self.state.get('kill_switch_reason')}"

        if total_dd_pct >= rg["max_total_drawdown_pct"]:
            reason = f"Max total drawdown breached ({total_dd_pct:.2f}% >= {rg['max_total_drawdown_pct']}%, equity=${eq:.2f} <= floor=${hard_floor_usd:.2f})"
            self.state["kill_switch_triggered"] = True
            self.state["kill_switch_reason"] = reason
            logger.error(f"KILL SWITCH TRIGGERED: {reason}")
            self.flatten_all_positions(mids, reason="KILL_SWITCH_TOTAL_DD")
            notify_webhook("KILL_SWITCH_TOTAL_DD", {"reason": reason, "equity_usdc": eq})
            save_state(self.state)
            return False, reason

        if daily_dd_pct >= rg["max_daily_drawdown_pct"]:
            reason = f"Max daily drawdown breached ({daily_dd_pct:.2f}% >= {rg['max_daily_drawdown_pct']}%, equity=${eq:.2f} <= daily_floor=${daily_floor_usd:.2f})"
            already_triggered = bool(self.state.get("daily_kill_switch"))
            self.state["daily_kill_switch"] = True
            self.state["kill_switch_reason"] = reason
            today_utc = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d")
            if not already_triggered or self.state.get("daily_ks_notified_day") != today_utc:
                logger.warning(f"DAILY KILL SWITCH TRIGGERED: {reason}")
                notify_webhook("KILL_SWITCH_DAILY_DD", {"reason": reason, "equity_usdc": eq})
                self.state["daily_ks_notified_day"] = today_utc
            save_state(self.state)
            return False, reason

        if self.state.get("daily_kill_switch"):
            return False, f"Daily kill-switch active for {self.state['current_day_utc']}"

        return (
            True,
            f"OK (equity=${eq:.2f}, peak=${peak:.2f}, daily_dd={daily_dd_pct:.2f}%/5.0% [floor=${daily_floor_usd:.2f}], total_dd={total_dd_pct:.2f}%/15.0% [floor=${hard_floor_usd:.2f}])",
        )

    def flatten_all_positions(self, mids: Dict[str, str], reason: str) -> None:
        for coin in list(self.state["positions"].keys()):
            px = float(mids.get(coin, self.state["positions"][coin]["entry_px"]))
            self.close_position(coin, px, reason)
        try:
            self.carry.close_for_kill_switch(mids, reason)
        except Exception as e:
            logger.error(f"Carry sleeve close on {reason} failed: {e}")

    def calculate_size(self, coin: str, entry_px: float, stop_px: float, risk_pct_override: Optional[float] = None) -> float:
        rg = self.cfg["risk_guards"]
        eq = float(self.state["equity_usdc"])
        if eq <= 0 or entry_px <= 0:
            return 0.0

        risk_pct = float(risk_pct_override) if risk_pct_override is not None else float(rg["risk_per_trade_pct"])
        risk_usdc = eq * (risk_pct / 100.0)
        stop_dist_pct = abs(entry_px - stop_px) / entry_px
        if stop_dist_pct <= 0.002:
            stop_dist_pct = 0.02

        notional_by_risk = risk_usdc / stop_dist_pct
        max_coin_notional = eq * float(rg["max_leverage"])
        current_total_notional = sum(
            float(p["size"]) * float(p["entry_px"]) for p in self.state["positions"].values()
        )
        remaining_total_notional = max(
            0.0, eq * float(rg["max_total_leverage"]) - current_total_notional
        )

        target_notional = min(notional_by_risk, max_coin_notional, remaining_total_notional)
        if self.plan_enabled():
            # PLAN_V2: margin for a new entry may only come from the bot's free perp margin (never money the
            # user was asked to move to Spot/HLP/Growi); spot and vault funds are never margin (non-unified account).
            free = float((self.state.get("bot_sleeve") or {}).get("free_margin", 0.0))
            lev = max(1.0, float(rg.get("exchange_leverage_int", 2)))
            target_notional = min(target_notional, free * 0.9 * lev)
        if target_notional < float(rg["min_order_notional_usdc"]):
            return 0.0

        raw_sz = target_notional / entry_px
        decimals = self.sz_decimals.get(coin, 4)
        factor = 10 ** decimals
        sz = math.floor(raw_sz * factor) / factor
        if sz * entry_px < float(rg["min_order_notional_usdc"]):
            return 0.0
        return sz

    def open_position(
        self, coin: str, side: str, size: float, price: float, stop_px: float, tp_px: float, strategy: str, reason: str
    ) -> None:
        if coin not in self.cfg["allowed_coins"]:
            logger.warning(f"Coin {coin} not in allowed_coins; skipping.")
            return
        if self.mode in ("mainnet", "testnet"):
            try:
                ustate_pre = self.info.user_state(self.account_address)
                for ap in ustate_pre.get("assetPositions", []):
                    pdata = ap.get("position", {})
                    if pdata.get("coin") == coin and abs(float(pdata.get("szi", 0.0))) > 0:
                        logger.info(f"[{self.mode}] On-chain duplicate-guard: {coin} position already open on exchange; skipping duplicate entry.")
                        return
            except Exception as e:
                logger.warning(f"Pre-entry duplicate check warning on {coin}: {e}")

        notional = size * price
        fee_rate = float(self.cfg["fee_bps"]["taker"]) / 10000.0
        fee_usdc = notional * fee_rate
        exec_px = price
        stop_px_rounded = self.round_px(coin, stop_px) if stop_px > 0 else 0.0
        tp_px_rounded = self.round_px(coin, tp_px) if tp_px > 0 else 0.0

        if self.mode in ("mainnet", "testnet") and self.exchange is not None:
            lev = int(self.cfg["risk_guards"].get("exchange_leverage_int", 2))
            self.exchange.update_leverage(lev, coin, is_cross=True)
            is_buy = side == "LONG"
            maker_wait = int(self.cfg["risk_guards"].get("maker_entry_wait_seconds", 10))
            rem_sz = self.round_sz(coin, size)
            maker_filled_sz = 0.0
            maker_px = price

            # Upgrade 1: Attempt Maker-First Post-Only (Alo) order at best bid (LONG) or best ask (SHORT)
            if maker_wait > 0:
                try:
                    l2 = self.info.l2_snapshot(coin)
                    levels = l2.get("levels", [[], []])
                    if is_buy and levels[0]:
                        maker_px = self.round_px(coin, float(levels[0][0]["px"]))
                    elif (not is_buy) and levels[1]:
                        maker_px = self.round_px(coin, float(levels[1][0]["px"]))
                    alo_res = self.exchange.order(
                        coin, is_buy, rem_sz, maker_px, {"limit": {"tif": "Alo"}}, reduce_only=False
                    )
                    logger.info(f"[{self.mode}] Maker Alo attempt {coin} {side} sz={rem_sz} @ {maker_px}: {alo_res}")
                    st_list = alo_res.get("response", {}).get("data", {}).get("statuses", [])
                    if st_list and "resting" in st_list[0]:
                        alo_oid = int(st_list[0]["resting"]["oid"])
                        waited = 0
                        while waited < maker_wait:
                            time.sleep(2)
                            waited += 2
                            fe = self.info.frontend_open_orders(self.account_address)
                            resting_order = next((o for o in fe if int(o.get("oid", -1)) == alo_oid), None)
                            if resting_order is None:
                                # Completely filled as Maker!
                                maker_filled_sz = rem_sz
                                rem_sz = 0.0
                                exec_px = maker_px
                                fee_rate = float(self.cfg["fee_bps"]["maker"]) / 10000.0
                                logger.info(f"[{self.mode}] Maker Alo order oid={alo_oid} on {coin} filled completely @ {maker_px}!")
                                break
                        if rem_sz > 0:
                            # Cancel remaining resting Alo order and check live position size
                            self.exchange.cancel(coin, alo_oid)
                            ustate = self.info.user_state(self.account_address)
                            live_szi = 0.0
                            for ap in ustate.get("assetPositions", []):
                                pdata = ap.get("position", {})
                                if pdata.get("coin") == coin:
                                    live_szi = abs(float(pdata.get("szi", 0.0)))
                                    if live_szi > 0:
                                        exec_px = float(pdata.get("entryPx", maker_px))
                            maker_filled_sz = live_szi
                            rem_sz = self.round_sz(coin, max(0.0, size - maker_filled_sz))
                    elif st_list and "filled" in st_list[0]:
                        filled = st_list[0]["filled"]
                        maker_filled_sz = float(filled.get("totalSz", rem_sz))
                        exec_px = float(filled.get("avgPx", maker_px))
                        rem_sz = 0.0
                        fee_rate = float(self.cfg["fee_bps"]["maker"]) / 10000.0
                except Exception as me:
                    logger.warning(f"Maker Alo attempt warning on {coin} (falling back to market_open): {me}")

            # Fallback to market_open for any remaining size (>= $11 min notional)
            if rem_sz * price >= float(self.cfg["risk_guards"].get("min_order_notional_usdc", 11.0)):
                res = self.exchange.market_open(coin, is_buy, rem_sz, None, 0.01)
                logger.info(f"[{self.mode}] market_open fallback {coin} {side} sz={rem_sz}: {res}")
                if res.get("status") != "ok" and maker_filled_sz <= 0:
                    logger.error(f"Order failed: {res}")
                    return
                statuses = res.get("response", {}).get("data", {}).get("statuses", [])
                if statuses and "error" in statuses[0] and maker_filled_sz <= 0:
                    logger.error(f"Order rejected by exchange: {statuses[0]['error']}")
                    return
                if statuses and "filled" in statuses[0]:
                    filled = statuses[0]["filled"]
                    mkt_px = float(filled.get("avgPx", price))
                    mkt_sz = float(filled.get("totalSz", rem_sz))
                    total_sz = self.round_sz(coin, maker_filled_sz + mkt_sz)
                    if total_sz > 0:
                        exec_px = (maker_filled_sz * exec_px + mkt_sz * mkt_px) / total_sz
                        size = total_sz
            elif maker_filled_sz > 0:
                size = self.round_sz(coin, maker_filled_sz)
            else:
                return

            notional = size * exec_px
            fee_usdc = notional * fee_rate
        else:
            self.state["cash_usdc"] = round(float(self.state["cash_usdc"]) - fee_usdc, 4)

        self.state["positions"][coin] = {
            "side": side,
            "size": size,
            "entry_px": round(exec_px, 6),
            "stop_px": stop_px_rounded,
            "tp_px": tp_px_rounded,
            "tp1_hit": False,
            "strategy": strategy,
            "sl_oid": None,
            "tp_oid": None,
            "opened_at": dt.datetime.now(dt.timezone.utc).isoformat(),
            "reason": reason,
        }
        save_state(self.state)

        if self.mode in ("mainnet", "testnet"):
            self.sync_onchain_triggers(coin)

        append_trade_csv(
            {
                "timestamp_utc": dt.datetime.now(dt.timezone.utc).isoformat(),
                "mode": self.mode,
                "strategy": strategy,
                "coin": coin,
                "action": "OPEN",
                "side": side,
                "size": size,
                "price": round(exec_px, 4),
                "notional_usdc": round(notional, 2),
                "fee_usdc": round(fee_usdc, 4),
                "realized_pnl_usdc": 0.0,
                "stop_px": stop_px_rounded,
                "tp_px": tp_px_rounded,
                "reason": reason,
                "equity_after_usdc": round(self.state["equity_usdc"], 2),
            }
        )
        logger.info(
            f"OPEN {side} {coin} [{strategy}]: sz={size} @ {exec_px:.4f} (notional=${notional:.2f}, SL={stop_px_rounded}, TP={tp_px_rounded}, reason={reason})"
        )

    def check_partial_tp_and_breakeven(self, coin: str, mid_px: float, atr: float) -> bool:
        """
        Upgrade 2B: Asymmetric Profit Locking — Close 75% at +1.5x ATR (or 100% if position is too small to split above $12 min notional),
        and move the remaining 25% runner Stop-Loss to a +0.30x ATR profit cushion above entry.
        """
        pos = self.state["positions"].get(coin)
        if not pos or pos.get("tp1_hit") or atr <= 0:
            return False

        rg = self.cfg["risk_guards"]
        tp1_mult = float(rg.get("tp1_atr_mult", 1.5))
        close_frac = float(rg.get("tp1_close_fraction", 0.75))
        cushion_mult = float(rg.get("tp1_profit_cushion_atr_mult", 0.30))
        be_buf = float(rg.get("breakeven_fee_buffer_pct", 0.08)) / 100.0
        min_notional = float(rg.get("min_order_notional_usdc", 12.0))

        side = pos["side"]
        entry_px = float(pos["entry_px"])
        cur_sz = float(pos["size"])

        reached_tp1 = (
            (side == "LONG" and mid_px >= entry_px + tp1_mult * atr)
            or (side == "SHORT" and mid_px <= entry_px - tp1_mult * atr)
        )
        if not reached_tp1:
            return False

        # Compute cushioned profit stop price (entry +/- max(fee_buffer, 0.30 * ATR))
        if side == "LONG":
            be_stop_raw = max(entry_px * (1.0 + be_buf), entry_px + cushion_mult * atr)
        else:
            be_stop_raw = min(entry_px * (1.0 - be_buf), entry_px - cushion_mult * atr)
        be_stop = self.round_px(coin, be_stop_raw)

        # Determine optimal partial close size (target 75%, or max split leaving >= $12.50, or 100% if total < $25)
        close_sz = self.round_sz(coin, cur_sz * close_frac)
        rem_sz = self.round_sz(coin, cur_sz - close_sz)
        if rem_sz * mid_px < min_notional and cur_sz * mid_px >= (2.0 * min_notional + 1.0):
            # Adjust split so remaining runner is just above min_notional ($12.50)
            target_rem = (min_notional + 0.5) / mid_px
            rem_sz = self.round_sz(coin, target_rem)
            close_sz = self.round_sz(coin, max(0.0, cur_sz - rem_sz))

        if close_sz * mid_px >= min_notional and rem_sz * mid_px >= min_notional:
            if self.mode in ("mainnet", "testnet") and self.exchange is not None:
                is_buy_close = (side == "SHORT")
                res = self.exchange.market_open(coin, is_buy_close, close_sz, None, 0.01)
                logger.info(f"[{self.mode}] Partial TP1 ({close_frac*100:.0f}% sz={close_sz}) on {coin}: {res}")
                statuses = res.get("response", {}).get("data", {}).get("statuses", [])
                exec_px = mid_px
                if statuses and "filled" in statuses[0]:
                    exec_px = float(statuses[0]["filled"].get("avgPx", mid_px))
                fee_usdc = close_sz * exec_px * (float(self.cfg["fee_bps"]["taker"]) / 10000.0)
                gross_pnl = (exec_px - entry_px) * close_sz if side == "LONG" else (entry_px - exec_px) * close_sz
                net_pnl = gross_pnl - fee_usdc
                pos["size"] = rem_sz
                append_trade_csv(
                    {
                        "timestamp_utc": dt.datetime.now(dt.timezone.utc).isoformat(),
                        "mode": self.mode,
                        "strategy": pos.get("strategy", self.get_strategy_for_coin(coin)),
                        "coin": coin,
                        "action": "PARTIAL_TP1",
                        "side": side,
                        "size": close_sz,
                        "price": round(exec_px, 4),
                        "notional_usdc": round(close_sz * exec_px, 2),
                        "fee_usdc": round(fee_usdc, 4),
                        "realized_pnl_usdc": round(net_pnl, 4),
                        "stop_px": be_stop,
                        "tp_px": pos.get("tp_px", 0.0),
                        "reason": f"TP1_75PCT_AT_{tp1_mult}xATR_AND_PROFIT_STOP",
                        "equity_after_usdc": round(self.state["equity_usdc"], 2),
                    }
                )
        else:
            # Position notional is too small (<$25) to split into two valid orders: close 100% at +1.5x ATR to bank full win!
            logger.info(
                f"[{coin}] Reached +{tp1_mult}x ATR profit on compact position (${cur_sz*mid_px:.2f}); closing 100% to lock in full profit."
            )
            self.close_position(coin, mid_px, f"TP1_FULL_PROFIT_AT_{tp1_mult}xATR")
            return True

        if side == "LONG" and be_stop > float(pos["stop_px"]):
            pos["stop_px"] = be_stop
        elif side == "SHORT" and be_stop < float(pos["stop_px"]):
            pos["stop_px"] = be_stop

        pos["tp1_hit"] = True
        save_state(self.state)
        return True

    def close_position(self, coin: str, price: float, reason: str) -> None:
        pos = self.state["positions"].get(coin)
        if not pos:
            return
        side = pos["side"]
        size = float(pos["size"])
        entry_px = float(pos["entry_px"])
        strategy = pos.get("strategy", self.get_strategy_for_coin(coin))
        exec_px = price

        if self.mode in ("mainnet", "testnet") and self.exchange is not None:
            self.cancel_coin_open_orders(coin)
            res = self.exchange.market_close(coin)
            logger.info(f"[{self.mode}] market_close {coin}: {res}")
            if res and res.get("status") == "ok":
                statuses = res.get("response", {}).get("data", {}).get("statuses", [])
                if statuses and "filled" in statuses[0]:
                    exec_px = float(statuses[0]["filled"].get("avgPx", price))

        notional = size * exec_px
        fee_rate = float(self.cfg["fee_bps"]["taker"]) / 10000.0
        fee_usdc = notional * fee_rate
        gross_pnl = (exec_px - entry_px) * size if side == "LONG" else (entry_px - exec_px) * size
        net_pnl = gross_pnl - fee_usdc

        if self.mode == "paper_sim":
            self.state["cash_usdc"] = round(float(self.state["cash_usdc"]) + gross_pnl - fee_usdc, 4)
            self.state["equity_usdc"] = round(float(self.state["cash_usdc"]), 4)

        del self.state["positions"][coin]
        save_state(self.state)
        append_trade_csv(
            {
                "timestamp_utc": dt.datetime.now(dt.timezone.utc).isoformat(),
                "mode": self.mode,
                "strategy": strategy,
                "coin": coin,
                "action": "CLOSE",
                "side": side,
                "size": size,
                "price": round(exec_px, 4),
                "notional_usdc": round(notional, 2),
                "fee_usdc": round(fee_usdc, 4),
                "realized_pnl_usdc": round(net_pnl, 4),
                "stop_px": pos.get("stop_px", 0.0),
                "tp_px": pos.get("tp_px", 0.0),
                "reason": reason,
                "equity_after_usdc": round(self.state["equity_usdc"], 2),
            }
        )
        logger.info(
            f"CLOSE {side} {coin} [{strategy}]: sz={size} @ {exec_px:.4f} (net_pnl=${net_pnl:.4f}, reason={reason})"
        )
        if reason == "STOP_LOSS":
            self.register_stop_cooldown(coin, net_pnl, time.time(), "bot STOP_LOSS close")

    # ------------------------------------------------------------------ PLAN_V2: plan pass + spot adapter
    def _plan_spot_ok(self, pair: str) -> bool:
        """Register the plan's spot pair (@142 UBTC/USDC, @151 UETH/USDC) on the SDK after verifying it via spotMeta."""
        reg = getattr(self, "_plan_pairs", None)
        if reg is None:
            reg = self._plan_pairs = {}
        if pair in reg:
            return reg[pair]
        want = {}
        pc = plan_mod.deep_merge(plan_mod.DEFAULT_PLAN_CFG, self.cfg.get("plan", {}))
        for c in [pc["core"]] + list(pc["dip"]["coins"].values()):
            want[c["pair"]] = c["token"]
        ok = False
        try:
            sm = self.info.spot_meta()
            toks = {t["index"]: t for t in sm.get("tokens", [])}
            for u in sm.get("universe", []):
                if u.get("name") == pair:
                    b, q = u["tokens"]
                    if toks[b]["name"] == want.get(pair) and toks[q]["name"] == "USDC" and self.exchange is not None:
                        asset = 10000 + int(u["index"])
                        self.exchange.info.coin_to_asset[pair] = asset
                        self.exchange.info.name_to_coin[pair] = pair
                        self.exchange.info.asset_to_sz_decimals[asset] = int(toks[b]["szDecimals"])
                        ok = True
                    else:
                        logger.error(f"[PLAN] spot pair {pair} is {toks[b]['name']}/{toks[q]['name']}, expected {want.get(pair)}/USDC; refusing")
        except Exception as e:
            logger.warning(f"[PLAN] spotMeta failed: {e}")
            return False
        reg[pair] = ok
        return ok

    def _plan_order(self, pair: str, is_buy: bool, sz: float, px: float, tif: str, cloid: str) -> Dict[str, Any]:
        from hyperliquid.utils.types import Cloid
        if self.exchange is None or not self._plan_spot_ok(pair):
            return {"ok": False, "status": "error", "error": "pair_not_registered"}
        res = self.exchange.order(pair, bool(is_buy), float(sz), float(px), {"limit": {"tif": tif}},
                                  reduce_only=False, cloid=Cloid.from_str(cloid))
        logger.info(f"[PLAN] order {pair} {'BUY' if is_buy else 'SELL'} {sz}@{px} {tif} cloid={cloid}: {str(res)[:300]}")
        return plan_mod.parse_order_response(res)

    def _plan_cancel(self, pair: str, cloid: str) -> bool:
        from hyperliquid.utils.types import Cloid
        if self.exchange is None or not self._plan_spot_ok(pair):
            return False
        res = self.exchange.cancel_by_cloid(pair, Cloid.from_str(cloid))
        logger.info(f"[PLAN] cancel {pair} cloid={cloid}: {str(res)[:200]}")
        return bool(res and res.get("status") == "ok")

    def plan_pass(self) -> Optional[Dict[str, Any]]:
        """Runs the plan engine once per loop (own watchdog budget). Only the bot process writes plan files."""
        if not self.plan_enabled():
            return None
        if self._plan is None:
            trading = self.mode == "mainnet" and self.exchange is not None
            io = plan_mod.PlanIO(order_fn=self._plan_order if trading else None,
                                 cancel_fn=self._plan_cancel if trading else None,
                                 notify_fn=notify_webhook, paused_fn=PAUSED_FLAG_PATH.exists)
            pcfg = dict(self.cfg)
            pcfg["plan"] = dict(self.cfg.get("plan") or {})
            pcfg["plan"].setdefault("account_address", self.account_address)
            self._plan = plan_mod.PlanEngine(BASE_DIR, pcfg, io, logger=logger)
        try:
            return self._plan.run_cycle()
        except CycleTimeoutError:
            raise
        except Exception as e:
            logger.exception(f"[PLAN] pass failed: {e}")
            return None

    def carry_open_pass(self) -> Optional[Dict[str, Any]]:
        """Dedicated short pass (own watchdog budget) so a slow main cycle on the Pi does not block carry opens forever."""
        reason = str(self.carry.cs.get("live_reason") or "")
        if not self.carry.enabled or self.carry.status != "OFF" or not reason.startswith("deferred"):
            return None
        ctxs = getattr(self, "_last_ctxs", None)
        if not ctxs:
            return None
        mids = self.info.all_mids()
        ok, risk_msg = self.check_risk_guards(mids)
        res = self.carry.on_cycle(mids, ctxs, risk_ok=ok, paused=PAUSED_FLAG_PATH.exists(), cycle_started_ts=time.time())
        save_state(self.state)
        logger.info(f"Carry pass: {res} | live={self.state.get('carry', {}).get('live', {}).get('note')}")
        return res

    # ------------------------------------------------------------------ I3_V1: daily 20-day breakout
    def i3_cfg(self) -> Dict[str, Any]:
        return i3_strategy.merged_cfg(self.cfg.get("i3") or {})

    def i3_enabled(self) -> bool:
        return bool((self.cfg.get("i3") or {}).get("enabled", False))

    def legacy_entries_enabled(self) -> bool:
        """Old 1h strategy may open NEW positions only if explicitly allowed (I3 replaces it)."""
        return bool(self.cfg.get("legacy_1h_entries", not self.i3_enabled()))

    def _i3_day(self, coin: str, now_ms: int):
        """(DayContext, forming candle) for coin. Full daily history fetched once per UTC day, then only the
        forming candle (one tiny request per 15-minute evaluation)."""
        P = self.i3_cfg()
        day0 = now_ms // i3_strategy.DAY_MS * i3_strategy.DAY_MS
        cached = self._i3_ctx.get(coin)
        if cached is None or cached[0] != day0:
            start = now_ms - int(P["fetch_days"]) * i3_strategy.DAY_MS
            rows = i3_strategy.parse_candles(self.info.candles_snapshot(coin, "1d", start, now_ms))
            done, forming = i3_strategy.split_completed(rows, now_ms)
            if not done or done[-1][0] != day0 - i3_strategy.DAY_MS:
                raise RuntimeError(f"daily candles for {coin} incomplete (last completed missing)")
            ctx = i3_strategy.DayContext(done, P)
            self._i3_ctx[coin] = (day0, ctx)
            return ctx, forming
        rows = i3_strategy.parse_candles(self.info.candles_snapshot(coin, "1d", day0 - i3_strategy.DAY_MS, now_ms))
        _, forming = i3_strategy.split_completed(rows, now_ms)
        return cached[1], forming

    def i3_evaluate(self, mids: Dict[str, str], all_ctxs: Dict[str, Any], breadth_pct: float) -> Dict[str, Any]:
        """I3 signals for the I3 coins on the FORMING daily candle (close = current mid)."""
        P = self.i3_cfg()
        now_ms = int(time.time() * 1000)
        coins = [c for c in P["coins"] if c in self.cfg.get("allowed_coins", [])]
        need = ["BTC"] + [c for c in coins if c != "BTC"]
        parts: Dict[str, Any] = {}
        for c in need:
            try:
                ctx, forming = self._i3_day(c, now_ms)
                mid = float(mids.get(c, 0) or 0)
                if forming is None:
                    if mid <= 0:
                        continue
                    forming = (now_ms // i3_strategy.DAY_MS * i3_strategy.DAY_MS, ctx.pc, max(ctx.pc, mid), min(ctx.pc, mid), mid, 0.0)
                parts[c] = (ctx, forming, mid)
            except Exception as e:
                logger.warning(f"[I3] daily data for {c} unavailable this slot: {e}")
        if "BTC" not in parts:
            return {}
        b_ctx, b_form, b_mid = parts["BTC"]
        t_, fo, fh, fl, fc, fv = b_form
        if b_mid > 0:
            fc = b_mid; fh = max(fh, fc); fl = min(fl, fc)
        btc = i3_strategy.btc_impulse(b_ctx.indicators(fo, fh, fl, fc, fv))
        out: Dict[str, Any] = {}
        for c in coins:
            if c not in parts:
                continue
            ctx, forming, mid = parts[c]
            fund = float((all_ctxs.get(c) or {}).get("funding_hourly_pct", 0.0))
            r = i3_strategy.coin_signal(c, ctx, forming, fund, btc, float(breadth_pct), mid=mid)
            ind = r["ind"]
            dist = (ind["fc"] / ind["dc_h"] - 1.0) * 100.0 if ind["dc_h"] and ind["dc_h"] == ind["dc_h"] else None
            out[c] = {
                "coin": c, "strategy": i3_strategy.NAME, "price": ind["fc"], "mid_px": ind["fc"],
                "atr": round(r["atr"], 6), "adx": 0.0, "rsi": round(ind["rsi"], 2),
                "bb_low": round(ind["bb_l"], 4), "bb_mid": round(ind["bb_m"], 4), "bb_high": round(ind["bb_h"], 4),
                "dc_high": round(ind["dc_h"], 4) if dist is not None else 0.0, "dc_low": 0.0,
                "ema20": round(ind["ema_f"], 4), "ema50": round(ind["ema_s"], 4), "ema200": round(ind["ema_200"], 4),
                "vol_ratio_1d": round(ind["vol_ratio"], 2), "dist_to_20d_high_pct": round(dist, 2) if dist is not None else None,
                "funding_hourly_pct": round(fund, 5), "breadth_pct": round(float(breadth_pct), 1),
                "signal": int(r["signal"]), "branch": i3_strategy.BRANCH.get(r["branch"], ""),
                "stop_px": self.round_px(c, r["stop"]) if r["stop"] > 0 else 0.0,
                "tp_px": self.round_px(c, r["tp"]) if r["tp"] > 0 else 0.0,
                "conviction_risk_pct": r["risk"], "reason": f"I3_{r['why'].replace(' ', '_')}",
                "warm": bool(ctx.warm),
                "next_trigger": (f"I3: LONG αν τιμή > {ind['dc_h']:.4g} (υψηλό 20 ημερών) & > EMA50 {ind['ema_s']:.4g} & RSI<70 (τώρα {ind['rsi']:.0f})"),
            }
        return out

    def _i3_write(self, sigs: Dict[str, Any], slot: int) -> None:
        try:
            tmp = I3_SIGNALS_PATH.with_suffix(".tmp")
            tmp.write_text(json.dumps({"ts": time.time(), "slot": slot, "strategy": i3_strategy.NAME, "coins": sigs}), encoding="utf-8")
            tmp.replace(I3_SIGNALS_PATH)
        except Exception as e:
            logger.debug(f"[I3] signals file write failed: {e}")

    def i3_manage_position(self, coin: str, pos: Dict[str, Any], mid_px: float, sig_info: Dict[str, Any], fresh: bool,
                           fe_orders: List[Any], summary: Dict[str, Any]) -> None:
        """I3 position: TP1 75 % + profit stop, bot-side SL/TP check every cycle (on-chain SL/TP are the real
        protection), ATR trailing (close - 2.2 x daily ATR, up only) at each 15-minute evaluation, as in the backtest."""
        p = self.i3_cfg()
        atr = float((sig_info or {}).get("atr") or pos.get("i3_atr") or 0.0)
        if fresh and atr > 0:
            pos["i3_atr"] = atr
        if atr > 0 and self.check_partial_tp_and_breakeven(coin, mid_px, atr):
            pos = self.state["positions"].get(coin)
            if not pos:
                return
        stop_px = float(pos.get("stop_px") or 0.0)
        tp_px = float(pos.get("tp_px") or 0.0)
        if stop_px > 0 and mid_px <= stop_px:
            self.close_position(coin, mid_px, "STOP_LOSS")
            return
        if tp_px > 0 and mid_px >= tp_px:
            self.close_position(coin, mid_px, "TAKE_PROFIT")
            return
        if fresh and atr > 0:
            new_stop = self.round_px(coin, mid_px - float(p["atr_trail_mult"]) * atr)
            if new_stop > stop_px:
                pos["stop_px"] = new_stop
        if self.mode in ("mainnet", "testnet"):
            summary["trigger_sync"][coin] = self.sync_onchain_triggers(coin, fe_orders=fe_orders)
        save_state(self.state)

    def i3_try_entry(self, coin: str, sig_info: Dict[str, Any], mid_px: float, mids: Dict[str, str]) -> None:
        if int(sig_info.get("signal", 0)) != 1:
            return
        cd_rem = self.stop_cooldown_remaining(coin)
        if cd_rem > 0:
            cd_until = dt.datetime.fromtimestamp(time.time() + cd_rem, tz=dt.timezone.utc).strftime("%H:%M UTC")
            logger.info(f"[I3] Skipping LONG {coin}: stop re-entry cooldown active until {cd_until} ({cd_rem/60:.0f} min left)")
            sig_info["cooldown_until_utc"] = cd_until
            return
        stop = float(sig_info["stop_px"])
        if stop <= 0 or stop >= mid_px:
            return
        # C2: max concurrent open perp positions (bot-owned positions incl. legacy 1h; existing positions untouched)
        max_open = int(self.i3_cfg().get("max_open_positions", 0) or 0)
        n_open = len(self.state.get("positions", {}) or {})
        if i3_strategy.at_position_cap(n_open, max_open):
            logger.info(f"[I3] Skipping LONG {coin}: max open positions reached ({n_open}/{max_open})")
            sig_info["skipped"] = "max_open_positions"
            return
        risk = float(sig_info.get("conviction_risk_pct", 1.2))
        sz = self.calculate_size(coin, mid_px, stop, risk_pct_override=risk)
        if sz <= 0:
            logger.info(f"[I3] LONG {coin} signal but size 0 (bot sleeve free margin/min notional) - waiting")
            return
        self.carry.preempt_for_main_entry(coin, sz * mid_px, mids)
        self.open_position(coin, "LONG", sz, mid_px, stop, float(sig_info.get("tp_px") or 0.0), i3_strategy.NAME,
                           f"{sig_info.get('reason')}|risk={risk}%")
        if coin in self.state["positions"]:
            self.state["positions"][coin]["i3_atr"] = float(sig_info.get("atr") or 0.0)
            save_state(self.state)
            notify_webhook("I3_ENTRY", {"coin": coin, "size": sz, "price": mid_px, "stop": stop, "tp": sig_info.get("tp_px"), "risk_pct": risk})

    def step(self) -> Dict[str, Any]:
        cycle_t0 = time.time()
        mids = self.info.all_mids()
        ok, risk_msg = self.check_risk_guards(mids)
        fe_orders = (
            self.info.frontend_open_orders(self.account_address)
            if self.mode in ("mainnet", "testnet")
            else []
        )
        allowed_coins = self.cfg.get("allowed_coins", ["BTC", "ETH", "SOL", "HYPE"])
        all_ctxs, breadth_info = market_intel.enrich_contexts_and_breadth(
            self.api_url, allowed_coins, self.state, HTTP_TIMEOUT_SECONDS
        )
        ext_prices_all = market_intel.fetch_external_cex_prices(allowed_coins)
        beh_snapshots = behavioral_intel.fetch_all_behavioral_Snapshots(self.api_url, allowed_coins)

        p = self.cfg["strategy_params"]
        rg = self.cfg["risk_guards"]
        candles_cache: Dict[str, strategies.CandleFrame] = {}
        btc_df = self.fetch_candles("BTC", self.cfg.get("candle_interval", "1h"))
        candles_cache["BTC"] = btc_df
        cross_market = market_intel.compute_btc_impulse(
            btc_df, int(p["atr_period"]), breadth_info, float(rg.get("btc_impulse_atr_mult", 0.6))
        )

        summary = {
            "timestamp": dt.datetime.now(dt.timezone.utc).isoformat(),
            "mode": self.mode,
            "risk": risk_msg,
            "cross_market": cross_market,
            "hlp_vault_summary": beh_snapshots.get("hlp", {}),
            "open_positions": self.state["positions"],
            "trigger_sync": {},
            "signals": {},
        }
        if not ok:
            logger.warning(f"Step halted by risk guard: {risk_msg}")
            # carry: no new opens, but keep managing/closing an existing hedge
            summary["carry"] = self.carry.on_cycle(mids, all_ctxs, risk_ok=False, paused=PAUSED_FLAG_PATH.exists(), cycle_started_ts=cycle_t0)
            save_state(self.state)
            return summary

        # I3_V1: daily 20-day breakout evaluated once per 15-minute slot (as in the backtest); the old 1h logic
        # only manages positions it opened itself (no new 1h entries unless legacy_1h_entries=true).
        i3_on = self.i3_enabled()
        legacy_entries = self.legacy_entries_enabled()
        i3_fresh = False
        if not hasattr(self, "_i3_ctx"):
            self._i3_ctx, self._i3_slot, self._i3_last = {}, None, {}
        if i3_on:
            slot = int(time.time() // (60 * max(1, int(self.i3_cfg().get("eval_every_minutes", 15)))))
            if slot != self._i3_slot:
                self._i3_slot = slot
                try:
                    self._i3_last = self.i3_evaluate(mids, all_ctxs, float(breadth_info.get("market_breadth_bull_pct", 50.0)))
                    i3_fresh = bool(self._i3_last)
                    self._i3_write(self._i3_last, slot)
                    logger.info("[I3] " + ", ".join(f"{c}:{'LONG' if v['signal'] == 1 else v['reason']} px={v['price']:.4g} hi20={v['dc_high']:.4g}" for c, v in self._i3_last.items()))
                except CycleTimeoutError:
                    raise
                except Exception as e:
                    logger.warning(f"[I3] evaluation failed this slot: {e}")
            summary["i3"] = {"fresh": i3_fresh, "slot": self._i3_slot}
        loop_coins = list(self.cfg.get("active_coins", ["SOL", "ETH", "BTC", "HYPE"]))
        if i3_on:  # C2: I3 coins are traded even if not listed in active_coins
            loop_coins += [c for c in self.i3_cfg()["coins"] if c not in loop_coins]
        for coin in loop_coins:
            if coin not in self.cfg["allowed_coins"]:
                continue
            pos0 = self.state["positions"].get(coin)
            if i3_on and (pos0 is None or pos0.get("strategy") == i3_strategy.NAME):
                sig_i3 = self._i3_last.get(coin)
                mid_px = float(mids.get(coin, (sig_i3 or {}).get("price", 0.0)) or 0.0)
                if sig_i3 is not None:
                    sig_i3 = dict(sig_i3, mid_px=mid_px)
                    summary["signals"][coin] = sig_i3
                if PAUSED_FLAG_PATH.exists() or mid_px <= 0:
                    continue
                if pos0 is not None:
                    self.i3_manage_position(coin, pos0, mid_px, sig_i3 or {}, i3_fresh, fe_orders, summary)
                elif i3_fresh and sig_i3 is not None:
                    self.i3_try_entry(coin, sig_i3, mid_px, mids)
                if not legacy_entries or pos0 is not None:
                    continue
                if coin in self.state["positions"]:
                    continue
            elif not legacy_entries and pos0 is None:
                continue
            df = candles_cache.get(coin)
            if df is None:
                df = self.fetch_candles(coin, self.cfg.get("candle_interval", "1h"))
            asset_ctx = all_ctxs.get(coin, {})
            ext_px = ext_prices_all.get(coin, {})
            sig_info = self.compute_signal(coin, df, asset_ctx=asset_ctx)
            sig_info = market_intel.apply_cross_market_and_anti_fakeout_filters(
                coin, sig_info["strategy"], df, sig_info, asset_ctx, ext_px, cross_market, rg, p, round_px_fn=self.round_px, beh_snapshots=beh_snapshots
            )
            mid_px = float(mids.get(coin, sig_info["price"]))
            funding_hr = float(asset_ctx.get("funding_hourly_pct", 0.0))
            sig_info["mid_px"] = mid_px
            sig_info["funding_hourly_pct"] = round(funding_hr, 5)
            summary["signals"][coin] = sig_info

            if PAUSED_FLAG_PATH.exists():
                continue
            pos = self.state["positions"].get(coin)
            if pos:
                self.check_partial_tp_and_breakeven(coin, mid_px, float(sig_info["atr"]))
                side = pos["side"]
                stop_px = float(pos["stop_px"])
                tp_px = float(pos["tp_px"])
                strat = pos.get("strategy", sig_info["strategy"])
                if strat == "bb_rsi_mr":
                    tp_px = self.round_px(coin, float(sig_info["bb_mid"]))
                    pos["tp_px"] = tp_px

                if side == "LONG":
                    if mid_px <= stop_px:
                        self.close_position(coin, mid_px, "STOP_LOSS")
                        continue
                    if tp_px > 0 and mid_px >= tp_px:
                        self.close_position(coin, mid_px, "TAKE_PROFIT")
                        continue
                    if sig_info["signal"] == -1:
                        self.close_position(coin, mid_px, "REVERSE_SIGNAL")
                        continue
                    new_stop = self.round_px(coin, mid_px - p["atr_trail_mult"] * sig_info["atr"])
                    if new_stop > stop_px:
                        pos["stop_px"] = new_stop
                elif side == "SHORT":
                    if mid_px >= stop_px:
                        self.close_position(coin, mid_px, "STOP_LOSS")
                        continue
                    if tp_px > 0 and mid_px <= tp_px:
                        self.close_position(coin, mid_px, "TAKE_PROFIT")
                        continue
                    if sig_info["signal"] == 1:
                        self.close_position(coin, mid_px, "REVERSE_SIGNAL")
                        continue
                    new_stop = self.round_px(coin, mid_px + p["atr_trail_mult"] * sig_info["atr"])
                    if new_stop < stop_px:
                        pos["stop_px"] = new_stop

                if self.mode in ("mainnet", "testnet"):
                    trig_res = self.sync_onchain_triggers(coin, fe_orders=fe_orders)
                    summary["trigger_sync"][coin] = trig_res
                save_state(self.state)
            else:
                if PAUSED_FLAG_PATH.exists() or not legacy_entries:
                    continue
                sig = sig_info["signal"]
                conv_risk = float(sig_info.get("conviction_risk_pct", rg["risk_per_trade_pct"]))
                if sig in (1, -1):
                    cd_rem = self.stop_cooldown_remaining(coin)
                    if cd_rem > 0:
                        cd_until = dt.datetime.fromtimestamp(time.time() + cd_rem, tz=dt.timezone.utc).strftime("%H:%M UTC")
                        logger.info(
                            f"Skipping {'LONG' if sig == 1 else 'SHORT'} {coin}: stop re-entry cooldown active until {cd_until} ({cd_rem/60:.0f} min left)"
                        )
                        sig_info["cooldown_until_utc"] = cd_until
                        continue
                if sig == 1:
                    if funding_hr > float(rg["max_adverse_funding_hourly_pct"]):
                        logger.info(f"Skipping LONG {coin}: adverse hourly funding {funding_hr:.4f}%")
                        continue
                    sz = self.calculate_size(coin, mid_px, sig_info["stop_px"], risk_pct_override=conv_risk)
                    if sz > 0:
                        # Main strategy has priority: free margin from the carry sleeve first if needed
                        self.carry.preempt_for_main_entry(coin, sz * mid_px, mids)
                        self.open_position(
                            coin, "LONG", sz, mid_px, sig_info["stop_px"], sig_info["tp_px"], sig_info["strategy"], f"{sig_info['reason']}|risk={conv_risk}%"
                        )
                elif sig == -1:
                    if funding_hr < -float(rg["max_adverse_funding_hourly_pct"]):
                        logger.info(f"Skipping SHORT {coin}: adverse hourly funding {funding_hr:.4f}%")
                        continue
                    sz = self.calculate_size(coin, mid_px, sig_info["stop_px"], risk_pct_override=conv_risk)
                    if sz > 0:
                        # Main strategy has priority: free margin from the carry sleeve first if needed
                        self.carry.preempt_for_main_entry(coin, sz * mid_px, mids)
                        self.open_position(
                            coin, "SHORT", sz, mid_px, sig_info["stop_px"], sig_info["tp_px"], sig_info["strategy"], f"{sig_info['reason']}|risk={conv_risk}%"
                        )

        self._last_ctxs = all_ctxs
        summary["carry"] = self.carry.on_cycle(mids, all_ctxs, risk_ok=ok, paused=PAUSED_FLAG_PATH.exists(), cycle_started_ts=cycle_t0)
        logger.info(
            f"Cycle complete: {risk_msg} | Breadth={cross_market['market_breadth_bull_pct']}% bull, BTC_1h={cross_market['btc_1h_ret_pct']}% ({cross_market['btc_impulse_state']}) | Open: {len(self.state['positions'])} | MIDS: BTC={mids.get('BTC')}, ETH={mids.get('ETH')}, SOL={mids.get('SOL')}, HYPE={mids.get('HYPE')}"
        )
        save_state(self.state)
        try:
            peak_eq = float(self.state.get("peak_equity_usdc", 0.0))
            day_start_eq = float(self.state.get("day_start_equity", 0.0))
            cur_eq = float(self.state.get("equity_usdc", 0.0))
            snap = {
                "timestamp_utc": dt.datetime.now(dt.timezone.utc).isoformat(),
                "elapsed_ms": 0.0,
                "zero_agent_mode": True,
                "pi_hardware": pi_telemetry.get_pi_hardware_telemetry(),
                "process_health": {
                    "daemon_pid": 0,
                    "daemon_alive": True,
                    "worker_pid": os.getpid(),
                    "worker_alive": True,
                    "heartbeat_age_seconds": 0.0,
                    "heartbeat_fresh": True,
                    "failsafe_action": "PAUSED_BY_USER" if PAUSED_FLAG_PATH.exists() else "NONE",
                },
                "account": {
                    "mode": self.mode,
                    "account_address": self.account_address,
                    "agent_public_address": self.agent_address,
                    "equity_usdc": cur_eq,
                    "equity_breakdown": self.state.get("equity_breakdown", {}),
                    "withdrawable_usdc": self.state.get("cash_usdc", cur_eq),
                    "peak_equity_usdc": peak_eq,
                    "day_start_equity_usdc": day_start_eq,
                    "daily_dd_5pct_floor_usd": round(day_start_eq * (1.0 - float(rg["max_daily_drawdown_pct"]) / 100.0), 2),
                    "total_dd_15pct_floor_usd": round(peak_eq * (1.0 - float(rg["max_total_drawdown_pct"]) / 100.0), 2),
                    "risk_status": risk_msg,
                    "open_positions": self.state.get("positions", {}),
                    "onchain_open_orders_count": len(fe_orders),
                    "emergency_sl_verification": summary.get("trigger_sync", {}),
                    "total_equity_usdc": self.state.get("total_equity_usdc", cur_eq),
                    "bot_sleeve": {k: v for k, v in (self.state.get("bot_sleeve") or {}).items() if k not in ("seen", "flows")},
                },
                "cross_market_regime": cross_market,
                "hlp_vault_positioning": beh_snapshots.get("hlp", {}),
                "elite_vaults_consensus": beh_snapshots.get("elite_vaults", {}),
                "coins": summary["signals"],
                "carry": self.state.get("carry", {}).get("live", {}),
            }
            tmp_snap = SNAPSHOT_PATH.with_suffix(".tmp")
            with open(tmp_snap, "w", encoding="utf-8") as sf:
                json.dump(snap, sf, indent=2)
            tmp_snap.replace(SNAPSHOT_PATH)
        except Exception as snap_err:
            logger.debug(f"Snapshot write warning: {snap_err}")
        return summary

    def status_report(self) -> Dict[str, Any]:
        mids = self.info.all_mids()
        self.sync_live_equity_and_positions(mids)
        save_state(self.state)
        ustate = self.info.user_state(self.account_address)
        fe_orders = self.info.frontend_open_orders(self.account_address)
        extra_agents = requests.post(
            f"{self.api_url}/info",
            json={"type": "extraAgents", "user": self.account_address},
            timeout=HTTP_TIMEOUT_SECONDS,
        ).json()
        approved_addrs = [a.get("address", "").lower() for a in extra_agents] if isinstance(extra_agents, list) else []
        agent_approved = bool(self.agent_address and self.agent_address.lower() in approved_addrs)
        peak = float(self.state.get("peak_equity_usdc", 0.0))
        day_start = float(self.state.get("day_start_equity", 0.0))
        rg = self.cfg["risk_guards"]
        return {
            "mode": self.mode,
            "profile": self.cfg.get("profile", "Profile C"),
            "api_url": self.api_url,
            "http_timeout_seconds": HTTP_TIMEOUT_SECONDS,
            "cycle_alarm_seconds": CYCLE_ALARM_SECONDS,
            "account_address": self.account_address,
            "agent_public_address": self.agent_address,
            "agent_approved_on_chain": agent_approved,
            "extra_agents": extra_agents,
            "mainnet_account_value_usdc": ustate.get("marginSummary", {}).get("accountValue"),
            "equity_breakdown": self.state.get("equity_breakdown", {}),
            "carry_live": self.state.get("carry", {}).get("live", {}),
            "frontend_open_orders": fe_orders,
            "kill_switch_floors_usd": {
                "daily_drawdown_5pct_floor_usd": round(day_start * (1.0 - float(rg["max_daily_drawdown_pct"]) / 100.0), 2),
                "total_drawdown_15pct_floor_usd": round(peak * (1.0 - float(rg["max_total_drawdown_pct"]) / 100.0), 2),
            },
            "bot_state": self.state,
        }


def main():
    parser = argparse.ArgumentParser(description="Hyperliquid Modular Bot")
    parser.add_argument("--status", action="store_true", help="Print account, agent approval, open orders, and bot state")
    parser.add_argument("--init-leverage", action="store_true", help="Configure cross leverage on exchange for active coins")
    parser.add_argument("--once", action="store_true", help="Run a single evaluation cycle and exit")
    parser.add_argument("--loop", action="store_true", help="Run continuous 24/7 loop")
    args = parser.parse_args()

    if hasattr(signal, "SIGALRM"):
        signal.signal(signal.SIGALRM, _sigalrm_handler)

    cfg = load_config()
    bot = HyperliquidBot(cfg)

    if args.init_leverage:
        _set_alarm(CYCLE_ALARM_SECONDS)
        try:
            print(json.dumps(bot.ensure_leverage_configured(), indent=2))
        finally:
            _set_alarm(0)
        return

    if args.status:
        _set_alarm(CYCLE_ALARM_SECONDS)
        try:
            print(json.dumps(bot.status_report(), indent=2))
        finally:
            _set_alarm(0)
        return

    if args.once or not args.loop:
        _set_alarm(CYCLE_ALARM_SECONDS)
        try:
            res = bot.step()
            print(json.dumps(res, indent=2))
        finally:
            _set_alarm(0)
        return

    try:
        WORKER_PID_PATH.write_text(str(os.getpid()), encoding="utf-8")
    except Exception:
        pass
    poll_sec = int(cfg.get("poll_interval_seconds", 60))
    pi_hw = pi_telemetry.get_pi_hardware_telemetry()
    logger.info(
        f"Starting continuous 24/7 loop (mode={bot.mode}, profile={cfg.get('profile')}, interval={poll_sec}s, host={pi_hw.get('hostname')}, lan_ip={pi_hw.get('lan_ip')})"
    )
    boot_flag = Path("/run/hl_pi_boot_notified.flag")
    if pi_hw.get("is_raspberry_pi") and not boot_flag.exists():
        try:
            boot_flag.write_text("1", encoding="utf-8")
        except Exception:
            pass
        notify_webhook("BOOT_PI_ZERO_W", {"pi_hardware": pi_hw, "equity_usdc": bot.state.get("equity_usdc")})
    _set_alarm(CYCLE_ALARM_SECONDS)
    try:
        bot.ensure_leverage_configured()
    except Exception as e:
        logger.warning(f"Initial leverage setup warning: {e}")
    finally:
        _set_alarm(0)

    while True:
        _set_alarm(CYCLE_ALARM_SECONDS)
        try:
            bot.step()
            _set_alarm(CYCLE_ALARM_SECONDS)
            bot.carry_open_pass()
            _set_alarm(PLAN_ALARM_SECONDS)
            bot.plan_pass()
        except CycleTimeoutError as te:
            logger.warning(f"Watchdog SIGALRM triggered: {te}; re-initializing HTTP clients...")
            _set_alarm(0)
            try:
                bot.init_clients()
            except Exception as re_err:
                logger.error(f"Client re-init error: {re_err}")
        except Exception as e:
            logger.exception(f"Error in bot loop: {e}")
            _set_alarm(0)
            try:
                bot.init_clients()
            except Exception as re_err:
                logger.error(f"Client re-init error: {re_err}")
        finally:
            _set_alarm(0)
        time.sleep(poll_sec)


if __name__ == "__main__":
    main()
