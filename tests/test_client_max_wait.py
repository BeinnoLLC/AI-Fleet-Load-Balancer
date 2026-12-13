import os
import unittest
from unittest import mock
import sys

# Add workspace to path
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import ollama_front


class MockRequest:
    def __init__(self, headers=None):
        self.headers = headers or {}
        self.client = None


class TestClientMaxWait(unittest.TestCase):
    def setUp(self):
        self.env_patcher = mock.patch.dict(os.environ, {}, clear=False)
        self.env_patcher.start()
        os.environ["JEV_QUEUE_MAX_WAIT"] = "20"

    def tearDown(self):
        self.env_patcher.stop()

    def test_absent_header(self):
        # Header absent => falls back to JEV_QUEUE_MAX_WAIT (20.0)
        req = MockRequest({})
        self.assertEqual(ollama_front._proxy_queue_wait(req), 20.0)

        # None request => falls back to JEV_QUEUE_MAX_WAIT (20.0)
        self.assertEqual(ollama_front._proxy_queue_wait(None), 20.0)

    def test_header_less_than_server_max(self):
        # Header = 5, Server Max = 20 => effective wait = min(5, 20) = 5.0
        req = MockRequest({"X-Client-Max-Wait": "5"})
        self.assertEqual(ollama_front._proxy_queue_wait(req), 5.0)

    def test_header_greater_than_server_max(self):
        # Header = 50, Server Max = 20 => effective wait = min(50, 20) = 20.0 (clamped by server max)
        req = MockRequest({"X-Client-Max-Wait": "50"})
        self.assertEqual(ollama_front._proxy_queue_wait(req), 20.0)

    def test_header_zero(self):
        # Header = 0 => effective wait = 0.0 (shed immediately)
        req = MockRequest({"X-Client-Max-Wait": "0"})
        self.assertEqual(ollama_front._proxy_queue_wait(req), 0.0)

    def test_invalid_header_fallback(self):
        # Invalid header value => falls back to server max
        req = MockRequest({"X-Client-Max-Wait": "not-a-number"})
        self.assertEqual(ollama_front._proxy_queue_wait(req), 20.0)


if __name__ == "__main__":
    unittest.main()
