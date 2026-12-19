"""Health I/O failures must not become authority changes or session exits."""
import tempfile, unittest
from pathlib import Path
from unittest.mock import patch
from copy_trading.real_execution_host import ExecutionHost
class HealthPublicationTests(unittest.TestCase):
 def host(self,callback):
  tmp=tempfile.TemporaryDirectory();self.addCleanup(tmp.cleanup)
  return ExecutionHost(None,None,root=tmp.name,template=None,state_root=tmp.name,
    build_executor=lambda:None,stop=lambda:False,health=callback,clock=lambda:1000)
 def test_transient_io_failure_keeps_session_then_publishes_truth(self):
  published=[]
  def health(value):
   if not published:published.append(None);raise PermissionError('secret path')
   published.append(value)
  h=self.host(health)
  with self.assertLogs('copy_trading.real_execution_host',level='WARNING') as logs:
   self.assertFalse(h.emit('RUNNING',execution_enabled=True))
  self.assertNotIn('secret',str(logs.output))
  self.assertTrue(h.emit('UNAUTHORIZED',execution_enabled=False))
  self.assertFalse(published[-1]['execution_enabled'])
  self.assertEqual(published[-1]['health_write_failures_since_success'],1)
  self.assertEqual(h._health_write_consecutive,0)
 def test_persistent_failure_never_refreshes_watchdog_file(self):
  with tempfile.TemporaryDirectory() as directory:
   target=Path(directory)/'health.json';target.write_text('{"at":1}');before=target.stat().st_mtime_ns
   def fail(value):raise PermissionError('locked')
   h=self.host(fail)
   with patch('copy_trading.real_execution_host.time.monotonic',return_value=1),patch('copy_trading.real_execution_host.logging.getLogger') as logger:
    for _ in range(30):self.assertFalse(h.emit('RUNNING',execution_enabled=True))
   self.assertEqual(logger.return_value.warning.call_count,1)
   self.assertEqual(h._health_write_consecutive,30)
   self.assertEqual(target.stat().st_mtime_ns,before);self.assertEqual(target.read_text(),'{"at":1}')
 def test_warning_rate_limit_and_no_exception_text(self):
  def fail(value):raise OSError('private password')
  h=self.host(fail)
  with patch('copy_trading.real_execution_host.time.monotonic',side_effect=[0,59,60]),patch('copy_trading.real_execution_host.logging.getLogger') as logger:
   for _ in range(3):h.emit('RUNNING')
  self.assertEqual(logger.return_value.warning.call_count,2)
  self.assertNotIn('private',str(logger.mock_calls))
 def test_non_io_error_propagates(self):
  def fail(value):raise ValueError('invalid health schema')
  h=self.host(fail)
  with self.assertRaises(ValueError):h.emit('RUNNING')
  self.assertEqual(h._health_write_failures,0)
 def test_safety_error_is_not_suppressed(self):
  from copy_trading.demo_policy import SafetyError
  def fail(value):raise SafetyError('AUTHORITY_DENIED')
  with self.assertRaises(SafetyError):self.host(fail).emit('RUNNING')
 def test_logging_error_does_not_kill_session(self):
  def fail(value):raise PermissionError('locked')
  with patch('copy_trading.real_execution_host.logging.getLogger',side_effect=RuntimeError('logging unavailable')):
   self.assertFalse(self.host(fail).emit('RUNNING'))
