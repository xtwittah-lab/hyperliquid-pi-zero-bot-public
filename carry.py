#!/usr/bin/env python3
"""
carry.py - Delta-neutral cash-and-carry sleeve for the Hyperliquid bot (pure stdlib).

Idea: buy spot X (e.g. HYPE '@107'), short the same size of the X perp at 1x isolated,
collect positive funding. Price exposure ~0. Uses only IDLE capital; the main strategy
(smart_vault_dip) always has priority: if it needs margin, the sleeve is closed first.

Also contains the equity helpers used by bot.py:
    total equity = perp accountValue + spot USDC + spot tokens valued at spot mid.

Never logs or prints private keys.
"""
import csv
import datetime as dt
import json
import logging
import math
import signal
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

BASE_DIR = Path(__file__).resolve().parent
CARRY_STATE_PATH = BASE_DIR / "carry_state.json"
CARRY_TRADES_CSV_PATH = BASE_DIR / "carry_trades.csv"
HOURS_PER_YEAR = 24.0 * 365.0

DEFAULT_CARRY_CFG: Dict[str, Any] = {
    "enabled": False,
    "dry_run": False,
    "coins": [
        {"perp": "HYPE", "spot_pair": "@107", "spot_token": "HYPE"},
        {"perp": "BTC", "spot_pair": "@142", "spot_token": "UBTC"},
    ],
    "hedge_leverage": 1,
    "max_sleeve_usd": 150.0,
    "min_sleeve_notional_usd": 25.0,
    "reserve_usd": 200.0,
    "reserve_fraction": 0.5,
    "min_perp_free_usd": 120.0,
    "min_order_usd": 11.0,
    "spot_taker_bps": 7.0,
    "perp_taker_bps": 4.5,
    "slippage_pct": 0.5,
    "open_min_funding_apr_7d": 5.0,
    "close_min_funding_apr_7d": 3.0,
    "funding_refresh_minutes": 60,
    "funding_poll_minutes": 15,
    "drift_rebalance_pct": 5.0,
    "price_move_rebalance_pct": 30.0,
    "reopen_cooldown_minutes": 60,
    "fail_cooldown_minutes": 120,
    "main_margin_buffer_pct": 15.0,
    "max_cycle_seconds_before_open": 30,
    "transfer_mode": "manual",
    "return_usdc_to_perp_on_close": True,
    "spot_cash_buffer_pct": 1.2,
}

OPEN_STATES = ("OPEN",)
BUSY_STATES = ("OPENING", "CLOSING", "ERROR")


# --------------------------------------------------------------------------------------
# Pure helpers (unit tested)
# --------------------------------------------------------------------------------------
def now_ts() -> float:
    return time.time()


def iso_now() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat()


def floor_to(x: float, decimals: int) -> float:
    f = 10 ** int(decimals)
    return math.floor(float(x) * f + 1e-9) / f


def round_px(px: float, sz_decimals: int, is_spot: bool) -> float:
    """Hyperliquid price rule: 5 significant figures, max (6|8 - szDecimals) decimals."""
    if px <= 0:
        return 0.0
    max_dec = max(0, (8 if is_spot else 6) - int(sz_decimals))
    return round(float(f"{px:.5g}"), max_dec)


def hourly_rate_to_apr_pct(rate: float) -> float:
    """Raw funding rate per hour (e.g. 1.25e-05) -> annualized % (10.95)."""
    return float(rate) * HOURS_PER_YEAR * 100.0


def avg_funding_apr_pct(history: List[Dict[str, Any]]) -> Optional[float]:
    rates = []
    for r in history or []:
        try:
            rates.append(float(r.get("fundingRate")))
        except Exception:
            continue
    if not rates:
        return None
    return hourly_rate_to_apr_pct(sum(rates) / len(rates))


def spot_balances_map(spot_state: Optional[Dict[str, Any]]) -> Dict[str, Dict[str, float]]:
    out: Dict[str, Dict[str, float]] = {}
    if not isinstance(spot_state, dict):
        return out
    for b in spot_state.get("balances", []) or []:
        coin = str(b.get("coin", ""))
        if not coin:
            continue
        try:
            out[coin] = {
                "total": float(b.get("total") or 0.0),
                "hold": float(b.get("hold") or 0.0),
                "entry_ntl": float(b.get("entryNtl") or 0.0),
            }
        except Exception:
            continue
    return out


def compute_total_equity(
    perp_account_value: float,
    spot_state: Optional[Dict[str, Any]],
    mids: Dict[str, Any],
    token_to_pair: Dict[str, str],
) -> Dict[str, Any]:
    """
    Total account equity WITHOUT double counting (standard / non-unified account mode):
      perp clearinghouse accountValue (USDC margin + unrealized perp PnL)
    + spot USDC 'total' (includes USDC on hold for spot orders)
    + every other spot token 'total' x spot mid of its <TOKEN>/USDC pair
      (fallback: entryNtl cost basis if no mid is known).
    Perp accountValue never contains spot balances and spot balances never contain perp
    margin, so the sum is exact. A usdClassTransfer moves value between the two terms only.
    """
    bals = spot_balances_map(spot_state)
    spot_usdc = bals.get("USDC", {}).get("total", 0.0)
    assets: Dict[str, Dict[str, float]] = {}
    spot_assets_usd = 0.0
    for tok, b in bals.items():
        if tok == "USDC":
            continue
        qty = b["total"]
        if qty == 0:
            continue
        pair = token_to_pair.get(tok)
        px = None
        if pair and mids.get(pair) is not None:
            try:
                px = float(mids.get(pair))
            except Exception:
                px = None
        if px is not None and px > 0:
            val = qty * px
            src = "mid"
        else:
            val = b.get("entry_ntl", 0.0)
            src = "entryNtl"
        assets[tok] = {"qty": qty, "px": px or 0.0, "usd": round(val, 4), "src": src}
        spot_assets_usd += val
    total = float(perp_account_value) + spot_usdc + spot_assets_usd
    return {
        "perp_account_value": round(float(perp_account_value), 4),
        "spot_usdc": round(spot_usdc, 4),
        "spot_assets_usd": round(spot_assets_usd, 4),
        "spot_assets": assets,
        "total_equity": round(total, 4),
    }


def compute_sleeve_notional(
    equity: float,
    perp_withdrawable: float,
    spot_usdc: float,
    main_margin_used: float,
    cc: Dict[str, Any],
    transfer_possible: bool,
) -> Dict[str, Any]:
    """How much spot notional N the sleeve may use. Sleeve capital = N (spot) + N/L (perp margin)."""
    L = max(1.0, float(cc.get("hedge_leverage", 1)))
    reserve = max(float(cc.get("reserve_usd", 200.0)), float(cc.get("reserve_fraction", 0.5)) * equity)
    idle = equity - reserve - max(0.0, main_margin_used)
    cap = min(float(cc.get("max_sleeve_usd", 150.0)), idle)
    n_cap = cap / (1.0 + 1.0 / L)
    buf = 1.0 + float(cc.get("spot_cash_buffer_pct", 1.2)) / 100.0
    perp_free = perp_withdrawable - float(cc.get("min_perp_free_usd", 120.0))
    transfer_needed = 0.0
    if transfer_possible:
        # perp must fund: margin N/L + transfer (N*buf - spot_usdc)
        # N/L + max(0, N*buf - spot) <= perp_free
        n_perp = perp_free * L  # if no transfer needed
        if n_perp * buf > spot_usdc:
            n_perp = (perp_free + spot_usdc) / (1.0 / L + buf)
        n = min(n_cap, n_perp)
        transfer_needed = max(0.0, n * buf - spot_usdc)
    else:
        n = min(n_cap, perp_free * L, spot_usdc / buf)
    n = max(0.0, n)
    ok = n >= float(cc.get("min_sleeve_notional_usd", 25.0))
    return {
        "notional_usd": round(n, 2) if ok else 0.0,
        "ok": ok,
        "reserve_usd": round(reserve, 2),
        "idle_usd": round(idle, 2),
        "sleeve_cap_usd": round(cap, 2),
        "transfer_needed_usd": round(transfer_needed, 2) if ok else 0.0,
        "limit_spot_usd": round(spot_usdc / buf, 2),
        "limit_perp_usd": round(perp_free * L, 2),
    }


def hedge_drift_pct(spot_qty: float, spot_px: float, perp_qty: float, perp_px: float) -> float:
    s = abs(spot_qty) * spot_px
    p = abs(perp_qty) * perp_px
    base = max(min(s, p), 1e-9) if (s > 0 and p > 0) else max(s, p, 1e-9)
    return abs(s - p) / base * 100.0


def parse_order_fill(res: Any) -> Dict[str, Any]:
    """Return {'ok', 'filled_sz', 'avg_px', 'oid', 'error'} from an SDK order response."""
    out = {"ok": False, "filled_sz": 0.0, "avg_px": 0.0, "oid": None, "error": None}
    try:
        if not isinstance(res, dict) or res.get("status") != "ok":
            out["error"] = str(res)
            return out
        statuses = res.get("response", {}).get("data", {}).get("statuses", [])
        if not statuses:
            out["error"] = "no_status"
            return out
        st = statuses[0]
        if "filled" in st:
            f = st["filled"]
            out.update(ok=True, filled_sz=float(f.get("totalSz", 0.0)), avg_px=float(f.get("avgPx", 0.0)), oid=f.get("oid"))
        elif "error" in st:
            out["error"] = st["error"]
        else:
            out["error"] = f"not_filled:{st}"
    except Exception as e:
        out["error"] = f"parse_error:{e}"
    return out


def response_ok(res: Any) -> bool:
    if not isinstance(res, dict) or res.get("status") != "ok":
        return False
    data = res.get("response", {})
    if isinstance(data, dict):
        statuses = data.get("data", {}).get("statuses", []) if isinstance(data.get("data"), dict) else []
        if statuses and isinstance(statuses[0], dict) and "error" in statuses[0]:
            return False
    return True


def default_carry_state() -> Dict[str, Any]:
    return {
        "version": 1,
        "status": "OFF",
        "seq": 0,
        "updated_ts": 0.0,
        "inception_at": iso_now(),
        "current": None,
        "totals": {"funding_usd": 0.0, "fees_usd": 0.0, "spread_pnl_usd": 0.0, "net_usd": 0.0, "cycles": 0},
        "history": [],
        "last_close_ts": 0.0,
        "last_close_reason": None,
        "cooldown_until_ts": 0.0,
        "funding_cache": {},
        "spot_meta_cache": {},
        "transfer_blocked_until_ts": 0.0,
        "last_notice": {},
        "live": {},
    }


# --------------------------------------------------------------------------------------
# Carry sleeve manager
# --------------------------------------------------------------------------------------
class CarrySleeve:
    def __init__(self, bot: Any, notify_fn: Optional[Callable[[str, Dict[str, Any]], Any]] = None,
                 logger: Optional[logging.Logger] = None, state_path: Path = CARRY_STATE_PATH,
                 trades_csv_path: Path = CARRY_TRADES_CSV_PATH,
                 save_state_fn: Optional[Callable[[Dict[str, Any]], Any]] = None):
        self.bot = bot
        self.notify_fn = notify_fn or (lambda e, p: None)
        self.save_state_fn = save_state_fn
        self.log = logger or logging.getLogger("hl_bot.carry")
        self.state_path = state_path
        self.trades_csv_path = trades_csv_path
        self.cc: Dict[str, Any] = dict(DEFAULT_CARRY_CFG)
        self.cc.update(bot.cfg.get("carry", {}) or {})
        self.last_spot_state: Optional[Dict[str, Any]] = None
        self.last_spot_ok_ts = 0.0
        self.cs = self._load_state()

    # ---------------- persistence ----------------
    def _load_state(self) -> Dict[str, Any]:
        """carry lives in state.json['carry'] and is mirrored to carry_state.json; newest seq wins
        (protects against failsafe_monitor saving an older copy of state.json)."""
        cand = []
        st_main = self.bot.state.get("carry") if isinstance(getattr(self.bot, "state", None), dict) else None
        if isinstance(st_main, dict):
            cand.append(st_main)
        try:
            if self.state_path.exists():
                cand.append(json.loads(self.state_path.read_text(encoding="utf-8")))
        except Exception as e:
            self.log.warning(f"[CARRY] could not read {self.state_path.name}: {e}")
        base = default_carry_state()
        if cand:
            best = max(cand, key=lambda c: (int(c.get("seq", 0)), float(c.get("updated_ts", 0.0))))
            base.update(best)
        self.bot.state["carry"] = base
        return base

    def save(self) -> None:
        self.cs["seq"] = int(self.cs.get("seq", 0)) + 1
        self.cs["updated_ts"] = now_ts()
        self.bot.state["carry"] = self.cs
        try:
            tmp = self.state_path.with_suffix(".tmp")
            tmp.write_text(json.dumps(self.cs, indent=2), encoding="utf-8")
            tmp.replace(self.state_path)
        except Exception as e:
            self.log.warning(f"[CARRY] could not write {self.state_path.name}: {e}")
        if self.save_state_fn is not None:
            try:
                self.save_state_fn(self.bot.state)
            except Exception as e:
                self.log.warning(f"[CARRY] could not save state.json: {e}")

    def _csv(self, row: Dict[str, Any]) -> None:
        fields = ["timestamp_utc", "cycle_id", "action", "leg", "coin", "side", "size", "price",
                  "notional_usdc", "fee_usdc", "reason", "dry_run"]
        try:
            exists = self.trades_csv_path.exists()
            with open(self.trades_csv_path, "a", newline="", encoding="utf-8") as f:
                w = csv.DictWriter(f, fieldnames=fields)
                if not exists:
                    w.writeheader()
                row.setdefault("timestamp_utc", iso_now())
                w.writerow({k: row.get(k, "") for k in fields})
        except Exception as e:
            self.log.warning(f"[CARRY] csv write failed: {e}")

    def _notify(self, event: str, payload: Dict[str, Any]) -> None:
        payload = dict(payload)
        payload.setdefault("sleeve", "carry_delta_neutral")
        payload.setdefault("dry_run", bool(self.cc.get("dry_run")))
        self.log.info(f"[CARRY] event {event}: {json.dumps(payload, default=str)[:400]}")
        try:
            self.notify_fn(event, payload)
        except Exception as e:
            self.log.warning(f"[CARRY] notify failed ({event}): {e}")

    def _notice_once(self, key: str, every_s: float, event: str, payload: Dict[str, Any]) -> None:
        ln = self.cs.setdefault("last_notice", {})
        if now_ts() - float(ln.get(key, 0.0)) >= every_s:
            ln[key] = now_ts()
            self._notify(event, payload)

    # ---------------- config / helpers ----------------
    @property
    def enabled(self) -> bool:
        return bool(self.cc.get("enabled"))

    @property
    def dry_run(self) -> bool:
        return bool(self.cc.get("dry_run"))

    @property
    def live_mode(self) -> bool:
        return self.bot.mode in ("mainnet", "testnet") and self.bot.exchange is not None

    @property
    def real(self) -> bool:
        """True when orders really go to the exchange."""
        return self.live_mode and not self.dry_run

    @property
    def status(self) -> str:
        return str(self.cs.get("status", "OFF"))

    def is_active(self) -> bool:
        return self.status in OPEN_STATES + BUSY_STATES and self.cs.get("current") is not None

    def current_perp_coin(self) -> Optional[str]:
        cur = self.cs.get("current") or {}
        return cur.get("perp_coin")

    def token_to_pair(self) -> Dict[str, str]:
        m = {}
        for c in self.cc.get("coins", []):
            m[c["spot_token"]] = c["spot_pair"]
        for pair, info in (self.cs.get("spot_meta_cache") or {}).items():
            if info.get("base_token") and info["base_token"] not in m:
                m[info["base_token"]] = pair
        return m

    def _addr(self) -> str:
        # spotClearinghouseState returns empty balances for a checksummed (mixed-case) address
        return str(self.bot.account_address or "").lower()

    def _cd(self, key: str) -> float:
        return float(self.cc.get(key, 60))

    def _extend_alarm(self, seconds: int = 45) -> None:
        """Critical two-leg sections must not be cut by the 55s cycle watchdog."""
        try:
            if hasattr(signal, "SIGALRM"):
                rem = signal.alarm(0)
                signal.alarm(max(int(rem), int(seconds)) if rem > 0 else 0)
        except Exception:
            pass

    # ---------------- market / account reads ----------------
    def fetch_spot_state(self) -> Optional[Dict[str, Any]]:
        if not self.bot.account_address:
            return None
        try:
            st = self.bot.info.spot_user_state(self._addr())
            if isinstance(st, dict):
                self.last_spot_state = st
                self.last_spot_ok_ts = now_ts()
                return st
        except Exception as e:
            self.log.warning(f"[CARRY] spotClearinghouseState failed: {e}")
        return None

    def ensure_spot_meta(self, pair: str, token: str) -> Optional[Dict[str, Any]]:
        cache = self.cs.setdefault("spot_meta_cache", {})
        if pair in cache and cache[pair].get("base_token") == token:
            self._register_spot_asset(pair, cache[pair])
            return cache[pair]
        try:
            sm = self.bot.info.spot_meta()
            toks = {t["index"]: t for t in sm.get("tokens", [])}
            for u in sm.get("universe", []):
                if u.get("name") == pair:
                    b, q = u["tokens"]
                    info = {
                        "pair_index": int(u["index"]),
                        "asset": 10000 + int(u["index"]),
                        "base_token": toks[b]["name"],
                        "quote_token": toks[q]["name"],
                        "sz_decimals": int(toks[b]["szDecimals"]),
                    }
                    if info["base_token"] != token or info["quote_token"] != "USDC":
                        self.log.error(f"[CARRY] spot pair {pair} is {info['base_token']}/{info['quote_token']}, expected {token}/USDC; refusing")
                        return None
                    cache[pair] = info
                    self._register_spot_asset(pair, info)
                    return info
        except Exception as e:
            self.log.warning(f"[CARRY] spotMeta fetch failed: {e}")
        return None

    def _register_spot_asset(self, pair: str, info: Dict[str, Any]) -> None:
        """bot.py builds Exchange with an empty spot_meta (RAM on Pi Zero). Inject just our pair
        (asset id = 10000 + spot pair index) so exchange.order('@107', ...) works."""
        ex = self.bot.exchange
        if ex is None or not hasattr(ex, "info"):
            return
        try:
            ex.info.coin_to_asset[pair] = int(info["asset"])
            ex.info.name_to_coin[pair] = pair
            ex.info.asset_to_sz_decimals[int(info["asset"])] = int(info["sz_decimals"])
        except Exception as e:
            self.log.warning(f"[CARRY] could not register spot asset {pair}: {e}")

    def funding_apr_7d(self, coin: str) -> Optional[float]:
        fc = self.cs.setdefault("funding_cache", {})
        ent = fc.get(coin) or {}
        if now_ts() - float(ent.get("ts", 0.0)) < self._cd("funding_refresh_minutes") * 60 and ent.get("apr7d") is not None:
            return float(ent["apr7d"])
        try:
            start = int((now_ts() - 7 * 86400) * 1000)
            hist = self.bot.info.funding_history(coin, start)
            apr = avg_funding_apr_pct(hist)
            if apr is not None:
                fc[coin] = {"ts": now_ts(), "apr7d": round(apr, 3), "n": len(hist)}
                return apr
        except Exception as e:
            self.log.warning(f"[CARRY] funding_history({coin}) failed: {e}")
        return float(ent["apr7d"]) if ent.get("apr7d") is not None else None

    @staticmethod
    def _perp_position(ustate: Dict[str, Any], coin: str) -> Optional[Dict[str, Any]]:
        for ap in (ustate or {}).get("assetPositions", []):
            p = ap.get("position", {})
            if p.get("coin") == coin and abs(float(p.get("szi", 0.0))) > 0:
                return p
        return None

    def _user_state(self) -> Dict[str, Any]:
        return self.bot.info.user_state(self.bot.account_address)

    # ---------------- ownership (used by bot.sync_live_equity_and_positions) ----------------
    def owns_perp_position(self, coin: str, pos_data: Dict[str, Any]) -> bool:
        """True if this on-chain perp position belongs to the carry sleeve (so the main bot must not adopt it)."""
        if coin in self.bot.state.get("positions", {}):
            return False
        szi = float(pos_data.get("szi", 0.0))
        if szi >= 0:
            return False
        cur = self.cs.get("current") or {}
        if self.is_active() and cur.get("perp_coin") == coin:
            return True
        # Orphan recovery: isolated short on a carry coin, hedged by spot balance of the matching token
        for c in self.cc.get("coins", []):
            if c["perp"] != coin:
                continue
            lev = pos_data.get("leverage", {}) or {}
            bals = spot_balances_map(self.last_spot_state)
            spot_qty = bals.get(c["spot_token"], {}).get("total", 0.0)
            if lev.get("type") == "isolated" and spot_qty >= 0.9 * abs(szi) and not self.is_active():
                self.log.warning(f"[CARRY] Recovered orphan carry hedge on {coin} (perp {szi}, spot {spot_qty}); adopting into sleeve")
                self._adopt_orphan(c, pos_data, spot_qty)
                return True
        return False

    def _adopt_orphan(self, c: Dict[str, str], pos_data: Dict[str, Any], spot_qty: float) -> None:
        px = float(pos_data.get("entryPx") or 0.0)
        self.cs["current"] = self._new_cycle(c, abs(float(pos_data.get("szi"))), px, spot_qty, px, recovered=True)
        self.cs["status"] = "OPEN"
        self.save()
        self._notify("CARRY_RECOVERED", {"coin": c["perp"], "perp_qty": pos_data.get("szi"), "spot_qty": spot_qty})

    def _new_cycle(self, c: Dict[str, str], perp_qty: float, perp_px: float, spot_qty: float, spot_px: float,
                   recovered: bool = False) -> Dict[str, Any]:
        return {
            "id": f"C{int(now_ts())}",
            "perp_coin": c["perp"],
            "spot_pair": c["spot_pair"],
            "spot_token": c["spot_token"],
            "opened_at": iso_now(),
            "opened_ts": now_ts(),
            "spot_qty": spot_qty,
            "spot_entry_px": spot_px,
            "perp_qty": perp_qty,
            "perp_entry_px": perp_px,
            "notional_usd": round(spot_qty * spot_px, 2),
            "ref_px": perp_px,
            "funding_usd": 0.0,
            "fees_usd": 0.0,
            "spread_realized_usd": 0.0,
            "margin_topups_usd": 0.0,
            "last_funding_time_ms": int(now_ts() * 1000),
            "rebalances": [],
            "dry_run": self.dry_run,
            "recovered": recovered,
            "leverage": int(self.cc.get("hedge_leverage", 1)),
        }

    # ---------------- order primitives ----------------
    def _ioc(self, coin: str, is_buy: bool, sz: float, ref_px: float, sz_dec: int, is_spot: bool,
             reduce_only: bool = False, slip_mult: float = 1.0) -> Dict[str, Any]:
        slip = float(self.cc.get("slippage_pct", 0.5)) / 100.0 * slip_mult
        px = round_px(ref_px * (1 + slip if is_buy else 1 - slip), sz_dec, is_spot)
        sz = floor_to(sz, sz_dec)
        if sz <= 0:
            return {"ok": False, "filled_sz": 0.0, "avg_px": 0.0, "oid": None, "error": "zero_size"}
        if not self.real:
            fill_px = ref_px * (1 + slip / 4 if is_buy else 1 - slip / 4)
            return {"ok": True, "filled_sz": sz, "avg_px": fill_px, "oid": None, "error": None, "sim": True}
        try:
            res = self.bot.exchange.order(coin, is_buy, sz, px, {"limit": {"tif": "Ioc"}}, reduce_only=reduce_only)
        except Exception as e:
            self.log.error(f"[CARRY] order exception {coin} {'BUY' if is_buy else 'SELL'} {sz}: {e}")
            return {"ok": False, "filled_sz": 0.0, "avg_px": 0.0, "oid": None, "error": str(e)}
        fill = parse_order_fill(res)
        self.log.info(f"[CARRY] IOC {coin} {'BUY' if is_buy else 'SELL'} sz={sz} lim={px} ro={reduce_only} -> {fill}")
        return fill

    def _ioc_retry(self, coin: str, is_buy: bool, sz: float, mid_fn: Callable[[], float], sz_dec: int,
                   is_spot: bool, reduce_only: bool = False, tries: int = 3) -> Dict[str, Any]:
        total, notional, oids, last_err = 0.0, 0.0, [], None
        remaining = floor_to(sz, sz_dec)
        for i in range(tries):
            if remaining <= 0:
                break
            px = mid_fn()
            if px <= 0:
                last_err = "no_mid"
                break
            f = self._ioc(coin, is_buy, remaining, px, sz_dec, is_spot, reduce_only, slip_mult=1.0 + i)
            if f["ok"] and f["filled_sz"] > 0:
                total += f["filled_sz"]
                notional += f["filled_sz"] * f["avg_px"]
                if f.get("oid") is not None:
                    oids.append(f["oid"])
                remaining = floor_to(remaining - f["filled_sz"], sz_dec)
            else:
                last_err = f.get("error")
        return {"filled_sz": total, "avg_px": (notional / total) if total > 0 else 0.0, "oids": oids,
                "remaining": remaining, "error": last_err, "complete": remaining <= 0}

    def _fees_for_oids(self, oids: List[Any], fallback_usd: float) -> float:
        """Real fees from userFills (spot buy fees are charged in the base token -> valued at fill px)."""
        if not oids or not self.real:
            return fallback_usd
        try:
            fills = self.bot.info.user_fills(self.bot.account_address)
            fee, hit = 0.0, False
            want = set(int(o) for o in oids)
            for f in fills[:200]:
                if int(f.get("oid", -1)) in want:
                    hit = True
                    fv = float(f.get("fee", 0.0))
                    tok = str(f.get("feeToken", "USDC"))
                    fee += fv if tok == "USDC" else fv * float(f.get("px", 0.0))
            return fee if hit else fallback_usd
        except Exception as e:
            self.log.warning(f"[CARRY] user_fills fee lookup failed: {e}")
            return fallback_usd

    @staticmethod
    def _mid(mids: Dict[str, Any], name: str) -> float:
        try:
            return float(mids.get(name) or 0.0)
        except Exception:
            return 0.0

    def _fresh_mid_fn(self, name: str, mids: Dict[str, Any]) -> Callable[[], float]:
        flag = {"first": True}

        def fn() -> float:
            if flag["first"] or not self.real:
                flag["first"] = False
                return self._mid(mids, name)
            try:
                return float(self.bot.info.all_mids().get(name) or 0.0)
            except Exception:
                return self._mid(mids, name)
        return fn

    def transfer_possible(self) -> bool:
        if not self.real:
            return True
        return str(self.cc.get("transfer_mode", "manual")) == "auto" and now_ts() >= float(self.cs.get("transfer_blocked_until_ts", 0))

    def _transfer(self, amount: float, to_perp: bool) -> bool:
        amount = floor_to(amount, 2)
        if amount <= 0 or not self.real:
            return True
        if not self.transfer_possible():
            return False
        try:
            res = self.bot.exchange.usd_class_transfer(amount, to_perp)
            self.log.info(f"[CARRY] usdClassTransfer {amount} toPerp={to_perp}: {res}")
            if isinstance(res, dict) and res.get("status") == "ok":
                self._csv({"cycle_id": (self.cs.get("current") or {}).get("id", ""), "action": "TRANSFER",
                           "leg": "spot->perp" if to_perp else "perp->spot", "notional_usdc": amount})
                return True
            raise RuntimeError(str(res))
        except Exception as e:
            self.cs["transfer_blocked_until_ts"] = now_ts() + 86400
            self.log.warning(f"[CARRY] usdClassTransfer rejected (API agent wallets cannot sign user-signed transfers): {e}")
            self._notice_once("transfer_blocked", 86400, "CARRY_TRANSFER_BLOCKED", {
                "amount_usd": amount, "to_perp": to_perp, "error": str(e)[:300],
                "msg_gr": "Το API wallet δεν μπορεί να κάνει μεταφορά Perp<->Spot. Κάνε μία φορά χειροκίνητα μεταφορά USDC στο Spot από το app.hyperliquid.xyz.",
            })
            return False

    # ---------------- main-bot priority ----------------
    def preempt_for_main_entry(self, coin: str, notional_usd: float, mids: Dict[str, Any]) -> bool:
        """Called by bot.step() right before a main-strategy entry. Returns True if carry was closed.
        Never raises: a carry problem must not block the main strategy."""
        try:
            return self._preempt_for_main_entry(coin, notional_usd, mids)
        except Exception as e:
            self.log.exception(f"[CARRY] preempt error (main entry continues): {e}")
            return False

    def _preempt_for_main_entry(self, coin: str, notional_usd: float, mids: Dict[str, Any]) -> bool:
        if not self.is_active():
            return False
        reason = None
        if coin == self.current_perp_coin():
            reason = f"MAIN_ENTRY_SAME_COIN({coin})"
        else:
            if self.real:
                try:
                    free = float(self._user_state().get("withdrawable", 0.0))
                except Exception as e:
                    self.log.warning(f"[CARRY] preempt check user_state failed ({e}); closing carry to be safe")
                    free = 0.0
            else:
                free = float(self.bot.state.get("cash_usdc", 0.0))
            lev = max(1.0, float(self.bot.cfg["risk_guards"].get("exchange_leverage_int", 2)))
            need = notional_usd / lev * (1.0 + float(self.cc.get("main_margin_buffer_pct", 15.0)) / 100.0) + 2.0
            if free < need:
                reason = f"MAIN_NEEDS_MARGIN({coin}: need ${need:.2f} > free ${free:.2f})"
        if reason is None:
            return False
        self.log.info(f"[CARRY] Priority to main strategy -> closing carry: {reason}")
        return self.close_cycle(reason, mids, cooldown_min=self._cd("reopen_cooldown_minutes"))

    def close_for_kill_switch(self, mids: Dict[str, Any], reason: str) -> None:
        if self.is_active():
            self.close_cycle(f"KILL_SWITCH:{reason}", mids, cooldown_min=24 * 60)

    # ---------------- per-cycle management ----------------
    def on_cycle(self, mids: Dict[str, Any], ctxs: Dict[str, Dict[str, float]], risk_ok: bool,
                 paused: bool, cycle_started_ts: Optional[float] = None) -> Dict[str, Any]:
        try:
            return self._on_cycle(mids, ctxs or {}, risk_ok, paused, cycle_started_ts or time.time())
        except Exception as e:
            self.log.exception(f"[CARRY] on_cycle error: {e}")
            try:
                self.save()
            except Exception:
                pass
            return {"error": str(e)}

    def _on_cycle(self, mids, ctxs, risk_ok, paused, t0) -> Dict[str, Any]:
        if paused:
            # paused.flag = no orders at all (same semantics as the main bot); accounting only
            if self.status == "OPEN":
                self.poll_funding()
            self._update_live(mids, ctxs, note="paused")
            self.save()
            return {"action": "paused", "status": self.status}

        if self.status in BUSY_STATES:
            self.reconcile(mids)

        cur = self.cs.get("current")
        if self.status == "OPEN" and cur:
            if not self.enabled:
                self.close_cycle("CARRY_DISABLED_IN_CONFIG", mids, cooldown_min=0)
            elif self.bot.state.get("kill_switch_triggered"):
                self.close_cycle("KILL_SWITCH_ACTIVE", mids, cooldown_min=24 * 60)
            elif cur["perp_coin"] in self.bot.state.get("positions", {}):
                self.close_cycle("MAIN_POSITION_ON_SAME_COIN", mids, cooldown_min=self._cd("reopen_cooldown_minutes"))
            else:
                self.poll_funding()
                apr = self.funding_apr_7d(cur["perp_coin"])
                thr = float(self.cc.get("close_min_funding_apr_7d", 3.0))
                if apr is not None and (apr < thr or apr < 0):
                    self.close_cycle(f"FUNDING_7D_LOW({apr:.2f}%<{thr}%)", mids, cooldown_min=self._cd("fail_cooldown_minutes"))
                else:
                    self.check_rebalance(mids)
        elif self.status == "OFF" and self.enabled and risk_ok and not self.bot.state.get("daily_kill_switch") \
                and not self.bot.state.get("kill_switch_triggered"):
            elapsed = time.time() - t0  # wall clock of this bot cycle (55s SIGALRM budget)
            if elapsed > float(self.cc.get("max_cycle_seconds_before_open", 30)):
                self.cs["live_reason"] = f"deferred(cycle {elapsed:.0f}s)"
            elif now_ts() < float(self.cs.get("cooldown_until_ts", 0.0)):
                self.cs["live_reason"] = "cooldown"
            else:
                self.try_open(mids, ctxs)
        self._update_live(mids, ctxs)
        self.save()
        return {"status": self.status}

    # ---------------- open ----------------
    def pick_coin(self, ctxs: Dict[str, Dict[str, float]]) -> Tuple[Optional[Dict[str, str]], Optional[float], str]:
        why = []
        for c in self.cc.get("coins", []):
            if c["perp"] in self.bot.state.get("positions", {}):
                why.append(f"{c['perp']}:main_position")
                continue
            apr = self.funding_apr_7d(c["perp"])
            cur_hr = float((ctxs.get(c["perp"]) or {}).get("funding_hourly_pct", 0.0))
            thr = float(self.cc.get("open_min_funding_apr_7d", 5.0))
            if apr is None:
                why.append(f"{c['perp']}:no_funding_data")
                continue
            if apr < thr:
                why.append(f"{c['perp']}:apr7d={apr:.2f}%<{thr}%")
                continue
            if cur_hr < 0:
                why.append(f"{c['perp']}:current_funding_negative")
                continue
            return c, apr, ";".join(why)
        return None, None, ";".join(why)

    def _capital_snapshot(self) -> Tuple[float, float, float]:
        eq = float(self.bot.state.get("equity_usdc", 0.0))
        if not self.real:
            wd = float(self.bot.state.get("cash_usdc", eq))
            spot_usdc = float((self.bot.state.get("equity_breakdown") or {}).get("spot_usdc", 0.0))
            return eq, wd, spot_usdc  # simulation: transfer_possible() is True, so spot cash is topped up virtually
        wd = float(self._user_state().get("withdrawable", 0.0))
        sp = self.fetch_spot_state()
        spot_usdc = spot_balances_map(sp).get("USDC", {}).get("total", 0.0) if sp else 0.0
        return eq, wd, spot_usdc

    def try_open(self, mids: Dict[str, Any], ctxs: Dict[str, Dict[str, float]]) -> bool:
        c, apr, why = self.pick_coin(ctxs)
        if c is None:
            self.cs["live_reason"] = f"no_eligible_coin({why})"
            return False
        meta = self.ensure_spot_meta(c["spot_pair"], c["spot_token"])
        if meta is None:
            self.cs["live_reason"] = "spot_meta_unavailable"
            return False
        spot_dec = int(meta["sz_decimals"])
        perp_dec = int(self.bot.sz_decimals.get(c["perp"], 4))
        spot_px = self._mid(mids, c["spot_pair"])
        perp_px = self._mid(mids, c["perp"])
        if spot_px <= 0 or perp_px <= 0:
            self.cs["live_reason"] = "no_mid"
            return False
        basis_pct = (perp_px - spot_px) / spot_px * 100.0
        if abs(basis_pct) > 1.0:
            self.cs["live_reason"] = f"basis_too_wide({basis_pct:.2f}%)"
            return False

        eq, wd, spot_usdc = self._capital_snapshot()
        lev_main = max(1.0, float(self.bot.cfg["risk_guards"].get("exchange_leverage_int", 2)))
        main_margin = sum(float(p["size"]) * float(p["entry_px"]) for p in self.bot.state.get("positions", {}).values()) / lev_main
        tp = self.transfer_possible()
        plan = compute_sleeve_notional(eq, wd, spot_usdc, main_margin, self.cc, tp)
        self.cs["last_plan"] = plan
        if not plan["ok"]:
            self.cs["live_reason"] = "not_enough_idle_capital"
            if not tp and spot_usdc < float(self.cc.get("min_sleeve_notional_usd", 25.0)) and plan["idle_usd"] > 0:
                L = max(1.0, float(self.cc.get("hedge_leverage", 1)))
                want = min(float(self.cc.get("max_sleeve_usd", 150.0)), plan["idle_usd"]) / (1 + 1.0 / L)
                if want >= float(self.cc.get("min_sleeve_notional_usd", 25.0)):
                    self._notice_once("need_spot_usdc", 86400, "CARRY_WAITING_SPOT_USDC", {
                        "spot_usdc": round(spot_usdc, 2), "suggested_transfer_usd": round(want * 1.02, 2),
                        "msg_gr": f"Το carry περιμένει USDC στο Spot. Μετέφερε μία φορά ~${want*1.02:.0f} USDC Perp->Spot στο app.hyperliquid.xyz.",
                    })
            return False
        N = plan["notional_usd"]
        spot_qty_target = floor_to(N / spot_px, spot_dec)
        if spot_qty_target * spot_px < float(self.cc.get("min_order_usd", 11.0)):
            self.cs["live_reason"] = "below_min_order"
            return False

        self._extend_alarm(50)
        if plan["transfer_needed_usd"] > 0 and not self._transfer(plan["transfer_needed_usd"], to_perp=False):
            self.cs["live_reason"] = "transfer_failed"
            return False

        if self.real:
            try:
                res = self.bot.exchange.update_leverage(int(self.cc.get("hedge_leverage", 1)), c["perp"], is_cross=False)
                if not response_ok(res):
                    self.log.error(f"[CARRY] update_leverage isolated failed: {res}")
                    self.cs["cooldown_until_ts"] = now_ts() + self._cd("fail_cooldown_minutes") * 60
                    return False
            except Exception as e:
                self.log.error(f"[CARRY] update_leverage exception: {e}")
                self.cs["cooldown_until_ts"] = now_ts() + self._cd("fail_cooldown_minutes") * 60
                return False

        cur = self._new_cycle(c, 0.0, perp_px, 0.0, spot_px)
        cur["funding_apr_7d_at_open"] = round(apr, 3)
        cur["phase"] = "spot_buy"
        cur["pre_spot_bal"] = spot_balances_map(self.last_spot_state).get(c["spot_token"], {}).get("total", 0.0) if self.real else 0.0
        self.cs["current"] = cur
        self.cs["status"] = "OPENING"
        self.save()

        pre_bal = float(cur["pre_spot_bal"])
        spot_bps = float(self.cc.get("spot_taker_bps", 7.0)) / 10000.0
        # LEG 1: spot buy
        b = self._ioc_retry(c["spot_pair"], True, spot_qty_target, self._fresh_mid_fn(c["spot_pair"], mids), spot_dec, True, tries=2)
        if b["filled_sz"] <= 0:
            self.log.warning(f"[CARRY] spot buy did not fill ({b['error']}); aborting open, nothing to unwind")
            self.cs["current"] = None
            self.cs["status"] = "OFF"
            self.cs["cooldown_until_ts"] = now_ts() + self._cd("fail_cooldown_minutes") * 60
            self._notify("CARRY_OPEN_FAILED", {"coin": c["perp"], "leg": "spot", "error": str(b["error"])[:300]})
            return False
        spot_fee_est = b["filled_sz"] * b["avg_px"] * spot_bps
        got = 0.0
        if self.real:
            sp2 = self.fetch_spot_state()
            if sp2:
                got = spot_balances_map(sp2).get(c["spot_token"], {}).get("total", 0.0) - pre_bal
        if got <= 0:
            got = b["filled_sz"] * (1 - spot_bps)  # spot buy fee is taken in the base token
        cur.update(spot_qty=got, spot_entry_px=b["avg_px"], phase="perp_short")
        cur["fees_usd"] += self._fees_for_oids(b["oids"], spot_fee_est)
        self._csv({"cycle_id": cur["id"], "action": "OPEN", "leg": "spot", "coin": c["spot_pair"], "side": "BUY",
                   "size": b["filled_sz"], "price": round(b["avg_px"], 6), "notional_usdc": round(b["filled_sz"] * b["avg_px"], 2),
                   "fee_usdc": round(spot_fee_est, 5), "reason": "carry_open", "dry_run": self.dry_run})
        self.save()

        # LEG 2: perp short, same size (nearest tick: spot buy fee is paid in the base token)
        perp_target = round(got, perp_dec)
        s = self._ioc_retry(c["perp"], False, perp_target, self._fresh_mid_fn(c["perp"], mids), perp_dec, False, tries=3)
        perp_fee_est = s["filled_sz"] * s["avg_px"] * float(self.cc.get("perp_taker_bps", 4.5)) / 10000.0
        if s["filled_sz"] > 0:
            cur["fees_usd"] += self._fees_for_oids(s["oids"], perp_fee_est)
            self._csv({"cycle_id": cur["id"], "action": "OPEN", "leg": "perp", "coin": c["perp"], "side": "SELL",
                       "size": s["filled_sz"], "price": round(s["avg_px"], 6), "notional_usdc": round(s["filled_sz"] * s["avg_px"], 2),
                       "fee_usdc": round(perp_fee_est, 5), "reason": "carry_open", "dry_run": self.dry_run})
        cur.update(perp_qty=s["filled_sz"], perp_entry_px=s["avg_px"] or perp_px, ref_px=s["avg_px"] or perp_px)
        if s["filled_sz"] < 0.95 * perp_target:
            self.log.error(f"[CARRY] perp short leg failed/partial ({s['filled_sz']}/{perp_target}, {s['error']}) -> UNWIND to avoid a naked leg")
            self._notify("CARRY_LEG_FAILED_UNWIND", {"coin": c["perp"], "spot_qty": got, "perp_filled": s["filled_sz"],
                                                     "error": str(s["error"])[:300],
                                                     "msg_gr": "Carry: το perp short απέτυχε -> πώληση του spot (καμία ακάλυπτη θέση)."})
            self.close_cycle("OPEN_PERP_LEG_FAILED", mids, cooldown_min=self._cd("fail_cooldown_minutes"))
            return False
        cur["notional_usd"] = round(cur["perp_qty"] * cur["perp_entry_px"], 2)
        cur["phase"] = "open"
        cur["last_funding_time_ms"] = int(now_ts() * 1000)
        self.cs["status"] = "OPEN"
        self.cs.pop("live_reason", None)
        self.save()
        self.log.info(f"[CARRY] OPEN {c['perp']}: spot {got} @ {b['avg_px']:.4f} / perp -{s['filled_sz']} @ {s['avg_px']:.4f} (N=${cur['notional_usd']}, apr7d={apr:.2f}%)")
        self._notify("CARRY_OPEN", {
            "coin": c["perp"], "spot_pair": c["spot_pair"], "spot_qty": got, "spot_px": round(b["avg_px"], 6),
            "perp_qty": s["filled_sz"], "perp_px": round(s["avg_px"], 6), "notional_usd": cur["notional_usd"],
            "funding_apr_7d_pct": round(apr, 2), "fees_usd": round(cur["fees_usd"], 4),
            "msg_gr": f"Carry ON: {c['perp']} ${cur['notional_usd']:.0f} (spot long + perp short 1x), funding 7d {apr:.1f}%/έτος",
        })
        return True

    # ---------------- close ----------------
    def close_cycle(self, reason: str, mids: Dict[str, Any], cooldown_min: float = 60.0) -> bool:
        """Spot sell first (if it fails we are still hedged), then perp buy reduce-only.
        Returns True only when both legs are flat."""
        cur = self.cs.get("current")
        if not cur:
            self.cs["status"] = "OFF"
            return True
        self._extend_alarm(50)
        self.cs["status"] = "CLOSING"
        cur["close_reason"] = cur.get("close_reason") or reason
        reason = cur["close_reason"]
        self.save()
        meta = self.ensure_spot_meta(cur["spot_pair"], cur["spot_token"]) or {"sz_decimals": 2}
        spot_dec = int(meta["sz_decimals"])
        perp_dec = int(self.bot.sz_decimals.get(cur["perp_coin"], 4))
        min_usd = float(self.cc.get("min_order_usd", 11.0))

        spot_qty, perp_qty = float(cur.get("spot_qty", 0.0)), float(cur.get("perp_qty", 0.0))
        if self.real:
            sp = self.fetch_spot_state()
            if sp is not None:
                bal = spot_balances_map(sp).get(cur["spot_token"], {}).get("total", 0.0)
                spot_qty = min(spot_qty, bal) if spot_qty > 0 else 0.0
            try:
                pp = self._perp_position(self._user_state(), cur["perp_coin"])
                perp_qty = abs(float(pp["szi"])) if (pp and float(pp["szi"]) < 0) else 0.0
            except Exception as e:
                self.log.warning(f"[CARRY] close: user_state failed ({e}); using recorded perp qty")
        spot_px_now = self._mid(mids, cur["spot_pair"]) or float(cur.get("spot_entry_px", 0.0))

        # LEG 1: spot sell (allow +1 tick so base-token fee dust from earlier buys is recycled, never more than the balance)
        sell_qty = floor_to(spot_qty, spot_dec)
        if self.real and sp is not None:
            sell_qty = floor_to(min(bal, spot_qty + 10 ** (-spot_dec)), spot_dec) if spot_qty > 0 else 0.0
        s_err = None
        if sell_qty > 0 and sell_qty * spot_px_now >= min_usd * 0.9:
            r = self._ioc_retry(cur["spot_pair"], False, sell_qty, self._fresh_mid_fn(cur["spot_pair"], mids), spot_dec, True, tries=3)
            s_err = r["error"]
            if r["filled_sz"] > 0:
                fee_est = r["filled_sz"] * r["avg_px"] * float(self.cc.get("spot_taker_bps", 7.0)) / 10000.0
                cur["fees_usd"] += self._fees_for_oids(r["oids"], fee_est)
                cur["spread_realized_usd"] += r["filled_sz"] * (r["avg_px"] - float(cur["spot_entry_px"]))
                self._csv({"cycle_id": cur["id"], "action": "CLOSE", "leg": "spot", "coin": cur["spot_pair"], "side": "SELL",
                           "size": r["filled_sz"], "price": round(r["avg_px"], 6),
                           "notional_usdc": round(r["filled_sz"] * r["avg_px"], 2), "fee_usdc": round(fee_est, 5),
                           "reason": reason, "dry_run": self.dry_run})
            cur["spot_qty"] = max(0.0, spot_qty - r["filled_sz"])
        else:
            if spot_qty > 0:
                self.log.warning(f"[CARRY] spot remainder {spot_qty} {cur['spot_token']} below min order; left as dust (still counted in equity)")
                cur["spot_dust_left"] = spot_qty
            cur["spot_qty"] = 0.0
        if cur["spot_qty"] * spot_px_now >= min_usd * 0.9:
            self.cs["status"] = "ERROR"
            cur["phase"] = "close_spot_pending(hedged)"
            self.save()
            self._notify("CARRY_CLOSE_SPOT_FAILED", {"coin": cur["perp_coin"], "spot_left": cur["spot_qty"], "error": str(s_err)[:300],
                                                     "msg_gr": "Carry: η πώληση spot απέτυχε, η αντιστάθμιση (perp short) παραμένει. Νέα προσπάθεια στον επόμενο κύκλο."})
            return False
        if cur["spot_qty"] > 0:
            cur["spot_dust_left"] = cur["spot_qty"]
            cur["spot_qty"] = 0.0

        # LEG 2: perp buy reduce-only
        p_err = None
        if perp_qty > 0:
            r = self._ioc_retry(cur["perp_coin"], True, perp_qty, self._fresh_mid_fn(cur["perp_coin"], mids), perp_dec, False, reduce_only=True, tries=3)
            p_err = r["error"]
            if r["filled_sz"] > 0:
                fee_est = r["filled_sz"] * r["avg_px"] * float(self.cc.get("perp_taker_bps", 4.5)) / 10000.0
                cur["fees_usd"] += self._fees_for_oids(r["oids"], fee_est)
                cur["spread_realized_usd"] += r["filled_sz"] * (float(cur["perp_entry_px"]) - r["avg_px"])
                self._csv({"cycle_id": cur["id"], "action": "CLOSE", "leg": "perp", "coin": cur["perp_coin"], "side": "BUY",
                           "size": r["filled_sz"], "price": round(r["avg_px"], 6),
                           "notional_usdc": round(r["filled_sz"] * r["avg_px"], 2), "fee_usdc": round(fee_est, 5),
                           "reason": reason, "dry_run": self.dry_run})
            cur["perp_qty"] = max(0.0, floor_to(perp_qty - r["filled_sz"], perp_dec))
        else:
            cur["perp_qty"] = 0.0
        if cur["perp_qty"] > 0:
            self.cs["status"] = "ERROR"
            cur["phase"] = "close_perp_pending(NAKED_SHORT)"
            self.save()
            self.log.error(f"[CARRY] NAKED PERP SHORT {cur['perp_coin']} {cur['perp_qty']} after spot sold - retrying every cycle")
            self._notify("CARRY_NAKED_LEG_ALERT", {"coin": cur["perp_coin"], "perp_short_left": cur["perp_qty"], "error": str(p_err)[:300],
                                                   "msg_gr": "⚠️ Carry: έμεινε ακάλυπτο perp short! Το bot ξαναδοκιμάζει κάθε κύκλο - έλεγξε το app."})
            return False

        self.poll_funding(force=True)
        self._finalize(cur, reason, cooldown_min)
        if self.cc.get("return_usdc_to_perp_on_close", True) and self.real and self.transfer_possible():
            sp = self.fetch_spot_state()
            usdc = spot_balances_map(sp).get("USDC", {}).get("total", 0.0) if sp else 0.0
            if usdc > 1.0:
                self._transfer(usdc - 0.01, to_perp=True)
        self.save()
        return True

    def _finalize(self, cur: Dict[str, Any], reason: str, cooldown_min: float) -> None:
        net = cur["funding_usd"] + cur["spread_realized_usd"] - cur["fees_usd"]
        dur_h = max(0.0, (now_ts() - float(cur.get("opened_ts", now_ts()))) / 3600.0)
        capital = max(float(cur.get("notional_usd", 0.0)) * (1 + 1.0 / max(1, int(cur.get("leverage", 1)))), 1e-9)
        rec = {
            "id": cur["id"], "perp_coin": cur["perp_coin"], "spot_pair": cur["spot_pair"],
            "opened_at": cur["opened_at"], "closed_at": iso_now(), "duration_h": round(dur_h, 2),
            "notional_usd": cur.get("notional_usd", 0.0), "funding_usd": round(cur["funding_usd"], 6),
            "fees_usd": round(cur["fees_usd"], 6), "spread_pnl_usd": round(cur["spread_realized_usd"], 6),
            "net_usd": round(net, 6), "margin_topups_usd": round(cur.get("margin_topups_usd", 0.0), 4),
            "close_reason": reason, "dry_run": bool(cur.get("dry_run")),
            "apr_on_capital_pct": round(net / capital / dur_h * HOURS_PER_YEAR * 100.0, 2) if dur_h >= 1.0 else None,
        }
        t = self.cs["totals"]
        if not cur.get("dry_run"):
            t["funding_usd"] = round(t["funding_usd"] + cur["funding_usd"], 6)
            t["fees_usd"] = round(t["fees_usd"] + cur["fees_usd"], 6)
            t["spread_pnl_usd"] = round(t["spread_pnl_usd"] + cur["spread_realized_usd"], 6)
            t["net_usd"] = round(t["funding_usd"] + t["spread_pnl_usd"] - t["fees_usd"], 6)
            t["cycles"] = int(t.get("cycles", 0)) + 1
        hist = self.cs.setdefault("history", [])
        hist.append(rec)
        del hist[:-300]
        self.cs["current"] = None
        self.cs["status"] = "OFF"
        self.cs["last_close_ts"] = now_ts()
        self.cs["last_close_reason"] = reason
        self.cs["cooldown_until_ts"] = now_ts() + float(cooldown_min) * 60.0
        self.log.info(f"[CARRY] CLOSED {rec['perp_coin']} ({reason}): funding ${rec['funding_usd']:.4f} fees ${rec['fees_usd']:.4f} "
                      f"spread ${rec['spread_pnl_usd']:.4f} net ${rec['net_usd']:.4f}")
        self._notify("CARRY_CLOSE", dict(rec, totals=dict(t),
                                         msg_gr=f"Carry OFF ({reason}): καθαρό κύκλου ${net:+.4f}, σύνολο ${t['net_usd']:+.4f}"))

    # ---------------- recovery ----------------
    def reconcile(self, mids: Dict[str, Any]) -> None:
        """Bring OPENING/CLOSING/ERROR back to a consistent state (e.g. after a crash/watchdog kill mid-trade)."""
        cur = self.cs.get("current")
        if not cur:
            self.cs["status"] = "OFF"
            return
        if not self.real:
            if self.status == "OPENING":
                self.close_cycle("RECOVER_INCOMPLETE_OPEN", mids, cooldown_min=self._cd("fail_cooldown_minutes"))
            else:
                self.close_cycle(cur.get("close_reason") or "RECOVER_CLOSE", mids, cooldown_min=self._cd("reopen_cooldown_minutes"))
            return
        sp = self.fetch_spot_state()
        try:
            pp = self._perp_position(self._user_state(), cur["perp_coin"])
        except Exception as e:
            self.log.warning(f"[CARRY] reconcile user_state failed: {e}")
            return
        if sp is None:
            return
        bal = spot_balances_map(sp).get(cur["spot_token"], {}).get("total", 0.0)
        spot_q = max(0.0, bal - float(cur.get("pre_spot_bal", 0.0))) if self.status == "OPENING" else min(bal, max(float(cur.get("spot_qty", 0.0)), 0.0))
        perp_q = abs(float(pp["szi"])) if (pp and float(pp["szi"]) < 0) else 0.0
        spot_px = self._mid(mids, cur["spot_pair"])
        perp_px = self._mid(mids, cur["perp_coin"])
        min_usd = float(self.cc.get("min_order_usd", 11.0))
        cur["spot_qty"], cur["perp_qty"] = spot_q, perp_q
        if self.status == "OPENING":
            if spot_q * spot_px >= min_usd and perp_q > 0 and \
                    hedge_drift_pct(spot_q, spot_px, perp_q, perp_px) <= float(self.cc.get("drift_rebalance_pct", 5.0)):
                if pp:
                    cur["perp_entry_px"] = float(pp.get("entryPx") or cur["perp_entry_px"])
                    cur["ref_px"] = cur["perp_entry_px"]
                cur["notional_usd"] = round(perp_q * cur["perp_entry_px"], 2)
                cur["phase"] = "open"
                self.cs["status"] = "OPEN"
                self.log.info("[CARRY] reconcile: interrupted open is fully hedged -> OPEN")
                self.save()
                return
            self.close_cycle("RECOVER_INCOMPLETE_OPEN", mids, cooldown_min=self._cd("fail_cooldown_minutes"))
            return
        if spot_q * spot_px < min_usd * 0.9 and perp_q == 0:
            self._finalize(cur, cur.get("close_reason") or "RECOVERED_CLOSED", self._cd("reopen_cooldown_minutes"))
            return
        self.close_cycle(cur.get("close_reason") or "RECOVER_CLOSE", mids, cooldown_min=self._cd("reopen_cooldown_minutes"))

    # ---------------- funding accounting ----------------
    def poll_funding(self, force: bool = False) -> None:
        cur = self.cs.get("current")
        if not cur:
            return
        if not force and now_ts() - float(cur.get("last_funding_poll_ts", 0.0)) < self._cd("funding_poll_minutes") * 60:
            return
        cur["last_funding_poll_ts"] = now_ts()
        if not self.real:
            # simulation: accrue the cached 7d average rate for every whole hour elapsed
            apr = (self.cs.get("funding_cache", {}).get(cur["perp_coin"]) or {}).get("apr7d") or 0.0
            last_ms = int(cur.get("last_funding_time_ms", int(now_ts() * 1000)))
            hrs = max(0.0, (now_ts() * 1000 - last_ms) / 3.6e6)
            if hrs >= 1.0:
                whole = math.floor(hrs)
                cur["funding_usd"] += cur["perp_qty"] * cur["perp_entry_px"] * float(apr) / 100.0 / HOURS_PER_YEAR * whole
                cur["last_funding_time_ms"] = last_ms + int(whole * 3.6e6)
            return
        try:
            opened_ms = int(float(cur["opened_ts"]) * 1000)
            last_ms = int(cur.get("last_funding_time_ms", opened_ms))
            rows = self.bot.info.user_funding_history(self.bot.account_address, last_ms + 1)
            got, mx = 0.0, last_ms
            for r in rows or []:
                d = r.get("delta", {}) or {}
                t_ms = int(r.get("time", 0))
                if d.get("coin") != cur["perp_coin"] or t_ms <= last_ms or t_ms < opened_ms:
                    continue
                got += float(d.get("usdc", 0.0))  # positive = received by our short
                mx = max(mx, t_ms)
            if mx > last_ms:
                cur["funding_usd"] = round(cur["funding_usd"] + got, 8)
                cur["last_funding_time_ms"] = mx
                self.log.info(f"[CARRY] funding {got:+.5f}$ on {cur['perp_coin']} (cycle total ${cur['funding_usd']:.4f})")
        except Exception as e:
            self.log.warning(f"[CARRY] user_funding_history failed: {e}")

    # ---------------- rebalancing ----------------
    def check_rebalance(self, mids: Dict[str, Any]) -> None:
        cur = self.cs["current"]
        spot_px = self._mid(mids, cur["spot_pair"])
        perp_px = self._mid(mids, cur["perp_coin"])
        if spot_px <= 0 or perp_px <= 0:
            return
        spot_q, perp_q = float(cur["spot_qty"]), float(cur["perp_qty"])
        if self.real:
            sp = self.last_spot_state if (now_ts() - self.last_spot_ok_ts) < 120 else self.fetch_spot_state()
            if sp is None:
                return
            bal = spot_balances_map(sp).get(cur["spot_token"], {}).get("total", 0.0)
            spot_q = min(bal, spot_q) if bal >= 0.98 * spot_q else bal   # leg reduced externally -> trust live balance
            try:
                us = self._user_state()
                pp = self._perp_position(us, cur["perp_coin"])
                perp_q = abs(float(pp["szi"])) if (pp and float(pp["szi"]) < 0) else 0.0
                free = float(us.get("withdrawable", 0.0))
            except Exception as e:
                self.log.warning(f"[CARRY] rebalance user_state failed: {e}")
                return
        else:
            free = float(self.bot.state.get("cash_usdc", 0.0))
        min_usd = float(self.cc.get("min_order_usd", 11.0))
        meta = self.ensure_spot_meta(cur["spot_pair"], cur["spot_token"]) or {"sz_decimals": 2}
        spot_dec = int(meta["sz_decimals"])
        perp_dec = int(self.bot.sz_decimals.get(cur["perp_coin"], 4))
        fcd = self._cd("fail_cooldown_minutes")

        # A leg disappeared externally (liquidation / manual action) -> unwind the other leg now
        if perp_q <= 0 and spot_q * spot_px >= min_usd * 0.5:
            self._notify("CARRY_NAKED_LEG_ALERT", {"coin": cur["perp_coin"], "issue": "perp leg missing", "spot_qty": spot_q})
            cur["perp_qty"], cur["spot_qty"] = 0.0, spot_q
            self.close_cycle("PERP_LEG_MISSING", mids, cooldown_min=fcd)
            return
        if spot_q * spot_px < min_usd * 0.5 and perp_q > 0:
            self._notify("CARRY_NAKED_LEG_ALERT", {"coin": cur["perp_coin"], "issue": "spot leg missing", "perp_qty": perp_q})
            cur["spot_qty"], cur["perp_qty"] = spot_q, perp_q
            self.close_cycle("SPOT_LEG_MISSING", mids, cooldown_min=fcd)
            return
        cur["spot_qty"], cur["perp_qty"] = spot_q, perp_q

        # 1) hedge drift > X% -> trim the bigger leg (or close if the fix is below the min order size)
        drift = hedge_drift_pct(spot_q, spot_px, perp_q, perp_px)
        cur["drift_pct"] = round(drift, 3)
        if drift > float(self.cc.get("drift_rebalance_pct", 5.0)):
            diff = spot_q - perp_q
            if abs(diff) * perp_px < min_usd:
                self.close_cycle(f"DRIFT_UNFIXABLE({drift:.2f}%)", mids, cooldown_min=self._cd("reopen_cooldown_minutes"))
                return
            self._extend_alarm(40)
            if diff > 0:
                r = self._ioc_retry(cur["spot_pair"], False, diff, self._fresh_mid_fn(cur["spot_pair"], mids), spot_dec, True, tries=2)
                if r["filled_sz"] > 0:
                    cur["spread_realized_usd"] += r["filled_sz"] * (r["avg_px"] - cur["spot_entry_px"])
                    cur["fees_usd"] += r["filled_sz"] * r["avg_px"] * float(self.cc.get("spot_taker_bps", 7.0)) / 10000.0
                    cur["spot_qty"] = spot_q - r["filled_sz"]
            else:
                r = self._ioc_retry(cur["perp_coin"], True, -diff, self._fresh_mid_fn(cur["perp_coin"], mids), perp_dec, False, reduce_only=True, tries=2)
                if r["filled_sz"] > 0:
                    cur["spread_realized_usd"] += r["filled_sz"] * (cur["perp_entry_px"] - r["avg_px"])
                    cur["fees_usd"] += r["filled_sz"] * r["avg_px"] * float(self.cc.get("perp_taker_bps", 4.5)) / 10000.0
                    cur["perp_qty"] = perp_q - r["filled_sz"]
            cur["rebalances"].append({"ts": iso_now(), "type": "drift", "drift_pct": round(drift, 2), "qty": round(diff, 8), "filled": r["filled_sz"]})
            self._csv({"cycle_id": cur["id"], "action": "REBALANCE", "leg": "spot" if diff > 0 else "perp", "coin": cur["perp_coin"],
                       "side": "SELL" if diff > 0 else "BUY", "size": r["filled_sz"], "price": round(r["avg_px"], 6),
                       "reason": f"drift {drift:.2f}%", "dry_run": self.dry_run})
            self._notify("CARRY_REBALANCE", {"coin": cur["perp_coin"], "type": "drift", "drift_pct": round(drift, 2), "filled": r["filled_sz"]})
            if r["filled_sz"] <= 0:
                self.close_cycle(f"DRIFT_REBALANCE_FAILED({drift:.2f}%)", mids, cooldown_min=fcd)
                return
            if cur["spot_qty"] * spot_px < min_usd or cur["perp_qty"] * perp_px < min_usd:
                self.close_cycle("SLEEVE_TOO_SMALL_AFTER_REBALANCE", mids, cooldown_min=self._cd("reopen_cooldown_minutes"))
                return

        # 2) perp price up > X% since reference -> top up isolated margin (keeps liq far) or close
        ref = float(cur.get("ref_px") or cur["perp_entry_px"])
        move = (perp_px - ref) / ref * 100.0 if ref > 0 else 0.0
        thr = float(self.cc.get("price_move_rebalance_pct", 30.0))
        if move >= thr:
            amount = round(cur["perp_qty"] * (perp_px - ref) * 1.02, 2)
            done = False
            if free - amount >= float(self.cc.get("min_perp_free_usd", 120.0)) * 0.5:
                if not self.real:
                    done = True
                else:
                    try:
                        res = self.bot.exchange.update_isolated_margin(amount, cur["perp_coin"])
                        done = response_ok(res)
                        self.log.info(f"[CARRY] top-up isolated margin ${amount} on {cur['perp_coin']}: {res}")
                    except Exception as e:
                        self.log.error(f"[CARRY] update_isolated_margin failed: {e}")
            if done:
                cur["margin_topups_usd"] = round(cur.get("margin_topups_usd", 0.0) + amount, 4)
                cur["ref_px"] = perp_px
                cur["rebalances"].append({"ts": iso_now(), "type": "margin_topup", "move_pct": round(move, 2), "amount_usd": amount})
                self._notify("CARRY_REBALANCE", {"coin": cur["perp_coin"], "type": "margin_topup", "move_pct": round(move, 2), "amount_usd": amount})
            else:
                self.close_cycle(f"PRICE_MOVE_{move:.0f}PCT_NO_MARGIN", mids, cooldown_min=fcd)
                return
        elif move <= -thr:
            cur["ref_px"] = perp_px
            cur["rebalances"].append({"ts": iso_now(), "type": "ref_reset_down", "move_pct": round(move, 2)})
        del cur["rebalances"][:-50]

    # ---------------- live summary for dashboard / HUD ----------------
    def _update_live(self, mids: Dict[str, Any], ctxs: Dict[str, Dict[str, float]], note: str = "") -> None:
        cur = self.cs.get("current")
        t = self.cs.get("totals", {})
        live: Dict[str, Any] = {
            "ts": iso_now(),
            "enabled": self.enabled,
            "dry_run": self.dry_run,
            "status": self.status,
            "on": self.status == "OPEN",
            "note": note or self.cs.get("live_reason", ""),
            "cooldown_until_ts": self.cs.get("cooldown_until_ts", 0.0),
            "last_close_reason": self.cs.get("last_close_reason"),
            "transfer_mode": self.cc.get("transfer_mode"),
            "cycles": t.get("cycles", 0),
            "inception_at": self.cs.get("inception_at"),
        }
        o_fund = o_fees = o_spread = 0.0
        if cur:
            spot_px = self._mid(mids, cur["spot_pair"]) or cur.get("spot_entry_px", 0.0)
            perp_px = self._mid(mids, cur["perp_coin"]) or cur.get("perp_entry_px", 0.0)
            unreal = cur["spot_qty"] * (spot_px - cur["spot_entry_px"]) + cur["perp_qty"] * (cur["perp_entry_px"] - perp_px)
            o_fund, o_fees = cur.get("funding_usd", 0.0), cur.get("fees_usd", 0.0)
            o_spread = cur.get("spread_realized_usd", 0.0) + unreal
            coin = cur["perp_coin"]
            live.update({
                "coin": coin, "spot_pair": cur["spot_pair"],
                "size_usd": round(cur["perp_qty"] * perp_px, 2),
                "spot_qty": cur["spot_qty"], "perp_qty": cur["perp_qty"],
                "opened_at": cur.get("opened_at"),
                "drift_pct": cur.get("drift_pct"),
                "cycle_funding_usd": round(o_fund, 4),
                "cycle_fees_usd": round(o_fees, 4),
                "cycle_spread_usd": round(o_spread, 4),
                "cycle_net_usd": round(o_fund + o_spread - o_fees, 4),
            })
        else:
            coin = ((self.cc.get("coins") or [{}])[0]).get("perp", "")
            live.update({"coin": coin, "size_usd": 0.0})
        hr = (ctxs.get(coin) or {}).get("funding_hourly_pct")
        if hr is not None:
            live["funding_apr_now_pct"] = round(float(hr) * HOURS_PER_YEAR, 2)
        else:
            live["funding_apr_now_pct"] = (self.cs.get("live") or {}).get("funding_apr_now_pct")
        live["funding_apr_7d_pct"] = (self.cs.get("funding_cache", {}).get(coin) or {}).get("apr7d")
        add = 0.0 if (cur and cur.get("dry_run")) else 1.0
        live["total_funding_usd"] = round(t.get("funding_usd", 0.0) + add * o_fund, 4)
        live["total_fees_usd"] = round(t.get("fees_usd", 0.0) + add * o_fees, 4)
        live["total_spread_usd"] = round(t.get("spread_pnl_usd", 0.0) + add * o_spread, 4)
        live["total_net_usd"] = round(live["total_funding_usd"] + live["total_spread_usd"] - live["total_fees_usd"], 4)
        self.cs["live"] = live
