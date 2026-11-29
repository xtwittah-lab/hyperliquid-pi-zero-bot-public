"""Non-blocking bounded LAN-only PAPER status poller, no file/ledger writes."""
import copy
import json
import os
import threading
import time
import urllib.request
from ipaddress import ip_address
from urllib.parse import urlsplit
from stocks_status_schema import validate, MAX_BYTES, timestamp

# Loopback unless STOCKS_STATUS_HOST is set to one private IPv4 you choose.
DEFAULT_HOST = (os.environ.get("STOCKS_STATUS_HOST") or "127.0.0.1").strip()
DEFAULT_URL = "http://%s:8766/status/v1" % DEFAULT_HOST
POLL_SECONDS = 15
TIMEOUT = 1

class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        raise ValueError('redirect_rejected')

def _allowed_host():
    return (os.environ.get("STOCKS_STATUS_HOST") or DEFAULT_HOST).strip()

def fetch(url=None, now=None):
    if url is None:
        url = "http://%s:8766/status/v1" % _allowed_host()
    p = urlsplit(url)
    host = _allowed_host()
    if p.scheme != 'http' or p.hostname != host or p.port != 8766 or p.path != '/status/v1' or p.query or p.fragment or p.username or p.password:
        raise ValueError('invalid_lan_endpoint')
    try:
        ip = ip_address(p.hostname)
        if not (ip.is_private or ip.is_loopback):
            raise ValueError('invalid_lan_endpoint')
    except ValueError:
        raise ValueError('invalid_lan_endpoint')
    # No system HTTP proxy: local status must never leave the LAN.
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())
    with opener.open(urllib.request.Request(url, headers={'Accept': 'application/json'}), timeout=TIMEOUT) as r:
        if r.status != 200 or r.headers.get_content_type() != 'application/json':
            raise ValueError('invalid_response')
        length = r.headers.get('Content-Length')
        if length is not None and (not length.isdigit() or int(length) > MAX_BYTES):
            raise ValueError('oversized_response')
        raw = r.read(MAX_BYTES+1)
        if len(raw) > MAX_BYTES: raise ValueError('oversized_response')
    return validate(json.loads(raw), time.time() if now is None else now)

class StocksPoller:
    def __init__(self, fetch_fn=fetch, clock=time.time):
        self.fetch_fn = fetch_fn; self.clock = clock; self.lock = threading.Lock()
        self.thread = None; self.next_poll = 0; self.data = None; self.ok = False; self.received = None
    def tick(self, now=None):
        now = self.clock() if now is None else now
        with self.lock:
            if now < self.next_poll-POLL_SECONDS: self.next_poll = now  # wall clock correction
            if now < self.next_poll or (self.thread is not None and self.thread.is_alive()): return False
            self.next_poll = now+POLL_SECONDS
            self.thread = threading.Thread(target=self._job, name='tft-stocks', daemon=True)
            self.thread.start()
            return True
    def _job(self):
        try:
            data = self.fetch_fn()
            validate(data, self.clock())
            with self.lock:
                self.data = copy.deepcopy(data); self.received = self.clock(); self.ok = True
        except Exception:
            with self.lock: self.ok = False
    def view(self, now=None):
        now = self.clock() if now is None else now
        with self.lock:
            data = copy.deepcopy(self.data); received = self.received; ok = self.ok
        age = max(0, now-received) if received is not None else None
        online = bool(ok and age is not None and age <= 45)
        try:
            stale = bool(data and now-timestamp(data['snapshot_at'], now) > 1800)
        except ValueError:
            online, stale = False, True  # never crash HUD on a clock correction
        return {'data': data, 'online': online, 'age_minutes': int(age//60) if age is not None else None,
                'stale': stale}
