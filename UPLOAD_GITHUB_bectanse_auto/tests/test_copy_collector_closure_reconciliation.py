import sys,importlib.util,tempfile,unittest,json
from pathlib import Path
from types import SimpleNamespace as S
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
import copy_trading.runtime_collection as runtime
from copy_trading.real_mt5 import RealMT5
from copy_trading.demo_store import Ledger
class Tests(unittest.TestCase):
 def setUp(self):
  self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup);self.ledger=Ledger(Path(self.tmp.name)/'ledger.db');self.addCleanup(self.ledger.close)
  self.link={'state':'OPEN','position_id':'123','symbol':'XAUUSD.s','magic':456,'side':'BUY','initial_volume':'.02','pending':None}
  self.ledger.save_link('owner','source',self.link)
  self.rows=[S(ticket=1,order=11,position_id=123,symbol='XAUUSD.s',magic=456,type=0,entry=0,volume=.02,time_msc=100),S(ticket=2,order=12,position_id=123,symbol='XAUUSD.s',magic=0,type=1,entry=1,volume=.02,time_msc=200)]
  self.broker=object.__new__(RealMT5);self.broker.guard=lambda:S(margin_mode=2);self.broker.positions=lambda:{};self.broker.native_orders=lambda:{};self.broker.clock=lambda:1000
  self.broker.mt5=S(history_deals_get=lambda **kw:self.rows,positions_get=lambda:[]);self.broker.external_position_inventory=None
 def test_real_collector_reconciles_before_engine_or_authority_exists(self):
  result=runtime.reconcile(self.broker,self.ledger,'owner',lambda:1000)
  self.assertTrue(result['reconciled'],result);self.assertEqual(self.ledger.links('owner')['source']['state'],'CLOSED_LOCAL')
  self.assertEqual(self.ledger.links('owner')['source']['closure_evidence']['deals'][1]['magic'],0)
 def test_partial_history_stays_open(self):
  self.rows[1].volume=.01;result=runtime.reconcile(self.broker,self.ledger,'owner',lambda:1000)
  self.assertFalse(result['reconciled']);self.assertEqual(result['closure_checks'][0]['deal_count'],2);self.assertEqual(self.ledger.links('owner')['source']['state'],'OPEN')
 def test_wrong_identity_stays_open(self):
  self.rows[0].magic=2;result=runtime.reconcile(self.broker,self.ledger,'owner',lambda:1000)
  self.assertIn('CLOSURE_HISTORY_IDENTITY_MISMATCH',result['issues']);self.assertEqual(self.ledger.links('owner')['source']['state'],'OPEN')
 def test_pending_intent_prevents_history_lookup(self):
  self.ledger.db.execute('INSERT INTO intents VALUES (?,?,?,?,?)',('intent','owner','source',json.dumps({'state':'SENDING'}),1));self.ledger.db.commit()
  self.broker.mt5.history_deals_get=lambda **kw:(_ for _ in ()).throw(AssertionError('history forbidden'))
  result=runtime.reconcile(self.broker,self.ledger,'owner',lambda:1000);self.assertIn('EXECUTION_UNCERTAIN',result['issues'])
 def test_concurrent_link_change_not_overwritten(self):
  def history(**kw):
   self.ledger.save_link('owner','source',{**self.link,'pending':'new-intent'});return self.rows
  self.broker.mt5.history_deals_get=history
  result=runtime.reconcile(self.broker,self.ledger,'owner',lambda:1000);self.assertIn('RECONCILIATION_LINK_CHANGED',result['issues']);self.assertEqual(self.ledger.links('owner')['source']['pending'],'new-intent')
 def test_repeat_does_not_query_closed_link(self):
  runtime.reconcile(self.broker,self.ledger,'owner',lambda:1000)
  self.broker.mt5.history_deals_get=lambda **kw:(_ for _ in ()).throw(AssertionError('closed history'))
  self.assertTrue(runtime.reconcile(self.broker,self.ledger,'owner',lambda:1000)['reconciled'])
if __name__=='__main__':unittest.main()
