import tempfile, unittest
from pathlib import Path
from unittest.mock import Mock, patch
from v3_host import Telemetry, UnsafeMemory, Host

class TelemetryAuditTest(unittest.TestCase):
    def test_write_failure_latches_abort(self):
        with tempfile.TemporaryDirectory() as d:
            abort=Mock(); host=Mock(spec=Host); path=Path(d)/'missing'/'telemetry.jsonl'
            t=Telemetry(host,path,lambda:None,abort); t.phase='inference'
            with patch('v3_host.system_memory',return_value={'free_ram_gib':10}), patch('v3_host.gpu_sample',return_value={'memory.free':500}), patch('v3_host.proc_memory',return_value={}):
                with self.assertRaises(UnsafeMemory): t.sample()
            self.assertTrue(abort.called); self.assertFalse(t.summary()['memory_safe']); self.assertEqual(t.summary()['samples'],0)
    def test_active_gap_is_fatal(self):
        with tempfile.TemporaryDirectory() as d:
            abort=Mock(); t=Telemetry(Mock(spec=Host),Path(d)/'telemetry.jsonl',lambda:None,abort); t.phase='inference'
            with patch('v3_host.system_memory',return_value={'free_ram_gib':10}), patch('v3_host.gpu_sample',return_value={'memory.free':500}), patch('v3_host.proc_memory',return_value={}), patch('v3_host.time.monotonic',side_effect=[1,100]):
                t.sample(); t.sample()
            self.assertTrue(abort.called); self.assertFalse(t.summary()['memory_safe'])
