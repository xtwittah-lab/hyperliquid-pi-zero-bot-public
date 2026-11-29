import copy
import datetime as dt
from decimal import Decimal
from pathlib import Path
import sys
import threading
import time
import unittest
from unittest.mock import patch
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
import stocks_status as ss
import tft_hud as hud
from stocks_status_schema import validate
NOW=1794052800.0

def payload():
    stamp=dt.datetime.fromtimestamp(NOW,dt.timezone.utc).isoformat()
    return {'version':1,'mode':'paper','currency':'USD','equity':'200.00','cash':'20.00',
     'holdings_value':'180.00','contributed':'150','pnl':'50.00',
     'return_pct':str(Decimal(100)*Decimal('50')/150),'valuation_complete':True,
     'last_run_at':stamp,'snapshot_at':stamp,'stale_or_proxy':[],
     'holdings':[{'symbol':'TSLAx','qty':'0.5','value':'100.00'},{'symbol':'NVDAx','qty':'0.4','value':'80'}]}

class PollTests(unittest.TestCase):
    def test_endpoint_is_fixed_lan_and_never_redirected(self):
        for u in ('https://example.com','http://192.168.1.11:8766/status/v1',ss.DEFAULT_URL+'?secret=x','http://user:pass@192.168.1.10:8766/status/v1'):
            with self.assertRaises(ValueError):ss.fetch(u,NOW)
        with self.assertRaises(ValueError):ss.NoRedirect().redirect_request(None,None,None,None,None,None)
    def test_fetch_bounded_content_and_validation(self):
        import json,email.message
        class Response:
            status=200
            headers=email.message.Message();headers['Content-Type']='application/json'
            def __enter__(self):return self
            def __exit__(self,*a):pass
            def read(self,n):return self.raw[:n]
        r=Response();r.raw=json.dumps(payload()).encode()
        with patch.object(ss.urllib.request,'build_opener') as build:
            build.return_value.open.return_value=r
            self.assertEqual(ss.fetch(now=NOW)['mode'],'paper')
            self.assertEqual(build.return_value.open.call_args.kwargs['timeout'],1)
            for raw in (b'bad', b'x'*32769, json.dumps(dict(payload(),mode='live')).encode()):
                r.raw=raw
                with self.assertRaises(ValueError):ss.fetch(now=NOW)
    def test_thread_nonblocking_single_flight_and_recovery(self):
        gate=threading.Event();entered=threading.Event();now=[NOW]
        def slow(): entered.set();gate.wait(2);return payload()
        p=ss.StocksPoller(slow,lambda:now[0]);start=time.monotonic()
        self.assertTrue(p.tick());self.assertLess(time.monotonic()-start,.2)
        self.assertTrue(entered.wait(1));self.assertFalse(p.tick(NOW+16));self.assertFalse(p.view()['online'])
        gate.set();p.thread.join(2);self.assertTrue(p.view()['online'])
        p.fetch_fn=lambda:(_ for _ in ()).throw(TimeoutError())
        now[0]=NOW+16;self.assertTrue(p.tick());p.thread.join(2)
        self.assertFalse(p.view()['online']);self.assertIsNotNone(p.view()['data'])
        p.fetch_fn=payload;now[0]=NOW+32;p.tick();p.thread.join(2);self.assertTrue(p.view()['online'])
        self.assertFalse(p.view(NOW+80)['online'])
    def test_stale_and_cache_age(self):
        p=ss.StocksPoller(payload,lambda:NOW);p._job()
        self.assertTrue(p.view(NOW+1801)['stale']);self.assertEqual(p.view(NOW+120)['age_minutes'],2)
    def test_clock_correction_fail_closed(self):
        p=ss.StocksPoller(payload,lambda:NOW);p._job()
        v=p.view(NOW-3600)
        self.assertFalse(v['online']);self.assertTrue(v['stale'])
    def test_frame_changes_when_result_changes(self):
        ui={'tab':'stocks','stocks':{'online':False}}
        a=hud.frame_key('perf',ui,(0,)*7,0,None,NOW,0)
        ui['stocks']['online']=True
        self.assertNotEqual(a,hud.frame_key('perf',ui,(0,)*7,0,None,NOW,0))
    def test_buttons_cycle_and_no_action(self):
        app=hud.App(now_fn=lambda:NOW)
        for tab in ('money','perf','bot','stocks','money'):
            app.key(1);self.assertEqual(app.ui['tab'],tab)
        app.key(2);self.assertEqual(app.screen,'wx')
        app.key(3);self.assertEqual(app.screen,'instr')
        app.key_hold(1);self.assertEqual(app.screen,'home')
    def test_existing_renderer_online_offline_and_no_trade_actions(self):
        for view in ({'online':True,'data':payload(),'sample':True}, {'online':False,'data':payload(),'sample':True,'age_minutes':4},{}):
            canvas,regs=hud.render('perf',{}, {'tab':'stocks','stocks':view})
            self.assertEqual((canvas.w,canvas.h),(320,240))
            self.assertTrue(any(r[4]==('tab','stocks') for r in regs))
            self.assertFalse(any(r[4][0]=='act' for r in regs))

if __name__=='__main__':unittest.main()
