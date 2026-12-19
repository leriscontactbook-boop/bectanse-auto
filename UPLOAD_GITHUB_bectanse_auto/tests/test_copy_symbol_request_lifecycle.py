"""Request files must release EFS handles before atomic replacement."""
import tempfile, unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from copy_trading import instrument_collection as c
from copy_trading.native_shared_read import SharedNativeFile
class SymbolRequestTests(unittest.TestCase):
 def setUp(self):
  self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup);root=Path(self.tmp.name)
  self.directory=root/'MQL5/Files';self.directory.mkdir(parents=True);self.request=self.directory/'BectanseNativeSymbols.txt'
  a=SimpleNamespace(login=1,server='demo',company='broker',trade_mode=0)
  t=SimpleNamespace(path=str(root),data_path=str(root),build=6410)
  self.broker=SimpleNamespace(mt5=SimpleNamespace(account_info=lambda:a,terminal_info=lambda:t,symbols_get=lambda:[]),guard=lambda:None)
 def collect(self):return c.collect(self.broker,['XAUUSD','BTCUSD'],reconciliation={},clock=lambda:1000)
 def test_handle_closed_before_replace_and_crlf(self):
  self.request.write_bytes(b'OLD\r\n');readers=[];original=c.os.replace
  def reader(path):
   value=SharedNativeFile(path);readers.append(value);return value
  def replace(source,destination):
   self.assertTrue(readers);self.assertTrue(all(v.file is None for v in readers));return original(source,destination)
  with patch.object(c,'SharedNativeFile',reader),patch.object(c.os,'replace',replace):self.collect()
  self.assertEqual(self.request.read_bytes(),b'BTCUSD\r\nXAUUSD\r\n');self.assertEqual(list(self.directory.glob('symbols-*.tmp')),[])
 def test_unchanged_request_not_replaced(self):
  self.request.write_bytes(b'BTCUSD\r\nXAUUSD\r\n')
  with patch.object(c.os,'replace') as replace:self.collect()
  replace.assert_not_called()
 def test_transient_denial_retries(self):
  original=c.os.replace;calls=[]
  def replace(source,destination):
   calls.append(1)
   if len(calls)<3:raise PermissionError('temporary conflict')
   return original(source,destination)
  with patch.object(c.os,'replace',replace),patch.object(c.time,'sleep') as sleep:self.collect()
  self.assertEqual(len(calls),3);self.assertEqual(sleep.call_count,2)
  self.assertEqual(self.request.read_bytes(),b'BTCUSD\r\nXAUUSD\r\n')
 def test_permanent_denial_bounded_preserves_old_request(self):
  self.request.write_bytes(b'OLD\r\n')
  with patch.object(c.os,'replace',side_effect=PermissionError('denied')) as replace,patch.object(c.time,'sleep') as sleep:
   with self.assertRaises(PermissionError):self.collect()
  self.assertEqual(replace.call_count,5);self.assertEqual(sleep.call_count,4)
  self.assertEqual(self.request.read_bytes(),b'OLD\r\n');self.assertEqual(list(self.directory.glob('symbols-*.tmp')),[])
