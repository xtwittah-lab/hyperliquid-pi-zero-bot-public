"""Lightweight CoinMetrics provider and MVRV cash/lot policy.
Reserve is a SUBSET of core cash, never a new wallet or transfer. Existing cash
is not split retroactively. Never reserve proceeds of sells as fresh flow.
"""
import datetime as dt
import json
import math
import urllib.request
API='https://community-api.coinmetrics.io/v4/timeseries/asset-metrics'
UTC=dt.timezone.utc


def select_mvrv(body, now):
    if now.tzinfo is None:
        raise ValueError('Timezone-aware now required')
    midnight=now.astimezone(UTC).replace(hour=0,minute=0,second=0,microsecond=0)
    cutoff=midnight-dt.timedelta(days=2) # mirrors conservative research availability lag
    points=[]
    for r in body.get('data',[]):
        if r.get('asset')!='btc':
            continue
        try:
            t=dt.datetime.fromisoformat(r['time'].replace('Z','+00:00'))
            v=float(r['CapMVRVCur']);age=(now-t).total_seconds()/3600
        except (ValueError,TypeError,KeyError):
            continue
        if t.tzinfo is not None and t<=cutoff and 0<=age<=72 and math.isfinite(v) and v>0:
            points.append((t,v))
    if not points:
        return None
    t,v=max(points)
    return {'asset':'btc','value':v,'asof':t.isoformat(),'source':'CoinMetrics community API'}


def fetch_mvrv(now=None, opener=urllib.request.urlopen):
    now=now or dt.datetime.now(UTC)
    start=(now-dt.timedelta(days=7)).date().isoformat()
    url=API+'?assets=btc&metrics=CapMVRVCur&frequency=1d&start_time='+start+'&page_size=100'
    try:
        req=urllib.request.Request(url, headers={'User-Agent':'hl-fr-research/1.0'})
        with opener(req, timeout=8) as resp:
            raw=resp.read(1024*1024+1)
        if len(raw)>1024*1024:
            return None
        return select_mvrv(json.loads(raw), now)
    except Exception:
        # No stale cache, proxy, alternative metric or buy-on-error.
        return None


def credit_flow(ledger, amount, flow_id):
    """Only call for a CONFIRMED new positive BTC core allocation.
    Caller owns persistent dedup ledger; no existing balance migration.
    """
    if amount<=0 or not math.isfinite(float(amount)) or not flow_id:
        raise ValueError('Positive confirmed flow and stable ID required')
    seen=ledger.setdefault('flow_ids',[])
    if flow_id in seen:
        return False
    ledger['core_cash']=round(float(ledger.get('core_cash',0))+amount,8)
    ledger['reserve_cash']=round(float(ledger.get('reserve_cash',0))+.25*amount,8)
    seen.append(flow_id)
    return True


def available_core_cash(ledger):
    return max(0.,float(ledger.get('core_cash',0))-float(ledger.get('reserve_cash',0)))


def reserve_budget(ledger, point, threshold=1.0, max_buy=20., min_order=12., now=None):
    now=now or dt.datetime.now(UTC)
    try:
        asof=dt.datetime.fromisoformat(point['asof'].replace('Z','+00:00'))
        age=(now-asof).total_seconds()/3600
        v=float(point['value'])
        if point.get('asset')!='btc' or not 0<=age<=72 or not math.isfinite(v) or not 0<v<threshold:
            return 0.
        budget=min(float(ledger.get('reserve_cash',0)),float(max_buy))
        return budget if math.isfinite(budget) and budget>=min_order else 0.
    except (KeyError,ValueError,TypeError,AttributeError):
        return 0.


def book_fill(ledger, filled_cost, fee_usdc, fill_id):
    total=float(filled_cost)+float(fee_usdc)
    seen=ledger.setdefault('fill_ids',[])
    if fill_id in seen:
        return False
    if not fill_id or not math.isfinite(total) or min(float(filled_cost),float(fee_usdc))<0 or total>float(ledger.get('reserve_cash',0))+1e-8:
        raise ValueError('Fill overspends confirmed reserve')
    ledger['reserve_cash']=round(float(ledger.get('reserve_cash',0))-total,8)
    ledger['core_cash']=round(float(ledger.get('core_cash',0))-total,8)
    seen.append(fill_id)
    return True


def new_ledger():
    return {"version": 1, "reserve_cash": 0., "lots": [], "pending": None,
            "fetch_day": None, "point": None, "credited_cash": 0.}


def credit_new_cash(ledger, amount):
    """Called inside the plan's atomic cash checkpoint, never for sale proceeds."""
    amount = float(amount)
    if not math.isfinite(amount) or amount <= 0:
        raise ValueError("Positive confirmed new core cash required")
    ledger["reserve_cash"] = round(float(ledger.get("reserve_cash", 0.)) + .25*amount, 8)
    ledger["credited_cash"] = round(float(ledger.get("credited_cash", 0.)) + amount, 8)
