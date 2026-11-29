"""
Fail-Safe Cross-Market, Anti-Fakeout, Cascade Squeeze, Behavioral Order-Flow & Conviction Sizing Module.
Pure-Python edition for Raspberry Pi Zero W (ARMv6, 512MB RAM) — zero pandas/numpy/ta dependencies.
Every external check is wrapped in try/except with instant fallback to native Hyperliquid data.
"""
import math
import time
from typing import Dict, Any, Tuple, List, Optional
import requests
import behavioral_intel
import strategies

EXTERNAL_CEX_TIMEOUT = 2.5


def fetch_external_cex_prices(allowed_coins: List[str]) -> Dict[str, Dict[str, float]]:
    ext: Dict[str, Dict[str, float]] = {c: {} for c in allowed_coins}
    for coin in ["BTC", "ETH", "SOL"]:
        if coin not in ext:
            continue
        try:
            r = requests.get(
                f"https://api.exchange.coinbase.com/products/{coin}-USD/ticker",
                timeout=EXTERNAL_CEX_TIMEOUT,
            )
            if r.status_code == 200:
                px = float(r.json().get("price") or 0.0)
                if px > 0:
                    ext[coin]["coinbase_spot"] = px
        except Exception:
            pass

    try:
        r = requests.get(
            "https://www.okx.com/api/v5/market/tickers?instType=SWAP",
            timeout=EXTERNAL_CEX_TIMEOUT,
        )
        if r.status_code == 200:
            for item in r.json().get("data", []):
                inst = item.get("instId", "")
                for coin in allowed_coins:
                    if inst == f"{coin}-USDT-SWAP":
                        px = float(item.get("last") or 0.0)
                        if px > 0:
                            ext[coin]["okx_swap"] = px
    except Exception:
        pass

    return ext


def enrich_contexts_and_breadth(
    api_url: str,
    allowed_coins: List[str],
    state: Dict[str, Any],
    http_timeout: float = 15.0,
) -> Tuple[Dict[str, Dict[str, float]], Dict[str, Any]]:
    ctxs_map: Dict[str, Dict[str, float]] = {}
    breadth_info: Dict[str, Any] = {
        "top20_bull_count": 10,
        "top20_total": 20,
        "market_breadth_bull_pct": 50.0,
        "top20_avg_change_pct": 0.0,
    }
    now_ts = time.time()
    oi_hist_all = state.setdefault("oi_history", {})

    try:
        resp = requests.post(
            f"{api_url}/info",
            json={"type": "metaAndAssetCtxs"},
            timeout=http_timeout,
        ).json()
        universe = resp[0]["universe"]
        ctxs = resp[1]
        all_rows = []

        for asset, ctx in zip(universe, ctxs):
            name = asset["name"]
            day_vol = float(ctx.get("dayNtlVlm") or 0.0)
            oi = float(ctx.get("openInterest") or 0.0)
            oracle_px = float(ctx.get("oraclePx") or 0.0)
            mid_px = float(ctx.get("midPx") or ctx.get("markPx") or oracle_px)
            prev_day_px = float(ctx.get("prevDayPx") or oracle_px)
            funding_hr = float(ctx.get("funding") or 0.0) * 100.0
            oracle_basis_bps = ((mid_px - oracle_px) / oracle_px * 10000.0) if oracle_px > 0 else 0.0
            day_change_pct = ((mid_px - prev_day_px) / prev_day_px * 100.0) if prev_day_px > 0 else 0.0

            oi_delta_pct = 0.0
            if name in allowed_coins and oi > 0:
                hist_list = oi_hist_all.setdefault(name, [])
                hist_list = [h for h in hist_list if now_ts - float(h.get("ts", 0)) <= 3900]
                if hist_list:
                    ref_oi = float(hist_list[0].get("oi", oi))
                    if ref_oi > 0:
                        oi_delta_pct = (oi - ref_oi) / ref_oi * 100.0
                hist_list.append({"ts": round(now_ts, 1), "oi": round(oi, 4)})
                if len(hist_list) > 20:
                    hist_list = hist_list[-20:]
                oi_hist_all[name] = hist_list

            ctxs_map[name] = {
                "funding_hourly_pct": funding_hr,
                "day_ntl_vlm_usd": day_vol,
                "open_interest_coins": oi,
                "oi_delta_pct": round(oi_delta_pct, 4),
                "oracle_px": oracle_px,
                "mid_px": mid_px,
                "prev_day_px": prev_day_px,
                "day_change_pct": round(day_change_pct, 3),
                "oracle_basis_bps": round(oracle_basis_bps, 2),
            }
            if day_vol > 0 and prev_day_px > 0:
                all_rows.append((day_vol, day_change_pct, name))

        all_rows.sort(key=lambda x: x[0], reverse=True)
        top20 = all_rows[:20]
        if top20:
            bulls = sum(1 for _, chg, _ in top20 if chg > 0)
            avg_chg = sum(chg for _, chg, _ in top20) / len(top20)
            breadth_info = {
                "top20_bull_count": bulls,
                "top20_total": len(top20),
                "market_breadth_bull_pct": round(bulls / len(top20) * 100.0, 1),
                "top20_avg_change_pct": round(avg_chg, 2),
            }
    except Exception:
        pass

    return ctxs_map, breadth_info


def compute_btc_impulse(
    btc_df: strategies.CandleFrame, atr_period: int, breadth_info: Dict[str, Any], imp_mult: float = 0.65
) -> Dict[str, Any]:
    try:
        h_list = btc_df["h"].to_list()
        l_list = btc_df["l"].to_list()
        c_list = btc_df["c"].to_list()
        btc_atr_series = strategies.atr(h_list, l_list, c_list, window=atr_period)
        btc_last = btc_df.iloc[-1]
        btc_prev = btc_df.iloc[-2]
        btc_c = float(btc_last["c"])
        btc_o = float(btc_last["o"])
        btc_prev_c = float(btc_prev["c"])
        btc_atr_val = float(btc_atr_series[-1])
        btc_atr_pct = (btc_atr_val / btc_c * 100.0) if btc_c > 0 else 0.5
        btc_current_bar_ret_pct = ((btc_c - btc_o) / btc_o * 100.0) if btc_o > 0 else 0.0
        btc_1h_ret_pct = ((btc_c - btc_prev_c) / btc_prev_c * 100.0) if btc_prev_c > 0 else 0.0

        impulse_state = "NEUTRAL"
        if btc_current_bar_ret_pct < (-imp_mult * btc_atr_pct):
            impulse_state = "DUMPING"
        elif btc_current_bar_ret_pct > (imp_mult * btc_atr_pct):
            impulse_state = "RIPPING"

        return {
            **breadth_info,
            "btc_price": btc_c,
            "btc_atr_pct": round(btc_atr_pct, 3),
            "btc_current_bar_ret_pct": round(btc_current_bar_ret_pct, 3),
            "btc_1h_ret_pct": round(btc_1h_ret_pct, 3),
            "btc_impulse_state": impulse_state,
        }
    except Exception:
        return {
            **breadth_info,
            "btc_price": 0.0,
            "btc_atr_pct": 0.5,
            "btc_current_bar_ret_pct": 0.0,
            "btc_1h_ret_pct": 0.0,
            "btc_impulse_state": "NEUTRAL",
        }


def apply_cross_market_and_anti_fakeout_filters(
    coin: str,
    strat: str,
    df: strategies.CandleFrame,
    sig_info: Dict[str, Any],
    asset_ctx: Dict[str, float],
    ext_prices: Dict[str, float],
    cross_market: Dict[str, Any],
    rg: Dict[str, Any],
    p: Dict[str, Any],
    round_px_fn=None,
    beh_snapshots: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    last = df.iloc[-1]
    prev = df.iloc[-2]
    c = float(last["c"])
    h = float(last["h"])
    l = float(last["l"])
    prev_c = float(prev["c"])
    atr = float(sig_info.get("atr", 0.0))

    dc_low_s, _, dc_high_s = strategies.donchian_channels(
        df["h"].to_list(), df["l"].to_list(), window=int(p["donchian_period"]), shift=1
    )
    prev_dc_h = float(dc_high_s[-2]) if not math.isnan(float(dc_high_s[-2])) else float(dc_high_s[-1])
    prev_dc_l = float(dc_low_s[-2]) if not math.isnan(float(dc_low_s[-2])) else float(dc_low_s[-1])

    oracle_px = float(asset_ctx.get("oracle_px") or c)
    mid_px = float(asset_ctx.get("mid_px") or c)
    oracle_basis_bps = float(asset_ctx.get("oracle_basis_bps", 0.0))
    oi_delta_pct = float(asset_ctx.get("oi_delta_pct", 0.0))
    funding_hr = float(asset_ctx.get("funding_hourly_pct", 0.0))

    cb_px = float(ext_prices.get("coinbase_spot") or 0.0)
    okx_px = float(ext_prices.get("okx_swap") or 0.0)
    coinbase_basis_bps = round((mid_px - cb_px) / cb_px * 10000.0, 2) if cb_px > 0 else None
    okx_basis_bps = round((mid_px - okx_px) / okx_px * 10000.0, 2) if okx_px > 0 else None

    basis_list = [oracle_basis_bps]
    if coinbase_basis_bps is not None:
        basis_list.append(coinbase_basis_bps)
    if okx_basis_bps is not None:
        basis_list.append(okx_basis_bps)
    external_basis_bps = round(sum(basis_list) / len(basis_list), 2)

    bar_range = max(h - l, 1e-8)
    close_pos_in_bar = (c - l) / bar_range
    close_frac_req = float(rg.get("breakout_close_range_frac", 0.40))
    min_vol_breakout = float(rg.get("breakout_min_vol_ratio", 1.15))
    min_oi_delta = float(rg.get("breakout_min_oi_delta_pct", -0.3))
    vol_ratio = float(sig_info.get("vol_ratio_1h_vs_20h", 1.0))
    adx = float(sig_info.get("adx", 25.0))
    rsi = float(sig_info.get("rsi", 50.0))
    bb_l = float(sig_info.get("bb_low", c))
    bb_h = float(sig_info.get("bb_high", c))
    bb_m = float(sig_info.get("bb_mid", c))
    ema_f = float(sig_info.get("ema20", c))
    signal = int(sig_info.get("signal", 0))
    reason = str(sig_info.get("reason", "neutral"))
    filter_notes: List[str] = []

    # Evaluate Behavioral Microstructure & Order-Flow Intelligence
    beh_snapshots = beh_snapshots or {}
    l2_info = beh_snapshots.get("l2", {}).get(coin, {})
    tape_info = beh_snapshots.get("tape", {}).get(coin, {})
    hlp_coin_info = beh_snapshots.get("hlp", {}).get("coins", {}).get(coin, {})
    elite_coin_info = beh_snapshots.get("elite_vaults", {}).get("coins", {}).get(coin, {})
    elite_bias = str(elite_coin_info.get("consensus_bias", "NEUTRAL"))
    elite_long_v = int(elite_coin_info.get("long_vaults", 0))
    elite_short_v = int(elite_coin_info.get("short_vaults", 0))
    elite_net_usd = float(elite_coin_info.get("net_notional_usd", 0.0))
    elite_upnl_usd = float(elite_coin_info.get("upnl_usd", 0.0))
    is_satellite_alt = coin not in ("BTC", "ETH", "SOL", "HYPE")
    beh_eval = behavioral_intel.evaluate_coin_behavior(
        coin, l2_info, tape_info, hlp_coin_info, asset_ctx, close_pos_in_bar, rsi
    )
    beh_score = float(beh_eval.get("behavioral_score", 0.0))
    beh_state = str(beh_eval.get("behavioral_state", "NEUTRAL"))
    obi_15 = float(beh_eval.get("obi_top15", 0.0))
    taker_buy_ratio = float(beh_eval.get("taker_buy_ratio", 0.5))

    # Upgrade 4: Liquidation Cascade & Funding Squeeze Catcher (high-probability snapback setup)
    cascade_oi_drop = float(rg.get("cascade_oi_drop_pct", -1.0))
    cascade_fund = float(rg.get("cascade_extreme_funding_hr_pct", 0.004))
    cascade_vol = float(rg.get("cascade_min_vol_ratio", 2.0))
    is_cascade_squeeze = False

    if (oi_delta_pct <= cascade_oi_drop or abs(funding_hr) >= cascade_fund) and vol_ratio >= cascade_vol and atr > 0:
        if l <= bb_l and c > bb_l and rsi < 38.0 and close_pos_in_bar >= 0.50:
            signal = 1
            is_cascade_squeeze = True
            stop_px = c - float(p["atr_stop_mult"]) * atr
            tp_px = bb_m
            sig_info["stop_px"] = round_px_fn(coin, stop_px) if round_px_fn else round(stop_px, 4)
            sig_info["tp_px"] = round_px_fn(coin, tp_px) if round_px_fn else round(tp_px, 4)
            reason = f"CASCADE_SQUEEZE_LONG(oi_d={oi_delta_pct:.2f}%,vol={vol_ratio:.2f}x,fund={funding_hr:.4f}%)"
            filter_notes.append(reason)
        elif h >= bb_h and c < bb_h and rsi > 62.0 and close_pos_in_bar <= 0.50:
            signal = -1
            is_cascade_squeeze = True
            stop_px = c + float(p["atr_stop_mult"]) * atr
            tp_px = bb_m
            sig_info["stop_px"] = round_px_fn(coin, stop_px) if round_px_fn else round(stop_px, 4)
            sig_info["tp_px"] = round_px_fn(coin, tp_px) if round_px_fn else round(tp_px, 4)
            reason = f"CASCADE_SQUEEZE_SHORT(oi_d={oi_delta_pct:.2f}%,vol={vol_ratio:.2f}x,fund={funding_hr:.4f}%)"
            filter_notes.append(reason)

    # Upgrade 5: Behavioral Order-Flow & Retail Trap Squeeze Trigger (at structural BB extremes)
    beh_squeeze_thresh = float(rg.get("behavioral_squeeze_score_threshold", 60.0))
    is_behavioral_squeeze = False
    if signal == 0 and atr > 0:
        if (
            beh_state in ("RETAIL_SHORT_TRAP", "BULLISH_ABSORPTION")
            and beh_score >= beh_squeeze_thresh
            and obi_15 >= 0.25
            and taker_buy_ratio >= 0.60
            and c <= bb_l * 1.003
            and rsi <= 38.0
            and close_pos_in_bar >= 0.55
        ):
            signal = 1
            is_behavioral_squeeze = True
            stop_px = c - float(p["atr_stop_mult"]) * atr
            tp_px = bb_m
            sig_info["stop_px"] = round_px_fn(coin, stop_px) if round_px_fn else round(stop_px, 4)
            sig_info["tp_px"] = round_px_fn(coin, tp_px) if round_px_fn else round(tp_px, 4)
            reason = f"BEHAVIORAL_SQUEEZE_LONG(state={beh_state},score={beh_score:+.1f},obi15={obi_15:+.2f},buy_r={taker_buy_ratio:.0%})"
            filter_notes.append(reason)
        elif (
            beh_state in ("RETAIL_LONG_TRAP", "BEARISH_DISTRIBUTION")
            and beh_score <= -beh_squeeze_thresh
            and obi_15 <= -0.25
            and taker_buy_ratio <= 0.40
            and c >= bb_h * 0.997
            and rsi >= 62.0
            and close_pos_in_bar <= 0.45
        ):
            signal = -1
            is_behavioral_squeeze = True
            stop_px = c + float(p["atr_stop_mult"]) * atr
            tp_px = bb_m if c > bb_m * 1.005 else (c - float(p["atr_tp_mult"]) * atr)
            sig_info["stop_px"] = round_px_fn(coin, stop_px) if round_px_fn else round(stop_px, 4)
            sig_info["tp_px"] = round_px_fn(coin, tp_px) if round_px_fn else round(tp_px, 4)
            reason = f"BEHAVIORAL_SQUEEZE_SHORT(state={beh_state},score={beh_score:+.1f},obi15={obi_15:+.2f},buy_r={taker_buy_ratio:.0%})"
            filter_notes.append(reason)

    # Layer 3: Anti-Fakeout Breakout Confirmation (for donchian_atr and trend-breakout branch of hybrid_regime)
    is_breakout_branch = (not is_cascade_squeeze) and (not is_behavioral_squeeze) and (
        (strat == "donchian_atr") or (strat == "hybrid_regime" and adx >= float(p["adx_trend_threshold"]))
    )
    if is_breakout_branch and signal != 0:
        if signal == 1:
            confirmed = (prev_c > prev_dc_h) or (
                vol_ratio >= min_vol_breakout and oi_delta_pct >= min_oi_delta and close_pos_in_bar >= (1.0 - close_frac_req)
            )
            if not confirmed:
                msg = f"ANTI_FAKEOUT_WAIT_LONG(prev_c={prev_c:.2f}<=dc_h,vol={vol_ratio:.2f}x,oi_d={oi_delta_pct:.2f}%,bar_pos={close_pos_in_bar:.2f})"
                filter_notes.append(msg)
                signal = 0
                reason = msg
        elif signal == -1:
            confirmed = (prev_c < prev_dc_l) or (
                vol_ratio >= min_vol_breakout and oi_delta_pct >= min_oi_delta and close_pos_in_bar <= close_frac_req
            )
            if not confirmed:
                msg = f"ANTI_FAKEOUT_WAIT_SHORT(prev_c={prev_c:.2f}>=dc_l,vol={vol_ratio:.2f}x,oi_d={oi_delta_pct:.2f}%,bar_pos={close_pos_in_bar:.2f})"
                filter_notes.append(msg)
                signal = 0
                reason = msg

    # Layer 1: Oracle & External CEX Spot/Perp Basis Dislocation Veto (for Mean-Reversion entries)
    max_basis_bps = float(rg.get("max_adverse_basis_bps", 12.0))
    is_mr_branch = (strat == "bb_rsi_mr") or (strat == "hybrid_regime" and adx < float(p["adx_trend_threshold"])) or is_cascade_squeeze
    basis_favorable = False
    if signal != 0:
        if signal == 1 and (oracle_basis_bps < -1.5 or external_basis_bps < -1.5):
            basis_favorable = True
        elif signal == -1 and (oracle_basis_bps > 1.5 or external_basis_bps > 1.5):
            basis_favorable = True

    if is_mr_branch and signal != 0:
        if signal == 1 and (oracle_basis_bps > max_basis_bps or external_basis_bps > max_basis_bps):
            msg = f"BLOCKED_LONG_BASIS_PREMIUM(oracle_bps={oracle_basis_bps:.2f},ext_bps={external_basis_bps:.2f}>+{max_basis_bps})"
            filter_notes.append(msg)
            signal = 0
            reason = msg
        elif signal == -1 and (oracle_basis_bps < -max_basis_bps or external_basis_bps < -max_basis_bps):
            msg = f"BLOCKED_SHORT_BASIS_DISCOUNT(oracle_bps={oracle_basis_bps:.2f},ext_bps={external_basis_bps:.2f}<-{max_basis_bps})"
            filter_notes.append(msg)
            signal = 0
            reason = msg
        elif basis_favorable:
            filter_notes.append(f"BASIS_DISLOCATION_FAVORABLE(ext_bps={external_basis_bps:.2f})")

    # Layer 2: Cross-Market Breadth (Top 20) & BTC Lead-Lag Impulse Hard Veto (for Altcoins ETH, SOL, HYPE)
    btc_bar_ret = float(cross_market.get("btc_current_bar_ret_pct", 0.0))
    btc_1h_ret = float(cross_market.get("btc_1h_ret_pct", 0.0))
    btc_atr_pct = float(cross_market.get("btc_atr_pct", 0.5))
    breadth_bull = float(cross_market.get("market_breadth_bull_pct", 50.0))
    imp_mult = float(rg.get("btc_impulse_atr_mult", 0.65))
    ret_thresh = float(rg.get("btc_1h_ret_impulse_pct", 1.2))
    bear_breadth = float(rg.get("breadth_bear_threshold_pct", 25.0))
    bull_breadth = float(rg.get("breadth_bull_threshold_pct", 75.0))

    if coin != "BTC" and signal != 0 and cross_market:
        if signal == 1 and (
            btc_bar_ret < (-imp_mult * btc_atr_pct)
            or (btc_1h_ret < -ret_thresh and breadth_bull < bear_breadth)
        ):
            msg = f"BLOCKED_ALT_LONG_BY_BTC_DUMP(btc_bar={btc_bar_ret:.2f}%,btc_1h={btc_1h_ret:.2f}%,breadth={breadth_bull:.1f}%)"
            filter_notes.append(msg)
            signal = 0
            reason = msg
        elif signal == -1 and (
            btc_bar_ret > (imp_mult * btc_atr_pct)
            or (btc_1h_ret > ret_thresh and breadth_bull > bull_breadth)
        ):
            msg = f"BLOCKED_ALT_SHORT_BY_BTC_RIP(btc_bar={btc_bar_ret:.2f}%,btc_1h={btc_1h_ret:.2f}%,breadth={breadth_bull:.1f}%)"
            filter_notes.append(msg)
            signal = 0
            reason = msg

    # Layer 4: Behavioral Microstructure & Order-Flow Wall Veto (do not enter directly into an opposing L2 wall / trap)
    max_opposing_obi = float(rg.get("max_opposing_obi_top15", 0.35))
    if signal != 0:
        if signal == 1 and (obi_15 < -max_opposing_obi or beh_score <= -45.0):
            msg = f"BLOCKED_LONG_BY_BEARISH_ORDERFLOW(obi15={obi_15:+.2f},beh_score={beh_score:+.1f},state={beh_state})"
            filter_notes.append(msg)
            signal = 0
            reason = msg
        elif signal == -1 and (obi_15 > max_opposing_obi or beh_score >= 45.0):
            msg = f"BLOCKED_SHORT_BY_BULLISH_ORDERFLOW(obi15={obi_15:+.2f},beh_score={beh_score:+.1f},state={beh_state})"
            filter_notes.append(msg)
            signal = 0
            reason = msg

    # Layer 5: Smart Copy / Elite Vaults Consensus & Naked-Short Protection
    allow_naked_shorts = bool(rg.get("allow_naked_breakdown_shorts", False))
    use_vault_copy = bool(rg.get("smart_copy_vault_consensus", True))

    # 5A) If Elite Vaults are LONG / STRONG_LONG and coin is in a clean dip (RSI <= rsi_dip_buy & px <= BB_mid) with positive orderflow, trigger Smart Copy Dip Long
    rsi_dip_thresh = float(p.get("rsi_dip_buy", 48.0))
    if use_vault_copy and signal == 0 and atr > 0 and elite_bias in ("STRONG_LONG", "LONG"):
        # Allow entry on pullback to BB_mid when RSI <= rsi_dip_thresh, or up to RSI <= 58 when STRONG_LONG + strong bullish absorption
        dip_ok = (c <= bb_m * 1.003 and rsi <= rsi_dip_thresh and beh_score >= -5.0) or (
            elite_bias == "STRONG_LONG" and c <= bb_m * 1.004 and rsi <= 58.5 and beh_score >= 20.0 and c > ema_f
        )
        if dip_ok and obi_15 >= -0.20:
            signal = 1
            stop_px = c - float(p.get("atr_stop_mult", 2.0)) * atr
            tp_px = max(bb_h * 0.995, c + 1.8 * atr)
            sig_info["stop_px"] = round_px_fn(coin, stop_px) if round_px_fn else round(stop_px, 4)
            sig_info["tp_px"] = round_px_fn(coin, tp_px) if round_px_fn else round(tp_px, 4)
            reason = f"SMART_COPY_VAULT_DIP_LONG(vaults={elite_long_v}L/{elite_short_v}S,net=${elite_net_usd:,.0f},rsi={rsi:.1f})"
            filter_notes.append(reason)

    # 5C) TOP-10 VAULT CONVERGENCE FOR SATELLITE ALTS (AAVE, ATOM, WLD, SEI):
    if is_satellite_alt:
        if signal == 1 and not (elite_long_v >= 3 and elite_short_v == 0 and elite_net_usd >= 500000):
            signal = 0
            sig_info["stop_px"] = 0.0
            sig_info["tp_px"] = 0.0
            reason = f"WAIT_UNANIMOUS_ALT_LONG({elite_long_v}L/{elite_short_v}S)"
            filter_notes.append(reason)
        elif signal == 0 and atr > 0 and elite_short_v >= 4 and elite_long_v == 0 and elite_net_usd <= -300000 and elite_upnl_usd >= 20000:
            ema200_val = float(sig_info.get("ema200", c))
            if c >= bb_m * 0.996 and rsi >= 51.0 and c < ema200_val and beh_score <= 15.0:
                signal = -1
                stop_px = c + float(p.get("atr_stop_mult", 2.0)) * atr
                tp_px = c - float(p.get("tp1_atr_mult", 1.5)) * atr
                sig_info["stop_px"] = round_px_fn(coin, stop_px) if round_px_fn else round(stop_px, 4)
                sig_info["tp_px"] = round_px_fn(coin, tp_px) if round_px_fn else round(tp_px, 4)
                reason = f"TOP10_CONVERGENCE_ALT_SHORT(vaults={elite_long_v}L/{elite_short_v}S,net=${elite_net_usd:,.0f},uPnL=+${elite_upnl_usd:,.0f},rsi={rsi:.1f})"
                filter_notes.append(reason)

    # 5B) Block counter-consensus Shorts unless Elite Vaults are firmly SHORT (prevents short-squeezes on BTC/ETH/SOL/HYPE)
    if signal == -1 and not allow_naked_shorts:
        if elite_bias != "STRONG_SHORT":
            msg = f"BLOCKED_SHORT_BY_VAULT_CONSENSUS(elite={elite_bias},vaults={elite_long_v}L/{elite_short_v}S,net=${elite_net_usd:,.0f})"
            filter_notes.append(msg)
            signal = 0
            reason = msg

    # Upgrade 3: Dynamic Conviction Position Sizing (1.0% base up to 2.0% max risk per trade)
    base_risk = float(rg.get("base_risk_per_trade_pct", 1.0))
    max_risk = float(rg.get("max_risk_per_trade_pct", 2.0))
    conviction_risk_pct = base_risk
    conviction_reasons: List[str] = ["base(1.0%)"]

    if (is_cascade_squeeze or is_behavioral_squeeze) and signal != 0:
        conviction_risk_pct = max_risk
        conviction_reasons.append("squeeze_max(2.0%)")
    else:
        if basis_favorable or (signal == 0 and abs(external_basis_bps) >= 2.0):
            conviction_risk_pct += 0.35
            conviction_reasons.append("+0.35%(basis)")
        vol_or_fund_ok = (vol_ratio >= 1.3) or (signal == 1 and funding_hr <= 0.0) or (signal == -1 and funding_hr >= 0.0005)
        if vol_or_fund_ok:
            conviction_risk_pct += 0.35
            conviction_reasons.append("+0.35%(vol/funding)")
        breadth_aligned = (
            (signal == 1 and breadth_bull >= 50.0 and btc_bar_ret >= -0.1)
            or (signal == -1 and breadth_bull <= 50.0 and btc_bar_ret <= 0.1)
            or (signal == 0 and 35.0 <= breadth_bull <= 65.0)
        )
        if breadth_aligned:
            conviction_risk_pct += 0.30
            conviction_reasons.append("+0.30%(breadth/btc)")
        if (signal == 1 and beh_score >= 25.0) or (signal == -1 and beh_score <= -25.0) or (signal == 0 and abs(beh_score) >= 25.0):
            conviction_risk_pct += 0.35
            conviction_reasons.append(f"+0.35%(behavior={beh_score:+.1f})")
        elif (signal == 1 and beh_score <= -15.0) or (signal == -1 and beh_score >= 15.0):
            conviction_risk_pct -= 0.25
            conviction_reasons.append(f"-0.25%(opposing_behavior={beh_score:+.1f})")

    conviction_risk_pct = round(min(max_risk, max(base_risk, conviction_risk_pct)), 2)

    sig_info.update({
        "oi_delta_pct": oi_delta_pct,
        "oracle_px": oracle_px,
        "oracle_basis_bps": oracle_basis_bps,
        "coinbase_spot_px": cb_px if cb_px > 0 else None,
        "coinbase_basis_bps": coinbase_basis_bps,
        "okx_swap_px": okx_px if okx_px > 0 else None,
        "okx_basis_bps": okx_basis_bps,
        "external_basis_bps": external_basis_bps,
        "close_pos_in_bar": round(close_pos_in_bar, 2),
        "behavioral_score": beh_score,
        "behavioral_state": beh_state,
        "behavioral_reasons": beh_eval.get("behavioral_reasons", []),
        "obi_top5": beh_eval.get("obi_top5", 0.0),
        "obi_top15": obi_15,
        "bid_ask_wall_ratio": beh_eval.get("bid_ask_wall_ratio", 1.0),
        "taker_buy_ratio": taker_buy_ratio,
        "cvd_delta_usd": beh_eval.get("cvd_delta_usd", 0.0),
        "whale_net_dir": beh_eval.get("whale_net_dir", "NEUTRAL"),
        "wallet_flow_skew": beh_eval.get("wallet_flow_skew", "NEUTRAL"),
        "unique_buyer_wallets": tape_info.get("unique_buyer_wallets", 0),
        "unique_seller_wallets": tape_info.get("unique_seller_wallets", 0),
        "trade_velocity_tps": tape_info.get("trade_velocity_tps", 0.0),
        "spread_bps": l2_info.get("spread_bps", 0.0),
        "bid_notional_top15_usd": l2_info.get("bid_notional_top15_usd", 0.0),
        "ask_notional_top15_usd": l2_info.get("ask_notional_top15_usd", 0.0),
        "largest_bid_wall_px": l2_info.get("largest_bid_wall_px", 0.0),
        "largest_bid_wall_usd": l2_info.get("largest_bid_wall_usd", 0.0),
        "largest_ask_wall_px": l2_info.get("largest_ask_wall_px", 0.0),
        "largest_ask_wall_usd": l2_info.get("largest_ask_wall_usd", 0.0),
        "hlp_bias": beh_eval.get("hlp_bias", "FLAT"),
        "hlp_net_notional_usd": beh_eval.get("hlp_net_notional_usd", 0.0),
        "hlp_unrealized_pnl_usd": beh_eval.get("hlp_unrealized_pnl_usd", 0.0),
        "elite_consensus_bias": elite_bias,
        "elite_long_vaults": elite_long_v,
        "elite_short_vaults": elite_short_v,
        "elite_net_notional_usd": elite_net_usd,
        "conviction_risk_pct": conviction_risk_pct,
        "conviction_breakdown": conviction_reasons,
        "filter_notes": filter_notes,
        "signal": signal,
        "reason": reason,
    })
    if signal == 0:
        sig_info["stop_px"] = 0.0
        sig_info["tp_px"] = 0.0
    return sig_info
