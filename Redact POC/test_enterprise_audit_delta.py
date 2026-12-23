import unittest

from audit_log import AuditError, AuditLog
from enterprise_audit_delta import AuditDeltaObservation
from enterprise_audit_preflight import AuditPreflightSnapshot
from test_audit_log import FakeGraph, SETTINGS


def record(item_id, **fields):
    complete = {
        "Outcome": None, "ReconciliationStatus": None, "Filename": None,
        "MessageID": None, "ProcessingNotes": None, "EstRunCost": None,
    }
    return {"id": item_id, "fields": {**complete, **fields}}


def page(items, *, next_link=None, delta_link=None):
    result = {"value": items}
    if next_link is not None:
        result["@odata.nextLink"] = next_link
    if delta_link is not None:
        result["@odata.deltaLink"] = delta_link
    return result


class AuditDeltaObservationTests(unittest.TestCase):
    def setUp(self):
        self.audit = AuditLog(FakeGraph(), SETTINGS)
        self.observation = AuditDeltaObservation(self.audit, "initial")

    def test_multi_page_updates_use_last_occurrence_and_later_batches(self):
        self.observation.apply([
            ("initial", page([
                record("1", Filename="file", ProcessingNotes="Main Server list item ID: 42\npending"),
                record("2", MessageID="message"),
            ], next_link="page-2")),
            ("page-2", page([
                record("1", Outcome="Success"),
                record("3", Outcome="invalid"),
            ], delta_link="checkpoint-1")),
        ])
        self.assertEqual(self.observation.summary(), {
            "document_issues": {"invalid_audit_outcome": 1},
            "email_issues": {"unresolved_email_audit": 1, "invalid_audit_outcome": 1},
        })
        self.observation.apply([
            ("checkpoint-1", page([record("2", Outcome="Success")], delta_link="checkpoint-2")),
        ])
        self.assertEqual(self.observation.summary(), {
            "document_issues": {"invalid_audit_outcome": 1},
            "email_issues": {"invalid_audit_outcome": 1},
        })

    def test_incomplete_or_wrong_page_does_not_commit_or_advance(self):
        first = page([record("1", MessageID="message")], next_link="page-2")
        for pages in (
                [("initial", first)],
                [("wrong", first)],
                [("initial", first), ("wrong", page([], delta_link="done"))],
                [("initial", page([], delta_link="done")), ("done", page([], delta_link="extra"))]):
            with self.subTest(pages=pages), self.assertRaises(AuditError):
                self.observation.apply(pages)
            self.assertEqual(self.observation.summary(), {"document_issues": {}, "email_issues": {}})
        self.observation.apply([("initial", page([], delta_link="checkpoint"))])

    def test_repeated_next_links_do_not_clear_blockers_or_advance(self):
        self.observation.apply([("initial", page([record("1", MessageID="message")],
                                                  delta_link="checkpoint"))])
        before = self.observation.summary()
        for links in (("checkpoint",), ("checkpoint", "more")):
            consumed = []

            def pages():
                for index, link in enumerate(links):
                    consumed.append(link)
                    next_link = links[index + 1] if index + 1 < len(links) else "checkpoint"
                    yield link, page([record("1", Outcome="Success")], next_link=next_link)
                consumed.append("unexpected")
                yield "checkpoint", page([], delta_link="later")

            with self.subTest(links=links), self.assertRaisesRegex(AuditError, "repeats"):
                self.observation.apply(pages())
            self.assertEqual(consumed, list(links))
            self.assertEqual(self.observation.summary(), before)
        self.observation.apply([("checkpoint", page([], delta_link="checkpoint"))])
        self.assertEqual(self.observation.summary(), before)

    def test_deletion_and_incomplete_fields_fail_without_clearing_prior_blocker(self):
        self.observation.apply([("initial", page([record("1", MessageID="message")],
                                                  delta_link="checkpoint"))])
        before = self.observation.summary()
        for change in ({"id": "1", "deleted": {}},
                       {"id": "1", "fields": {"Outcome": "Success"}},
                       {"id": "", "fields": {}},
                       {"id": "1", "fields": None}):
            with self.subTest(change=change), self.assertRaises(AuditError):
                self.observation.apply([("checkpoint", page([change], delta_link="next"))])
            self.assertEqual(self.observation.summary(), before)
        self.observation.apply([("checkpoint", page([record("1", Outcome="Success")],
                                                     delta_link="next"))])
        self.assertEqual(self.observation.summary()["email_issues"], {})

    def test_invalid_page_and_interrupted_reader_leave_previous_observation_intact(self):
        self.observation.apply([("initial", page([record("1", MessageID="message")],
                                                  delta_link="checkpoint"))])
        before = self.observation.summary()
        invalid = (
            {"value": [], "@odata.nextLink": "next", "@odata.deltaLink": "done"},
            {"value": []},
            {"value": None, "@odata.deltaLink": "done"},
            {"value": [], "@odata.deltaLink": ""},
        )
        for response in invalid:
            with self.subTest(response=response), self.assertRaises(AuditError):
                self.observation.apply([("checkpoint", response)])
            self.assertEqual(self.observation.summary(), before)

        def interrupted():
            yield "checkpoint", page([record("1", Outcome="Success")], next_link="next")
            raise RuntimeError("fictional read failure")

        with self.assertRaisesRegex(RuntimeError, "fictional read failure"):
            self.observation.apply(interrupted())
        self.assertEqual(self.observation.summary(), before)

    def test_returned_summary_does_not_modify_observation(self):
        self.observation.apply([("initial", page([record("1", MessageID="message")],
                                                  delta_link="checkpoint"))])
        summary = self.observation.summary()
        summary["email_issues"]["unresolved_email_audit"] = 0
        self.assertEqual(self.observation.summary()["email_issues"]["unresolved_email_audit"], 1)

    def test_completed_batches_match_fresh_observations(self):
        batches = (
            [record("1", Filename="file", ProcessingNotes="Main Server list item ID: 42\npending"),
             record("2", MessageID="message"), record("3", Outcome="invalid")],
            [record("1", Outcome="Success"), record("2", Filename="file", MessageID="message"),
             record("4", Filename="file", ProcessingNotes="Main Server list item ID: 42\npending")],
            [record("2", Outcome="Success"), record("3", Outcome="Success")],
        )
        current = {}
        previous = "initial"
        for index, batch in enumerate(batches):
            next_checkpoint = f"checkpoint-{index}"
            self.observation.apply([(previous, page(batch, delta_link=next_checkpoint))])
            current.update({item["id"]: item["fields"] for item in batch})
            self.audit.graph.items = current.copy()
            fresh = AuditPreflightSnapshot.read(self.audit).summary()
            self.assertEqual(self.observation.summary(), {
                "document_issues": fresh["document_issues"], "email_issues": fresh["email_issues"],
            })
            previous = next_checkpoint

    def test_streams_500000_fictional_successes_without_retaining_them(self):
        def pages():
            for number in range(2500):
                items = [record(str(number * 200 + i + 1), Outcome="Success") for i in range(200)]
                if number == 12:
                    items[0] = record("2401", MessageID="message")
                request = "initial" if number == 0 else str(number)
                response = (page(items, delta_link="checkpoint") if number == 2499
                            else page(items, next_link=str(number + 1)))
                yield request, response

        self.observation.apply(pages())
        self.assertEqual(self.observation.summary()["email_issues"], {"unresolved_email_audit": 1})
        self.assertEqual(len(self.observation._issues), 1)


if __name__ == "__main__":
    unittest.main()
