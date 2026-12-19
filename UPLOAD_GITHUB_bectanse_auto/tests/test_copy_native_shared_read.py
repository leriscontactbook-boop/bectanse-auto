import tempfile,unittest,os
from pathlib import Path
from copy_trading.native_shared_read import SharedNativeFile,read_rows,close_all
class Tests(unittest.TestCase):
 def setUp(self):
  self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup);self.p=Path(self.tmp.name)/'native.csv';self.p.write_bytes(b'one');self.r=SharedNativeFile(self.p);self.addCleanup(self.r.close)
 def test_live_bytes_same_handle(self):
  self.assertEqual(self.r.read(),b'one');fd=self.r.file.fileno();self.p.write_bytes(b'two');self.assertEqual(self.r.read(),b'two');self.assertEqual(self.r.file.fileno(),fd)
 def test_replaced_file_rebinds(self):
  self.r.read();other=self.p.with_suffix('.new');other.write_bytes(b'new');os.replace(other,self.p);self.assertEqual(self.r.read(),b'new')
 def test_deleted_file_never_returns_old_bytes(self):
  self.r.read();self.p.unlink()
  with self.assertRaises(FileNotFoundError):self.r.read()
  self.assertIsNone(self.r.file)
 def test_oversize_rejected(self):
  self.p.write_bytes(b'x'*2_000_001)
  with self.assertRaises(ValueError):self.r.read()
  self.assertIsNone(self.r.file)
 def test_empty_rewrite_is_not_old_content(self):
  self.r.read();self.p.write_bytes(b'');self.assertEqual(self.r.read(),b'')
 def test_reader_does_not_create_missing_file(self):
  self.p.unlink()
  with self.assertRaises(FileNotFoundError):self.r.read()
  self.assertFalse(self.p.exists())
 def test_rows_are_read_again(self):
  self.addCleanup(close_all);self.p.write_bytes(b'END,1\r\n');self.assertEqual(read_rows(self.p),[['END','1']]);self.p.write_bytes(b'END,2\r\n');self.assertEqual(read_rows(self.p),[['END','2']])
class PoolTests(unittest.TestCase):
 def test_ninth_terminal_evicts_handle_without_blocking_reader(self):
  from copy_trading import native_shared_read as native
  native.close_all();self.addCleanup(native.close_all)
  with tempfile.TemporaryDirectory() as directory:
   first=None
   for number in range(9):
    path=Path(directory)/str(number);path.write_bytes(str(number).encode())
    self.assertEqual(native.read_current_bytes(path),str(number).encode())
    if number==0:first=next(iter(native._handles.values()))
   self.assertEqual(len(native._handles),8);self.assertIsNone(first.file)
   self.assertEqual(native.read_current_bytes(Path(directory)/'0'),b'0')
if __name__=='__main__':unittest.main()
