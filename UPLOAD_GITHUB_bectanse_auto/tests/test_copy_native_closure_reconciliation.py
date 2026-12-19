import copy, unittest
from types import SimpleNamespace
from copy_trading import demo_engine as engine, demo_mt5 as native
from copy_trading.demo_policy import SafetyError
class Ledger:
 def __init__(self,pending=False):self.value={'source1':{'state':'OPEN','position_id':'123','pending':pending}};self.writes=[]
 def get(self,key,*args):return None
 def links(self,owner):return copy.deepcopy(self.value)
 def save_link(self,owner,identity,link):self.value[identity]=copy.deepcopy(link);self.writes.append((owner,identity,copy.deepcopy(link)))
class Broker:
 def __init__(self,closed=True,present=False,error=False):self.closed,self.present,self.error=closed,present,error;self.history_calls=0;self.orders=0;self.writable=False
 def guard(self):return None
 def positions(self):return {'123':{'id':'123'}}if self.present else{}
 def position_closed(self,pid,expected=None):
  self.history_calls+=1
  if self.error:raise SafetyError('HISTORY_UNAVAILABLE')
  self.last_position_closure_proof={"position_id":pid,"test":True}
  return self.closed
 def send(self,*a,**k):self.orders+=1;raise AssertionError('ORDER_FORBIDDEN')
class ClosureTest(unittest.TestCase):
 def run_engine(self,broker,pending=False):
  e=object.__new__(engine.DemoEngine);e.broker=broker;e.ledger=Ledger(pending);e.owner='owner';e.source='source';e.clock=lambda:1000;e.limits={'snapshot_max_age':5};e.suspend=lambda reason:None;e._report=lambda errors:{'errors':errors};e._settle=lambda identity,link:False
  r=e.cycle({'enabled':False,'management_enabled':False,'valid_until':0});self.assertEqual(broker.orders,0);return e,r
 def test_native_closed_settles_with_expired_authority_and_offline_master(self):
  e,r=self.run_engine(Broker());self.assertEqual(e.ledger.value['source1']['state'],'CLOSED_LOCAL');self.assertEqual(len(e.ledger.writes),1);self.assertIn('SOURCE_STALE',r['errors'])
 def test_missing_history_never_marks_closed(self):
  e,r=self.run_engine(Broker(closed=False));self.assertEqual(e.ledger.value['source1']['state'],'OPEN');self.assertFalse(e.ledger.writes)
 def test_live_position_never_queries_closure(self):
  b=Broker(present=True);e,r=self.run_engine(b);self.assertEqual(b.history_calls,0);self.assertFalse(e.ledger.writes)
 def test_uncertain_intent_not_overwritten(self):
  b=Broker();e,r=self.run_engine(b,pending=True);self.assertEqual(b.history_calls,0);self.assertIn('EXECUTION_UNCERTAIN',r['errors']);self.assertFalse(e.ledger.writes)
 def test_history_error_is_fail_closed(self):
  e,r=self.run_engine(Broker(error=True));self.assertIn('HISTORY_UNAVAILABLE',r['errors']);self.assertFalse(e.ledger.writes)
 def test_already_closed_is_idempotent(self):
  b=Broker();e,r=self.run_engine(b);e.cycle({'enabled':False,'management_enabled':False});self.assertEqual(len(e.ledger.writes),1);self.assertEqual(b.history_calls,1)
class NativeProofTest(unittest.TestCase):
 def rows(self):
  return [SimpleNamespace(ticket=1,order=11,position_id=123,symbol='XAUUSD',type=0,entry=0,volume=.02,magic=456,time_msc=100),SimpleNamespace(ticket=2,order=12,position_id=123,symbol='XAUUSD',type=1,entry=1,volume=.02,magic=0,time_msc=200)]
 def broker(self,rows,present=False):
  b=object.__new__(native.DemoMT5);b.mt5=SimpleNamespace(history_deals_get=lambda **kwargs:rows);b.guard=lambda:None;b.positions=lambda:{'123':{}}if present else {};b.clock=lambda:1000;return b
 def expected(self):return {'position_id':'123','symbol':'XAUUSD','side':'BUY','magic':456,'initial_volume':'.02'}
 def test_manual_exit_magic_zero_is_valid_native_proof(self):
  b=self.broker(self.rows());self.assertTrue(b.position_closed('123',expected=self.expected()));self.assertEqual(b.last_position_closure_proof['deals'][1]['magic'],0);self.assertEqual(b.last_position_closure_proof['outgoing_volume'],'0.02')
 def test_partial_exit_is_not_closed(self):
  rows=self.rows();rows[1].volume=.01;b=self.broker(rows);self.assertFalse(b.position_closed('123',expected=self.expected()));self.assertIsNone(b.last_position_closure_proof)
 def test_missing_history_and_empty_history(self):
  with self.assertRaises(SafetyError):self.broker(None).position_closed('123',expected=self.expected())
  self.assertFalse(self.broker([]).position_closed('123',expected=self.expected()))
 def test_still_open_after_balanced_history_is_not_closed(self):self.assertFalse(self.broker(self.rows(),True).position_closed('123',expected=self.expected()))
 def test_wrong_open_magic_symbol_direction_or_position_is_rejected(self):
  for field,value in [('magic',999),('symbol','EURUSD'),('type',1),('position_id',999)]:
   with self.subTest(field=field):
    rows=self.rows();setattr(rows[0],field,value)
    with self.assertRaises(SafetyError):self.broker(rows).position_closed('123',expected=self.expected())
 def test_wrong_exit_direction_or_position_or_symbol_is_rejected(self):
  for field,value in [('symbol','EURUSD'),('type',0),('position_id',999)]:
   with self.subTest(field=field):
    rows=self.rows();setattr(rows[1],field,value)
    with self.assertRaises(SafetyError):self.broker(rows).position_closed('123',expected=self.expected())
 def test_duplicate_ticket_and_reversal_are_rejected(self):
  rows=self.rows();rows[1].ticket=1
  with self.assertRaises(SafetyError):self.broker(rows).position_closed('123',expected=self.expected())
  rows=self.rows();rows[1].entry=2
  with self.assertRaises(SafetyError):self.broker(rows).position_closed('123',expected=self.expected())
 def test_wrong_initial_volume_is_rejected(self):
  expected=self.expected();expected['initial_volume']='.03'
  with self.assertRaises(SafetyError):self.broker(self.rows()).position_closed('123',expected=expected)
 def test_identity_change_during_history_is_rejected(self):
  b=self.broker(self.rows());calls=[]
  def guard():
   calls.append(1)
   if len(calls)>1:raise SafetyError('ACCOUNT_IDENTITY_CHANGED')
  b.guard=guard
  with self.assertRaises(SafetyError):b.position_closed('123',expected=self.expected())
  self.assertIsNone(b.last_position_closure_proof)
if __name__=='__main__':unittest.main()

