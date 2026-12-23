import unittest
from urllib.parse import parse_qs, urlsplit

from audit_log import AuditError
from enterprise_audit_create import EnterpriseAuditConflict, EnterpriseAuditLog
from enterprise_identity import enterprise_job_id
from reset_poc import ResetError
from test_audit_log import SETTINGS, FakeGraph

RUN = "a" * 32
JOB = enterprise_job_id("email", "synthetic-message")


class LossyGraph(FakeGraph):
    """Fake whose POST can fail after committing, and whose reference lookup returns item ids."""

    def __init__(self):
        super().__init__()
        self.post_error = None
        self.commit_before_error = False
        self.lookup_error = None
        self.posts = 0
        self.lookups = 0
        self.mutate = {}
    def pages(self, path):
        if "/items?" in path and "$filter" in parse_qs(urlsplit(path).query):
            if self.lookup_error:
                raise self.lookup_error
            self.lookups += 1
            value = parse_qs(urlsplit(path).query)["$filter"][0].split("'")[1]
            return iter([{"id": item_id, "fields": fields.copy()}
                         for item_id, fields in self.items.items() if fields.get("RunReference") == value])
        return super().pages(path)

    def request(self, path, method="GET", body=None, etag=None):
        if method == "POST":
            self.posts += 1
            if self.post_error:
                if self.commit_before_error:
                    self.post_error, error = None, self.post_error
                    super().request(path, method, body, etag)
                    for fields in self.items.values():
                        fields.update(self.mutate)
                    raise error
                raise self.post_error
        return super().request(path, method, body, etag)


def audit(graph):
    return EnterpriseAuditLog(graph, SETTINGS, processing_mode="Enterprise",
                              enterprise_run_id=RUN, enterprise_job_id=JOB)


class EnterpriseAuditCreateTests(unittest.TestCase):
    def start(self, graph):
        return audit(graph).start_item(message_id="synthetic-message")

    def test_plain_create_is_unchanged(self):
        graph = LossyGraph()
        item, reference = self.start(graph)
        self.assertEqual(reference, f"E{RUN}_{JOB}")
        self.assertEqual(graph.posts, 1)

    def test_lost_response_is_adopted_without_second_post(self):
        graph = LossyGraph()
        graph.post_error = ResetError("POST failed with HTTP 503")
        graph.commit_before_error = True
        log = audit(graph)
        item, _ = log.start_item(message_id="synthetic-message")
        self.assertEqual(len(graph.items), 1)
        self.assertEqual(graph.posts, 1)
        log.finish_item(item, "Uncertain", "Requires review.")  # adopted etag is usable

    def test_ambiguous_failure_with_no_item_reraises_original(self):
        graph = LossyGraph()
        graph.post_error = ResetError("POST failed with HTTP 503")
        with self.assertRaisesRegex(ResetError, "HTTP 503"):
            self.start(graph)
        self.assertEqual(graph.items, {})

    def test_ambiguous_failure_with_unreadable_lookup_reraises_original(self):
        graph = LossyGraph()
        graph.post_error = ResetError("POST failed with HTTP 429")
        graph.commit_before_error = True
        graph.lookup_error = ResetError("lookup failed with HTTP 500")
        with self.assertRaisesRegex(ResetError, "HTTP 429"):
            self.start(graph)

    def test_ambiguous_failure_does_not_adopt_a_finished_or_different_item(self):
        for change in ({"Outcome": "Success"}, {"Filename": "other.txt"}):
            with self.subTest(change=change):
                graph = LossyGraph()
                graph.post_error = ResetError("POST failed with HTTP 503")
                graph.commit_before_error = True
                graph.mutate = change
                with self.assertRaises(ResetError):
                    self.start(graph)

    def test_definite_conflict_is_never_adopted(self):
        graph = LossyGraph()
        self.start(graph)
        with self.assertRaisesRegex(AuditError, "already exists") as caught:
            audit(graph).start_item(message_id="synthetic-message", retry_email=True)
        self.assertIsInstance(caught.exception, EnterpriseAuditConflict)
        self.assertEqual(caught.exception.state, "pending")
        self.assertEqual(len(graph.items), 1)

    def test_conflict_reports_a_final_item(self):
        graph = LossyGraph()
        item, _ = self.start(graph)
        graph.items[item]["Outcome"] = "Success"
        with self.assertRaises(EnterpriseAuditConflict) as caught:
            audit(graph).start_item(message_id="synthetic-message", retry_email=True)
        self.assertEqual(caught.exception.state, "final")

    def test_conflict_status_without_an_existing_item_reraises_original(self):
        graph = LossyGraph()
        graph.post_error = ResetError("POST failed with HTTP 409")
        with self.assertRaisesRegex(ResetError, "HTTP 409"):
            self.start(graph)

    def test_other_client_errors_are_not_retried_or_adopted(self):
        graph = LossyGraph()
        graph.post_error = ResetError("POST failed with HTTP 403")
        with self.assertRaisesRegex(ResetError, "HTTP 403"):
            self.start(graph)
        self.assertEqual(graph.lookups, 0)


if __name__ == "__main__":
    unittest.main()
