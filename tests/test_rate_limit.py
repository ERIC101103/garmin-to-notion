import importlib
import sys
import types
import unittest
from unittest.mock import Mock, patch

sys.modules.setdefault("garminconnect", types.SimpleNamespace(Garmin=object))
sys.modules.setdefault("notion_client", types.SimpleNamespace(Client=object))
sys.modules.setdefault("garmin_to_notion.config", types.SimpleNamespace(Settings=object))
clients = importlib.import_module("garmin_to_notion.clients")


class RateLimitTests(unittest.TestCase):
    def error(self, delay=None):
        error = Exception("limited")
        error.response = types.SimpleNamespace(status_code=429, headers={} if delay is None else {"Retry-After": delay})
        return error

    def test_retry_after_then_success(self):
        request = Mock(side_effect=[self.error("3"), {"ok": True}])
        garmin = types.SimpleNamespace(garth=types.SimpleNamespace(connectapi=request))
        clients._install_rate_limit_retry(garmin)
        with patch.object(clients.time, "sleep") as sleep:
            self.assertEqual(garmin.garth.connectapi("/test"), {"ok": True})
        sleep.assert_called_once_with(3)

    def test_exhausted_stops_and_non_rate_limit_not_retried(self):
        for error, expected in [(self.error(), 3), (ValueError("bad"), 1), (self.error("301"), 1)]:
            request = Mock(side_effect=error)
            garmin = types.SimpleNamespace(garth=types.SimpleNamespace(connectapi=request))
            clients._install_rate_limit_retry(garmin)
            with patch.object(clients.time, "sleep"), self.assertRaises(type(error)):
                garmin.garth.connectapi("/test")
            self.assertEqual(request.call_count, expected)

    def test_wrapped_error_is_detected(self):
        outer = Exception("wrapped")
        outer.__cause__ = self.error()
        self.assertTrue(clients.is_rate_limited(outer))


if __name__ == "__main__":
    unittest.main()
