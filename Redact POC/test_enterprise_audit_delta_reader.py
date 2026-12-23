import io
import tempfile
import unittest
import urllib.error
import urllib.request
import urllib.response
from email.message import Message
from pathlib import Path
from unittest.mock import Mock, patch

from audit_log import AuditError, AuditLog
from enterprise_audit_delta import AuditDeltaObservation
from enterprise_audit_delta_reader import AuditDeltaReader, AuditDeltaResyncRequired
from enterprise_audit_delta_simulation import SyntheticAuditDelta
from reset_poc import Graph, ResetError
from test_audit_log import FakeGraph, SETTINGS
from test_enterprise_audit_delta import page, record


class AuditDeltaReaderTests(unittest.TestCase):
    def setUp(self):
        self.audit = AuditLog(FakeGraph(), SETTINGS)
        self.reader = AuditDeltaReader(self.audit)
        self.initial = self.reader.initial_link
        self.endpoint = self.initial.split("?")[0]
        self.page_two = self.endpoint + "?token=fictional-page"
        self.checkpoint = self.endpoint + "?token=fictional-checkpoint"
        self.audit.graph.request = Mock()

    def test_reads_pages_in_order_into_observation_without_allowing_redirects(self):
        self.audit.graph.request.side_effect = [
            page([record("1", MessageID="message")], next_link=self.page_two),
            page([record("2", Outcome="invalid")], delta_link=self.checkpoint),
            page([record("1", Outcome="Success")], delta_link=self.checkpoint),
        ]
        observation = AuditDeltaObservation(self.audit, self.initial)
        observation.apply(self.reader.pages(self.initial))
        self.assertEqual(observation.summary()["email_issues"], {
            "unresolved_email_audit": 1, "invalid_audit_outcome": 1,
        })
        observation.apply(self.reader.pages(self.checkpoint))
        self.assertEqual(observation.summary()["email_issues"], {"invalid_audit_outcome": 1})
        self.assertEqual(self.audit.graph.request.call_args_list, [
            unittest.mock.call(self.initial, allow_redirects=False),
            unittest.mock.call(self.page_two, allow_redirects=False),
            unittest.mock.call(self.checkpoint, allow_redirects=False),
        ])

    def test_refuses_untrusted_or_wrong_list_continuations_before_following(self):
        invalid = (
            "https://example.invalid/v1.0/sites/site/lists/list/items/delta?token=x",
            "http://graph.microsoft.com/v1.0/sites/site/lists/list/items/delta?token=x",
            "https://graph.microsoft.com@evil.invalid/v1.0/sites/site/lists/list/items/delta",
            self.endpoint.replace("/lists/list/", "/lists/other/") + "?token=x",
            self.endpoint + "?token=x#fragment",
            "/sites/site/lists/list/items/delta?token=x",
        )
        for link in invalid:
            with self.subTest(link=link):
                self.audit.graph.request.reset_mock()
                self.audit.graph.request.return_value = page([], next_link=link)
                observation = AuditDeltaObservation(self.audit, self.initial)
                with self.assertRaises(AuditError):
                    observation.apply(self.reader.pages(self.initial))
                self.assertEqual(self.audit.graph.request.call_count, 1)
                self.assertEqual(observation.summary()["email_issues"], {})
                with self.assertRaises(AuditError):
                    list(self.reader.pages(link))
                self.assertEqual(self.audit.graph.request.call_count, 1)

    def test_invalid_or_repeated_pages_fail_without_committing(self):
        for response in (
                None, {}, {"value": "bad", "@odata.deltaLink": self.checkpoint},
                page([], next_link=self.initial),
                page([], next_link=self.page_two, delta_link=self.checkpoint)):
            with self.subTest(response=response):
                self.audit.graph.request.reset_mock()
                self.audit.graph.request.return_value = response
                observation = AuditDeltaObservation(self.audit, self.initial)
                with self.assertRaises(AuditError):
                    observation.apply(self.reader.pages(self.initial))
                self.assertEqual(observation.summary()["email_issues"], {})
                self.assertEqual(self.audit.graph.request.call_count, 1)

    def test_410_requires_resynchronization_without_advancing(self):
        error = ResetError("GET failed with HTTP 410")
        cause = urllib.error.HTTPError(self.initial, 410, "gone", {}, io.BytesIO())
        error.__cause__ = cause
        self.addCleanup(cause.close)
        self.audit.graph.request.side_effect = error
        observation = AuditDeltaObservation(self.audit, self.initial)
        with self.assertRaises(AuditDeltaResyncRequired):
            observation.apply(self.reader.pages(self.initial))
        self.assertEqual(observation.summary()["email_issues"], {})

    def test_network_failure_does_not_expose_continuation_or_advance(self):
        self.audit.graph.request.side_effect = ResetError("fictional sensitive link")
        observation = AuditDeltaObservation(self.audit, self.initial)
        with self.assertRaises(AuditError) as raised:
            observation.apply(self.reader.pages(self.initial))
        self.assertNotIn("sensitive", str(raised.exception))
        self.assertEqual(observation.summary()["email_issues"], {})

    def test_interrupted_reader_rolls_back_synthetic_checkpoint_and_items(self):
        with tempfile.TemporaryDirectory() as directory:
            simulation = SyntheticAuditDelta(Path(directory) / "fictional.sqlite", self.audit)
            simulation.initialize(self.initial)
            self.audit.graph.request.side_effect = [
                page([record("1", MessageID="message")], next_link=self.page_two),
                ResetError("fictional failure"),
            ]
            with self.assertRaises(AuditError):
                simulation.apply(self.reader.pages(self.initial), expected_revision=0)
            self.assertEqual(simulation.position(), (self.initial, 0))
            with self.assertRaisesRegex(AuditError, "initial enumeration"):
                simulation.summary()

    def test_expired_reader_checkpoint_can_be_rebuilt_in_synthetic_store(self):
        with tempfile.TemporaryDirectory() as directory:
            simulation = SyntheticAuditDelta(Path(directory) / "fictional.sqlite", self.audit)
            simulation.initialize(self.initial)
            self.audit.graph.request.return_value = page([record("1", MessageID="message")],
                                                          delta_link=self.checkpoint)
            simulation.apply(self.reader.pages(self.initial), expected_revision=0)
            cause = urllib.error.HTTPError(self.checkpoint, 410, "gone", {}, io.BytesIO())
            self.addCleanup(cause.close)
            error = ResetError("GET failed")
            error.__cause__ = cause
            self.audit.graph.request.side_effect = error
            with self.assertRaises(AuditDeltaResyncRequired):
                simulation.apply(self.reader.pages(self.checkpoint), expected_revision=1)
            self.assertEqual(simulation.status(), ("resync_required", 2))
            self.audit.graph.request.side_effect = None
            self.audit.graph.request.return_value = page([record("1", Outcome="Success")],
                                                          delta_link=self.checkpoint)
            simulation.rebuild(self.initial, self.reader.pages(self.initial), expected_revision=2)
            self.assertEqual(simulation.status(), ("active", 3))
            self.assertEqual(simulation.summary()["email_issues"], {})


class GraphRedirectTests(unittest.TestCase):
    @patch("urllib.request.build_opener")
    def test_restricted_request_disables_redirects_and_reports_302(self, build_opener):
        opener = build_opener.return_value
        cause = urllib.error.HTTPError(
            "https://graph.microsoft.com/v1.0/fictional", 302, "redirect",
            {"Location": "https://example.invalid"}, io.BytesIO())
        self.addCleanup(cause.close)
        opener.open.side_effect = cause
        with self.assertRaisesRegex(ResetError, "HTTP 302"):
            Graph("fictional-token").request("/fictional", allow_redirects=False)
        handler = build_opener.call_args.args[0]
        self.assertIsNone(handler.redirect_request(None, None, 302, "redirect", {},
                                                   "https://example.invalid"))
        opener.open.assert_called_once()

    def test_redirect_handler_does_not_follow_the_redirect(self):
        class FakeHTTPSHandler(urllib.request.BaseHandler):
            handler_order = 1

            def __init__(self):
                self.urls = []

            def https_open(self, request):
                self.urls.append(request.full_url)
                if len(self.urls) > 1:
                    raise AssertionError("The redirect was followed")
                headers = Message()
                headers["Location"] = "https://example.invalid/fictional"
                response = urllib.response.addinfourl(io.BytesIO(), headers, request.full_url, 302)
                response.msg = "redirect"
                return response

        fake = FakeHTTPSHandler()
        build_opener = urllib.request.build_opener
        with patch.object(urllib.request.HTTPSHandler, "https_open",
                          side_effect=AssertionError("Unexpected network access")), \
                patch("urllib.request.build_opener", side_effect=lambda handler: build_opener(fake, handler)):
            with self.assertRaisesRegex(ResetError, "HTTP 302") as raised:
                Graph("fictional-token").request("/fictional", allow_redirects=False)
        cause = raised.exception.__cause__
        self.assertIsInstance(cause, urllib.error.HTTPError)
        if isinstance(cause, urllib.error.HTTPError):
            self.addCleanup(cause.close)
        self.assertEqual(fake.urls, ["https://graph.microsoft.com/v1.0/fictional"])


if __name__ == "__main__":
    unittest.main()
