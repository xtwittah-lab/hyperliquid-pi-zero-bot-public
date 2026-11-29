import copy
import datetime as dt
import json
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen
from http.server import ThreadingHTTPServer

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from pnl_view import PnlCache, PnlUnavailable, project
import dashboard_server as dashboard

TS = dt.datetime(2026, 11, 7, 13, 45, tzinfo=dt.timezone.utc).timestamp()


def fixture():
    # Internal perp -> vault move cancels in total flows; external +$88.89 does not.
    history = [
        {'date': '2026-10-20', 'values': {'total': 380}, 'flows': {}},
        {'date': '2026-10-31', 'values': {'total': 400}, 'flows': {}},
        {'date': '2026-11-01', 'values': {'total': 498.89},
         'flows': {'total': 88.89, 'bot': -11.11, 'hlp': 100}},
        {'date': '2026-11-07', 'values': {'total': 508.89}, 'flows': {}}]
    state = {'equity': {'ts': TS, 'values': {'bot': 130, 'core': 110,
             'hlp': 150, 'growi': 120, 'total': 510}},
             'flows_live': {'total': 0},
             'ledger': {'net_deposits_all': 488.89},
             'perf': {'total': {'day': {'pnl': 1.11, 'pct': 0.22},
                               'month': {'pnl': 21.11, 'pct': 4.35}}},
             'secret_canary': 'MUST_NOT_LEAK'}
    return state, history


class TestProjection(unittest.TestCase):
    def test_deposit_adjusted_and_total_all_sleeves(self):
        state, hist = fixture()
        out = project(state, hist)
        self.assertEqual(out['total_usd'], 510)
        self.assertEqual(out['deposits_usd'], 488.89)
        self.assertEqual(out['all'], {'usd': 21.11, 'pct': 4.32})
        self.assertEqual(out['week']['usd'], 21.11)  # not 110!
        self.assertEqual(out['day'], {'usd': 1.11, 'pct': .22})
        self.assertEqual(out['month'], {'usd': 21.11, 'pct': 4.35})
        self.assertEqual(out['updated'], '2026-11-07T15:45:00+02:00')
        self.assertNotIn('MUST_NOT_LEAK', json.dumps(out))
        self.assertEqual(set(out), {'day', 'week', 'month', 'all', 'total_usd',
                                    'deposits_usd', 'updated'})

    def test_week_excludes_older_gains_and_chains_existing_dietz(self):
        state, hist = fixture()
        out = project(state, hist)
        expected = ((1+10/(400+88.89/2)) * (1+10/498.89) * (1+1.11/508.89)-1)*100
        self.assertEqual(out['week']['pct'], round(expected, 2))

    def test_does_not_mutate_state_or_history(self):
        state, hist = fixture()
        before = copy.deepcopy((state, hist))
        project(state, hist)
        self.assertEqual((state, hist), before)

    def test_missing_history_is_unknown_not_zero(self):
        state, _ = fixture()
        self.assertEqual(project(state, [])['week'], {'pct': None, 'usd': None})

    def test_inception_less_than_week(self):
        state, hist = fixture()
        self.assertEqual(project(state, hist[-1:])['week']['usd'], 1.11)

    def test_zero_net_deposits(self):
        state, hist = fixture()
        state['ledger']['net_deposits_all'] = 0
        self.assertEqual(project(state, hist)['all'], {'pct': None, 'usd': 510})

    def test_future_deposit_not_hardcoded(self):
        state, hist = fixture()
        state['ledger']['net_deposits_all'] += 50
        state['equity']['values']['total'] += 50
        out = project(state, hist)
        self.assertEqual(out['all']['usd'], 21.11)
        self.assertEqual(out['deposits_usd'], 538.89)


class TestCacheAndHTTP(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.base = Path(self.temp.name)
        self.state, self.hist = fixture()
        self.write()
        self.now = 100
        self.cache = PnlCache(self.base, clock=lambda: self.now)

    def tearDown(self):
        self.temp.cleanup()

    def write(self):
        (self.base/'plan_state.json').write_text(json.dumps(self.state))
        (self.base/'plan_history.json').write_text(json.dumps(self.hist))

    def test_cache_refresh_and_defensive_copy(self):
        out = self.cache.get()
        out['day']['usd'] = 999
        with patch.object(Path, 'read_text', side_effect=AssertionError('cache did IO')):
            self.assertEqual(self.cache.get()['day']['usd'], 1.11)
        self.state['equity']['values']['total'] = 520
        self.write()
        self.now += 6
        self.assertEqual(self.cache.get()['total_usd'], 520)

    def test_invalid_state_fails_closed_no_stale_success(self):
        self.cache.get()
        (self.base/'plan_state.json').write_text('{')
        self.now += 6
        with self.assertRaises(PnlUnavailable):
            self.cache.get()

    def test_missing_state(self):
        (self.base/'plan_state.json').unlink()
        with self.assertRaises(PnlUnavailable):
            self.cache.get()

    def test_missing_history(self):
        (self.base/'plan_history.json').unlink()
        self.assertIsNone(self.cache.get()['week']['usd'])

    def test_malformed_history_fails_closed(self):
        (self.base/'plan_history.json').write_text('[null]')
        with self.assertRaises(PnlUnavailable):
            self.cache.get()

    def test_nonfinite_rejected(self):
        self.state['equity']['values']['total'] = float('nan')
        self.write()
        with self.assertRaises(PnlUnavailable):
            self.cache.get()

    def test_http_read_only_and_no_writes(self):
        before = {p.name: p.read_bytes() for p in self.base.iterdir()}
        token = 'pnl-test-token'
        dashboard.DASHBOARD_TOKEN = token
        authed = {'X-Dashboard-Token': token}
        with patch.object(dashboard, 'PNL_CACHE', self.cache):
            server = ThreadingHTTPServer(('127.0.0.1', 0), dashboard.DashboardRequestHandler)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                url = 'http://127.0.0.1:%d/pnl' % server.server_port
                with self.assertRaises(HTTPError) as missing:
                    urlopen(url, timeout=2)
                self.assertEqual(missing.exception.code, 401)
                with urlopen(Request(url, headers=authed), timeout=2) as response:
                    self.assertEqual(response.status, 200)
                    self.assertIn('application/json', response.headers['Content-Type'])
                    self.assertEqual(json.load(response)['all']['usd'], 21.11)
                with self.assertRaises(HTTPError) as error:
                    urlopen(Request(url, data=b'{}', method='POST'), timeout=2)
                self.assertIn(error.exception.code, (401, 404))
                (self.base/'plan_state.json').write_text('{}')
                self.now += 6
                with self.assertRaises(HTTPError) as error:
                    urlopen(Request(url, headers=authed), timeout=2)
                self.assertEqual(error.exception.code, 503)
                self.write()
            finally:
                dashboard.DASHBOARD_TOKEN = ''
                server.shutdown()
                server.server_close()
                thread.join()
        self.assertEqual(before, {p.name: p.read_bytes() for p in self.base.iterdir()})


if __name__ == '__main__':
    unittest.main()
