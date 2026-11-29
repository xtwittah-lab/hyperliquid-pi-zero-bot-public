#!/usr/bin/env python3
"""
Featherweight Pure-Python Technical Indicators & Candle Frame (strategies.py)
Designed for 1st-Generation Raspberry Pi Zero W (ARMv6 32-bit armv6l, 512MB RAM).
Zero external C/Fortran dependencies: requires ONLY Python's standard `math` module.
Produces 100% mathematically identical results to `pandas` + `ta` (0.11.0):
  - EMA(20), EMA(50), EMA(200)
  - RSI(14) (Wilder's smoothing via alpha = 1 / window)
  - Bollinger Bands(20, 2.0) (SMA +/- 2.0 * population_std ddof=0)
  - ATR(14) (Wilder's smoothing)
  - ADX(14) (Wilder's DX/ADX smoothing matching ta.trend.ADXIndicator)
  - Donchian Channels(20) (shifted by 1 bar to prevent lookahead bias)
  - Volume Ratio (current_vol / SMA(vol, 20))
"""
import math
from typing import Any, Dict, List, Optional, Sequence, Tuple, Union


class PureSeries:
    """Minimal pandas-Series-compatible wrapper around a Python list of floats for backwards compatibility."""

    def __init__(self, data: List[Any]):
        self._data = list(data)
        self.iloc = self

    def __len__(self) -> int:
        return len(self._data)

    def __getitem__(self, idx: Union[int, slice]) -> Any:
        if isinstance(idx, slice):
            return PureSeries(self._data[idx])
        return self._data[idx]

    def __iter__(self):
        return iter(self._data)

    def to_list(self) -> List[Any]:
        return list(self._data)

    def shift(self, periods: int = 1) -> "PureSeries":
        n = len(self._data)
        if periods <= 0:
            return PureSeries(self._data)
        return PureSeries([math.nan] * min(periods, n) + self._data[: max(0, n - periods)])

    def rolling(self, window: int) -> "PureRolling":
        return PureRolling(self._data, window)


class PureRolling:
    def __init__(self, data: List[float], window: int):
        self._data = data
        self._window = window

    def max(self) -> PureSeries:
        out: List[float] = []
        w = self._window
        for i in range(len(self._data)):
            if i + 1 < w:
                out.append(math.nan)
            else:
                window_slice = self._data[i + 1 - w : i + 1]
                if any(isinstance(x, float) and math.isnan(x) for x in window_slice):
                    out.append(math.nan)
                else:
                    out.append(max(window_slice))
        return PureSeries(out)

    def min(self) -> PureSeries:
        out: List[float] = []
        w = self._window
        for i in range(len(self._data)):
            if i + 1 < w:
                out.append(math.nan)
            else:
                window_slice = self._data[i + 1 - w : i + 1]
                if any(isinstance(x, float) and math.isnan(x) for x in window_slice):
                    out.append(math.nan)
                else:
                    out.append(min(window_slice))
        return PureSeries(out)

    def mean(self) -> PureSeries:
        return PureSeries(sma(self._data, self._window))


class CandleFrame:
    """
    Lightweight pure-Python replacement for a pandas DataFrame of OHLCV candles.
    Supports both dict-like column access (`df["c"]`), row indexing (`df.iloc[-1]`),
    `df.copy()`, and iteration over rows as dicts.
    """

    def __init__(self, rows: List[Dict[str, Any]]):
        self._rows: List[Dict[str, Any]] = [dict(r) for r in rows]
        self.iloc = self

    def copy(self) -> "CandleFrame":
        return CandleFrame(self._rows)

    def __len__(self) -> int:
        return len(self._rows)

    def __getitem__(self, key: Union[str, int, slice]) -> Any:
        if isinstance(key, str):
            return PureSeries([r.get(key) for r in self._rows])
        if isinstance(key, int):
            return self._rows[key]
        if isinstance(key, slice):
            return CandleFrame(self._rows[key])
        raise KeyError(f"Unsupported key: {key}")

    def __setitem__(self, key: str, values: Union[Sequence[Any], PureSeries]) -> None:
        vals = values.to_list() if isinstance(values, PureSeries) else list(values)
        for r, v in zip(self._rows, vals):
            r[key] = v

    def to_records(self) -> List[Dict[str, Any]]:
        return [dict(r) for r in self._rows]


def build_candle_frame(raw_candles: List[Dict[str, Any]]) -> CandleFrame:
    """Convert raw Hyperliquid candles_snapshot list into a sorted pure-Python CandleFrame."""
    parsed: List[Dict[str, Any]] = []
    for item in raw_candles:
        parsed.append(
            {
                "t": int(item["t"]),
                "o": float(item["o"]),
                "h": float(item["h"]),
                "l": float(item["l"]),
                "c": float(item["c"]),
                "v": float(item["v"]),
            }
        )
    parsed.sort(key=lambda r: r["t"])
    return CandleFrame(parsed)


def sma(values: Sequence[float], window: int = 20) -> List[float]:
    """Simple Moving Average matching pandas `.rolling(window).mean()`."""
    n = len(values)
    if window <= 0 or n == 0:
        return [math.nan] * n
    out: List[float] = []
    running_sum = 0.0
    for i, v in enumerate(values):
        val = float(v)
        running_sum += val
        if i >= window:
            running_sum -= float(values[i - window])
        if i + 1 < window:
            out.append(math.nan)
        else:
            out.append(running_sum / float(window))
    return out


def ema(values: Sequence[float], span: int = 20, fillna: bool = False) -> List[float]:
    """
    Exponential Moving Average matching `pandas.Series.ewm(span=span, min_periods=span, adjust=False).mean()`
    and `ta.trend.ema_indicator(close, window=span)`.
    """
    n = len(values)
    if n == 0 or span <= 0:
        return []
    alpha = 2.0 / (float(span) + 1.0)
    out: List[float] = []
    cur = float(values[0])
    for i, v in enumerate(values):
        val = float(v)
        if i == 0:
            cur = val
        else:
            cur = alpha * val + (1.0 - alpha) * cur
        if not fillna and (i + 1) < span:
            out.append(math.nan)
        else:
            out.append(cur)
    return out


def rsi(close: Sequence[float], window: int = 14, fillna: bool = False) -> List[float]:
    """
    Wilder's Relative Strength Index matching `ta.momentum.RSIIndicator(close, window=14)`.
    Uses alpha = 1.0 / window with adjust=False and up[0] = down[0] = 0.0.
    """
    n = len(close)
    if n == 0 or window <= 0:
        return []
    alpha = 1.0 / float(window)
    ema_up = 0.0
    ema_dn = 0.0
    out: List[float] = []

    for i in range(n):
        if i == 0:
            up = 0.0
            dn = 0.0
            ema_up = 0.0
            ema_dn = 0.0
        else:
            diff = float(close[i]) - float(close[i - 1])
            up = diff if diff > 0.0 else 0.0
            dn = -diff if diff < 0.0 else 0.0
            ema_up = alpha * up + (1.0 - alpha) * ema_up
            ema_dn = alpha * dn + (1.0 - alpha) * ema_dn

        if not fillna and (i + 1) < window:
            out.append(math.nan)
        else:
            if ema_dn == 0.0:
                out.append(100.0)
            else:
                rs = ema_up / ema_dn
                out.append(100.0 - (100.0 / (1.0 + rs)))
    return out


def bollinger_bands(
    close: Sequence[float], window: int = 20, window_dev: float = 2.0
) -> Tuple[List[float], List[float], List[float]]:
    """
    Bollinger Bands matching `ta.volatility.BollingerBands(close, window=20, window_dev=2.0)`.
    Returns `(bb_low, bb_mid, bb_high)` using population standard deviation (`ddof=0`).
    """
    n = len(close)
    bb_low: List[float] = []
    bb_mid: List[float] = []
    bb_high: List[float] = []
    for i in range(n):
        if i + 1 < window:
            bb_low.append(math.nan)
            bb_mid.append(math.nan)
            bb_high.append(math.nan)
        else:
            seg = [float(x) for x in close[i + 1 - window : i + 1]]
            mean_val = sum(seg) / float(window)
            var_val = sum((x - mean_val) ** 2 for x in seg) / float(window)
            std_val = math.sqrt(max(0.0, var_val))
            bb_mid.append(mean_val)
            bb_high.append(mean_val + window_dev * std_val)
            bb_low.append(mean_val - window_dev * std_val)
    return bb_low, bb_mid, bb_high


def atr(high: Sequence[float], low: Sequence[float], close: Sequence[float], window: int = 14) -> List[float]:
    """
    Average True Range (Wilder's smoothing) matching `ta.volatility.average_true_range(high, low, close, window=14)`.
    """
    n = len(close)
    if n == 0 or window <= 0:
        return []
    tr: List[float] = []
    for i in range(n):
        h_i = float(high[i])
        l_i = float(low[i])
        if i == 0:
            tr.append(h_i - l_i)
        else:
            prev_c = float(close[i - 1])
            tr.append(max(h_i - l_i, abs(h_i - prev_c), abs(l_i - prev_c)))

    out = [0.0] * n
    if n >= window:
        out[window - 1] = sum(tr[0:window]) / float(window)
        for i in range(window, n):
            out[i] = (out[i - 1] * float(window - 1) + tr[i]) / float(window)
    return out


def adx(high: Sequence[float], low: Sequence[float], close: Sequence[float], window: int = 14) -> List[float]:
    """
    Average Directional Index matching `ta.trend.adx(high, low, close, window=14)` exactly.
    """
    n = len(close)
    if n == 0 or window <= 0:
        return []
    if n < 2 * window + 1:
        return [0.0] * n

    # In ta.trend.ADXIndicator, index 0 is NaN; .dropna().iloc[0:window] sums indices 1..window,
    # while the loop indexes the full length-n series at [window + i] for i in 1..(m-2).
    diff_dm: List[float] = [0.0]
    pos: List[float] = [0.0]
    neg: List[float] = [0.0]
    for i in range(1, n):
        h_i = float(high[i])
        l_i = float(low[i])
        c_prev = float(close[i - 1])
        h_prev = float(high[i - 1])
        l_prev = float(low[i - 1])

        pdm = max(h_i, c_prev)
        pdn = min(l_i, c_prev)
        diff_dm.append(pdm - pdn)

        diff_up = h_i - h_prev
        diff_down = l_prev - l_i
        p_val = abs(diff_up) if (diff_up > diff_down and diff_up > 0.0) else 0.0
        n_val = abs(diff_down) if (diff_down > diff_up and diff_down > 0.0) else 0.0
        pos.append(p_val)
        neg.append(n_val)

    m = n - (window - 1)
    trs = [0.0] * m
    dip_raw = [0.0] * m
    din_raw = [0.0] * m

    trs[0] = sum(diff_dm[1 : window + 1])
    dip_raw[0] = sum(pos[1 : window + 1])
    din_raw[0] = sum(neg[1 : window + 1])

    for i in range(1, m - 1):
        trs[i] = trs[i - 1] - (trs[i - 1] / float(window)) + diff_dm[window + i]
        dip_raw[i] = dip_raw[i - 1] - (dip_raw[i - 1] / float(window)) + pos[window + i]
        din_raw[i] = din_raw[i - 1] - (din_raw[i - 1] / float(window)) + neg[window + i]

    dx = [0.0] * m
    for idx in range(m):
        if trs[idx] != 0.0:
            p_di = 100.0 * (dip_raw[idx] / trs[idx])
            n_di = 100.0 * (din_raw[idx] / trs[idx])
        else:
            p_di = 0.0
            n_di = 0.0
        if (p_di + n_di) != 0.0:
            dx[idx] = 100.0 * abs((p_di - n_di) / (p_di + n_di))
        else:
            dx[idx] = 0.0

    adx_sub = [0.0] * m
    adx_sub[window] = sum(dx[0:window]) / float(window)
    for i in range(window + 1, m):
        adx_sub[i] = ((adx_sub[i - 1] * float(window - 1)) + dx[i - 1]) / float(window)

    return ([0.0] * (window - 1)) + adx_sub


def donchian_channels(
    high: Sequence[float], low: Sequence[float], window: int = 20, shift: int = 1
) -> Tuple[List[float], List[float], List[float]]:
    """
    Donchian Channels `(dc_low, dc_mid, dc_high)` over `window` bars shifted by `shift` bars
    (matching `df["h"].shift(1).rolling(window).max()`).
    """
    n = len(high)
    dc_low: List[float] = []
    dc_mid: List[float] = []
    dc_high: List[float] = []
    for i in range(n):
        end_idx = i + 1 - shift
        start_idx = end_idx - window
        if start_idx < 0 or end_idx <= 0:
            dc_low.append(math.nan)
            dc_mid.append(math.nan)
            dc_high.append(math.nan)
        else:
            h_seg = [float(x) for x in high[start_idx:end_idx]]
            l_seg = [float(x) for x in low[start_idx:end_idx]]
            hi = max(h_seg)
            lo = min(l_seg)
            dc_low.append(lo)
            dc_high.append(hi)
            dc_mid.append((hi + lo) / 2.0)
    return dc_low, dc_mid, dc_high
