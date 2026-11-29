#!/usr/bin/env python3
"""
Quantitative Market Microstructure & Trader-Behavior Intelligence Engine (behavioral_intel.py)
Zero-AI-cost real-time order-flow & behavioral analysis using native Hyperliquid on-chain data:
1. L2 Orderbook Depth Imbalance (Top-5 & Top-15 Bid/Ask Notional OBI, Spread, Largest Liquidity Walls)
2. Aggressive Trade-Tape Delta / CVD (Taker Buy vs Sell Volume, Trade Velocity, Whale Prints, On-Chain Wallet Concentration)
3. Hyperliquid HLP Market-Maker Vault Positioning (Parent + Active Child Strategy Vaults Counter-Retail Skew)
4. Retail Crowding & Bull/Bear Trap Detector (OI Delta + Funding + Price vs Orderflow Divergence)
All HTTP calls run concurrently with a strict 3.0s timeout and graceful fallback.
"""
from concurrent.futures import ThreadPoolExecutor
import time
from typing import Dict, Any, List, Optional
import requests

BEHAVIORAL_HTTP_TIMEOUT = 3.0

# Hyperliquid Protocol Liquidity Provider (HLP) Parent Vault + Active Strategy Child Vaults
HLP_PARENT_VAULT = "0xdfc24b077bc1425ad1dea75bcb6f8158e10df303"
HLP_ACTIVE_CHILD_VAULTS = [
    "0x010461c14e146ac35fe42271bdc1134ee31c703a",  # HLP Strategy A
    "0x31ca8395cf837de08b24da3f660e77761dfb974b",  # HLP Strategy B
]

# All-Time & 30d Top Performing Hyperliquid Vaults for Smart Copy / Consensus
TOP_ELITE_VAULTS = [
    ("Systemic_HyperGrowth", "0xd6e56265890b76413d1d527eb9b75e334c0c5b42"),
    ("Long_HYPE_BTC", "0xac26cf5f3c46b5e102048c65b977d2551b72a9c7"),
    ("Systemic_LS_Grids", "0x07fd993f0fa3a185f7207adccd29f7a87404689d"),
    ("Hyperrr", "0xca230e816bdb34a46960c2f978a30a563d1ae9e0"),
    ("AceVault_Hyper01", "0x9e02aca9865e1859bb7865f6f64801e804a173df"),
    ("Elsewhere", "0x8fc7c0442e582bca195978c5a4fdec2e7c5bb0f7"),
    ("HLP_Strategy_X", "0x469f690213c467c39a23efacfd2816896009d7d8"),
    ("Jade_Lotus", "0xbc5bf88fd012612ba92c5bd96e183955801b7fdc"),
    ("Satori_Quantum", "0xbbf7d7a9d0eaeab4115f022a6863450296112422"),
]
_ELITE_CACHE = {"ts": 0.0, "data": {}}


def fetch_top_vaults_consensus(
    api_url: str,
    allowed_coins: List[str],
    timeout: float = BEHAVIORAL_HTTP_TIMEOUT,
) -> Dict[str, Any]:
    """
    Query the 6 all-time top-performing Hyperliquid vaults (cached for 45s)
    to extract real-time Smart Copy / Consensus positioning per coin.
    """
    now = time.time()
    if now - float(_ELITE_CACHE.get("ts", 0.0)) < 45.0 and _ELITE_CACHE.get("data"):
        return _ELITE_CACHE["data"]

    coins_consensus: Dict[str, Dict[str, Any]] = {
        c: {
            "long_vaults": 0,
            "short_vaults": 0,
            "net_vault_count": 0,
            "total_long_usd": 0.0,
            "total_short_usd": 0.0,
            "net_notional_usd": 0.0,
            "consensus_bias": "NEUTRAL",
            "long_leaders": [],
            "short_leaders": [],
        }
        for c in allowed_coins
    }
    try:
        for v_name, v_addr in TOP_ELITE_VAULTS:
            st = _post_info(api_url, {"type": "clearinghouseState", "user": v_addr}, timeout=timeout)
            for ap in st.get("assetPositions", []):
                pos = ap.get("position", {})
                coin = pos.get("coin")
                if coin in coins_consensus:
                    szi = float(pos.get("szi") or 0.0)
                    val = abs(float(pos.get("positionValue") or 0.0))
                    upnl = float(pos.get("unrealizedPnl") or 0.0)
                    if val < 1000.0 or abs(szi) <= 0:
                        continue
                    c_entry = coins_consensus[coin]
                    c_entry["upnl_usd"] = round(float(c_entry.get("upnl_usd", 0.0)) + upnl, 0)
                    if szi > 0:
                        c_entry["long_vaults"] += 1
                        c_entry["total_long_usd"] = round(c_entry["total_long_usd"] + val, 0)
                        c_entry["long_leaders"].append(v_name)
                    else:
                        c_entry["short_vaults"] += 1
                        c_entry["total_short_usd"] = round(c_entry["total_short_usd"] + val, 0)
                        c_entry["short_leaders"].append(v_name)

        for coin, c_entry in coins_consensus.items():
            lv = c_entry["long_vaults"]
            sv = c_entry["short_vaults"]
            net_cnt = lv - sv
            net_usd = c_entry["total_long_usd"] - c_entry["total_short_usd"]
            c_entry["net_vault_count"] = net_cnt
            c_entry["net_notional_usd"] = round(net_usd, 0)
            if net_cnt >= 2 or (lv >= 2 and net_usd > 250000):
                c_entry["consensus_bias"] = "STRONG_LONG"
            elif net_cnt >= 1 or (lv >= 1 and sv == 0 and net_usd > 50000):
                c_entry["consensus_bias"] = "LONG"
            elif lv == 0 and sv >= 4 and net_usd <= -300000 and float(c_entry.get("upnl_usd", 0.0)) >= 20000:
                c_entry["consensus_bias"] = "STRONG_SHORT"
            elif net_cnt <= -1:
                c_entry["consensus_bias"] = "SHORT"
            else:
                c_entry["consensus_bias"] = "NEUTRAL"

        res = {"updated_at": now, "vaults_tracked": len(TOP_ELITE_VAULTS), "coins": coins_consensus}
        _ELITE_CACHE["ts"] = now
        _ELITE_CACHE["data"] = res
        return res
    except Exception:
        return _ELITE_CACHE.get("data") or {"updated_at": now, "vaults_tracked": len(TOP_ELITE_VAULTS), "coins": coins_consensus}



def _post_info(api_url: str, payload: Dict[str, Any], timeout: float = BEHAVIORAL_HTTP_TIMEOUT) -> Any:
    resp = requests.post(f"{api_url}/info", json=payload, timeout=timeout)
    resp.raise_for_status()
    return resp.json()


def fetch_coin_l2_metrics(api_url: str, coin: str, timeout: float = BEHAVIORAL_HTTP_TIMEOUT) -> Dict[str, Any]:
    """Fetch L2 orderbook for `coin` and compute top-5 / top-15 OBI and liquidity wall ratios."""
    default = {
        "obi_top5": 0.0,
        "obi_top15": 0.0,
        "bid_notional_top5_usd": 0.0,
        "ask_notional_top5_usd": 0.0,
        "bid_notional_top15_usd": 0.0,
        "ask_notional_top15_usd": 0.0,
        "spread_bps": 0.0,
        "largest_bid_wall_px": 0.0,
        "largest_bid_wall_usd": 0.0,
        "largest_ask_wall_px": 0.0,
        "largest_ask_wall_usd": 0.0,
        "bid_ask_wall_ratio": 1.0,
    }
    try:
        data = _post_info(api_url, {"type": "l2Book", "coin": coin}, timeout=timeout)
        levels = data.get("levels", [[], []])
        bids = levels[0] if len(levels) > 0 else []
        asks = levels[1] if len(levels) > 1 else []
        if not bids or not asks:
            return default

        best_bid = float(bids[0]["px"])
        best_ask = float(asks[0]["px"])
        mid = (best_bid + best_ask) / 2.0 if (best_bid + best_ask) > 0 else 1.0
        spread_bps = (best_ask - best_bid) / mid * 10000.0

        bid_5 = sum(float(b["px"]) * float(b["sz"]) for b in bids[:5])
        ask_5 = sum(float(a["px"]) * float(a["sz"]) for a in asks[:5])
        bid_15 = sum(float(b["px"]) * float(b["sz"]) for b in bids[:15])
        ask_15 = sum(float(a["px"]) * float(a["sz"]) for a in asks[:15])

        obi_5 = (bid_5 - ask_5) / (bid_5 + ask_5) if (bid_5 + ask_5) > 0 else 0.0
        obi_15 = (bid_15 - ask_15) / (bid_15 + ask_15) if (bid_15 + ask_15) > 0 else 0.0

        max_bid_lvl = max(bids[:15], key=lambda b: float(b["px"]) * float(b["sz"]))
        max_ask_lvl = max(asks[:15], key=lambda a: float(a["px"]) * float(a["sz"]))
        max_bid_usd = float(max_bid_lvl["px"]) * float(max_bid_lvl["sz"])
        max_ask_usd = float(max_ask_lvl["px"]) * float(max_ask_lvl["sz"])
        wall_ratio = max_bid_usd / max(max_ask_usd, 1.0)

        return {
            "obi_top5": round(obi_5, 4),
            "obi_top15": round(obi_15, 4),
            "bid_notional_top5_usd": round(bid_5, 2),
            "ask_notional_top5_usd": round(ask_5, 2),
            "bid_notional_top15_usd": round(bid_15, 2),
            "ask_notional_top15_usd": round(ask_15, 2),
            "spread_bps": round(spread_bps, 2),
            "largest_bid_wall_px": float(max_bid_lvl["px"]),
            "largest_bid_wall_usd": round(max_bid_usd, 2),
            "largest_ask_wall_px": float(max_ask_lvl["px"]),
            "largest_ask_wall_usd": round(max_ask_usd, 2),
            "bid_ask_wall_ratio": round(wall_ratio, 3),
        }
    except Exception:
        return default


def fetch_coin_tape_metrics(api_url: str, coin: str, timeout: float = BEHAVIORAL_HTTP_TIMEOUT) -> Dict[str, Any]:
    """
    Fetch recentTrades for `coin` and compute Taker Buy Ratio, CVD Imbalance,
    Trade Velocity (trades/sec), Whale Print Direction, and On-Chain Buyer/Seller Wallet Concentration.
    """
    default = {
        "trades_count": 0,
        "taker_buy_vol_usd": 0.0,
        "taker_sell_vol_usd": 0.0,
        "cvd_delta_usd": 0.0,
        "taker_buy_ratio": 0.5,
        "cvd_imbalance": 0.0,
        "trade_velocity_tps": 0.0,
        "whale_net_dir": "NEUTRAL",
        "unique_buyer_wallets": 0,
        "unique_seller_wallets": 0,
        "wallet_flow_skew": "NEUTRAL",
    }
    try:
        trades = _post_info(api_url, {"type": "recentTrades", "coin": coin}, timeout=timeout)
        if not isinstance(trades, list) or not trades:
            return default

        buy_usd = 0.0
        sell_usd = 0.0
        timestamps_ms: List[int] = []
        trade_records = []
        buyer_wallets = set()
        seller_wallets = set()

        for t in trades:
            px = float(t.get("px") or 0.0)
            sz = float(t.get("sz") or 0.0)
            ntl = px * sz
            side = str(t.get("side") or "")
            ts_ms = int(t.get("time") or 0)
            if ts_ms > 0:
                timestamps_ms.append(ts_ms)
            users = t.get("users") or []
            if isinstance(users, list) and len(users) >= 2:
                if users[0]:
                    buyer_wallets.add(str(users[0]).lower())
                if users[1]:
                    seller_wallets.add(str(users[1]).lower())

            if side == "B":
                buy_usd += ntl
            elif side == "A":
                sell_usd += ntl
            trade_records.append((side, ntl))

        total_usd = buy_usd + sell_usd
        taker_buy_ratio = (buy_usd / total_usd) if total_usd > 0 else 0.5
        cvd_delta = buy_usd - sell_usd
        cvd_imb = (cvd_delta / total_usd) if total_usd > 0 else 0.0

        span_sec = 1.0
        if len(timestamps_ms) >= 2:
            span_sec = max((max(timestamps_ms) - min(timestamps_ms)) / 1000.0, 0.5)
        velocity_tps = len(trades) / span_sec

        avg_ntl = (total_usd / len(trade_records)) if trade_records else 0.0
        whale_buy = sum(ntl for s, ntl in trade_records if s == "B" and ntl >= 1.5 * avg_ntl)
        whale_sell = sum(ntl for s, ntl in trade_records if s == "A" and ntl >= 1.5 * avg_ntl)
        whale_dir = "NEUTRAL"
        if whale_buy > whale_sell * 1.35 and whale_buy > 500:
            whale_dir = "WHALE_TAKER_BUY"
        elif whale_sell > whale_buy * 1.35 and whale_sell > 500:
            whale_dir = "WHALE_TAKER_SELL"

        # Wallet concentration: fewer buyers absorbing many sellers = whale accumulation
        n_buyers = len(buyer_wallets)
        n_sellers = len(seller_wallets)
        wallet_skew = "NEUTRAL"
        if n_buyers > 0 and n_sellers > 0:
            if n_sellers >= n_buyers * 1.5 and taker_buy_ratio >= 0.45:
                wallet_skew = "FEW_BUYERS_ABSORBING_MANY_SELLERS"
            elif n_buyers >= n_sellers * 1.5 and taker_buy_ratio <= 0.55:
                wallet_skew = "FEW_SELLERS_DISTRIBUTING_TO_MANY_BUYERS"

        return {
            "trades_count": len(trades),
            "taker_buy_vol_usd": round(buy_usd, 2),
            "taker_sell_vol_usd": round(sell_usd, 2),
            "cvd_delta_usd": round(cvd_delta, 2),
            "taker_buy_ratio": round(taker_buy_ratio, 4),
            "cvd_imbalance": round(cvd_imb, 4),
            "trade_velocity_tps": round(velocity_tps, 2),
            "whale_net_dir": whale_dir,
            "unique_buyer_wallets": n_buyers,
            "unique_seller_wallets": n_sellers,
            "wallet_flow_skew": wallet_skew,
        }
    except Exception:
        return default


def fetch_hlp_vault_positioning(
    api_url: str,
    allowed_coins: List[str],
    timeout: float = BEHAVIORAL_HTTP_TIMEOUT,
) -> Dict[str, Any]:
    """
    Query Hyperliquid HLP Vault (parent + active strategy child vaults) to inspect
    market-maker inventory and unrealized PnL per coin.
    Because HLP is the counterparty to retail taker flow on Hyperliquid:
    - HLP net LONG => retail is net SHORT
    - HLP net SHORT => retail is net LONG
    """
    coins_map: Dict[str, Dict[str, Any]] = {
        c: {
            "hlp_net_szi": 0.0,
            "hlp_net_notional_usd": 0.0,
            "hlp_gross_notional_usd": 0.0,
            "hlp_unrealized_pnl_usd": 0.0,
            "hlp_bias": "FLAT",
            "implied_retail_positioning": "NEUTRAL",
        }
        for c in allowed_coins
    }
    vault_meta = {
        "parent_vault": HLP_PARENT_VAULT,
        "child_vaults_queried": len(HLP_ACTIVE_CHILD_VAULTS),
        "hlp_active_equity_usd": 0.0,
        "coins": coins_map,
    }
    try:
        total_eq = 0.0
        for v_addr in HLP_ACTIVE_CHILD_VAULTS:
            st = _post_info(api_url, {"type": "clearinghouseState", "user": v_addr}, timeout=timeout)
            eq = float(st.get("marginSummary", {}).get("accountValue") or 0.0)
            total_eq += eq
            for ap in st.get("assetPositions", []):
                pos = ap.get("position", {})
                coin = pos.get("coin")
                if coin in coins_map:
                    szi = float(pos.get("szi") or 0.0)
                    pos_val = float(pos.get("positionValue") or 0.0)
                    upnl = float(pos.get("unrealizedPnl") or 0.0)
                    signed_ntl = pos_val if szi >= 0 else -pos_val
                    coins_map[coin]["hlp_net_szi"] = round(coins_map[coin]["hlp_net_szi"] + szi, 5)
                    coins_map[coin]["hlp_net_notional_usd"] = round(
                        coins_map[coin]["hlp_net_notional_usd"] + signed_ntl, 2
                    )
                    coins_map[coin]["hlp_gross_notional_usd"] = round(
                        coins_map[coin]["hlp_gross_notional_usd"] + abs(pos_val), 2
                    )
                    coins_map[coin]["hlp_unrealized_pnl_usd"] = round(
                        coins_map[coin]["hlp_unrealized_pnl_usd"] + upnl, 2
                    )

        vault_meta["hlp_active_equity_usd"] = round(total_eq, 2)
        for coin, info in coins_map.items():
            net_ntl = info["hlp_net_notional_usd"]
            if net_ntl > 500.0:
                info["hlp_bias"] = "NET_LONG"
                info["implied_retail_positioning"] = "RETAIL_TILTED_SHORT"
            elif net_ntl < -500.0:
                info["hlp_bias"] = "NET_SHORT"
                info["implied_retail_positioning"] = "RETAIL_TILTED_LONG"
            else:
                info["hlp_bias"] = "HEDGED_NEUTRAL"
                info["implied_retail_positioning"] = "BALANCED"
    except Exception:
        pass

    return vault_meta


def fetch_all_behavioral_Snapshots(
    api_url: str,
    allowed_coins: List[str],
    timeout: float = BEHAVIORAL_HTTP_TIMEOUT,
) -> Dict[str, Any]:
    """
    Concurrently fetch L2 Orderbook, Recent Trades, and HLP Vault positioning for all `allowed_coins`
    so total wall-clock latency is < 0.6s.
    """
    l2_map: Dict[str, Dict[str, Any]] = {}
    tape_map: Dict[str, Dict[str, Any]] = {}
    hlp_data: Dict[str, Any] = {}

    with ThreadPoolExecutor(max_workers=10) as pool:
        fut_l2 = {c: pool.submit(fetch_coin_l2_metrics, api_url, c, timeout) for c in allowed_coins}
        fut_tape = {c: pool.submit(fetch_coin_tape_metrics, api_url, c, timeout) for c in allowed_coins}
        fut_hlp = pool.submit(fetch_hlp_vault_positioning, api_url, allowed_coins, timeout)
        fut_elite = pool.submit(fetch_top_vaults_consensus, api_url, allowed_coins, timeout)

        for c in allowed_coins:
            try:
                l2_map[c] = fut_l2[c].result(timeout=timeout + 0.5)
            except Exception:
                l2_map[c] = fetch_coin_l2_metrics("", c, 0.01)
            try:
                tape_map[c] = fut_tape[c].result(timeout=timeout + 0.5)
            except Exception:
                tape_map[c] = fetch_coin_tape_metrics("", c, 0.01)

        try:
            hlp_data = fut_hlp.result(timeout=timeout + 0.5)
        except Exception:
            hlp_data = {"hlp_active_equity_usd": 0.0, "coins": {}}

        try:
            elite_data = fut_elite.result(timeout=timeout + 0.5)
        except Exception:
            elite_data = {"vaults_tracked": 6, "coins": {}}

    return {
        "l2": l2_map,
        "tape": tape_map,
        "hlp": hlp_data,
        "elite_vaults": elite_data,
    }


def evaluate_coin_behavior(
    coin: str,
    l2_info: Dict[str, Any],
    tape_info: Dict[str, Any],
    hlp_coin_info: Dict[str, Any],
    asset_ctx: Dict[str, float],
    close_pos_in_bar: float,
    rsi: float,
) -> Dict[str, Any]:
    """
    Synthesize L2 Orderbook Imbalance, Aggressive Trade-Tape CVD, On-Chain Wallet Concentration,
    HLP Counter-Retail Positioning, and Open Interest / Funding Divergence into:
      - `behavioral_score` (-100.0 to +100.0)
      - `behavioral_state` (BULLISH_ABSORPTION, BEARISH_DISTRIBUTION, RETAIL_LONG_TRAP, RETAIL_SHORT_TRAP, NEUTRAL)
      - `behavioral_reasons` (list of human-readable microstructure drivers)
    """
    obi_5 = float(l2_info.get("obi_top5", 0.0))
    obi_15 = float(l2_info.get("obi_top15", 0.0))
    wall_ratio = float(l2_info.get("bid_ask_wall_ratio", 1.0))

    taker_buy_ratio = float(tape_info.get("taker_buy_ratio", 0.5))
    cvd_imb = float(tape_info.get("cvd_imbalance", 0.0))
    whale_dir = str(tape_info.get("whale_net_dir", "NEUTRAL"))
    wallet_skew = str(tape_info.get("wallet_flow_skew", "NEUTRAL"))

    hlp_bias = str(hlp_coin_info.get("hlp_bias", "FLAT"))
    hlp_upnl = float(hlp_coin_info.get("hlp_unrealized_pnl_usd", 0.0))

    oi_delta_pct = float(asset_ctx.get("oi_delta_pct", 0.0))
    funding_hr = float(asset_ctx.get("funding_hourly_pct", 0.0))
    oracle_basis_bps = float(asset_ctx.get("oracle_basis_bps", 0.0))

    reasons: List[str] = []

    # 1. L2 Orderbook Component (-40 to +40 points)
    blended_obi = 0.55 * obi_5 + 0.45 * obi_15
    l2_pts = max(-40.0, min(40.0, blended_obi * 55.0))
    if obi_15 >= 0.20:
        reasons.append(f"L2_bid_wall(obi15={obi_15:+.2f},wall_ratio={wall_ratio:.2f}x)")
    elif obi_15 <= -0.20:
        reasons.append(f"L2_ask_wall(obi15={obi_15:+.2f},wall_ratio={wall_ratio:.2f}x)")

    # 2. Aggressive Trade-Tape & Whale Component (-30 to +30 points)
    tape_pts = max(-24.0, min(24.0, cvd_imb * 28.0))
    if whale_dir == "WHALE_TAKER_BUY":
        tape_pts += 6.0
        reasons.append(f"whale_taker_buy(buy_ratio={taker_buy_ratio:.0%})")
    elif whale_dir == "WHALE_TAKER_SELL":
        tape_pts -= 6.0
        reasons.append(f"whale_taker_sell(buy_ratio={taker_buy_ratio:.0%})")

    if wallet_skew == "FEW_BUYERS_ABSORBING_MANY_SELLERS":
        tape_pts += 5.0
        reasons.append("wallet_accumulation(few_buyers_vs_many_sellers)")
    elif wallet_skew == "FEW_SELLERS_DISTRIBUTING_TO_MANY_BUYERS":
        tape_pts -= 5.0
        reasons.append("wallet_distribution(few_sellers_vs_many_buyers)")
    tape_pts = max(-30.0, min(30.0, tape_pts))

    # 3. Retail Crowding & Bull/Bear Trap Component (-20 to +20 points)
    trap_pts = 0.0
    is_long_trap = False
    is_short_trap = False

    # Crowded Long Trap: OI rising or high positive funding + price stalling/rejecting + negative orderflow
    if (oi_delta_pct >= 0.25 or funding_hr >= 0.0020 or oracle_basis_bps >= 4.0) and (
        obi_15 <= -0.10 or taker_buy_ratio <= 0.45
    ) and close_pos_in_bar <= 0.55:
        is_long_trap = True
        trap_pts -= 18.0
        reasons.append(f"RETAIL_LONG_TRAP(oi_d={oi_delta_pct:+.2f}%,fund={funding_hr:.4f}%,obi15={obi_15:+.2f})")

    # Crowded Short Trap / Capitulation Absorption: Negative funding or OI flush + strong bid wall / taker buy absorption
    elif (oi_delta_pct <= -0.20 or funding_hr <= 0.0005 or oracle_basis_bps <= -2.0 or rsi <= 42.0) and (
        obi_15 >= 0.12 or taker_buy_ratio >= 0.56
    ) and close_pos_in_bar >= 0.45:
        is_short_trap = True
        trap_pts += 18.0
        reasons.append(f"RETAIL_SHORT_TRAP(oi_d={oi_delta_pct:+.2f}%,fund={funding_hr:.4f}%,obi15={obi_15:+.2f})")

    # 4. HLP Market-Maker Counter-Retail Component (-10 to +10 points)
    hlp_pts = 0.0
    if hlp_bias == "NET_LONG":
        hlp_pts += 6.0 if hlp_upnl >= 0 else 3.0
        reasons.append(f"HLP_net_long(uPnL=${hlp_upnl:+.0f})")
    elif hlp_bias == "NET_SHORT":
        hlp_pts -= 6.0 if hlp_upnl >= 0 else 3.0
        reasons.append(f"HLP_net_short(uPnL=${hlp_upnl:+.0f})")

    score = round(max(-100.0, min(100.0, l2_pts + tape_pts + trap_pts + hlp_pts)), 1)

    if is_long_trap and score <= -15.0:
        b_state = "RETAIL_LONG_TRAP"
    elif is_short_trap and score >= 15.0:
        b_state = "RETAIL_SHORT_TRAP"
    elif score >= 28.0:
        b_state = "BULLISH_ABSORPTION"
    elif score <= -28.0:
        b_state = "BEARISH_DISTRIBUTION"
    else:
        b_state = "NEUTRAL"

    return {
        "behavioral_score": score,
        "behavioral_state": b_state,
        "behavioral_reasons": reasons,
        "obi_top5": obi_5,
        "obi_top15": obi_15,
        "bid_notional_top15_usd": l2_info.get("bid_notional_top15_usd", 0.0),
        "ask_notional_top15_usd": l2_info.get("ask_notional_top15_usd", 0.0),
        "bid_ask_wall_ratio": wall_ratio,
        "spread_bps": l2_info.get("spread_bps", 0.0),
        "taker_buy_ratio": taker_buy_ratio,
        "cvd_delta_usd": tape_info.get("cvd_delta_usd", 0.0),
        "trade_velocity_tps": tape_info.get("trade_velocity_tps", 0.0),
        "whale_net_dir": whale_dir,
        "wallet_flow_skew": wallet_skew,
        "hlp_net_szi": hlp_coin_info.get("hlp_net_szi", 0.0),
        "hlp_net_notional_usd": hlp_coin_info.get("hlp_net_notional_usd", 0.0),
        "hlp_unrealized_pnl_usd": hlp_upnl,
        "hlp_bias": hlp_bias,
    }
