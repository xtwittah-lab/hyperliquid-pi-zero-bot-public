"""Bounded, explicitly PAPER-only wire contract. Pure stdlib / ARMv6."""
import datetime as dt
from decimal import Decimal, InvalidOperation
import re

MAX_BYTES = 32768
FIELDS = {'version', 'mode', 'currency', 'equity', 'cash', 'holdings_value', 'contributed', 'pnl',
          'return_pct', 'valuation_complete', 'last_run_at', 'snapshot_at', 'stale_or_proxy', 'holdings'}

def amount(value, nullable=False, signed=False):
    if value is None and nullable:
        return None
    if not isinstance(value, str) or len(value) > 64 or not re.fullmatch(r'-?\d+(?:\.\d+)?', value):
        raise ValueError('invalid_amount')
    try:
        n = Decimal(value)
    except InvalidOperation:
        raise ValueError('invalid_amount') from None
    if not n.is_finite() or abs(n) > Decimal('1e12') or n.as_tuple().exponent < -36 or (n < 0 and not signed):
        raise ValueError('invalid_amount')
    return n

def timestamp(value, now):
    if not isinstance(value, str) or len(value) > 40:
        raise ValueError('invalid_timestamp')
    try:
        d = dt.datetime.fromisoformat(value)
        if d.tzinfo is None or d.timestamp() < 0 or d.timestamp() > now + 60:
            raise ValueError()
        return d.timestamp()
    except (ValueError, OverflowError, OSError):
        raise ValueError('invalid_timestamp') from None

def symbol(s):
    if not isinstance(s, str) or not re.fullmatch(r'[A-Za-z0-9.]{1,16}', s):
        raise ValueError('invalid_symbol')
    return s

def validate(data, now):
    if not isinstance(data, dict) or set(data) != FIELDS:
        raise ValueError('invalid_schema')
    if type(data['version']) is not int or data['version'] != 1 or data['mode'] != 'paper' or data['currency'] != 'USD':
        raise ValueError('unsupported_mode_or_version')
    complete = data['valuation_complete']
    if type(complete) is not bool:
        raise ValueError('invalid_valuation')
    for k in ('cash', 'contributed'):
        amount(data[k])
    for k in ('equity', 'holdings_value', 'pnl', 'return_pct'):
        amount(data[k], nullable=True, signed=k in ('pnl', 'return_pct'))
    for k in ('last_run_at', 'snapshot_at'):
        timestamp(data[k], now)
    if timestamp(data['last_run_at'], now) != timestamp(data['snapshot_at'], now):
        raise ValueError('inconsistent_timestamp')
    if not isinstance(data['stale_or_proxy'], list) or len(data['stale_or_proxy']) > 32:
        raise ValueError('invalid_stale_symbols')
    for s in data['stale_or_proxy']:
        symbol(s)
    hs = data['holdings']
    if not isinstance(hs, list) or len(hs) > 32:
        raise ValueError('invalid_holdings')
    seen = set(); total = Decimal(0)
    for h in hs:
        if not isinstance(h, dict) or set(h) != {'symbol', 'qty', 'value'}:
            raise ValueError('invalid_holding')
        s = symbol(h['symbol'])
        if s in seen: raise ValueError('duplicate_symbol')
        seen.add(s); amount(h['qty']); value = amount(h['value'], nullable=True)
        if value is not None: total += value
        elif complete: raise ValueError('missing_valuation')
    if complete:
        e = amount(data['equity']); hv = amount(data['holdings_value']); p = amount(data['pnl'], signed=True)
        c = amount(data['contributed'])
        if e != amount(data['cash']) + hv or hv != total or p != e-c:
            raise ValueError('inconsistent_totals')
        ret = amount(data['return_pct'], nullable=True, signed=True)
        if (c == 0 and ret is not None) or (c != 0 and (ret is None or abs(ret - 100*p/c) > Decimal('0.000001'))):
            raise ValueError('inconsistent_return')
    elif any(data[k] is not None for k in ('equity', 'holdings_value', 'pnl', 'return_pct')):
        raise ValueError('incomplete_valuation')
    return data
