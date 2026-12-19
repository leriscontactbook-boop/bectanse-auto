import ast,csv,ntpath,time,tempfile,unittest
from pathlib import Path
from types import SimpleNamespace
from copy_trading.native_shared_read import read_rows,close_all
from unittest.mock import patch
from copy_trading.demo_policy import SafetyError
from copy_trading.instrument_collection import NativeSessions
class FrameTests(unittest.TestCase):
 def setUp(self):
  self.addCleanup(close_all);self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup);self.root=Path(self.tmp.name);self.path=self.root/'MQL5/Files/BectanseNativeSessions.csv';self.path.parent.mkdir(parents=True)
  self.now=1000.;self.a=SimpleNamespace(login=700234264,server='PUPrime-Demo',trade_mode=0);self.t=SimpleNamespace(connected=True,data_path=str(self.root),path=str(self.root),build=6410)
  self.module=SimpleNamespace(account_info=lambda:self.a,terminal_info=lambda:self.t);self.write()
 def write(self,generation='1',complete=True):
  rows=[['IDENTITY','700234264','PUPrime-Demo','0','6410',str(self.root),str(self.now),'0','10',generation]]
  rows += [['DAY',s,str(d),'0:86400'] for s in ['BTCUSD','XAUUSD.s'] for d in range(7)]
  if complete:rows.append(['END',generation])
  with self.path.open('w',newline='') as f:csv.writer(f).writerows(rows)
 def reader(self,cache=True):return NativeSessions(self.module,lambda:self.now,cache_frame=cache)
 def test_one_read_per_collection(self):
  original=read_rows;calls=[]
  def counted(p):calls.append(p);return original(p)
  with patch('copy_trading.instrument_collection.read_rows',counted):
   r=self.reader();a=r('BTCUSD');b=r('XAUUSD.s');self.assertEqual(a,b)
  self.assertEqual(len(calls),1)
 def test_stale_cached_generation_denied(self):
  r=self.reader();r('BTCUSD');self.now+=3.001
  with self.assertRaises(SafetyError):r('XAUUSD.s')
 def test_changed_identity_denied(self):
  r=self.reader();r('BTCUSD');self.a.login=7
  with self.assertRaises(SafetyError):r('BTCUSD')
 def test_partial_generation_denied(self):
  self.write(complete=False)
  with self.assertRaises(SafetyError):self.reader()('BTCUSD')
 def test_new_collection_reads_new_generation(self):
  a=self.reader()('BTCUSD');self.now+=1;self.write('2');b=self.reader()('BTCUSD');self.assertEqual(b['observed_at']-a['observed_at'],1)
 def test_default_reader_still_reads_each_call(self):
  r=self.reader(False);a=r('BTCUSD');self.now+=1;self.write('2');b=r('BTCUSD');self.assertEqual(b['observed_at']-a['observed_at'],1)
 def test_disconnection_denies_cached_frame(self):
  r=self.reader();r('BTCUSD');self.t.connected=False
  with self.assertRaises(SafetyError):r('BTCUSD')
if __name__=='__main__':unittest.main()
