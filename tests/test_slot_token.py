import unittest
import os
import tempfile
import inspect
from gpu_monitor import FleetMonitor

class TestFleetMonitorSlotToken(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.NamedTemporaryFile(mode='w', delete=False, suffix='.json')
        self.tmp.write('[{"name": "test-host", "url": "http://127.0.0.1:11434"}]')
        self.tmp.close()
        self.monitor = FleetMonitor(hosts_file=self.tmp.name)

    def tearDown(self):
        try:
            os.unlink(self.tmp.name)
        except Exception:
            pass

    def test_begin_request_returns_token(self):
        url = "http://127.0.0.1:11434"
        token = self.monitor.begin_request(url)
        self.assertIsInstance(token, float)
        # Check inflight count
        counts = self.monitor.inflight_counts()
        self.assertEqual(counts.get(url, 0), 1)

        # Release with token
        self.monitor.end_request(url, token)
        counts_after = self.monitor.inflight_counts()
        self.assertEqual(counts_after.get(url, 0), 0)

    def test_end_request_signature(self):
        sig = inspect.signature(FleetMonitor.end_request)
        self.assertIn('token', sig.parameters)

if __name__ == '__main__':
    unittest.main()
