import csv
import io
import json
import unittest

import enterprise_uncertain_report as report

SECRET_NAME = "Jane Fictional care plan.docx"
SECRET_NOTE = "Possible link to Jane Fictional; person recheck unresolved"


def rec(i, outcome="Uncertain", notes=SECRET_NOTE, name=SECRET_NAME, **extra):
    fields = {"Outcome": outcome, "Processing Notes": notes, "Filename": name,
              "Run Reference": "E1", **extra}
    return {"id": i, "fields": fields}


class UncertainReportTests(unittest.TestCase):
    def sample(self):
        return [
            rec(1), rec(2, notes="Word file has unsupported drawing content", name="a.docx",
                        Folder="Fictional Service A", Rule="R-12"),
            rec(3, notes="Excel owner file ~$x", name="~$x.xlsx", Rule="bad rule!"),
            rec(4, outcome="Success"), rec(5, notes="Reason code: custom_code", name="b.pdf"),
            rec(6, notes="PowerPoint above the POC size limit", name="s.pptx", **{"Message ID": "m"}),
            {"Outcome": "Uncertain", "Processing Notes": None, "Filename": "weird.zzz", "id": 7},
            "not a record",
        ]

    def test_groups_and_counts(self):
        s = report.summarise(self.sample())
        self.assertEqual(s["uncertain"], 6)
        self.assertEqual(s["records_in_scope"], 7)
        self.assertEqual(s["skipped_non_dict"], 1)
        self.assertEqual(s["groups"]["reason"]["person_unresolved"], 1)
        self.assertEqual(s["groups"]["reason"]["unsupported_drawing"], 1)
        self.assertEqual(s["groups"]["reason"]["office_lock_file"], 1)
        self.assertEqual(s["groups"]["reason"]["custom_code"], 1)
        self.assertEqual(s["groups"]["reason"]["unclassified"], 1)
        self.assertEqual(s["groups"]["category"]["unsupported_content"], 1)
        self.assertEqual(s["groups"]["file_type"]["email"], 1)
        self.assertEqual(s["groups"]["file_type"]["other"], 1)
        self.assertEqual(s["groups"]["rule"]["R-12"], 1)
        self.assertEqual(s["groups"]["rule"]["unsafe_value"], 1)
        self.assertEqual(s["example_ids_by_reason"]["person_unresolved"], ["1"])

    def test_no_content_or_names_in_any_format(self):
        s = report.summarise(self.sample())
        c = report.compare(s, s)
        for fmt in ("text", "json", "csv"):
            out = report.render(s, fmt, c)
            for leaked in ("Jane", "Fictional", "care plan", "bad rule", "weird", "~$x"):
                self.assertNotIn(leaked, out, fmt)

    def test_folder_hashed_unless_allow_listed(self):
        s = report.summarise(self.sample())
        self.assertTrue(any(k.startswith("folder-") for k in s["groups"]["folder"]))
        s2 = report.summarise(self.sample(), folder_labels={"Fictional Service A"})
        self.assertIn("Fictional Service A", s2["groups"]["folder"])

    def test_run_reference_filter_and_example_limit(self):
        records = [rec(i) for i in range(20)] + [rec(99, Folder="x")]
        records[-1]["fields"]["Run Reference"] = "E2"
        s = report.summarise(records, run_reference="E1", example_limit=3)
        self.assertEqual(s["records_in_scope"], 20)
        self.assertEqual(len(s["top_reasons"][0]["example_ids"]), 3)

    def test_unsafe_ids_omitted(self):
        s = report.summarise([rec("Jane Fictional")])
        self.assertEqual(s["example_ids_by_reason"], {})

    def test_comparison_between_batches(self):
        prev = report.summarise([rec(1), rec(2), rec(3, outcome="Success"), rec(4, outcome="Success")])
        cur = report.summarise([rec(5, notes="size limit", name="a.pptx"),
                                rec(6, outcome="Success"), rec(7, outcome="Success"),
                                rec(8, outcome="Success")])
        c = report.compare(prev, cur)
        self.assertEqual(c["previous_uncertain"], 2)
        self.assertEqual(c["current_uncertain"], 1)
        self.assertAlmostEqual(c["rate_change"], 0.25 - 0.5)
        by_key = {r["key"]: r for r in c["changes"]["reason"]}
        self.assertEqual(by_key["person_unresolved"]["change"], -2)
        self.assertEqual(by_key["size_limit"]["change"], 1)

    def test_empty_input_and_formats(self):
        s = report.summarise([])
        self.assertIsNone(s["uncertain_rate"])
        self.assertIsNone(report.compare(s, s)["rate_change"])
        self.assertEqual(json.loads(report.render(s, "json"))["uncertain"], 0)
        with self.assertRaises(ValueError):
            report.render(s, "xml")

    def test_csv_parses_with_comparison(self):
        s = report.summarise(self.sample())
        rows = list(csv.reader(io.StringIO(report.render(s, "csv", report.compare(s, s)))))
        self.assertEqual(rows[0], ["dimension", "key", "count", "previous", "change"])
        self.assertTrue(all(r[4] == "0" for r in rows[1:]))

    def test_flat_records_supported(self):
        s = report.summarise([{"id": 3, "Outcome": "Uncertain", "Processing Notes": "size limit",
                               "Filename": "a.pdf"}])
        self.assertEqual(s["groups"]["reason"], {"size_limit": 1})


if __name__ == "__main__":
    unittest.main()
