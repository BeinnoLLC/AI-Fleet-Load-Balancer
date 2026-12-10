import os
import unittest
from unittest import mock

import ollama_front


class TestRetryAfterConfig(unittest.TestCase):
    def setUp(self):
        self.env_patcher = mock.patch.dict(os.environ, {}, clear=False)
        self.env_patcher.start()
        for k in ["JEV_QUEUE_MAX_WAIT", "JEV_BUSY_RETRY_AFTER", "JEV_LEASE_RETRY_AFTER"]:
            os.environ.pop(k, None)

    def tearDown(self):
        self.env_patcher.stop()

    def test_unset_envs_defaults(self):
        # Unset envs -> busy default 20 (queue wait default 20), lease default 60
        self.assertEqual(ollama_front._proxy_busy_retry_after(), 20)
        self.assertEqual(ollama_front._proxy_lease_retry_after(), 60)

    def test_queue_max_wait_custom(self):
        # JEV_QUEUE_MAX_WAIT=45 -> busy retry after 45
        os.environ["JEV_QUEUE_MAX_WAIT"] = "45"
        self.assertEqual(ollama_front._proxy_queue_wait(), 45.0)
        self.assertEqual(ollama_front._proxy_busy_retry_after(), 45)

    def test_busy_retry_after_override(self):
        # JEV_BUSY_RETRY_AFTER=7 overrides queue wait (e.g. queue wait 45)
        os.environ["JEV_QUEUE_MAX_WAIT"] = "45"
        os.environ["JEV_BUSY_RETRY_AFTER"] = "7"
        self.assertEqual(ollama_front._proxy_busy_retry_after(), 7)

    def test_lease_retry_after_custom(self):
        # JEV_LEASE_RETRY_AFTER=90
        os.environ["JEV_LEASE_RETRY_AFTER"] = "90"
        self.assertEqual(ollama_front._proxy_lease_retry_after(), 90)

    def test_garbage_values_fallback(self):
        # Garbage values -> fallback to 20 / 60
        os.environ["JEV_QUEUE_MAX_WAIT"] = "not-a-number"
        os.environ["JEV_BUSY_RETRY_AFTER"] = "garbage"
        os.environ["JEV_LEASE_RETRY_AFTER"] = "invalid"
        self.assertEqual(ollama_front._proxy_busy_retry_after(), 20)
        self.assertEqual(ollama_front._proxy_lease_retry_after(), 60)

    def test_zero_or_negative_clamping(self):
        # 0 or negative -> clamped to 1
        os.environ["JEV_QUEUE_MAX_WAIT"] = "0"
        self.assertEqual(ollama_front._proxy_busy_retry_after(), 1)

        os.environ["JEV_BUSY_RETRY_AFTER"] = "-5"
        self.assertEqual(ollama_front._proxy_busy_retry_after(), 1)

        os.environ["JEV_LEASE_RETRY_AFTER"] = "0"
        self.assertEqual(ollama_front._proxy_lease_retry_after(), 1)

        os.environ["JEV_LEASE_RETRY_AFTER"] = "-10"
        self.assertEqual(ollama_front._proxy_lease_retry_after(), 1)


if __name__ == "__main__":
    unittest.main()
