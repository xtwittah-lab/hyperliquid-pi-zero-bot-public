"""Read-only watch P&L projection. No network, config, credentials or writes.

Day/month reuse TFT perf.total (UTC snapshot day / calendar month).
Week is rolling seven UTC snapshot days, with the preceding snapshot as baseline.
All-time is equity minus net external deposits, NOT the truncated history return.
Missing weekly history is null, never a fabricated zero. updated is the equity
observation timestamp, not the HTTP request time; consumers must check freshness.
"""
import copy
import datetime as dt
import json
import math
import threading
import time
from pathlib import Path

from plan import period_stats, athens_dt


class PnlUnavailable(Exception):
    pass


def number(value):
    if isinstance(value, bool):
        raise ValueError('not a number')
    n = float(value)
    if not math.isfinite(n):
        raise ValueError('not finite')
    return n


def pair(stats):
    return {'pct': round(number(stats['pct']), 2),
            'usd': round(number(stats['pnl']), 2)}


def project(state, history):
    perf = state['perf']
    total = number(state['equity']['values']['total'])
    # Same external-flow ledger used by PlanEngine.compute_perf; no stale $419.60
    # dashboard constant and no hardcoded $488.89 that would break later deposits.
    deposits = number(state['ledger']['net_deposits_all'])
    ts = number(state['equity']['ts'])
    updated = dt.datetime.fromtimestamp(ts, dt.timezone.utc)
    week = {'pct': None, 'usd': None}
    if history:
        cutoff = (updated - dt.timedelta(days=7)).date().isoformat()
        # Keep the most recent snapshot on/before cutoff as the baseline. If
        # tracking began later, use inception, matching existing period_stats.
        before = [i for i, snap in enumerate(history) if snap['date'] <= cutoff]
        start = before[-1] if before else 0
        stats = period_stats(history[start:], state['equity']['values'],
                             state.get('flows_live') or {}, ts)
        week = pair(stats['total']['all'])
    pnl = total - deposits
    return {'day': pair(perf['total']['day']), 'week': week,
            'month': pair(perf['total']['month']),
            'all': {'pct': round(pnl / deposits * 100, 2) if deposits > 0 else None,
                    'usd': round(pnl, 2)},
            'total_usd': round(total, 2), 'deposits_usd': round(deposits, 2),
            'updated': athens_dt(ts).isoformat()}


class PnlCache:
    """Thread-safe five-second cache; failed refreshes return 503, not stale success."""
    def __init__(self, base, ttl=5.0, clock=time.monotonic):
        self.base = Path(base)
        self.ttl = ttl
        self.clock = clock
        self.lock = threading.Lock()
        self.expires = 0
        self.payload = None
        self.failed = False

    def get(self):
        with self.lock:
            if self.clock() >= self.expires:
                try:
                    state = json.loads((self.base / 'plan_state.json').read_text(encoding='utf-8'))
                    try:
                        history = json.loads((self.base / 'plan_history.json').read_text(encoding='utf-8'))
                        if not isinstance(history, list):
                            history = []
                    except (OSError, ValueError):
                        history = []
                    self.payload = project(state, history)
                    # Strict JSON check also catches any accidental NaN/Infinity.
                    json.dumps(self.payload, allow_nan=False)
                    self.failed = False
                except (OSError, ValueError, KeyError, TypeError, AttributeError, IndexError, OverflowError):
                    self.payload = None
                    self.failed = True
                self.expires = self.clock() + self.ttl
            if self.failed or self.payload is None:
                raise PnlUnavailable()
            return copy.deepcopy(self.payload)
