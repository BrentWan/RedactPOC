import io
import unittest
import urllib.error
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
from unittest.mock import Mock, patch

from http_retry import open_with_429_retry
from reset_poc import Graph, ResetError
from sharepoint_reader import SharePointError, _request


def rejected(code=429, headers=None):
    return urllib.error.HTTPError("https://example.invalid", code, "rejected", headers or {}, io.BytesIO())


class RetryTests(unittest.TestCase):
    @patch("http_retry.random.uniform", return_value=0)
    @patch("http_retry.time.sleep")
    def test_explicit_throttling_obeys_server_delays_then_succeeds(self, sleep, jitter):
        response = object()
        opener = Mock(side_effect=[rejected(headers={"Retry-After": "2"}),
                                   rejected(headers={"retry-after-ms": "1500"}), response])
        self.assertIs(open_with_429_retry(opener), response)
        self.assertEqual(opener.call_count, 3)
        self.assertEqual([call.args[0] for call in sleep.call_args_list], [2, 1.5])

    @patch("http_retry.random.uniform", return_value=0)
    @patch("http_retry.time.sleep")
    def test_missing_retry_header_uses_bounded_backoff_and_exhaustion_is_raised(self, sleep, jitter):
        opener = Mock(side_effect=[rejected(), rejected(), rejected()])
        with self.assertRaises(urllib.error.HTTPError) as raised:
            open_with_429_retry(opener)
        self.assertEqual(raised.exception.code, 429)
        self.assertEqual(opener.call_count, 3)
        self.assertEqual([call.args[0] for call in sleep.call_args_list], [1, 2])

    @patch("http_retry.time.sleep")
    def test_long_server_delay_is_not_shortened_and_other_failures_are_not_retried(self, sleep):
        tomorrow = format_datetime(datetime.now(timezone.utc) + timedelta(days=1), usegmt=True)
        for error in (rejected(headers={"Retry-After": "31"}),
                      rejected(headers={"Retry-After": tomorrow}), rejected(503),
                      urllib.error.URLError("network"), TimeoutError()):
            opener = Mock(side_effect=error)
            with self.subTest(error=type(error).__name__), self.assertRaises(type(error)):
                open_with_429_retry(opener)
            self.assertEqual(opener.call_count, 1)
        sleep.assert_not_called()

    @patch("http_retry.random.uniform", return_value=0)
    @patch("http_retry.time.sleep")
    def test_graph_reads_retry_but_writes_and_auth_posts_do_not(self, sleep, jitter):
        with patch("urllib.request.urlopen", side_effect=[rejected(), io.BytesIO(b'{"ok": true}')]) as send:
            self.assertEqual(Graph("token").request("/items"), {"ok": True})
            self.assertEqual(send.call_count, 2)
        with patch("urllib.request.urlopen", side_effect=rejected()) as send:
            with self.assertRaisesRegex(ResetError, "HTTP 429"):
                Graph("token").request("/items", method="POST", body={"value": 1})
            self.assertEqual(send.call_count, 1)
        with patch("urllib.request.urlopen", side_effect=rejected()) as send:
            with self.assertRaisesRegex(SharePointError, "HTTP 429"):
                _request("https://example.invalid/token", data=b"test")
            self.assertEqual(send.call_count, 1)


if __name__ == "__main__":
    unittest.main()
