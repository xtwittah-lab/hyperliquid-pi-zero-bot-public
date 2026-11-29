#!/usr/bin/env python3
"""
plan.py - «Πλάνο» engine for the Hyperliquid Pi bot (stdlib only; Python 3.7+ / ARMv6 friendly).

Portfolio (targets of total equity, all configurable in config.json -> plan.targets):
  * Bot (perp) 25%     the existing 1h perp bot keeps running on the perp account value (its own sleeve).
  * BTC πυρήνας 22.5%  spot UBTC/USDC (@142). Hold BTC when the last completed UTC daily close > SMA200,
                       else USDC. Evaluated once per day on the daily close. LIVE (agent wallet trades spot).
  * HLP 30%            vault 0xdfc2...f303 (includes the dip reserve). Deposits/withdrawals: USER, manually.
  * Extra vault          optional second vault (name and address in config). USER, manually.
  * Dip ladder         BTC & ETH spot, 10% of equity each (20% reserve), funded from HLP when a coin arms.
                     Orders are DRY-RUN (logged only) until dip.dry_run_orders=false AND date >= live_not_before.

Single writer: only the bot process (bot.py main loop -> PlanEngine.run_cycle) writes
plan_state.json / instructions.json / plan_history.json / plan_log.jsonl (guarded by an flock).
The TFT and the dashboard only READ them and APPEND user actions to plan_actions.jsonl.

The agent wallet CANNOT sign usdClassTransfer (user-signed EIP-712 action); vault transfers are never
attempted by design -> those steps become Greek instructions for the user.
"""
import datetime as dt
import hashlib
import json
import logging
import math
import os
import time
import urllib.request
import spot_mvrv
from pathlib import Path

try:
    import fcntl  # POSIX only
except Exception:  # pragma: no cover
    fcntl = None

log = logging.getLogger("hl_bot.plan")

# Display clock. PlanEngine.apply_display_timezone() sets this from config.json "timezone".
DISPLAY_TZ = "Europe/Athens"

BASE_DIR = Path(__file__).resolve().parent
STATE_FILE = "plan_state.json"
INSTR_FILE = "instructions.json"
HISTORY_FILE = "plan_history.json"
ACTIONS_FILE = "plan_actions.jsonl"
LOG_FILE = "plan_log.jsonl"
CANDLES_FILE = "plan_candles.json"
LOCK_FILE = "plan.lock"

INFO_URL = "https://api.hyperliquid.xyz/info"
DAY = 86400.0

SLEEVES = ["bot", "core", "hlp", "growi", "dip_BTC", "dip_ETH", "earn", "other"]  # EARN_V1: earn = Hyperliquid Earn supply
SLEEVE_GR = {
    "bot": "Bot (perp)", "core": "BTC πυρήνας", "hlp": "HLP", "growi": "Extra vault",
    "dip_BTC": "Dip BTC", "dip_ETH": "Dip ETH", "earn": "Earn USDC", "other": "Λοιπά", "total": "Σύνολο",
}
DIP_STATUS_GR = {"off": "ανενεργό", "near": "πλησιάζει", "ready": "έτοιμο", "buy": "αγορά", "wait": "αναμένει κεφάλαιο"}
TARGET_SLEEVES = ("bot", "core", "hlp", "growi")
PERP_OUT_ACTIONS = {"vault_deposit": None, "to_spot": "core"}  # actions that take money OUT of perp

DEFAULT_PLAN_CFG = {
    "enabled": True,
    "account_address": "",  # set in config.json / HL_ACCOUNT_ADDRESS
    "targets": {"bot": 0.25, "core": 0.225, "hlp": 0.30, "growi": 0.225},  # hlp includes the dip reserve
    # CLOSE_GROWI_V1 (20/11/2026): sleeves that are closed: no target, no rows, no deposit suggestions, no alerts.
    # Their past values/flows stay in plan_history.json (all-time P&L keeps them); the frozen record is closed_sleeves.json.
    # example: targets bot .25 / core .25 / hlp .50, closed_sleeves ["growi"], optional perp_parked
    "closed_sleeves": [],
    # PERP_PARKED_V1: the bot's perp money is parked in a vault (user decision). While perp equity < min_usd and the bot has
    # no positions, the bot target is shown as "parked" and counted with that vault (no deviation, no top-up suggestions).
    "perp_parked": {"enabled": False, "vault": "hlp", "since": None, "until": None, "min_usd": 5.0},
    "bot_min_usd": 0.0,      # display only: minimum perp sleeve (e.g. 100)
    "btc_bucket_usd": 0.0,   # BTC_BUCKET_V1 display only: part of HLP that is the BTC core's money while the core is in bear
    "vaults": {
        "hlp": {"address": "0xdfc24b077bc1425ad1dea75bcb6f8158e10df303", "name": "HLP", "lockup_days": 4},
        "growi": {"address": "", "name": "Extra vault", "lockup_days": 1},
    },
    "spot_mvrv": {"enabled": False},
    "earn": {"enabled": True},  # EARN_V1: read-only borrowLendUserState (Hyperliquid Earn supply)
    "core": {
        "live": True, "pair": "@142", "token": "UBTC", "candle_coin": "BTC", "sz_decimals": 5,
        "sma_days": 200, "min_order_usd": 11.0, "max_order_usd": 500.0, "slippage_pct": 0.5,
        "max_orders_per_day": 6, "taker_fee_pct": 0.07,
    },
    "dip": {
        "dry_run_orders": True, "live_not_before": "2099-01-01",
        "budget_pct_per_coin": 10.0, "partial_fund_after_days": 3,
        "tranches": [0.90, 0.80, 0.70, 0.60],
        "sell_levels": [1.35, 1.50, 1.75, 2.00],
        "arm_within_pct": 10.0, "near_within_pct": 25.0,
        "disarm_days": 90, "disarm_above_pct": 25.0, "rearm_cooldown_days": 30,
        "safeguard_days": 540, "safeguard_min_gain_pct": 10.0,
        "lookback_start_days": 365, "lookback_end_days": 31,
        "min_order_usd": 10.5, "maker_fee_pct": 0.04, "taker_fee_pct": 0.07, "slippage_pct": 0.5,
        "coins": {
            "BTC": {"pair": "@142", "token": "UBTC", "candle_coin": "BTC", "sz_decimals": 5},
            "ETH": {"pair": "@151", "token": "UETH", "candle_coin": "ETH", "sz_decimals": 4},
        },
    },
    "deposits": {"min_detect_usd": 1.0, "min_vault_chunk_usd": 10.0},
    "reminders": {"monthly_day": 1, "dca_min_usd": 30, "dca_max_usd": 50, "quarter_months": [1, 4, 7, 10]},
    "reviews": {"growi_exit_drawdown_pct": 15.0, "hlp_min_12m_return_pct": 5.0, "vault_details_every_days": 7},
    "schedule": {"daily_after_utc": "00:10", "orders_every_s": 300, "vaults_every_s": 600, "ledger_every_s": 120},
    "perp": {"free_buffer_pct_of_margin": 50.0, "free_buffer_min_usd": 5.0},
    "rebalance": {"min_gap_days": 3, "min_usd": 20.0, "min_dev_pct_of_total": 5.0},
    "webhook": True,
}


# ----------------------------------------------------------------------------------------------
# small helpers
# ----------------------------------------------------------------------------------------------
def deep_merge(base, over):
    out = dict(base)
    for k, v in (over or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = deep_merge(out[k], v)
        else:
            out[k] = v
    return out


def f2(x):
    try:
        return float(x)
    except Exception:
        return 0.0


def usd(x):
    """Dollar amount with exactly 2 decimals: $1,234.50"""
    return "${:,.2f}".format(float(x))


def usd0(x):
    return "${:,.0f}".format(float(x))


def utc_date(ts):
    return dt.datetime.fromtimestamp(ts, dt.timezone.utc).strftime("%Y-%m-%d")


def iso(ts):
    return dt.datetime.fromtimestamp(ts, tz=dt.timezone.utc).isoformat(timespec="seconds")


def _eu_dst(ts):
    """EU summer time: last Sunday of March 01:00 UTC .. last Sunday of October 01:00 UTC."""
    y = dt.datetime.fromtimestamp(ts, dt.timezone.utc).year

    def last_sunday(month):
        d = dt.datetime(y, month, 31, 1, 0)
        while d.weekday() != 6:
            d -= dt.timedelta(days=1)
        return d.replace(tzinfo=dt.timezone.utc).timestamp()
    return last_sunday(3) <= ts < last_sunday(10)


def apply_display_timezone(name):
    """Set the IANA zone used by athens_dt / athens_str. Falls back to Europe/Athens."""
    global DISPLAY_TZ
    name = str(name or "").strip()
    DISPLAY_TZ = name or "Europe/Athens"


def athens_dt(ts):
    try:
        from zoneinfo import ZoneInfo
        return dt.datetime.fromtimestamp(ts, tz=ZoneInfo(DISPLAY_TZ))
    except Exception:
        if DISPLAY_TZ != "Europe/Athens":
            return dt.datetime.fromtimestamp(ts, tz=dt.timezone.utc)
        off = 3 if _eu_dst(ts) else 2
        return dt.datetime.fromtimestamp(ts, tz=dt.timezone(dt.timedelta(hours=off)))


def athens_str(ts, fmt="%d/%m %H:%M"):
    return athens_dt(ts).strftime(fmt)


def cloid_for(*parts):
    """Deterministic 16-byte client order id (0x + 32 hex) -> re-runs never duplicate an order."""
    h = hashlib.md5("|".join(str(p) for p in parts).encode("utf-8")).hexdigest()
    return "0x" + h


def floor_to(x, dec):
    f = 10 ** int(dec)
    return math.floor(float(x) * f + 1e-9) / f


def round_spot_px(px, sz_dec):
    """Hyperliquid spot price rule: <= 5 significant figures and <= (8 - szDecimals) decimals."""
    if px <= 0:
        return 0.0
    max_dec = max(0, 8 - int(sz_dec))
    return round(float("%.5g" % px), max_dec)


def atomic_write_json(path, obj, backup=True):
    path = Path(path)
    tmp = path.with_suffix(path.suffix + ".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=1)
        f.flush()
        try:
            os.fsync(f.fileno())
        except Exception:
            pass
    if backup and path.exists():
        try:
            os.replace(str(path), str(path) + ".bak")
        except Exception:
            pass
    os.replace(str(tmp), str(path))


def read_json(path, default):
    for p in (Path(path), Path(str(path) + ".bak")):
        try:
            if p.exists():
                with open(p, "r", encoding="utf-8") as f:
                    return json.load(f)
        except Exception:
            continue
    return default


# ----------------------------------------------------------------------------------------------
# pure market math (unit-tested)
# ----------------------------------------------------------------------------------------------
def completed_daily_closes(candles, now_ts):
    """[(YYYY-MM-DD, close)] for COMPLETED UTC daily candles only (the running day is excluded)."""
    today = utc_date(now_ts)
    out = {}
    for c in candles or []:
        try:
            d = utc_date(int(c["t"]) / 1000.0)
            if d >= today:
                continue
            out[d] = float(c["c"])
        except Exception:
            continue
    return sorted(out.items())


def sma(values, n):
    if len(values) < n or n <= 0:
        return None
    return sum(values[-n:]) / float(n)


def prior_year_low(closes, today, start_days=365, end_days=31):
    """User rule: lowest DAILY CLOSE between `start_days` and `end_days` days ago (inclusive).
    closes = [(date_str, close)], today = 'YYYY-MM-DD' (UTC)."""
    t = dt.date(*[int(x) for x in today.split("-")])
    lo_d = (t - dt.timedelta(days=start_days)).isoformat()
    hi_d = (t - dt.timedelta(days=end_days)).isoformat()
    vals = [c for d, c in closes if lo_d <= d <= hi_d]
    return min(vals) if vals else None


def ladder_levels(ref_low, fracs):
    return [ref_low * f for f in fracs]


def ladder_slots(n_levels, budget, min_order):
    """Which tranche indexes get an order when the budget is too small for all of them
    (each order must be >= min_order). Keeps the first tranche and spreads the rest over the depth."""
    k = min(n_levels, int(budget // max(min_order, 1e-9)))
    if k <= 0:
        return []
    if k >= n_levels:
        return list(range(n_levels))
    if k == 1:
        return [0]
    return sorted(set(int(round(j * (n_levels - 1) / float(k - 1))) for j in range(k)))


def weekly_ma(closes, weeks=200):
    """200-week MA from daily closes: last close of each ISO week (the running week excluded)."""
    if not closes:
        return None
    wk = {}
    for d, c in closes:
        y, w, _ = dt.date(*[int(x) for x in d.split("-")]).isocalendar()
        wk[(y, w)] = c
    keys = sorted(wk)
    last_d = dt.date(*[int(x) for x in closes[-1][0].split("-")])
    if last_d.isoweekday() != 7 and keys:
        keys = keys[:-1]  # running week incomplete
    return sma([wk[k] for k in keys], weeks)


def market_metrics(closes, today, dcfg, price=None):
    cl = [c for _, c in closes]
    last_close = cl[-1] if cl else None
    s200 = sma(cl, 200)
    wma = weekly_ma(closes, 200)
    L = prior_year_low(closes, today, dcfg["lookback_start_days"], dcfg["lookback_end_days"])
    px = price or last_close
    t1 = L * dcfg["tranches"][0] if L else None
    return {
        "close": last_close, "close_date": closes[-1][0] if closes else None,
        "sma200": s200, "mayer": (px / s200) if (px and s200) else None,
        "wma200": wma, "wma_ratio": (px / wma) if (px and wma) else None,
        "low_ref": L, "tranche1": t1,
        "dist_t1_pct": ((px / t1 - 1.0) * 100.0) if (px and t1) else None,
    }


def sell_ladder(qty, avg_cost, levels, sold_levels, min_usd, sz_dec):
    """Remaining sell ladder: equal slices of the position at each not-yet-filled level (+35/+50/+75/+100%).
    Slices below the minimum order value roll into the next level; the last level takes the rest.
    Never below average cost. Returns [(level_index, px, sz)]."""
    remaining = [i for i in range(len(levels)) if i not in set(sold_levels or [])]
    if qty <= 0 or avg_cost <= 0 or not remaining:
        return []
    out = []
    left = floor_to(qty, sz_dec)
    per = qty / float(len(remaining))
    carry = 0.0
    for n, i in enumerate(remaining):
        px = round_spot_px(avg_cost * levels[i], sz_dec)
        if px <= avg_cost:
            px = round_spot_px(avg_cost * 1.001, sz_dec)
            if px <= avg_cost:  # 5-sig-fig rounding could still land at/below cost
                px = round_spot_px(avg_cost * 1.01, sz_dec)
        last = n == len(remaining) - 1
        want = left if last else floor_to(per + carry, sz_dec)
        want = min(want, left)
        if want * px < min_usd and not last:
            carry += per
            continue
        if want <= 0:
            continue
        if want * px < min_usd and last:
            if out:  # merge the dust into the previous slice
                j, ppx, psz = out[-1]
                out[-1] = (j, ppx, floor_to(psz + want, sz_dec))
            break
        out.append((i, px, want))
        left = floor_to(left - want, sz_dec)
        carry = 0.0
    return out


def allocate_new_money(amount, values, targets, min_chunk=10.0):
    """Contribution rebalancing: new money goes to the sleeve(s) most below target (water-filling).
    values/targets keyed by sleeve (core/hlp/growi). Returns {sleeve: amount} summing to `amount`."""
    amount = float(amount)
    if amount <= 0:
        return {}
    total_after = sum(max(0.0, v) for v in values.values()) + amount
    deficit = {k: max(0.0, targets[k] * total_after - max(0.0, values.get(k, 0.0))) for k in targets}
    alloc = {k: 0.0 for k in targets}
    left = amount
    for _ in range(50):
        if left <= 1e-9:
            break
        pos = {k: d - alloc[k] for k, d in deficit.items() if d - alloc[k] > 1e-9}
        if not pos:
            break
        order = sorted(pos.items(), key=lambda kv: -kv[1])
        top = order[0][1]
        group = [k for k, d in order if abs(d - top) < 1e-9]
        nxt = order[len(group)][1] if len(order) > len(group) else 0.0
        step = min(left, (top - nxt) * len(group))
        for k in group:
            alloc[k] += step / len(group)
        left -= step
    if left > 1e-9:  # every sleeve at/above target: split by target weights
        tw = sum(targets.values())
        for k in targets:
            alloc[k] += left * targets[k] / tw
    small = [k for k, v in alloc.items() if 0 < v < min_chunk]
    if small and amount >= min_chunk:  # chunks too small for a separate transfer -> biggest chunk
        big = max(alloc, key=lambda k: alloc[k])
        for k in small:
            if k != big:
                alloc[big] += alloc[k]
                alloc[k] = 0.0
    out = {k: round(v, 2) for k, v in alloc.items() if v >= 0.005}
    diff = round(amount - sum(out.values()), 2)
    if out and abs(diff) >= 0.01:
        big = max(out, key=lambda k: out[k])
        out[big] = round(out[big] + diff, 2)
    return out


def classify_ledger(entry, account):
    """Classify a userNonFundingLedgerUpdates entry -> dict(kind, amount, vault, dex).
    kind: external_in | external_out | to_spot | to_perp | vault_in | vault_out | other"""
    acct = account.lower()
    d = entry.get("delta") or {}
    t = d.get("type")
    res = {"kind": "other", "amount": 0.0, "vault": None, "dex": None, "type": t}
    user = str(d.get("user", "")).lower()
    dest = str(d.get("destination", "")).lower()
    if t == "deposit":
        res.update(kind="external_in", amount=f2(d.get("usdc")), dex="perp")
    elif t == "withdraw":
        res.update(kind="external_out", amount=f2(d.get("usdc")) + f2(d.get("fee")), dex="perp")
    elif t in ("send", "spotTransfer", "internalTransfer", "subAccountTransfer"):
        if d.get("usdcValue") is not None:
            amt = f2(d.get("usdcValue"))
        elif t == "spotTransfer":
            amt = f2(d.get("amount")) if str(d.get("token", "")).startswith("USDC") else 0.0
        else:
            amt = f2(d.get("usdc") if d.get("usdc") is not None else d.get("amount"))
        if user == acct and dest == acct:
            src, dst = d.get("sourceDex"), d.get("destinationDex")
            if src == "" and dst == "spot":
                res.update(kind="to_spot", amount=amt)
            elif src == "spot" and dst == "":
                res.update(kind="to_perp", amount=amt)
        elif dest == acct and user != acct:
            dst = d.get("destinationDex")
            res.update(kind="external_in", amount=amt, dex="spot" if (dst == "spot" or t == "spotTransfer") else "perp")
        elif user == acct and dest != acct:
            res.update(kind="external_out", amount=amt + f2(d.get("fee")),
                       dex="spot" if (d.get("sourceDex") == "spot" or t == "spotTransfer") else "perp")
    elif t == "accountClassTransfer":
        res.update(kind="to_perp" if d.get("toPerp") else "to_spot", amount=f2(d.get("usdc")))
    elif t == "vaultDeposit":
        res.update(kind="vault_in", amount=f2(d.get("usdc")), vault=str(d.get("vault", "")).lower())
    elif t == "vaultWithdraw":
        amt = d.get("netWithdrawnUsd", d.get("requestedUsd", d.get("usdc")))
        res.update(kind="vault_out", amount=f2(amt), vault=str(d.get("vault", "")).lower())
    return res


def perp_flow(c):
    """Signed USDC flow into the PERP account for a classify_ledger() result (deposit-aware bot sleeve)."""
    k = c.get("kind")
    a = f2(c.get("amount"))
    if k == "external_in":
        return a if c.get("dex") != "spot" else 0.0
    if k == "external_out":
        return -a if c.get("dex") != "spot" else 0.0
    return {"to_spot": -a, "to_perp": a, "vault_in": -a, "vault_out": a}.get(k, 0.0)


def sleeve_index_step(idx, last_av, av, flows):
    """One step of a deposit/transfer-aware index: r = (av - flows - last_av) / last_av."""
    if last_av is None or float(last_av) <= 1.0:
        return float(idx)
    r = (float(av) - float(flows) - float(last_av)) / float(last_av)
    return float(idx) * (1.0 + max(-0.9, min(1.0, r)))


def perp_free_usd(perp_state, pcfg):
    """USDC that can leave perp without starving open positions: withdrawable minus a margin buffer."""
    ms = (perp_state or {}).get("marginSummary", {}) or {}
    used = f2(ms.get("totalMarginUsed"))
    wd = f2((perp_state or {}).get("withdrawable"))
    if used <= 0:
        return max(0.0, wd - 1.0)
    buf = max(f2(pcfg.get("free_buffer_min_usd", 5.0)), used * f2(pcfg.get("free_buffer_pct_of_margin", 50.0)) / 100.0)
    return max(0.0, wd - buf)


def period_stats(history, live, live_flows, now_ts):
    """Deposit-aware performance per sleeve for day / month / year / all-time.
    history: [{date, values{sleeve}, flows{sleeve}}] daily snapshots (value at snapshot time, flows since the
    previous snapshot). live: current values; live_flows: flows since the last snapshot.
    P&L = value_end - value_start - flows. % = chained (Modified-Dietz) period returns."""
    keys = SLEEVES + ["total"]
    today = utc_date(now_ts)
    seq = list(history or []) + [{"date": "LIVE", "values": live, "flows": live_flows}]
    res = {}
    for k in keys:
        per = {"day": [0.0, 1.0], "month": [0.0, 1.0], "year": [0.0, 1.0], "all": [0.0, 1.0]}
        prev = None
        for snap in seq:
            v = f2((snap.get("values") or {}).get(k))
            fl = f2((snap.get("flows") or {}).get(k))
            if prev is None:
                prev = v  # first snapshot = starting capital
                continue
            pnl = v - prev - fl
            base = prev + max(0.0, fl) * 0.5
            r = pnl / base if base > 1e-6 else 0.0
            r = max(-0.99, min(5.0, r))
            is_live = snap.get("date") == "LIVE"
            dd = today if is_live else snap.get("date")
            buckets = ["all"]
            if dd[:4] == today[:4]:
                buckets.append("year")
            if dd[:7] == today[:7]:
                buckets.append("month")
            if is_live:
                buckets.append("day")
            for b in buckets:
                per[b][0] += pnl
                per[b][1] *= (1.0 + r)
            prev = v
        res[k] = {b: {"pnl": round(p[0], 2), "pct": round((p[1] - 1.0) * 100.0, 2)} for b, p in per.items()}
        res[k]["value"] = round(f2(live.get(k)), 2)
    return res


def vault_12m_return(details, now_ts):
    """Approximate 12-month return of a vault from vaultDetails 'allTime' histories: Δpnl(12m) / average accountValue."""
    for per, p in details.get("portfolio", []):
        if per != "allTime":
            continue
        av = [(int(t), f2(v)) for t, v in p.get("accountValueHistory", [])]
        pn = [(int(t), f2(v)) for t, v in p.get("pnlHistory", [])]
        if len(av) < 2 or len(pn) < 2:
            return None
        cut = (now_ts - 365 * DAY) * 1000
        if av[0][0] > cut:
            return None
        pn_then = [v for t, v in pn if t <= cut][-1]
        # denominator: average account value over the window (robust to TVL inflows/outflows)
        win = [v for t, v in av if t >= cut] or [av[-1][1]]
        av_avg = sum(win) / float(len(win))
        if av_avg <= 0:
            return None
        return round((pn[-1][1] - pn_then) / av_avg * 100.0, 2)
    return None


# ----------------------------------------------------------------------------------------------
# I/O adapter (bot.py injects the exchange adapter; tests inject a fake)
# ----------------------------------------------------------------------------------------------
class PublicInfo(object):
    def __init__(self, url=INFO_URL, timeout=15.0):
        self.url = url
        self.timeout = timeout

    def __call__(self, payload):
        req = urllib.request.Request(self.url, data=json.dumps(payload).encode("utf-8"),
                                     headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=self.timeout) as r:
            return json.loads(r.read().decode("utf-8"))


class PlanIO(object):
    """info(payload)->json ; order(pair,is_buy,sz,px,tif,cloid)->dict ; cancel(pair,cloid)->bool ;
    notify(event_type,payload) ; now()->epoch seconds. Without order_fn the engine can never trade."""

    def __init__(self, info=None, order_fn=None, cancel_fn=None, notify_fn=None, now_fn=None, paused_fn=None):
        self.info = info or PublicInfo()
        self._paused = paused_fn or (lambda: False)
        self._order = order_fn
        self._cancel = cancel_fn
        self._notify = notify_fn
        self._now = now_fn or time.time

    def now(self):
        return float(self._now())

    def paused(self):
        try:
            return bool(self._paused())
        except Exception:
            return True

    def can_trade(self):
        return self._order is not None and not self.paused()

    def order(self, pair, is_buy, sz, px, tif, cloid):
        if self._order is None:
            return {"ok": False, "status": "error", "error": "no_exchange"}
        if self.paused():  # paused.flag = no orders at all (same semantics as the main bot)
            return {"ok": False, "status": "error", "error": "paused"}
        return self._order(pair, is_buy, sz, px, tif, cloid)

    def cancel(self, pair, cloid):
        if self._cancel is None:
            return False
        return self._cancel(pair, cloid)

    def notify(self, event_type, payload):
        if self._notify is None:
            return False
        try:
            return self._notify(event_type, payload)
        except Exception as e:  # pragma: no cover
            log.warning("[PLAN] notify failed: %s", e)
            return False


def parse_order_response(res):
    """SDK order() response -> {ok, status: filled|resting|error, oid, filled_sz, avg_px, error}"""
    out = {"ok": False, "status": "error", "oid": None, "filled_sz": 0.0, "avg_px": 0.0, "error": None}
    try:
        if not res or res.get("status") != "ok":
            out["error"] = str(res)[:200]
            return out
        st = (res.get("response", {}).get("data", {}).get("statuses") or [{}])[0]
        if "filled" in st:
            fl = st["filled"]
            out.update(ok=True, status="filled", oid=fl.get("oid"), filled_sz=f2(fl.get("totalSz")), avg_px=f2(fl.get("avgPx")))
        elif "resting" in st:
            out.update(ok=True, status="resting", oid=st["resting"].get("oid"))
        else:
            out["error"] = str(st.get("error", st))[:200]
    except Exception as e:
        out["error"] = str(e)
    return out


# ----------------------------------------------------------------------------------------------
# Greek instruction texts
# ----------------------------------------------------------------------------------------------
def _short(addr):
    return addr[:6] + "…" + addr[-4:]


def steps_vault_deposit(vcfg, amount):
    days = int(vcfg["lockup_days"])
    return [
        "Άνοιξε app.hyperliquid.xyz/vaults/%s (%s) με το κύριο πορτοφόλι σου." % (vcfg["address"], vcfg["name"]),
        "Πάτα «Deposit», γράψε %.2f USDC και επιβεβαίωσε (Confirm)." % amount,
        "Κλείδωμα: %d %s μετά από κάθε κατάθεση." % (days, "ημέρα" if days == 1 else "ημέρες"),
    ]


def steps_vault_withdraw(vcfg, amount):
    return [
        "Άνοιξε app.hyperliquid.xyz/vaults/%s (%s) με το κύριο πορτοφόλι σου." % (vcfg["address"], vcfg["name"]),
        "Πάτα «Withdraw», γράψε %.2f USDC και επιβεβαίωσε. Τα χρήματα έρχονται στο Perps." % amount,
    ]


def steps_to_spot(amount):
    return [
        "Στο app.hyperliquid.xyz πάτα «Transfer» (Perps ⇄ Spot).",
        "Από Perps σε Spot: %.2f USDC → Confirm." % amount,
    ]


def steps_to_perp(amount):
    return [
        "Στο app.hyperliquid.xyz πάτα «Transfer» (Spot ⇄ Perps).",
        "Από Spot σε Perps: %.2f USDC → Confirm." % amount,
    ]


# ----------------------------------------------------------------------------------------------
# the engine
# ----------------------------------------------------------------------------------------------
class PlanEngine(object):
    def __init__(self, base_dir=None, cfg=None, io=None, logger=None):
        self.base = Path(base_dir or BASE_DIR)
        full = cfg or {}
        apply_display_timezone(full.get("timezone") or (full.get("plan") or {}).get("timezone"))
        self.cfg = deep_merge(DEFAULT_PLAN_CFG, full.get("plan", {}))
        self.io = io or PlanIO()
        self.log = logger or log
        self._last_mids = {}  # EARN_V1: mids of the current cycle (values non-USDC Earn tokens)
        self.acct = str(self.cfg.get("account_address") or full.get("account_address") or "").lower()
        st = read_json(self.base / STATE_FILE, None)
        self.state = deep_merge(self._new_state(), st) if st else self._new_state()
        self.instr = read_json(self.base / INSTR_FILE, None) or {"items": []}
        self.history = read_json(self.base / HISTORY_FILE, None) or []
        self._lock_fd = None
        self._dirty_instr = False
        self._dirty_hist = False
        mirror = read_json(self.base / "spot_mvrv_state.json", None)
        if self.cfg.get("spot_mvrv", {}).get("enabled") or mirror:
            ledger = self.state.setdefault("spot_mvrv", spot_mvrv.new_ledger())
            # The plan checkpoint is authoritative; the standalone ledger is an
            # extra ownership safety copy. A fallback to older .bak must not sell lots.
            known = {x.get("cloid") for x in ledger.get("lots", [])}
            for lot in (mirror or {}).get("lots", []):
                if lot.get("cloid") not in known:
                    ledger.setdefault("lots", []).append(lot)
                    ledger["pending"] = {"reason": "ownership checkpoint mismatch; manual reconciliation"}
            mp = (mirror or {}).get("pending")
            if mp and mp.get("cloid") not in known and not ledger.get("pending"):
                ledger["pending"] = mp

    # ---------------- state ----------------
    @staticmethod
    def _new_state():
        return {
            "version": 1, "created": None, "seq": 0,
            "legacy": {"flat": False, "flat_since": None, "positions": []},
            "setup": {"status": "pending", "instr_id": None, "created": None},
            "perp": {"av": 0.0, "free": 0.0, "reserve": 0.0, "positions": 0},
            "rebalance": {"last_ts": 0},
            "ledger": {"cursor_ms": None, "seen": [], "net_deposits_all": 0.0, "deposits": [], "last_poll": 0},
            "buckets": {"core_usdc": 0.0, "dip_BTC_usdc": 0.0, "dip_ETH_usdc": 0.0, "outbox_usdc": 0.0, "init": False},
            "dip": {},
            "core": {"regime": None, "regime_date": None, "orders_day": None, "orders_n": 0, "trades": [], "last_err": None},
            "market": {}, "vaults": {}, "spot": {}, "equity": {}, "flows_live": {}, "perf": {},
            "growi_track": {"index": 1.0, "peak": 1.0, "last_value": None, "alerted_peak": None},
            "growi_flow_day": 0.0,
            "hlp_review": {"last_ts": 0, "ret_12m_pct": None, "growi_ret_12m_pct": None, "alerted_q": None},
            "daily": {"last_date": None, "last_candles_ts": 0},
            "reminders": {"monthly": None, "quarterly": None, "golive": None},
            "timers": {}, "actions_offset": 0, "errors": [], "events": [], "moves": [],
        }

    def save(self):
        self.state["seq"] = int(self.state.get("seq", 0)) + 1
        self.state["updated"] = iso(self.io.now())
        atomic_write_json(self.base / STATE_FILE, self.state)
        if "spot_mvrv" in self.state:
            # Same atomic checkpoint as cash accounting; separate readable ledger.
            atomic_write_json(self.base / "spot_mvrv_state.json", self.state["spot_mvrv"])
        if self._dirty_instr:
            self.instr["updated"] = iso(self.io.now())
            atomic_write_json(self.base / INSTR_FILE, self.instr)
            self._dirty_instr = False
        if self._dirty_hist:
            atomic_write_json(self.base / HISTORY_FILE, self.history)
            self._dirty_hist = False

    def event(self, kind, **kw):
        rec = {"ts": iso(self.io.now()), "kind": kind}
        rec.update(kw)
        try:
            with open(self.base / LOG_FILE, "a", encoding="utf-8") as f:
                f.write(json.dumps(rec, ensure_ascii=False, default=str) + "\n")
        except Exception:
            pass
        ev = self.state.setdefault("events", [])
        ev.append(rec)
        del ev[:-40]
        self.log.info("[PLAN] %s %s", kind, json.dumps(kw, ensure_ascii=False, default=str)[:300])

    def _err(self, where, e):
        er = self.state.setdefault("errors", [])
        er.append({"ts": iso(self.io.now()), "where": where, "err": str(e)[:200]})
        del er[:-20]
        self.log.warning("[PLAN] %s failed: %s", where, e)

    def _due(self, key, every_s):
        t = self.state.setdefault("timers", {})
        now = self.io.now()
        if now - f2(t.get(key, 0)) >= every_s:
            t[key] = now
            return True
        return False

    def lock(self):
        if fcntl is None:
            return True
        try:
            self._lock_fd = open(self.base / LOCK_FILE, "w")
            fcntl.flock(self._lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except Exception:
            try:
                if self._lock_fd:
                    self._lock_fd.close()
            except Exception:
                pass
            self._lock_fd = None
            return False

    def unlock(self):
        if self._lock_fd is not None:
            try:
                fcntl.flock(self._lock_fd, fcntl.LOCK_UN)
                self._lock_fd.close()
            except Exception:
                pass
            self._lock_fd = None

    def dip_live(self):
        """Real dip orders only if the config flag says so AND the date gate has passed."""
        d = self.cfg["dip"]
        if d.get("dry_run_orders", True):
            return False
        return utc_date(self.io.now()) >= str(d.get("live_not_before", "2099-01-01"))

    def _flow(self, sleeve, amount):
        fl = self.state.setdefault("flows_live", {})
        fl[sleeve] = round(f2(fl.get(sleeve)) + amount, 6)

    # ---------------- instructions ----------------
    def add_instruction(self, iid, itype, title, steps, kind="todo", amounts=None, actions=None):
        """Idempotent: an instruction id is created only once. kind: todo (user must act) | info."""
        for it in self.instr["items"]:
            if it["id"] == iid:
                return None
        it = {"id": iid, "created": iso(self.io.now()), "created_ts": self.io.now(), "type": itype, "kind": kind,
              "title": title, "steps": steps, "status": "new", "amounts": amounts or {}, "actions": actions or []}
        vaults = self.state.get("vaults") or {}
        for a in it["actions"]:
            if a.get("kind") == "vault_deposit":
                a["equity_at_create"] = f2((vaults.get(self._vault_key(a.get("vault"))) or {}).get("equity"))
        self.instr["items"].insert(0, it)
        del self.instr["items"][200:]
        self._dirty_instr = True
        self.event("instruction", id=iid, type=itype, title=title)
        # WEBHOOK_DEDUP_V1 (weekly review 2026-11-15): PLAN_FILL info-instructions are already
        # announced by their own PLAN_FILL webhook -> do not send a second PLAN_INSTRUCTION for the same fill.
        if self.cfg.get("webhook", True) and itype != "PLAN_FILL":
            self.io.notify("PLAN_INSTRUCTION", {"id": iid, "type": itype, "kind": kind, "title": title,
                                                "steps": steps, "amounts": amounts or {}})
        return it

    def set_instr_status(self, iid, status, reason):
        for it in self.instr["items"]:
            if it["id"] == iid and it["status"] != status:
                it["status"] = status
                it["status_ts"] = iso(self.io.now())
                it["status_reason"] = reason
                self._dirty_instr = True
                self.event("instruction_status", id=iid, status=status, reason=reason)
                return True
        return False

    def open_instructions(self, itype=None):
        return [i for i in self.instr["items"] if i["status"] == "new" and (itype is None or i["type"] == itype)]

    def consume_actions(self):
        """Apply user actions (done / dismiss) appended by the TFT / dashboard to plan_actions.jsonl."""
        p = self.base / ACTIONS_FILE
        if not p.exists():
            return 0
        size = p.stat().st_size
        off = int(self.state.get("actions_offset", 0))
        if size < off:
            off = 0  # file was rotated/truncated
        if size == off:
            return 0
        with open(p, "rb") as f:
            f.seek(off)
            raw = f.read()
        # only consume complete lines (a writer may be mid-append)
        cut = raw.rfind(b"\n")
        if cut < 0:
            return 0
        raw = raw[:cut + 1]
        n = 0
        for line in raw.decode("utf-8", "replace").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                a = json.loads(line)
            except Exception:
                continue
            st = {"done": "done", "dismiss": "dismissed", "dismissed": "dismissed"}.get(a.get("action"))
            if st and a.get("id") and self.set_instr_status(a["id"], st, "user:%s" % a.get("src", "?")):
                n += 1
        self.state["actions_offset"] = off + len(raw)
        return n

    # ---------------- data fetch ----------------
    def fetch_candles(self, coin, days=1500):
        """Daily candles with a small on-disk cache: full history once, then only the last 10 days."""
        cache = read_json(self.base / CANDLES_FILE, {})
        now = self.io.now()
        have = cache.get(coin) or []
        start = int((now - (10 if len(have) > 300 else days) * DAY) * 1000)
        if len(have) <= 300:
            have = []
        new = self.io.info({"type": "candleSnapshot", "req": {"coin": coin, "interval": "1d",
                                                             "startTime": start, "endTime": int(now * 1000)}})
        merged = {}
        for c in have:
            merged[int(c[0])] = c
        for c in new or []:
            merged[int(c["t"])] = [int(c["t"]), float(c["c"])]
        rows = [merged[k] for k in sorted(merged)][-days:]
        cache[coin] = rows
        atomic_write_json(self.base / CANDLES_FILE, cache, backup=False)
        return [{"t": r[0], "c": r[1]} for r in rows]

    def refresh_vaults(self):
        res = self.io.info({"type": "userVaultEquities", "user": self.acct}) or []
        out = {}
        for key in self.cfg["vaults"]:
            out[key] = {"equity": 0.0, "locked_until": None}
        for e in res:
            va = str(e.get("vaultAddress", "")).lower()
            for key, v in self.cfg["vaults"].items():
                if va == v["address"].lower():
                    lu = e.get("lockedUntilTimestamp")
                    out[key] = {"equity": f2(e.get("equity")), "locked_until": (int(lu) / 1000.0) if lu else None}
        out["ts"] = self.io.now()
        self.state["vaults"] = out
        return out

    def refresh_earn(self):
        """EARN_V1 (20/11/2026): Hyperliquid Earn (borrow/lend) balance, read-only info 'borrowLendUserState'.
        tokenToState = [[token_index, {"supply": {"basis", "value"}, "borrow": {"basis", "value"}}], ...] in token
        units; token 0 = USDC (other tokens valued at their spot mid when known). Net = supply - borrow.
        A change of the supplied principal (basis) is an internal move spot <-> Earn: flow earn +d / other -d with
        d = change of the balance
        (reconcile_buckets books the spot side as core -d / other +d), so the move is never shown as P&L;
        interest (value above basis) is Earn P&L. On an API error the last known balance is kept."""
        res = self.io.info({"type": "borrowLendUserState", "user": self.acct})
        if not isinstance(res, dict) or not isinstance(res.get("tokenToState"), list):
            raise RuntimeError("borrowLendUserState: unexpected reply")
        prev = self.state.get("earn")
        names = {0: "USDC"}
        usd_v, basis, toks = 0.0, 0.0, {}
        for row in res["tokenToState"]:
            try:
                tok, st = int(row[0]), row[1] or {}
            except Exception:
                continue
            sup, bor = st.get("supply") or {}, st.get("borrow") or {}
            v = f2(sup.get("value")) - f2(bor.get("value"))
            b = f2(sup.get("basis")) - f2(bor.get("basis"))
            name = names.get(tok, "token%d" % tok)
            px = 1.0 if tok == 0 else f2((self._last_mids or {}).get(name))
            toks[name] = {"value": round(v, 8), "basis": round(b, 8), "px": px}
            usd_v += v * px
            basis += b * px
        out = {"usd": round(usd_v, 6), "basis": round(basis, 6), "interest": round(usd_v - basis, 6),
               "tokens": toks, "health": res.get("health"), "ts": self.io.now()}
        if isinstance(prev, dict) and prev.get("ts") and abs(basis - f2(prev.get("basis"))) >= 0.01:
            # supply / withdraw: the moved cash = change of the balance (incl. withdrawn interest); the interest
            # accrued between two reads (~10 min) is negligible
            d = round(usd_v - f2(prev.get("usd")), 6)
            if abs(d) >= 0.01:
                self._flow("earn", d)
                self._flow("other", -d)
                self.event("earn_move", amount=round(d, 2), basis=round(basis, 2))
        self.state["earn"] = out
        return out

    # ---------------- accounting ----------------
    @staticmethod
    def _spot_map(spot_state):
        m = {}
        for b in (spot_state or {}).get("balances", []):
            m[b.get("coin")] = {"total": f2(b.get("total")), "hold": f2(b.get("hold"))}
        return m

    def reconcile_buckets(self, spot):
        """Spot USDC is split into buckets: core / dip_BTC / dip_ETH / outbox (cash waiting to go back to vaults).
        Unexplained increases go to a dip coin that waits for its budget first, then to the BTC core;
        decreases are taken from the outbox first, then core, then dips."""
        b = self.state["buckets"]
        usdc = spot.get("USDC", {}).get("total", 0.0)
        keys = ["core_usdc", "dip_BTC_usdc", "dip_ETH_usdc", "outbox_usdc"]
        if not b.get("init"):
            b["init"] = True
            b["core_usdc"] = usdc  # spot USDC belongs to the BTC core unless a dip bucket claims it
            b["unowned_usdc"] = 0.0
        assigned = sum(f2(b.get(k)) for k in keys) + f2(b.get("unowned_usdc"))
        delta = round(usdc - assigned, 6)
        if delta > 0.01:
            for c in ("BTC", "ETH"):
                ds = self.state["dip"].get(c) or {}
                if ds.get("state") == "ARMED_WAIT_FUNDS" and not ds.get("paper"):
                    need = max(0.0, f2(ds.get("budget")) - f2(b.get("dip_%s_usdc" % c)))
                    take = min(need, delta)
                    if take > 0:
                        b["dip_%s_usdc" % c] = f2(b.get("dip_%s_usdc" % c)) + take
                        delta -= take
                        self._flow("dip_" + c, take)
                        self._flow("other", -take)
            if delta > 0.01:
                b["core_usdc"] = f2(b.get("core_usdc")) + delta
                if self.mvrv_enabled():
                    spot_mvrv.credit_new_cash(self.state["spot_mvrv"], delta)
                self._flow("core", delta)
                self._flow("other", -delta)
        elif delta < -0.01:
            need = -delta
            for k in ("unowned_usdc", "outbox_usdc", "core_usdc", "dip_BTC_usdc", "dip_ETH_usdc"):
                take = min(need, f2(b.get(k)))
                if take > 0:
                    b[k] = f2(b.get(k)) - take
                    need -= take
                    sl = {"core_usdc": "core", "dip_BTC_usdc": "dip_BTC", "dip_ETH_usdc": "dip_ETH"}.get(k)
                    if sl:
                        self._flow(sl, -take)
                        self._flow("other", take)
                if need <= 1e-9:
                    break
        for k in keys + ["unowned_usdc"]:
            b[k] = round(max(0.0, f2(b.get(k))), 6)
        if self.mvrv_enabled():
            # Unexplained cash reductions cannot leave imaginary earmarked cash.
            ledger = self.state["spot_mvrv"]
            ledger["reserve_cash"] = min(f2(ledger.get("reserve_cash")), f2(b.get("core_usdc")))
        return b

    def compute_equity(self, perp_state, spot_state, mids):
        self._last_mids = mids
        spot = self._spot_map(spot_state)
        self.state["spot"] = spot
        perp_av = f2((perp_state or {}).get("marginSummary", {}).get("accountValue"))
        withdrawable = f2((perp_state or {}).get("withdrawable"))
        dcoins = self.cfg["dip"]["coins"]
        px = {}
        for c, cc in dcoins.items():
            px[c] = f2(mids.get(cc["pair"])) or f2(mids.get(cc["candle_coin"]))
        b = self.reconcile_buckets(spot)
        btc_tok, eth_tok = dcoins["BTC"]["token"], dcoins["ETH"]["token"]
        btc_tot = spot.get(btc_tok, {}).get("total", 0.0)
        eth_tot = spot.get(eth_tok, {}).get("total", 0.0)
        dq = {}
        for c in dcoins:
            ds = self.state["dip"].get(c) or {}
            dq[c] = 0.0 if ds.get("paper") else f2(ds.get("qty"))
        dq["BTC"] = min(dq["BTC"], btc_tot)
        dq["ETH"] = min(dq["ETH"], eth_tot)
        core_qty = max(0.0, btc_tot - dq["BTC"])
        other_spot = 0.0
        for tok, bal in spot.items():
            if tok in ("USDC", btc_tok, eth_tok):
                continue
            other_spot += bal["total"] * f2(mids.get(tok))  # dust (e.g. HYPE) if a mid is known
        va = self.state.get("vaults") or {}
        v_hlp = f2((va.get("hlp") or {}).get("equity"))
        v_gr = f2((va.get("growi") or {}).get("equity"))
        v_earn = f2((self.state.get("earn") or {}).get("usd")) if self.cfg.get("earn", {}).get("enabled", True) else 0.0
        values = {
            "bot": perp_av,
            "core": f2(b.get("core_usdc")) + core_qty * px["BTC"],
            "hlp": v_hlp, "growi": v_gr,
            "dip_BTC": f2(b.get("dip_BTC_usdc")) + dq["BTC"] * px["BTC"],
            "dip_ETH": f2(b.get("dip_ETH_usdc")) + dq["ETH"] * px["ETH"],
            "earn": v_earn,
        }
        spot_usdc = spot.get("USDC", {}).get("total", 0.0)
        total = perp_av + spot_usdc + btc_tot * px["BTC"] + eth_tot * px["ETH"] + other_spot + v_hlp + v_gr + v_earn
        values["other"] = total - sum(values.values())
        values["total"] = total
        free = perp_free_usd(perp_state, self.cfg["perp"])
        res = self.pending_reserve()
        eq = {"ts": self.io.now(), "total": round(total, 4), "perp_av": round(perp_av, 4), "withdrawable": round(withdrawable, 4),
              "perp_free": round(free, 2), "spot_usdc": round(spot_usdc, 4), "earn": round(v_earn, 4), "core_qty": core_qty, "btc_tot": btc_tot,
              "eth_tot": eth_tot, "dip_qty": dq, "btc_px": px["BTC"], "eth_px": px["ETH"],
              "values": {k: round(v, 4) for k, v in values.items()}}
        self.state["equity"] = eq
        n_pos = len([1 for ap in (perp_state or {}).get("assetPositions", []) if abs(f2(ap.get("position", {}).get("szi"))) > 0])
        reserve = min(perp_av, f2(res["total"]))
        # read by bot.py: the perp bot sizes & risk-checks on perp AV minus money earmarked to leave perp
        self.state["perp"] = {"av": round(perp_av, 4), "free": round(free, 2), "reserve": round(reserve, 2),
                              "bot_equity": round(max(0.0, perp_av - reserve), 4), "positions": n_pos,
                              "withdrawable": round(withdrawable, 4), "ts": self.io.now()}
        return eq

    def pending_reserve(self):
        """Money the user was asked to move OUT of perp (open todo instructions, actions not yet done)."""
        by = {}
        for it in self.open_instructions():
            if it.get("kind") != "todo":
                continue
            for a in it.get("actions") or []:
                if a.get("done") or a.get("kind") not in PERP_OUT_ACTIONS:
                    continue
                sl = PERP_OUT_ACTIONS[a["kind"]] or self._vault_key(a.get("vault")) or "other"
                by[sl] = by.get(sl, 0.0) + f2(a.get("amount"))
        return {"total": round(sum(by.values()), 2), "by": by}

    # ---------------- legacy wind-down ----------------
    def update_legacy(self, perp_state, legacy_positions):
        pos = []
        for ap in (perp_state or {}).get("assetPositions", []):
            p = ap.get("position", {})
            if abs(f2(p.get("szi"))) > 0:
                pos.append({"coin": p.get("coin"), "szi": f2(p.get("szi")), "upnl": f2(p.get("unrealizedPnl"))})
        lg = self.state["legacy"]
        flat = not pos and not legacy_positions
        if flat and not lg.get("flat"):
            lg["flat_since"] = iso(self.io.now())
            self.event("legacy_flat")
        lg["flat"] = flat
        lg["positions"] = pos
        return flat

    # ---------------- initial setup / rebalancing ----------------
    def _closed(self):
        return set(self.cfg.get("closed_sleeves") or [])

    def _open_vaults(self):
        """vault sleeves still in use (CLOSE_GROWI_V1)"""
        return [k for k in self.cfg["vaults"] if k not in self._closed()]

    def perp_parked(self):
        """PERP_PARKED_V1: perp money parked in a vault -> True while perp AV is ~0 and the bot has no positions"""
        pp = self.cfg.get("perp_parked") or {}
        if not pp.get("enabled"):
            return False
        pr = self.state.get("perp") or {}
        return f2(pr.get("av")) < f2(pp.get("min_usd", 5.0)) and int(pr.get("positions") or 0) == 0

    def _vname(self, key):
        """User-facing vault label. The sleeve id stays `growi`; the name comes from config."""
        v = (self.cfg.get("vaults") or {}).get(key) or {}
        name = str(v.get("name") or "").strip()
        if name:
            return name
        return SLEEVE_GR.get(key) or key

    def _targets(self):
        t = dict(self.cfg["targets"])
        closed = self._closed()
        keys = [k for k in TARGET_SLEEVES if k not in closed]
        tw = sum(f2(t.get(k)) for k in keys) or 1.0
        out = {k: f2(t.get(k)) / tw for k in keys}
        if self.perp_parked():
            vk = (self.cfg.get("perp_parked") or {}).get("vault", "hlp")
            if vk in out:
                out[vk] += out.get("bot", 0.0)
                out["bot"] = 0.0
        return out

    def _move_steps(self, plan_amounts, free, intro):
        """Greek steps to move money out of perp: hlp / growi deposits + perp->spot for the BTC core."""
        v = self.cfg["vaults"]
        steps, acts, n = [intro], [], 1
        for key in self._open_vaults():
            a = round(f2(plan_amounts.get(key)), 2)
            if a >= 1:
                steps += ["%d) %s: %s" % (n, v[key]["name"], x) for x in steps_vault_deposit(v[key], a)]
                acts.append({"kind": "vault_deposit", "vault": v[key]["address"], "amount": a, "done": False})
                n += 1
        a = round(f2(plan_amounts.get("core")), 2)
        if a >= 1:
            steps += ["%d) BTC πυρήνας: %s" % (n, x) for x in steps_to_spot(a)]
            steps.append("   Μετά το bot αγοράζει μόνο του BTC (αν BTC > μέσος όρος 200 ημερών, αλλιώς κρατά USDC).")
            acts.append({"kind": "to_spot", "amount": a, "done": False})
        need = sum(x["amount"] for x in acts)
        steps.append("Ελεύθερο περιθώριο perp αυτή τη στιγμή: %s (σύνολο κινήσεων %s). Κάνε ΜΟΝΟ όσα χωράνε στο ελεύθερο· "
                     "τα υπόλοιπα το bot θα τα ξαναπροτείνει όταν ελευθερωθεί περιθώριο." % (usd(free), usd(need)))
        steps.append("ΠΟΤΕ μη μεταφέρεις από το perp περισσότερα από το «ελεύθερο» όσο το bot έχει ανοιχτές θέσεις.")
        steps.append("Μπορείς να κάνεις και κάτι διαφορετικό· το bot ξαναϋπολογίζει από τα πραγματικά υπόλοιπα. Μετά πάτα «Έγινε».")
        return steps, acts

    def maybe_setup(self):
        st = self.state["setup"]
        if st["status"] != "pending" or not self.state.get("vaults") or self.state["ledger"].get("cursor_ms") is None:
            return None
        eq = self.state.get("equity") or {}
        total = f2(eq.get("total"))
        if total <= 0:
            return None
        t = self._targets()
        vals = eq.get("values") or {}
        want = {k: max(0.0, t[k] * total - f2(vals.get(k)) - (f2(vals.get("dip_BTC")) + f2(vals.get("dip_ETH")) if k == "hlp" else 0.0))
                for k in ["core"] + self._open_vaults()}
        want = {k: math.floor(x * 100) / 100.0 for k, x in want.items()}
        free = f2(eq.get("perp_free"))
        keep = max(0.0, f2(vals.get("bot")) - sum(want.values()))
        extra = self._vname("growi")
        intro = ("Νέο πλάνο (σύνολο %s): Bot perp %.1f%%, BTC πυρήνας %.1f%%, HLP %.1f%% (μαζί το απόθεμα dip %.0f%%), %s %.1f%%. "
                 "Κράτα ~%s στο perp για το bot." % (usd(total), t["bot"] * 100, t["core"] * 100, t["hlp"] * 100,
                                                   2 * f2(self.cfg["dip"]["budget_pct_per_coin"]), extra, t.get("growi", 0.0) * 100, usd(keep)))
        steps, acts = self._move_steps(want, free, intro)
        steps.append("Το απόθεμα για αγορές στον πάτο (dip) μένει μέσα στο HLP μέχρι να έρθει σήμα.")
        it = self.add_instruction("SETUP-1", "SETUP", "Αρχική ρύθμιση: HLP %s, %s %s, BTC %s (κράτα %s στο bot)" % (
            usd(want["hlp"]), extra, usd(want.get("growi", 0.0)), usd(want["core"]), usd(keep)),
            steps, amounts={"hlp": want["hlp"], "growi": want.get("growi", 0.0), "spot": want["core"], "bot_keep": round(keep, 2),
                            "total": round(total, 2), "perp_free": round(free, 2)}, actions=acts)
        self.add_instruction("WARN-PERP", "WARNING", "Ποτέ μη βγάζεις χρήματα από το perp όσο το bot έχει ανοιχτές θέσεις",
                             ["Το bot perp χρησιμοποιεί το υπόλοιπο του perp ως περιθώριο για τις θέσεις του.",
                              "Μεταφορές προς Spot/HLP/%s κάνε μόνο από το «ελεύθερο» ποσό που δείχνει η οθόνη (Πού είναι τα λεφτά)." % extra,
                              "Αν δεν υπάρχει ελεύθερο, περίμενε να κλείσουν θέσεις· το bot θα σου ξαναπεί."])
        st.update(status="instructed", instr_id="SETUP-1", created=iso(self.io.now()))
        self.state["rebalance"]["last_ts"] = self.io.now()
        return it

    def maybe_rebalance(self):
        """Suggest moving perp money that is above the bot target (and free) to the most-underweight sleeves.
        Never more often than min_gap_days; never while another money-moving instruction is open."""
        if self.state["setup"]["status"] == "pending":
            return None
        rc = self.cfg["rebalance"]
        rb = self.state["rebalance"]
        now = self.io.now()
        if now - f2(rb.get("last_ts")) < f2(rc["min_gap_days"]) * DAY:
            return None
        if any(i.get("kind") == "todo" and i["type"] in ("SETUP", "DEPOSIT", "REBALANCE", "DIP_ARM", "DIP_DISARM", "GROWI_EXIT")
               for i in self.open_instructions()):
            return None
        eq = self.state.get("equity") or {}
        total = f2(eq.get("total"))
        vals = self.sleeve_values_for_alloc()
        t = self._targets()
        excess = vals["bot"] - t["bot"] * total
        mv = min(excess, f2(eq.get("perp_free")))
        if total <= 0 or mv < max(f2(rc["min_usd"]), total * f2(rc["min_dev_pct_of_total"]) / 100.0):
            return None
        others = {k: vals[k] for k in ["core"] + self._open_vaults() if k in vals and k in t}
        tt = {k: t[k] for k in others}
        alloc = allocate_new_money(math.floor(mv * 100) / 100.0, others, tt, f2(self.cfg["deposits"]["min_vault_chunk_usd"]))
        steps, acts = self._move_steps(alloc, f2(eq.get("perp_free")),
                                       "Το perp (bot) έχει %s πάνω από τον στόχο %.1f%%. Πρόταση εξισορρόπησης:" % (usd(excess), t["bot"] * 100))
        if not acts:
            return None
        rb["last_ts"] = now
        iid = "REBAL-%s" % utc_date(now)
        names = {"core": "BTC", "hlp": "HLP", "growi": self._vname("growi")}
        return self.add_instruction(iid, "REBALANCE", "Εξισορρόπηση: " + ", ".join("%s %s" % (names[k], usd(a)) for k, a in alloc.items() if a > 0),
                                    steps, amounts={"alloc": alloc, "perp_free": f2(eq.get("perp_free"))}, actions=acts)

    # ---------------- ledger / deposits ----------------
    def poll_ledger(self):
        lg = self.state["ledger"]
        now = self.io.now()
        first = lg.get("cursor_ms") is None
        start = 0 if first else int(lg["cursor_ms"]) - 60000
        rows = self.io.info({"type": "userNonFundingLedgerUpdates", "user": self.acct, "startTime": start,
                             "endTime": int(now * 1000)}) or []
        rows = sorted(rows, key=lambda r: int(r.get("time", 0)))
        seen = list(lg.get("seen") or [])
        seen_set = set(seen)
        new_events = []
        for r in rows:
            h = r.get("hash") or ("%s-%s" % (r.get("time"), json.dumps(r.get("delta"), sort_keys=True)))
            if h in seen_set:
                continue
            seen_set.add(h)
            seen.append(h)
            c = classify_ledger(r, self.acct)
            c["time"] = int(r.get("time", 0))
            c["hash"] = h
            if c["kind"] == "external_in":
                lg["net_deposits_all"] = f2(lg.get("net_deposits_all")) + c["amount"]
            elif c["kind"] == "external_out":
                lg["net_deposits_all"] = f2(lg.get("net_deposits_all")) - c["amount"]
            if not first:
                new_events.append(c)
            lg["cursor_ms"] = max(int(lg.get("cursor_ms") or 0), c["time"])
        if first:
            lg["cursor_ms"] = int(now * 1000)
            self.event("ledger_baseline", net_deposits_all=round(lg["net_deposits_all"], 2), n=len(rows))
        lg["seen"] = seen[-300:]
        lg["last_poll"] = now
        for c in new_events:
            self.on_ledger_event(c)
        return new_events

    def _vault_key(self, addr):
        for k, v in self.cfg["vaults"].items():
            if v["address"].lower() == (addr or "").lower():
                return k
        return None

    def on_ledger_event(self, c):
        k = c["kind"]
        amt = round(c["amount"], 2)
        pf = perp_flow(c)
        if pf:
            self._flow("bot", pf)
            if k in ("to_spot", "to_perp"):
                self._flow("other", -pf)  # spot side: reconcile_buckets moves it from 'other' into core/dip
        if k == "external_in" and amt >= f2(self.cfg["deposits"]["min_detect_usd"]):
            if c.get("dex") == "spot":
                self._flow("other", amt)
            self._flow("total", amt)
            self.state["ledger"].setdefault("deposits", []).append({"t": c["time"], "amount": amt, "dex": c.get("dex"), "hash": c["hash"]})
            del self.state["ledger"]["deposits"][:-100]
            self.on_deposit(amt, c)
        elif k == "external_out":
            if c.get("dex") == "spot":
                self._flow("other", -amt)
            self._flow("total", -amt)
            self.event("withdrawal", amount=amt)
        elif k in ("vault_in", "vault_out"):
            vk = self._vault_key(c.get("vault"))
            if vk:
                sgn = 1 if k == "vault_in" else -1
                self._flow(vk, sgn * amt)
        if k in ("vault_in", "vault_out", "to_spot", "to_perp"):
            mv = self.state.setdefault("moves", [])
            mv.append({"t": c["time"], "kind": k, "amount": amt, "vault": c.get("vault")})
            del mv[:-100]

    def sleeve_values_for_alloc(self):
        """ACTUAL balances (vault equities, spot, perp AV) + money already earmarked by open instructions."""
        vals = (self.state.get("equity") or {}).get("values") or {}
        res = self.pending_reserve()
        out = {
            "bot": f2(vals.get("bot")),
            "core": f2(vals.get("core")) + f2(vals.get("earn")),  # EARN_V1: Earn = the BTC core's parked cash
            # the HLP target includes the dip reserve (dip sleeves are funded from HLP)
            "hlp": f2(vals.get("hlp")) + f2(vals.get("dip_BTC")) + f2(vals.get("dip_ETH")),
        }
        for k in self._open_vaults():
            if k != "hlp":
                out[k] = f2(vals.get(k))
        for k, a in res["by"].items():
            if k in out:
                out[k] += a
                out["bot"] -= a
        out["bot"] = max(0.0, out["bot"])
        return out

    def on_deposit(self, amt, c):
        iid = "DEP-" + hashlib.md5(c["hash"].encode()).hexdigest()[:10]
        vals = self.sleeve_values_for_alloc()
        if c.get("dex") != "spot":
            vals["bot"] = max(0.0, vals["bot"] - amt)  # the deposit is already inside perp AV
        else:
            vals["core"] = max(0.0, vals["core"] - amt)
        alloc = allocate_new_money(amt, vals, self._targets(), f2(self.cfg["deposits"]["min_vault_chunk_usd"]))
        v = self.cfg["vaults"]
        names = {"bot": "bot (perp)", "core": "BTC", "hlp": "HLP", "growi": self._vname("growi")}
        parts, steps, acts = [], [], []
        n = 1
        on_spot = c.get("dex") == "spot"
        if on_spot:
            back = round(sum(alloc.get(k, 0.0) for k in ["bot"] + self._open_vaults()), 2)
            if back >= 1:
                steps += ["%d) %s" % (n, x) for x in steps_to_perp(back)]
                acts.append({"kind": "to_perp", "amount": back, "done": False})
                n += 1
        for key in self._open_vaults():
            a = alloc.get(key, 0.0)
            if a > 0:
                parts.append("Βάλε %s στο %s" % (usd(a), v[key]["name"]))
                steps += ["%d) %s: %s" % (n, v[key]["name"], s) for s in steps_vault_deposit(v[key], a)]
                acts.append({"kind": "vault_deposit", "vault": v[key]["address"], "amount": a, "done": False})
                n += 1
        a = alloc.get("bot", 0.0)
        if a > 0:
            parts.append("Τα %s μένουν στο perp για το bot" % usd(a))
            steps.append("%d) Bot (perp): τίποτα για σένα — τα %s μένουν στο perp." % (n, usd(a)))
            n += 1
        a = alloc.get("core", 0.0)
        core_txt = ""
        if a > 0:
            if on_spot:
                core_txt = "Τα %s πάνε στο BTC — τα κάνει το bot." % usd(a)
                steps.append("%d) BTC: τίποτα για σένα· τα χρήματα είναι ήδη στο Spot και το bot αγοράζει μόνο του." % n)
            else:
                core_txt = "Τα %s πάνε στο BTC — τα κάνει το bot (πρώτα μετέφερέ τα στο Spot)." % usd(a)
                steps += ["%d) BTC: %s" % (n, s) for s in steps_to_spot(a)]
                steps.append("Μετά το bot αγοράζει μόνο του BTC (αν BTC > μέσος όρος 200 ημερών, αλλιώς κρατά USDC).")
                acts.append({"kind": "to_spot", "amount": a, "done": False})
        steps.append("Είναι πρόταση: μπορείς να κάνεις ό,τι θέλεις· η επόμενη πρόταση ξαναϋπολογίζεται από τα πραγματικά υπόλοιπα. "
                     "Μετά πάτα «Έγινε» (ή «Απόρριψη»).")
        title = "Ήρθαν %s. %s%s" % (usd(amt), "".join(p + ". " for p in parts), core_txt)
        self.add_instruction(iid, "DEPOSIT", title.strip(), steps, amounts={"amount": amt, "alloc": alloc}, actions=acts,
                             kind="todo" if acts else "info")

    # ---------------- auto-complete instructions ----------------
    def auto_complete(self):
        moves = self.state.get("moves") or []
        vaults = self.state.get("vaults") or {}
        for it in self.open_instructions():
            acts = it.get("actions") or []
            if not acts:
                continue
            created_ms = f2(it.get("created_ts")) * 1000.0 - 120000
            used = set(it.get("used_moves") or [])
            changed = False
            for a in acts:
                if a.get("done"):
                    continue
                need = 0.9 * f2(a.get("amount")) - 0.01
                want = {"vault_deposit": "vault_in", "vault_withdraw": "vault_out", "to_spot": "to_spot", "to_perp": "to_perp"}[a["kind"]]
                for m in moves:
                    mid = "%s-%s-%s" % (m["t"], m["kind"], m["amount"])
                    if mid in used or m["t"] < created_ms or m["kind"] != want:
                        continue
                    if a.get("vault") and (m.get("vault") or "").lower() != a["vault"].lower():
                        continue
                    if m["amount"] >= need:
                        a["done"] = True
                        used.add(mid)
                        changed = True
                        break
                if not a.get("done") and a["kind"] == "vault_deposit":
                    # fallback: userVaultEquities grew by ~the amount since the instruction was created
                    cur = f2((vaults.get(self._vault_key(a["vault"])) or {}).get("equity"))
                    if "equity_at_create" not in a:
                        a["equity_at_create"] = cur
                        changed = True
                    elif cur - f2(a["equity_at_create"]) >= need:
                        a["done"] = True
                        changed = True
            if changed:
                it["used_moves"] = sorted(used)
                self._dirty_instr = True
            if all(a.get("done") for a in acts):
                self.set_instr_status(it["id"], "done", "auto: η αλλαγή φάνηκε on-chain")
        st = self.state["setup"]
        if st["status"] == "instructed":
            for it in self.instr["items"]:
                if it["id"] == st.get("instr_id") and it["status"] in ("done", "dismissed"):
                    st["status"] = "done"
                    st["done_at"] = iso(self.io.now())
                    self.event("setup_done")

    def mvrv_enabled(self):
        return bool(self.cfg.get("spot_mvrv", {}).get("enabled"))

    def mvrv_cash(self):
        # Never release ownership merely because the config is disabled.
        return f2(self.state.get("spot_mvrv", {}).get("reserve_cash"))

    def mvrv_qty(self):
        return sum(f2(x.get("qty")) for x in self.state.get("spot_mvrv", {}).get("lots", []))

    def mvrv_execute(self, mids):
        if not self.mvrv_enabled():
            return None
        ledger = self.state["spot_mvrv"]
        now = dt.datetime.fromtimestamp(self.io.now(), dt.timezone.utc)
        # Fetch attempts, including failures, are cached once per UTC day.
        if ledger.get("fetch_day") != now.date().isoformat():
            ledger["fetch_day"] = now.date().isoformat()
            ledger["point"] = None
            self.save()  # even a process interruption must not hammer the API
            ledger["point"] = spot_mvrv.fetch_mvrv(now)
            self.save()
        cc = self.cfg["core"]
        core = self.state["core"]
        if ledger.get("pending") or not cc.get("live", True) or not self.io.can_trade():
            return None
        today = utc_date(self.io.now())
        if core.get("orders_day") != today:
            core.update(orders_day=today, orders_n=0)
        if int(core.get("orders_n", 0)) >= int(cc["max_orders_per_day"]):
            return None
        budget = spot_mvrv.reserve_budget(ledger, ledger.get("point"),
                    max_buy=f2(cc["max_order_usd"]), min_order=12., now=now)
        spot = self.state.get("spot") or {}
        usdc = spot.get("USDC", {})
        budget = min(budget, f2(self.state["buckets"].get("core_usdc")),
                     max(0., f2(usdc.get("total"))-f2(usdc.get("hold")))) * .995
        px = f2(mids.get(cc["pair"]))
        if px <= 0 or budget < 12.:
            return None
        lim = round_spot_px(px * (1 + f2(cc["slippage_pct"])/100.), cc["sz_decimals"])
        sz = floor_to(budget/lim, cc["sz_decimals"])
        if sz * px < 12.:
            return None
        core["orders_n"] = int(core.get("orders_n", 0)) + 1
        cl = cloid_for("mvrv", today, core["orders_n"], self.state.get("seq", 0))
        ledger["pending"] = {"cloid": cl, "qty": sz, "limit": lim, "ts": iso(self.io.now())}
        self.save()  # write-ahead ownership: timeout/unknown status freezes core, never retry
        res = self.io.order(cc["pair"], True, sz, lim, "Ioc", cl)
        if res.get("status") != "filled" or f2(res.get("filled_sz")) <= 0:
            ledger["pending"]["result"] = str(res)[:300]
            self.save()
            self.event("mvrv_order_needs_reconciliation", cloid=cl)
            return None
        qty, price = f2(res["filled_sz"]), f2(res["avg_px"])
        cost = qty * price
        # Record actual lot FIRST; even an anomalous response may never lose ownership.
        ledger.setdefault("lots", []).append({"cloid": cl, "oid": res.get("oid"), "qty": qty,
                     "price": price, "cost": cost, "ts": iso(self.io.now())})
        # SDK does not expose actual fee here. Reserve conservative configured fee estimate;
        # next spot reconciliation corrects any difference without minting new reserves.
        debit = cost * (1 + f2(cc["taker_fee_pct"])/100.)
        ledger["reserve_cash"] = max(0., f2(ledger.get("reserve_cash"))-debit)
        self.state["buckets"]["core_usdc"] = max(0., f2(self.state["buckets"].get("core_usdc"))-debit)
        ledger["pending"] = None
        self.save()
        self.event("mvrv_fill", qty=qty, price=price, oid=res.get("oid"))
        return ledger["lots"][-1]

    # ---------------- BTC core (LIVE) ----------------
    def core_daily(self, closes):
        cc = self.cfg["core"]
        cl = [c for _, c in closes]
        s = sma(cl, int(cc["sma_days"]))
        if s is None or not cl:
            return None
        regime = "BTC" if cl[-1] > s else "USDC"
        core = self.state["core"]
        if core.get("regime") != regime:
            self.event("core_regime", regime=regime, close=cl[-1], sma200=round(s, 2), date=closes[-1][0])
            if core.get("regime") is not None:
                self.add_instruction("CORE-%s-%s" % (closes[-1][0], regime), "CORE_SWITCH",
                                     "BTC πυρήνας: %s" % ("πάνω από τον μέσο όρο 200 ημερών → αγορά BTC" if regime == "BTC"
                                                          else "κάτω από τον μέσο όρο 200 ημερών → πώληση σε USDC"),
                                     ["Κλείσιμο ημέρας %s: %s, μέσος όρος 200 ημερών %s." % (closes[-1][0], usd0(cl[-1]), usd0(s)),
                                      "Το bot το κάνει μόνο του, δεν χρειάζεται τίποτα από σένα."], kind="info")
        core.update(regime=regime, regime_date=closes[-1][0], close=cl[-1], sma200=s)
        return regime

    def core_execute(self, mids):
        """Bring the core sleeve in line with the regime: one IOC order per cycle, capped per order and per day."""
        cc = dict(self.cfg["core"])
        if self.mvrv_enabled():
            cc["min_order_usd"] = max(12.0, f2(cc["min_order_usd"]))
        core = self.state["core"]
        if self.state.get("spot_mvrv", {}).get("pending"):
            return None  # ambiguous reserve order: protect ALL core BTC until reconciled
        regime = core.get("regime")
        if regime is None or not cc.get("live", True) or not self.io.can_trade():
            return None
        today = utc_date(self.io.now())
        if core.get("orders_day") != today:
            core["orders_day"] = today
            core["orders_n"] = 0
        if int(core.get("orders_n", 0)) >= int(cc["max_orders_per_day"]):
            return None
        px = f2(mids.get(cc["pair"]))
        if px <= 0:
            return None
        b = self.state["buckets"]
        spot = self.state.get("spot") or {}
        usdc = spot.get("USDC", {})
        usdc_free = usdc.get("total", 0.0) - usdc.get("hold", 0.0)
        slip = f2(cc["slippage_pct"]) / 100.0
        if regime == "BTC":
            reserve = self.mvrv_cash()
            cash = min(max(0.0, f2(b.get("core_usdc")) - reserve), max(0.0, usdc_free - reserve)) * 0.995
            if cash < f2(cc["min_order_usd"]):
                return None
            lim = round_spot_px(px * (1 + slip), cc["sz_decimals"])
            sz = floor_to(min(cash, f2(cc["max_order_usd"])) / lim, cc["sz_decimals"])
            is_buy = True
        else:
            tok = spot.get(cc["token"], {})
            core_qty = max(0.0, f2((self.state.get("equity") or {}).get("core_qty")) - self.mvrv_qty())
            sz = floor_to(min(core_qty, tok.get("total", 0.0) - tok.get("hold", 0.0)), cc["sz_decimals"])
            lim = round_spot_px(px * (1 - slip), cc["sz_decimals"])
            is_buy = False
        if sz * px < f2(cc["min_order_usd"]):
            return None
        core["orders_n"] = int(core.get("orders_n", 0)) + 1
        cl = cloid_for("core", today, core["orders_n"], "B" if is_buy else "S")
        res = self.io.order(cc["pair"], is_buy, sz, lim, "Ioc", cl)
        if res.get("status") == "filled" and f2(res.get("filled_sz")) > 0:
            fsz, fpx = f2(res["filled_sz"]), f2(res["avg_px"])
            if is_buy:
                b["core_usdc"] = max(0.0, f2(b.get("core_usdc")) - fsz * fpx)
            else:
                b["core_usdc"] = f2(b.get("core_usdc")) + fsz * fpx * (1 - f2(cc["taker_fee_pct"]) / 100.0)
            tr = {"ts": iso(self.io.now()), "side": "BUY" if is_buy else "SELL", "sz": fsz, "px": fpx, "usd": round(fsz * fpx, 2)}
            core.setdefault("trades", []).append(tr)
            del core["trades"][:-50]
            self.event("core_fill", **tr)
            if self.cfg.get("webhook", True):
                self.io.notify("PLAN_FILL", dict(tr, sleeve="core", coin="BTC", live=True))
            self.add_instruction("COREFILL-" + cl[2:14], "PLAN_FILL",
                                 "Το bot %s BTC %s (πυρήνας)" % ("αγόρασε" if is_buy else "πούλησε", usd(fsz * fpx)),
                                 ["%s %.5f UBTC @ %s." % ("Αγορά" if is_buy else "Πώληση", fsz, usd0(fpx)),
                                  "Δεν χρειάζεται τίποτα από σένα."], kind="info")
            return tr
        core["last_err"] = res.get("error") or res.get("status")
        self.event("core_order_unfilled", res=str(res)[:200])
        return None

    # ---------------- dip ladder ----------------
    def _dip(self, coin):
        d = self.state["dip"].setdefault(coin, {})
        d.setdefault("state", "IDLE")
        return d

    def dip_status(self, coin, price):
        d = self._dip(coin)
        m = (self.state.get("market") or {}).get(coin) or {}
        st = d.get("state")
        if st == "HOLDING" or f2(d.get("qty")) > 0 or f2(d.get("paper_qty")) > 0:
            return "buy"
        if st == "ARMED_WAIT_FUNDS" and not d.get("paper"):
            return "wait"  # armed, waiting for the user to bring the budget to Spot
        if st in ("ARMED_WAIT_FUNDS", "ARMED"):
            return "ready"
        t1 = f2(m.get("tranche1"))
        if t1 > 0 and 0 < price <= t1 * (1 + f2(self.cfg["dip"]["near_within_pct"]) / 100.0):
            return "near"
        return "off"

    def dip_cycle(self, coin, price, daily=False):
        """Per coin: IDLE -> ARMED_WAIT_FUNDS -> ARMED (resting buys) -> HOLDING (sells resting) -> IDLE."""
        dc = self.cfg["dip"]
        cc = dc["coins"][coin]
        d = self._dip(coin)
        m = (self.state.get("market") or {}).get(coin) or {}
        now = self.io.now()
        if price <= 0:
            return d
        if d["state"] == "IDLE":
            t1 = f2(m.get("tranche1"))
            if t1 > 0 and price <= t1 * (1 + f2(dc["arm_within_pct"]) / 100.0) and now >= f2(d.get("cooldown_until")):
                self._dip_arm(coin, d, m, price, self.dip_live())
            return d
        t1 = f2(d.get("low_ref")) * dc["tranches"][0]
        if d["state"] in ("ARMED_WAIT_FUNDS", "ARMED") and f2(d.get("qty")) <= 0 and f2(d.get("paper_qty")) <= 0:
            too_long = now - f2(d.get("armed_ts")) > f2(dc["disarm_days"]) * DAY
            too_high = price > t1 * (1 + f2(dc["disarm_above_pct"]) / 100.0)
            if too_long or too_high:
                self._dip_disarm(coin, d, "90 ημέρες χωρίς αγορά" if too_long else "η τιμή ανέβηκε >25% πάνω από τη βαθμίδα 1")
                return d
        if d["state"] == "ARMED_WAIT_FUNDS":
            have = f2(self.state["buckets"].get("dip_%s_usdc" % coin))
            partial = (have >= f2(dc["min_order_usd"]) and
                       now - f2(d.get("armed_ts")) > f2(dc.get("partial_fund_after_days", 3)) * DAY)
            if not d.get("paper") and partial and have < 0.95 * f2(d.get("budget")):
                self.event("dip_partial_budget", coin=coin, budget=d.get("budget"), have=round(have, 2))
                d["budget"] = round(have, 2)  # user brought less: run the ladder with what is there
            if d.get("paper") or have >= 0.95 * f2(d.get("budget")):
                d["state"] = "ARMED"
                d["funded_ts"] = now
                self.event("dip_funded", coin=coin, usd=round(have, 2), paper=bool(d.get("paper")))
        if d["state"] in ("ARMED", "HOLDING"):
            self._dip_place_buys(coin, d, cc)
            if d.get("paper"):
                self._dip_paper_fills(coin, d, price)
        if d.get("state") == "HOLDING" and d.get("last_buy_ts") and daily:
            age = now - f2(d.get("last_buy_ts"))
            avg = f2(d.get("avg_cost"))
            if age > f2(dc["safeguard_days"]) * DAY and price > max(avg * (1 + f2(dc["safeguard_min_gain_pct"]) / 100.0),
                                                                    f2(m.get("sma200"))):
                self._dip_safeguard_sell(coin, d, cc, price)
        return d

    def _ctx_line(self, coin):
        m = (self.state.get("market") or {}).get(coin) or {}
        parts = []
        if m.get("mayer"):
            parts.append("Mayer %.2f" % m["mayer"])
        if m.get("wma200"):
            parts.append("200W MA %s (%.2f×)" % (usd0(m["wma200"]), f2(m.get("wma_ratio"))))
        return "Πλαίσιο: " + (", ".join(parts) if parts else "—")

    def _dip_arm(self, coin, d, m, price, live):
        dc = self.cfg["dip"]
        total = f2((self.state.get("equity") or {}).get("total"))
        budget = round(total * f2(dc["budget_pct_per_coin"]) / 100.0, 2)
        L = f2(m.get("low_ref"))  # frozen for the whole episode from here on
        if budget <= 0 or L <= 0:
            return
        ep = "%s-%s" % (coin, utc_date(self.io.now()))
        levels = [round_spot_px(x, dc["coins"][coin]["sz_decimals"]) for x in ladder_levels(L, dc["tranches"])]
        d.clear()
        d.update({"state": "ARMED_WAIT_FUNDS", "episode": ep, "low_ref": L, "levels": levels, "budget": budget,
                  "armed_ts": self.io.now(), "armed_price": price, "paper": not live, "qty": 0.0, "cost": 0.0,
                  "avg_cost": 0.0, "paper_qty": 0.0, "paper_cost": 0.0, "buys": [], "sells": [], "sold_levels": [],
                  "sell_ver": 0, "realized": 0.0})
        self.event("dip_arm", coin=coin, episode=ep, low_ref=L, levels=levels, budget=budget, paper=not live)
        hlp = self.cfg["vaults"]["hlp"]
        locked = ((self.state.get("vaults") or {}).get("hlp") or {}).get("locked_until")
        lv_txt = ", ".join(usd0(x) for x in levels)
        head = "Η τιμή %s (%s) είναι μέσα στο 10%% από τη βαθμίδα 1 (%s). Χαμηλό αναφοράς (παγωμένο): %s." % (
            coin, usd0(price), usd0(levels[0]), usd0(L))
        if live:
            steps = [head]
            steps += ["1) " + s for s in steps_vault_withdraw(hlp, budget)]
            steps += ["2) " + s for s in steps_to_spot(budget)]
            steps.append("Μετά το bot βάζει μόνο του 4 εντολές αγοράς στα %s." % lv_txt)
            if locked and locked > self.io.now():
                steps.append("Προσοχή: το HLP είναι κλειδωμένο μέχρι %s (τοπική ώρα)· αν βιάζεσαι πάρε το υπόλοιπο από "
                             "το %s (κλείδωμα 1 ημέρας), ποτέ από τον BTC πυρήνα." % (athens_str(locked), self._vname("growi")))
            steps.append(self._ctx_line(coin))
            self.add_instruction("DIPARM-" + ep, "DIP_ARM", "Dip %s: βγάλε %s από το HLP για αγορές στον πάτο" % (coin, usd(budget)),
                                 steps, amounts={"budget": budget, "levels": levels},
                                 actions=[{"kind": "vault_withdraw", "vault": hlp["address"], "amount": budget, "done": False},
                                          {"kind": "to_spot", "amount": budget, "done": False}])
        else:
            steps = [head, "ΔΟΚΙΜΑΣΤΙΚΗ ΛΕΙΤΟΥΡΓΙΑ: ΜΗΝ βγάλεις χρήματα από το HLP.",
                     "Σε κανονική λειτουργία θα έβγαζες %s από το HLP → Spot και το bot θα έβαζε αγορές στα %s." % (usd(budget), lv_txt),
                     "Τώρα οι εντολές μόνο καταγράφονται.", self._ctx_line(coin)]
            self.add_instruction("DIPARM-" + ep, "DIP_ARM", "Dip %s: σήμα πάτου (δοκιμή) — βαθμίδα 1 %s" % (coin, usd0(levels[0])),
                                 steps, kind="info", amounts={"budget": budget, "levels": levels})

    def _dip_place_buys(self, coin, d, cc):
        dc = self.cfg["dip"]
        if not d.get("buys"):
            idx = ladder_slots(len(d["levels"]), f2(d["budget"]), f2(dc["min_order_usd"]))
            if not idx:
                if not d.get("small_budget_noted"):
                    d["small_budget_noted"] = True
                    self.event("dip_budget_too_small", coin=coin, budget=d.get("budget"))
                return
            per = f2(d["budget"]) / float(len(idx))
            for i in idx:
                lv = d["levels"][i]
                d["buys"].append({"i": i, "px": lv, "sz": floor_to(per / lv, cc["sz_decimals"]),
                                  "cloid": cloid_for("dipbuy", d["episode"], i), "status": "planned", "filled": 0.0})
        for o in d["buys"]:
            if o["status"] != "planned":
                continue
            if o["sz"] * o["px"] < f2(dc["min_order_usd"]):
                o["status"] = "skipped_small"
                continue
            if d.get("paper"):
                o["status"] = "dry_run"
                self.event("dip_order_dry_run", coin=coin, side="BUY", px=o["px"], sz=o["sz"], cloid=o["cloid"])
                continue
            if not self.io.can_trade():
                return
            o["status"] = "placing"
            self.save()  # intent persisted before the network call; same cloid on retry
            res = self.io.order(cc["pair"], True, o["sz"], o["px"], "Gtc", o["cloid"])
            if res.get("ok"):
                o["status"] = "resting" if res["status"] == "resting" else "filled_pending"
                o["oid"] = res.get("oid")
                self.event("dip_order", coin=coin, side="BUY", px=o["px"], sz=o["sz"], cloid=o["cloid"], status=o["status"])
            else:
                o["status"] = "placing"  # unknown outcome -> reconcile via orderStatus(cloid) before any resend
                o["last_err"] = res.get("error")
                self._err("dip_order_%s" % coin, res.get("error"))

    def _dip_paper_fills(self, coin, d, price):
        """Dry-run bookkeeping only: simulate resting-limit fills on the mid price (never real money)."""
        bought = False
        for o in d["buys"]:
            if o["status"] == "dry_run" and price <= o["px"]:
                o["status"] = "paper_filled"
                o["filled"] = o["sz"]
                d["paper_qty"] = f2(d.get("paper_qty")) + o["sz"]
                d["paper_cost"] = f2(d.get("paper_cost")) + o["sz"] * o["px"]
                d["last_buy_ts"] = self.io.now()
                bought = True
                self._fill_notice(coin, "BUY", o["sz"], o["px"], paper=True, tranche=o["i"] + 1)
        if bought:
            d["state"] = "HOLDING"
            d["avg_cost"] = d["paper_cost"] / d["paper_qty"]
        q = f2(d.get("paper_qty"))
        avg = f2(d.get("avg_cost"))
        if q <= 0 or avg <= 0:
            return
        levels = self.cfg["dip"]["sell_levels"]
        for i, lv in enumerate(levels):
            if i in d["sold_levels"] or price < avg * lv:
                continue
            left_levels = len(levels) - len(d["sold_levels"])
            sz = q / left_levels if left_levels > 1 else q
            d["sold_levels"].append(i)
            d["paper_qty"] = q - sz
            d["realized"] = f2(d.get("realized")) + sz * (avg * lv - avg)
            q = d["paper_qty"]
            self._fill_notice(coin, "SELL", sz, avg * lv, paper=True, level=i)
        if q <= 1e-12 and d["sold_levels"]:
            self._dip_close(coin, d, paper=True)

    def _fill_notice(self, coin, side, sz, px, paper, **kw):
        payload = {"sleeve": "dip_" + coin, "coin": coin, "side": side, "sz": sz, "px": px, "usd": round(sz * px, 2),
                   "live": not paper}
        payload.update(kw)
        self.event("dip_fill", **payload)
        if self.cfg.get("webhook", True):
            self.io.notify("PLAN_FILL", payload)
        what = "αγορά" if side == "BUY" else "πώληση"
        tag = " (δοκιμή)" if paper else ""
        self.add_instruction("DIPFILL-%s-%s-%s-%d" % (coin, side, kw.get("tranche", kw.get("level", "")), int(self.io.now())),
                             "PLAN_FILL", "Dip %s: %s %s @ %s%s" % (coin, what, usd(sz * px), usd0(px), tag),
                             ["Ποσότητα %.5f %s." % (sz, coin), "Δεν χρειάζεται τίποτα από σένα."], kind="info")

    def _order_filled_sz(self, o, open_by_cloid):
        """Filled size of one of our orders (None = unknown, retry later). Sets o['_final']."""
        if o["cloid"] in open_by_cloid:
            oo = open_by_cloid[o["cloid"]]
            o["_final"] = False
            o["status"] = "resting"
            return max(0.0, f2(oo.get("origSz")) - f2(oo.get("sz")))
        try:
            st = self.io.info({"type": "orderStatus", "user": self.acct, "oid": o["cloid"]})
        except Exception as e:
            self._err("orderStatus", e)
            return None
        if not st or st.get("status") != "order":
            if o.get("status") == "placing":
                o["attempts"] = int(o.get("attempts", 0)) + 1
                # never reached the exchange -> safe to send again with the same cloid (max 5 tries)
                o["status"] = "planned" if o["attempts"] < 5 else "error"
            return None
        od = st["order"]
        inner = od.get("order", {})
        status = od.get("status")
        filled = max(0.0, f2(inner.get("origSz")) - f2(inner.get("sz")))
        if status in ("open", "triggered"):
            o["_final"] = False
            o["status"] = "resting"
        else:
            o["_final"] = True
            if status == "filled":
                filled = f2(inner.get("origSz"))
        return filled

    def dip_reconcile_orders(self):
        """Live orders: read open orders + orderStatus by cloid; book fills; re-place the sell ladder after buys."""
        dc = self.cfg["dip"]
        act = ("resting", "filled_pending", "placing")
        if not any(not (self.state["dip"].get(c) or {}).get("paper") and
                   any(o.get("status") in act for o in (self.state["dip"].get(c) or {}).get("buys", []) +
                       (self.state["dip"].get(c) or {}).get("sells", []))
                   for c in dc["coins"]):
            return
        oo = self.io.info({"type": "frontendOpenOrders", "user": self.acct}) or []
        open_by_cloid = {str(o.get("cloid")): o for o in oo if o.get("cloid")}
        b = self.state["buckets"]
        for coin, cc in dc["coins"].items():
            d = self.state["dip"].get(coin) or {}
            if not d or d.get("paper"):
                continue
            bought = False
            for o in d.get("buys", []):
                if o.get("status") not in act:
                    continue
                filled = self._order_filled_sz(o, open_by_cloid)
                if filled is None:
                    continue
                newf = filled - f2(o.get("filled"))
                if newf > 0:
                    fee = newf * f2(dc["maker_fee_pct"]) / 100.0  # spot buy fee is charged in the base token
                    o["filled"] = filled
                    d["qty"] = f2(d.get("qty")) + newf - fee
                    d["cost"] = f2(d.get("cost")) + newf * o["px"]
                    k = "dip_%s_usdc" % coin
                    b[k] = max(0.0, f2(b.get(k)) - newf * o["px"])
                    d["avg_cost"] = d["cost"] / d["qty"] if d["qty"] > 0 else 0.0
                    d["last_buy_ts"] = self.io.now()
                    d["state"] = "HOLDING"
                    bought = True
                    self._fill_notice(coin, "BUY", newf, o["px"], paper=False, tranche=o["i"] + 1)
                if o.get("_final"):
                    o["status"] = "filled" if filled >= o["sz"] * 0.999 else "canceled"
            for o in d.get("sells", []):
                if o.get("status") not in act:
                    continue
                filled = self._order_filled_sz(o, open_by_cloid)
                if filled is None:
                    continue
                newf = filled - f2(o.get("filled"))
                if newf > 0:
                    o["filled"] = filled
                    proceeds = newf * o["px"] * (1 - f2(dc["maker_fee_pct"]) / 100.0)
                    avg = f2(d.get("avg_cost"))
                    d["qty"] = max(0.0, f2(d.get("qty")) - newf)
                    d["cost"] = max(0.0, f2(d.get("cost")) - newf * avg)
                    d["realized"] = f2(d.get("realized")) + proceeds - newf * avg
                    k = "dip_%s_usdc" % coin
                    b[k] = f2(b.get(k)) + proceeds
                    self._fill_notice(coin, "SELL", newf, o["px"], paper=False, level=o["i"])
                if o.get("_final"):
                    o["status"] = "filled" if filled >= o["sz"] * 0.999 else "canceled"
                    if o["status"] == "filled" and o["i"] not in d["sold_levels"]:
                        d["sold_levels"].append(o["i"])
            if bought:
                self._dip_replace_sells(coin, d, cc)
            all_buys_done = all(o.get("status") not in act + ("planned",) for o in d.get("buys", []))
            if d.get("state") == "HOLDING" and d.get("sold_levels") and f2(d.get("qty")) * f2(d.get("avg_cost")) < 1.0 \
                    and all_buys_done and not any(o.get("status") in act for o in d.get("sells", [])):
                self._dip_close(coin, d, paper=False)

    def _dip_replace_sells(self, coin, d, cc):
        dc = self.cfg["dip"]
        for o in d.get("sells", []):
            if o.get("status") == "resting":
                self.io.cancel(cc["pair"], o["cloid"])
                o["status"] = "canceled_replace"
        d["sell_ver"] = int(d.get("sell_ver", 0)) + 1
        avg = f2(d.get("avg_cost"))
        ladder = sell_ladder(f2(d.get("qty")), avg, dc["sell_levels"], d.get("sold_levels"), f2(dc["min_order_usd"]), cc["sz_decimals"])
        for (i, px, sz) in ladder:
            if px < avg:  # hard rule: never sell below average cost
                continue
            cl = cloid_for("dipsell", d["episode"], d["sell_ver"], i)
            o = {"i": i, "px": px, "sz": sz, "cloid": cl, "status": "placing", "filled": 0.0}
            d["sells"].append(o)
            self.save()
            res = self.io.order(cc["pair"], False, sz, px, "Gtc", cl)
            if res.get("ok"):
                o["status"] = "resting" if res["status"] == "resting" else "filled_pending"
                self.event("dip_order", coin=coin, side="SELL", px=px, sz=sz, cloid=cl)
            else:
                o["status"] = "error"
                self._err("dip_sell_%s" % coin, res.get("error"))
        d["sells"] = [o for o in d["sells"] if o["status"] != "canceled_replace"][-12:]

    def _dip_safeguard_sell(self, coin, d, cc, price):
        dc = self.cfg["dip"]
        if d.get("paper"):
            q = f2(d.get("paper_qty"))
            if q > 0:
                d["realized"] = f2(d.get("realized")) + q * (price - f2(d.get("avg_cost")))
                d["paper_qty"] = 0.0
                self._fill_notice(coin, "SELL", q, price, paper=True, level="safeguard")
                self._dip_close(coin, d, paper=True)
            return
        for o in d.get("sells", []) + d.get("buys", []):
            if o.get("status") == "resting":
                self.io.cancel(cc["pair"], o["cloid"])
                o["status"] = "canceled"
        q = floor_to(f2(d.get("qty")), cc["sz_decimals"])
        avg = f2(d.get("avg_cost"))
        lim = round_spot_px(max(price * (1 - f2(dc["slippage_pct"]) / 100.0), avg * 1.001), cc["sz_decimals"])
        if q * lim < f2(dc["min_order_usd"]):
            return
        res = self.io.order(cc["pair"], False, q, lim, "Ioc", cloid_for("dipsafe", d["episode"], utc_date(self.io.now())))
        if res.get("status") == "filled":
            fsz, fpx = f2(res["filled_sz"]), f2(res["avg_px"])
            proceeds = fsz * fpx * (1 - f2(dc["taker_fee_pct"]) / 100.0)
            d["qty"] = max(0.0, f2(d.get("qty")) - fsz)
            d["realized"] = f2(d.get("realized")) + proceeds - fsz * avg
            k = "dip_%s_usdc" % coin
            self.state["buckets"][k] = f2(self.state["buckets"].get(k)) + proceeds
            self._fill_notice(coin, "SELL", fsz, fpx, paper=False, level="safeguard")
            if d["qty"] * fpx < 1.0:
                self._dip_close(coin, d, paper=False)

    def _release_to_outbox(self, coin, cash):
        b = self.state["buckets"]
        k = "dip_%s_usdc" % coin
        amt = min(cash, f2(b.get(k)))
        b[k] = f2(b.get(k)) - amt
        b["outbox_usdc"] = f2(b.get("outbox_usdc")) + amt
        self._flow("dip_" + coin, -amt)
        self._flow("other", amt)
        return amt

    def _dip_disarm(self, coin, d, why):
        cc = self.cfg["dip"]["coins"][coin]
        for o in d.get("buys", []):
            if o.get("status") == "resting":
                self.io.cancel(cc["pair"], o["cloid"])
                o["status"] = "canceled"
        cash = 0.0 if d.get("paper") else f2(self.state["buckets"].get("dip_%s_usdc" % coin))
        ep = d.get("episode")
        self.event("dip_disarm", coin=coin, why=why, cash=round(cash, 2), paper=bool(d.get("paper")))
        if cash >= 1.0:
            self._release_to_outbox(coin, cash)
            hlp = self.cfg["vaults"]["hlp"]
            steps = ["Ακύρωση σήματος %s: %s. Οι εντολές αγοράς ακυρώθηκαν." % (coin, why)]
            steps += ["1) " + s for s in steps_to_perp(cash)]
            steps += ["2) " + s for s in steps_vault_deposit(hlp, cash)]
            self.add_instruction("DIPDISARM-%s" % ep, "DIP_DISARM", "Dip %s: βάλε πίσω %s στο HLP" % (coin, usd(cash)), steps,
                                 amounts={"cash": round(cash, 2)},
                                 actions=[{"kind": "to_perp", "amount": round(cash, 2), "done": False},
                                          {"kind": "vault_deposit", "vault": hlp["address"], "amount": round(cash, 2), "done": False}])
        else:
            self.add_instruction("DIPDISARM-%s" % ep, "DIP_DISARM", "Dip %s: το σήμα ακυρώθηκε (%s)" % (coin, why),
                                 ["Δεν χρειάζεται τίποτα από σένα."], kind="info")
        d.clear()
        d.update({"state": "IDLE", "cooldown_until": self.io.now() + f2(self.cfg["dip"]["rearm_cooldown_days"]) * DAY,
                  "last_episode": ep})

    def _dip_close(self, coin, d, paper):
        ep = d.get("episode")
        realized = f2(d.get("realized"))
        self.event("dip_closed", coin=coin, episode=ep, realized=round(realized, 2), paper=paper)
        if paper:
            self.add_instruction("DIPCLOSE-%s" % ep, "DIP_CLOSED", "Dip %s (δοκιμή): ο κύκλος έκλεισε, κέρδος %s" % (coin, usd(realized)),
                                 ["Ήταν δοκιμαστική λειτουργία· δεν κινήθηκαν χρήματα."], kind="info")
        else:
            b = self.state["buckets"]
            k = "dip_%s_usdc" % coin
            cash = f2(b.get(k))
            alloc = allocate_new_money(cash, self.sleeve_values_for_alloc(), self.cfg["targets"],
                                       f2(self.cfg["deposits"]["min_vault_chunk_usd"])) if cash > 1 else {}
            core_part = alloc.get("core", 0.0)
            if core_part > 0:  # the BTC share stays in spot and moves straight into the core sleeve
                b[k] = f2(b.get(k)) - core_part
                b["core_usdc"] = f2(b.get("core_usdc")) + core_part
                self._flow("dip_" + coin, -core_part)
                self._flow("core", core_part)
            rest = round(cash - core_part, 2)
            if rest > 0:
                self._release_to_outbox(coin, rest)
            v = self.cfg["vaults"]
            steps = ["Ο κύκλος dip %s έκλεισε με καθαρό κέρδος %s. Διαθέσιμα %s." % (coin, usd(realized), usd(cash))]
            acts = []
            if rest > 0:
                steps += ["1) " + s for s in steps_to_perp(rest)]
                acts.append({"kind": "to_perp", "amount": rest, "done": False})
            n = 2
            for key in self._open_vaults():
                a = alloc.get(key, 0.0)
                if a > 0:
                    steps += ["%d) %s: %s" % (n, v[key]["name"], s) for s in steps_vault_deposit(v[key], a)]
                    acts.append({"kind": "vault_deposit", "vault": v[key]["address"], "amount": a, "done": False})
                    n += 1
            if core_part > 0:
                steps.append("Τα %s για BTC μένουν στο Spot — τα κάνει το bot." % usd(core_part))
            self.add_instruction("DIPCLOSE-%s" % ep, "DIP_CLOSED", "Dip %s: ο κύκλος έκλεισε — μοίρασε %s" % (coin, usd(cash)),
                                 steps, amounts={"cash": round(cash, 2), "alloc": alloc}, actions=acts,
                                 kind="todo" if acts else "info")
        d.clear()
        d.update({"state": "IDLE", "last_episode": ep, "cooldown_until": 0})

    # ---------------- reminders & reviews ----------------
    def reminders(self):
        now = self.io.now()
        a = athens_dt(now)
        rc = self.cfg["reminders"]
        rem = self.state["reminders"]
        active = self.state["setup"]["status"] != "pending"
        ym = a.strftime("%Y-%m")
        if active and a.day == int(rc["monthly_day"]) and rem.get("monthly") != ym:
            rem["monthly"] = ym
            alloc = allocate_new_money(40.0, self.sleeve_values_for_alloc(), self._targets(), 10.0)
            names = {"bot": "Bot perp", "core": "BTC", "hlp": "HLP", "growi": self._vname("growi")}
            hint = ", ".join("%s %s" % (names.get(k, k), usd(v)) for k, v in sorted(alloc.items()))
            self.add_instruction("MONTHLY-" + ym, "MONTHLY", "Μηνιαία κατάθεση: στείλε $%d–$%d" % (rc["dca_min_usd"], rc["dca_max_usd"]),
                                 ["Στείλε $%d–$%d USDC στον λογαριασμό σου στο Hyperliquid (%s)." % (rc["dca_min_usd"], rc["dca_max_usd"], _short(self.acct)),
                                  "Μόλις φτάσουν, το bot θα σου πει ακριβώς πού να πάνε (π.χ. για $40 σήμερα: %s)." % hint,
                                  "Κάνε τις καταθέσεις στο HLP μία φορά τον μήνα (κλείδωμα 4 ημερών)."])
        if active and a.day == 1 and a.month in rc["quarter_months"]:
            q = "%d-Q%d" % (a.year, (a.month - 1) // 3 + 1)
            if rem.get("quarterly") != q:
                rem["quarterly"] = q
                hr = self.state.get("hlp_review") or {}
                gt = self.state.get("growi_track") or {}
                dd = (1 - f2(gt.get("index", 1)) / f2(gt.get("peak", 1))) * 100.0 if f2(gt.get("peak")) > 0 else 0.0
                rv = self.cfg["reviews"]
                fmt = lambda x: ("%.1f%%" % x) if x is not None else "—"
                qsteps = ["HLP: απόδοση 12 μηνών %s (κανόνας: ≥ %.0f%%)." % (fmt(hr.get("ret_12m_pct")), rv["hlp_min_12m_return_pct"])]
                if "growi" not in self._closed():
                    qsteps.append("%s: απόδοση 12 μηνών %s· πτώση της θέσης μας από το μέγιστο %.1f%% (έξοδος στο -%.0f%%)." % (
                        self._vname("growi"), fmt(hr.get("growi_ret_12m_pct")), dd, rv["growi_exit_drawdown_pct"]))
                self.add_instruction("QUARTER-" + q, "QUARTERLY", "Τριμηνιαίος έλεγχος vaults (%s)" % q,
                                     qsteps + [
                                      "Αν ένα vault έκλεισε, άλλαξε στρατηγική/μόχλευση ή σπάει τους κανόνες, ζήτα νέα ανάλυση vaults.",
                                      "Πάτα «Έγινε» όταν το δεις."])
        dc = self.cfg["dip"]
        if dc.get("dry_run_orders", True) and utc_date(now) >= str(dc.get("live_not_before")) and not rem.get("golive"):
            rem["golive"] = utc_date(now)
            self.add_instruction("DIP-GOLIVE", "DIP_GOLIVE", "Dip ladder: τέλος δοκιμαστικής περιόδου",
                                 ["Από %s το dip ladder επιτρέπεται να στέλνει πραγματικές εντολές." % dc.get("live_not_before"),
                                  "Για ενεργοποίηση: config.json → plan.dip.dry_run_orders = false και επανεκκίνηση του hyperliquid-bot.",
                                  "Μέχρι τότε σήματα και οδηγίες λειτουργούν κανονικά, οι εντολές μόνο καταγράφονται."])

    def growi_track(self):
        """Deposit-aware index of OUR Growi position (daily); exit rule: -15% from its peak."""
        if "growi" in self._closed():
            self.state["growi_flow_day"] = 0.0
            return  # sleeve listed in closed_sleeves: no more tracking / exit alerts
        gt = self.state["growi_track"]
        v = f2(((self.state.get("vaults") or {}).get("growi") or {}).get("equity"))
        fl = f2(self.state.get("growi_flow_day"))
        last = gt.get("last_value")
        if last is not None and f2(last) > 1.0 and v > 0:
            r = (v - fl) / f2(last) - 1.0
            gt["index"] = f2(gt.get("index", 1.0)) * (1.0 + max(-0.9, min(1.0, r)))
            gt["peak"] = max(f2(gt.get("peak", 1.0)), gt["index"])
        gt["last_value"] = v
        self.state["growi_flow_day"] = 0.0
        lim = f2(self.cfg["reviews"]["growi_exit_drawdown_pct"]) / 100.0
        if v > 5 and gt["index"] < gt["peak"] * (1 - lim) and gt.get("alerted_peak") != gt["peak"]:
            gt["alerted_peak"] = gt["peak"]
            hlp, gro = self.cfg["vaults"]["hlp"], self.cfg["vaults"]["growi"]
            dd = (1 - gt["index"] / gt["peak"]) * 100.0
            gname = self._vname("growi")
            steps = ["Η θέση μας στο %s έπεσε %.1f%% από το μέγιστό της (κανόνας: έξοδος στο -%.0f%%)." % (gname, dd, lim * 100)]
            steps += ["1) " + s for s in steps_vault_withdraw(gro, v)]
            steps += ["2) " + s for s in steps_vault_deposit(hlp, v)]
            steps.append("Μετά ζήτα νέα ανάλυση για αντικαταστάτη του %s." % gname)
            self.add_instruction("GROWIEXIT-%s" % utc_date(self.io.now()), "GROWI_EXIT", "Κανόνας εξόδου %s: βγάλε %s" % (gname, usd(v)), steps,
                                 amounts={"amount": round(v, 2)},
                                 actions=[{"kind": "vault_withdraw", "vault": gro["address"], "amount": round(v * 0.95, 2), "done": False}])

    def vault_review(self):
        rv = self.cfg["reviews"]
        hr = self.state["hlp_review"]
        if self.io.now() - f2(hr.get("last_ts")) < f2(rv["vault_details_every_days"]) * DAY:
            return
        hr["last_ts"] = self.io.now()
        for key, out_key in [x for x in (("hlp", "ret_12m_pct"), ("growi", "growi_ret_12m_pct")) if x[0] not in self._closed()]:
            try:
                d = self.io.info({"type": "vaultDetails", "vaultAddress": self.cfg["vaults"][key]["address"]})
                hr[out_key] = vault_12m_return(d or {}, self.io.now())
                hr[key + "_closed"] = bool((d or {}).get("isClosed"))
                hr[key + "_apr"] = (d or {}).get("apr")
            except Exception as e:
                self._err("vaultDetails_" + key, e)
        r = hr.get("ret_12m_pct")
        a = athens_dt(self.io.now())
        q = "%d-Q%d" % (a.year, (a.month - 1) // 3 + 1)
        if r is not None and r < f2(rv["hlp_min_12m_return_pct"]) and hr.get("alerted_q") != q:
            hr["alerted_q"] = q
            self.add_instruction("HLPREVIEW-" + q, "HLP_REVIEW",
                                 "HLP: απόδοση 12 μηνών %.1f%% < %.0f%% — επανεξέταση" % (r, rv["hlp_min_12m_return_pct"]),
                                 ["Κανόνας: αν το HLP αποδίδει κάτω από %.0f%% τον χρόνο, ξανακοιτάμε την κατανομή." % rv["hlp_min_12m_return_pct"],
                                  "Δεν χρειάζεται άμεση κίνηση· ζήτα νέα ανάλυση vaults."])

    # ---------------- daily snapshot & performance ----------------
    def daily_snapshot(self, day):
        vals = dict((self.state.get("equity") or {}).get("values") or {})
        if not vals or (self.history and self.history[-1].get("date") == day):
            return False
        fl = dict(self.state.get("flows_live") or {})
        self.history.append({"date": day, "ts": iso(self.io.now()), "values": {k: round(f2(v), 4) for k, v in vals.items()},
                             "flows": {k: round(f2(v), 4) for k, v in fl.items()}})
        del self.history[:-800]
        self._dirty_hist = True
        self.state["growi_flow_day"] = f2(fl.get("growi"))
        self.state["flows_live"] = {}
        return True

    def compute_perf(self):
        vals = dict((self.state.get("equity") or {}).get("values") or {})
        if not vals:
            return {}
        p = period_stats(self.history, vals, self.state.get("flows_live") or {}, self.io.now())
        nd = round(f2(self.state["ledger"].get("net_deposits_all")), 2)
        p["net_deposits_all"] = nd
        p["pnl_vs_deposits"] = round(f2(vals.get("total")) - nd, 2) if nd > 0 else None
        p["pnl_vs_deposits_pct"] = round((f2(vals.get("total")) / nd - 1) * 100.0, 2) if nd > 0 else None
        self.state["perf"] = p
        return p

    # ---------------- market (daily heavy) ----------------
    def refresh_market(self, mids):
        dc = self.cfg["dip"]
        now = self.io.now()
        today = utc_date(now)
        out = {}
        for coin, cc in dc["coins"].items():
            closes = completed_daily_closes(self.fetch_candles(cc["candle_coin"]), now)
            px = f2(mids.get(cc["pair"])) or f2(mids.get(cc["candle_coin"]))
            m = market_metrics(closes, today, dc, price=px)
            m["n_days"] = len(closes)
            if closes and closes[-1][0] < utc_date(now - 2 * DAY):
                raise RuntimeError("stale daily candles for %s (last %s)" % (coin, closes[-1][0]))
            out[coin] = m
            if coin == "BTC":
                self.core_daily(closes)
        self.state["market"] = out
        self.state["daily"]["last_candles_ts"] = now
        return out

    def ui_snapshot(self, mids):
        """Compact read-only block for the TFT and the dashboard."""
        sig = {}
        for coin, cc in self.cfg["dip"]["coins"].items():
            m = (self.state.get("market") or {}).get(coin) or {}
            px = f2(mids.get(cc["pair"])) or f2(mids.get(cc["candle_coin"])) or f2(m.get("close"))
            d = self.state["dip"].get(coin) or {}
            levels = d.get("levels") or ([round(f2(m.get("low_ref")) * f, 2) for f in self.cfg["dip"]["tranches"]] if m.get("low_ref") else [])
            t1 = f2(levels[0]) if levels else 0.0
            st = self.dip_status(coin, px)
            sig[coin] = {"price": px, "tranche1": t1, "dist_pct": ((px / t1 - 1) * 100.0) if (px and t1) else None,
                         "status": st, "status_gr": DIP_STATUS_GR[st], "mayer": m.get("mayer"), "wma200": m.get("wma200"),
                         "wma_ratio": m.get("wma_ratio"), "sma200": m.get("sma200"), "low_ref": d.get("low_ref") or m.get("low_ref"),
                         "frozen": bool(d.get("low_ref")), "state": d.get("state", "IDLE"), "paper": bool(d.get("paper")),
                         "levels": levels, "qty": f2(d.get("qty")) or f2(d.get("paper_qty")), "avg_cost": f2(d.get("avg_cost"))}
        core = self.state["core"]
        items = self.instr["items"]
        eq = self.state.get("equity") or {}
        vals = eq.get("values") or {}
        total = f2(eq.get("total"))
        t = self._targets()
        pr = self.state.get("perp") or {}
        bpx = f2(eq.get("btc_px"))
        core_btc_qty = f2(eq.get("core_qty"))
        pct = lambda x: round(x / total * 100.0, 1) if total > 0 else 0.0
        dip_val = f2(vals.get("dip_BTC")) + f2(vals.get("dip_ETH"))
        parked = self.perp_parked()
        pvault = (self.cfg.get("perp_parked") or {}).get("vault", "hlp")
        bot_t = f2(self.cfg["targets"].get("bot")) / (sum(f2(self.cfg["targets"].get(k)) for k in TARGET_SLEEVES if k not in self._closed()) or 1.0)
        money = [
            {"key": "perp", "label": "Perp περιθώριο (bot)", "usd": round(f2(eq.get("perp_av")), 2),
             "note": ("παρκαρισμένο στο %s%s · στόχος %.1f%% όταν επιστρέψει" % (
                         self.cfg["vaults"].get(pvault, {}).get("name", pvault),
                         (" έως ~%s" % (self.cfg.get("perp_parked") or {}).get("until")) if (self.cfg.get("perp_parked") or {}).get("until") else "",
                         bot_t * 100))
                     if parked else
                     "ελεύθερο %s%s%s" % (usd(pr.get("free")), (", προς μεταφορά %s" % usd(pr.get("reserve"))) if f2(pr.get("reserve")) >= 1 else "",
                                          (" · ελάχ. %s" % usd(f2(self.cfg.get("bot_min_usd")))) if f2(self.cfg.get("bot_min_usd")) > 0 else ""),
             "target_pct": None if parked else round(t["bot"] * 100, 1), "actual_pct": pct(f2(vals.get("bot"))),
             "parked": parked},
            {"key": "spot_btc", "label": "Bitcoin (Spot)", "usd": round(core_btc_qty * bpx, 2),
             "note": "%.5f BTC του πυρήνα (στόχος μαζί με USDC)" % core_btc_qty + (
                 " · BTC bucket %s μέσα στο HLP" % usd(f2(self.cfg.get("btc_bucket_usd"))) if f2(self.cfg.get("btc_bucket_usd")) > 0 else ""),
             "target_pct": round(t["core"] * 100, 1),
             "actual_pct": pct(f2(vals.get("core")) + f2(vals.get("earn")))},
            {"key": "spot_usdc", "label": "USDC μετρητά (Spot)", "usd": round(f2(eq.get("spot_usdc")), 2),
             "note": "περιμένουν αγορά BTC ή dip", "target_pct": None, "actual_pct": pct(f2(eq.get("spot_usdc")))},
            {"key": "earn", "label": "Earn USDC (τόκος)", "usd": round(f2(vals.get("earn")), 2),
             "note": "βάση %s · τόκος %s" % (usd(f2((self.state.get("earn") or {}).get("basis"))),
                                             ("+$%.2f" % f2((self.state.get("earn") or {}).get("interest")))),
             "target_pct": None, "actual_pct": pct(f2(vals.get("earn")))},
            {"key": "hlp", "label": "HLP vault", "usd": round(f2(vals.get("hlp")), 2),
             "note": "στόχος μαζί με dip" + (" + παρκαρισμένο perp" if parked and pvault == "hlp" else "") + (
                 " · εκ των οποίων BTC bucket %s" % usd(f2(self.cfg.get("btc_bucket_usd"))) if f2(self.cfg.get("btc_bucket_usd")) > 0 else ""),
             "btc_bucket_usd": round(f2(self.cfg.get("btc_bucket_usd")), 2),
             "target_pct": round(t["hlp"] * 100, 1), "actual_pct": pct(f2(vals.get("hlp")) + dip_val)},
        ] + [
            {"key": k, "label": "%s vault" % self.cfg["vaults"][k].get("name", k), "usd": round(f2(vals.get(k)), 2), "note": "",
             "target_pct": round(t.get(k, 0.0) * 100, 1), "actual_pct": pct(f2(vals.get(k)))}
            for k in self._open_vaults() if k != "hlp"
        ] + [
            {"key": "dip", "label": "Dip θέσεις (BTC/ETH)", "usd": round(dip_val, 2),
             "note": "έως %.0f%% από HLP" % (2 * f2(self.cfg["dip"]["budget_pct_per_coin"])), "target_pct": None, "actual_pct": pct(dip_val)},
        ]
        regime = core.get("regime")
        core_cash = f2(self.state["buckets"].get("core_usdc"))
        if regime == "BTC" and core_btc_qty * bpx < f2(self.cfg["core"]["min_order_usd"]) and core_cash < f2(self.cfg["core"]["min_order_usd"]):
            core_status = "αναμένει κεφάλαιο"
        elif regime == "BTC":
            core_status = "κρατά BTC"
        elif regime == "USDC":
            core_status = "κρατά USDC"
        else:
            core_status = "—"
        self.state["ui"] = {
            "ts": self.io.now(), "signals": sig,
            "core": {"regime": core.get("regime"), "close": core.get("close"), "sma200": core.get("sma200"),
                     "regime_date": core.get("regime_date"), "live": bool(self.cfg["core"].get("live")), "status_gr": core_status},
            "money": money, "total": round(total, 2), "perp": pr, "perp_parked": parked,
            "closed_sleeves": sorted(self._closed()), "btc_bucket_usd": round(f2(self.cfg.get("btc_bucket_usd")), 2),
            "dip_live": self.dip_live(), "setup": self.state["setup"]["status"],
            "legacy_flat": self.state["legacy"]["flat"], "legacy_positions": self.state["legacy"].get("positions", []),
            "pending": len([i for i in items if i["status"] == "new" and i.get("kind") == "todo"]),
            "pending_all": len([i for i in items if i["status"] == "new"]),
        }
        return self.state["ui"]

    # ---------------- main entry ----------------
    def run_cycle(self, perp_state=None, spot_state=None, mids=None, legacy_positions=None, force_daily=False):
        """Called once per bot loop. Light work every cycle; heavy work once per UTC day (after 00:10 UTC)."""
        if not self.cfg.get("enabled", True):
            return {"enabled": False}
        if not self.lock():
            return {"skipped": "locked"}
        out = {"ok": True}
        try:
            now = self.io.now()
            if not self.state.get("created"):
                self.state["created"] = iso(now)
            if not mids:
                mids = self.io.info({"type": "allMids"}) or {}
            if perp_state is None:
                perp_state = self.io.info({"type": "clearinghouseState", "user": self.acct})
            if spot_state is None:
                spot_state = self.io.info({"type": "spotClearinghouseState", "user": self.acct})
            self.consume_actions()
            sc = self.cfg["schedule"]
            if self._due("vaults", sc["vaults_every_s"]) or not self.state.get("vaults"):
                try:
                    self.refresh_vaults()
                except Exception as e:
                    self._err("vaults", e)
            if self.cfg.get("earn", {}).get("enabled", True) and (self._due("earn", sc["vaults_every_s"]) or not self.state.get("earn")):
                try:
                    self._last_mids = mids
                    self.refresh_earn()
                except Exception as e:
                    self._err("earn", e)
            if self._due("ledger", sc["ledger_every_s"]) or self.state["ledger"].get("cursor_ms") is None:
                try:
                    self.poll_ledger()
                except Exception as e:
                    self._err("ledger", e)
            self.update_legacy(perp_state, legacy_positions)
            self.compute_equity(perp_state, spot_state, mids)
            self.auto_complete()
            self.maybe_setup()
            if self._due("rebalance_check", 3600):
                self.maybe_rebalance()
            hh, mm = [int(x) for x in str(sc["daily_after_utc"]).split(":")]
            udt = dt.datetime.fromtimestamp(now, dt.timezone.utc)
            today = utc_date(now)
            if force_daily or not self.state.get("market") or \
                    (self.state["daily"].get("last_date") != today and (udt.hour, udt.minute) >= (hh, mm)):
                try:
                    self.refresh_market(mids)
                    self.daily_snapshot(today)
                    self.growi_track()
                    self.vault_review()
                    self.state["daily"]["last_date"] = today
                    out["daily"] = True
                except Exception as e:
                    self._err("daily", e)
            for coin, cc in self.cfg["dip"]["coins"].items():
                try:
                    self.dip_cycle(coin, f2(mids.get(cc["pair"])) or f2(mids.get(cc["candle_coin"])), daily=out.get("daily", False))
                except Exception as e:
                    self._err("dip_" + coin, e)
            if self._due("orders", sc["orders_every_s"]):
                try:
                    self.dip_reconcile_orders()
                except Exception as e:
                    self._err("reconcile", e)
            try:
                out["core"] = self.core_execute(mids)
            except Exception as e:
                self._err("core", e)
            try:
                out["spot_mvrv"] = self.mvrv_execute(mids)
            except Exception as e:
                self._err("spot_mvrv", e)
            try:
                self.reminders()
            except Exception as e:
                self._err("reminders", e)
            self.compute_perf()
            self.ui_snapshot(mids)
            self.save()
        finally:
            self.unlock()
        return out


# ----------------------------------------------------------------------------------------------
# helpers for the read-only consumers (TFT / dashboard): they never write plan_state.json
# ----------------------------------------------------------------------------------------------
def append_user_action(base_dir, iid, action, src):
    """The ONLY write a consumer does: one JSON line appended to plan_actions.jsonl (applied by the bot)."""
    if action not in ("done", "dismiss"):
        raise ValueError("bad action")
    rec = {"ts": time.time(), "id": str(iid)[:80], "action": action, "src": str(src)[:20]}
    with open(Path(base_dir) / ACTIONS_FILE, "a", encoding="utf-8") as f:
        f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    return rec


def load_instructions_view(base_dir):
    """instructions.json with not-yet-applied user actions overlaid (a tap shows immediately)."""
    base = Path(base_dir)
    data = read_json(base / INSTR_FILE, {"items": []})
    st = read_json(base / STATE_FILE, {}) or {}
    off = int(st.get("actions_offset", 0))
    p = base / ACTIONS_FILE
    pend = {}
    try:
        if p.exists() and p.stat().st_size > off:
            with open(p, "rb") as f:
                f.seek(off)
                for line in f.read().decode("utf-8", "replace").splitlines():
                    try:
                        a = json.loads(line)
                        pend[a["id"]] = {"done": "done", "dismiss": "dismissed"}.get(a.get("action"), "new")
                    except Exception:
                        pass
    except Exception:
        pass
    for it in data.get("items", []):
        if it["id"] in pend and it["status"] == "new":
            it["status"] = pend[it["id"]]
            it["pending_sync"] = True
    return data


if __name__ == "__main__":  # read-only run against the public API: no exchange adapter -> can never trade
    import argparse
    ap = argparse.ArgumentParser()
    ap.add_argument("--dir", default=str(BASE_DIR))
    a = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
    eng = PlanEngine(a.dir, read_json(Path(a.dir) / "config.json", {}), PlanIO())
    print(json.dumps(eng.run_cycle(force_daily=True), ensure_ascii=False, default=str))
