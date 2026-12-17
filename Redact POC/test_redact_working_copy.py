import io
import unittest
import warnings
from zipfile import ZipFile

from docx import Document
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.opc.constants import RELATIONSHIP_TYPE
from openpyxl import Workbook, load_workbook
from lxml import etree

from extract_content import FormulaReport, IncompleteContent, extract_bytes, extract_document_for_assessment
from redact_working_copy import _remove_excel_printer_settings, redact


def workbook_with_printer_settings(*, formula=False):
    workbook = Workbook()
    workbook.active["A1"] = "Jane Example attended"
    if formula:
        workbook.active["B1"] = "=1+1"
    workbook.active.page_setup.orientation = "landscape"
    stream = io.BytesIO()
    workbook.save(stream)
    workbook.close()
    result = io.BytesIO()
    with ZipFile(io.BytesIO(stream.getvalue())) as source, ZipFile(result, "w") as target:
        for info in source.infolist():
            data = source.read(info)
            if info.filename == "[Content_Types].xml":
                root = etree.fromstring(data)
                etree.SubElement(root, "{http://schemas.openxmlformats.org/package/2006/content-types}Default",
                                 Extension="bin",
                                 ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.printerSettings")
                data = etree.tostring(root)
            elif info.filename == "xl/worksheets/sheet1.xml":
                root = etree.fromstring(data)
                setup = root.find("{http://schemas.openxmlformats.org/spreadsheetml/2006/main}pageSetup")
                setup.set("{http://schemas.openxmlformats.org/officeDocument/2006/relationships}id", "rId1")
                data = etree.tostring(root)
            target.writestr(info, data)
        target.writestr(
            "xl/worksheets/_rels/sheet1.xml.rels",
            b'<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            b'<Relationship Id="rId1" '
            b'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/printerSettings" '
            b'Target="../printerSettings/printerSettings1.bin"/></Relationships>')
        target.writestr("xl/printerSettings/printerSettings1.bin", b"Jane Example private printer setting")
    return result.getvalue()


class RedactionTests(unittest.TestCase):
    def test_word_hyperlinks_are_assessed_and_sensitive_destinations_removed(self):
        document = Document()
        paragraph = document.add_paragraph("See ")
        hyperlink = OxmlElement("w:hyperlink")
        hyperlink.set(qn("r:id"), document.part.relate_to(
            "https://example.invalid/Jane%2520Example", RELATIONSHIP_TYPE.HYPERLINK, is_external=True))
        run = OxmlElement("w:r")
        text = OxmlElement("w:t")
        text.text = "Jane Example"
        run.append(text)
        hyperlink.append(run)
        paragraph._p.append(hyperlink)
        stream = io.BytesIO()
        document.save(stream)
        source = stream.getvalue()
        self.assertIn("Jane Example", extract_bytes("note.docx", source))
        output = redact("note.docx", source, ["jane example"])
        extracted = extract_bytes("note.docx", output)
        self.assertNotIn("Jane Example", extracted)
        self.assertIn("[REDACTED]", extracted)
        with ZipFile(io.BytesIO(output)) as archive:
            rels = archive.read("word/_rels/document.xml.rels")
            self.assertNotIn(b"Jane%2520Example", rels)
            self.assertIn(b"#redacted", rels)

    def test_excel_hyperlinks_are_assessed_and_sensitive_destinations_removed(self):
        workbook = Workbook()
        workbook.active["A1"] = "Read the report"
        workbook.active["A1"].hyperlink = "https://example.invalid/?name=Jane+Example"
        workbook.active["A2"] = "Jane Example attended"
        stream = io.BytesIO()
        workbook.save(stream)
        workbook.close()
        source = stream.getvalue()
        self.assertIn("https://example.invalid/?name=Jane Example", extract_bytes("review.xlsx", source))
        output = redact("review.xlsx", source, ["jane example"])
        workbook = load_workbook(io.BytesIO(output))
        try:
            self.assertEqual(workbook.active["A1"].value, "Read the report")
            self.assertEqual(workbook.active["A1"].hyperlink.target, "#redacted")
            self.assertEqual(workbook.active["A2"].value, "[REDACTED] attended")
        finally:
            workbook.close()
        self.assertNotIn("Jane Example", extract_bytes("review.xlsx", output))

    def test_word_target_only_names_are_removed_and_other_links_are_preserved(self):
        document = Document()
        paragraph = document.add_paragraph()
        for label, target in (("Report", "https://example.invalid/Jane%20Example"),
                              ("Homepage", "https://example.invalid/home")):
            hyperlink = OxmlElement("w:hyperlink")
            hyperlink.set(qn("r:id"), document.part.relate_to(
                target, RELATIONSHIP_TYPE.HYPERLINK, is_external=True))
            run = OxmlElement("w:r")
            text = OxmlElement("w:t")
            text.text = label
            run.append(text)
            hyperlink.append(run)
            paragraph._p.append(hyperlink)
        stream = io.BytesIO()
        document.save(stream)
        output = redact("note.docx", stream.getvalue(), ["jane example"])
        extracted = extract_bytes("note.docx", output)
        self.assertIn("Report", extracted)
        self.assertIn("Homepage", extracted)
        self.assertNotIn("Jane Example", extracted)
        with ZipFile(io.BytesIO(output)) as archive:
            rels = archive.read("word/_rels/document.xml.rels")
            self.assertIn(b"https://example.invalid/home", rels)
            self.assertIn(b"#redacted", rels)

    def test_excel_removes_printer_settings_before_redaction(self):
        source = workbook_with_printer_settings()
        output = redact("workbook.xlsx", source, ["jane example"])
        with ZipFile(io.BytesIO(output)) as archive:
            self.assertNotIn("xl/printerSettings/printerSettings1.bin", archive.namelist())
            self.assertNotIn(b"printerSettings", archive.read("xl/worksheets/_rels/sheet1.xml.rels"))
            self.assertNotIn(b"printerSettings", archive.read("[Content_Types].xml"))
        workbook = load_workbook(io.BytesIO(output))
        try:
            self.assertEqual(workbook.active["A1"].value, "[REDACTED] attended")
            self.assertEqual(workbook.active.page_setup.orientation, "landscape")
        finally:
            workbook.close()
        with ZipFile(io.BytesIO(source)) as archive:
            self.assertIn("xl/printerSettings/printerSettings1.bin", archive.namelist())

    def test_excel_printer_settings_with_unknown_references_are_held(self):
        source = workbook_with_printer_settings()
        for path, before, after in (
            ("xl/worksheets/_rels/sheet1.xml.rels",
             b"../printerSettings/printerSettings1.bin",
             b"../printerSettings/%70rinterSettings1.bin"),
            ("docProps/core.xml", b"</cp:coreProperties>",
             b"<cp:subject>xl/printerSettings/printerSettings1.bin</cp:subject></cp:coreProperties>"),
            ("xl/worksheets/sheet1.xml", b"rId1", b"rId2"),
        ):
            with self.subTest(path=path):
                result = io.BytesIO()
                with ZipFile(io.BytesIO(source)) as original, ZipFile(result, "w") as target:
                    for info in original.infolist():
                        data = original.read(info)
                        if info.filename == path:
                            self.assertIn(before, data)
                            data = data.replace(before, after)
                        target.writestr(info, data)
                with ZipFile(io.BytesIO(result.getvalue())) as archive:
                    names = set(archive.namelist())
                with self.assertRaises(IncompleteContent):
                    _remove_excel_printer_settings(result.getvalue(), names)

    def test_excel_other_binary_parts_still_require_review(self):
        source = io.BytesIO(workbook_with_printer_settings())
        with ZipFile(source, "a") as archive:
            archive.writestr("xl/unknown.bin", b"private data")
        with self.assertRaisesRegex(IncompleteContent, "non-XML component"):
            redact("workbook.xlsx", source.getvalue(), ["jane example"])

    def test_printer_removal_preserves_ignored_formulas(self):
        source = workbook_with_printer_settings(formula=True)
        output = redact("workbook.xlsx", source, ["jane example"], ignore_excel_formulas=True)
        workbook = load_workbook(io.BytesIO(output), data_only=False)
        try:
            self.assertEqual(workbook.active["A1"].value, "[REDACTED] attended")
            self.assertEqual(workbook.active["B1"].value, "=1+1")
        finally:
            workbook.close()

    def test_unreferenced_office_trash_is_removed_from_redacted_copy(self):
        document = Document()
        document.add_paragraph("April Dunning attended.")
        stream = io.BytesIO()
        document.save(stream)
        source = io.BytesIO(stream.getvalue())
        with ZipFile(source, "a") as archive:
            archive.writestr("[trash]/0001.dat", b"April Dunning historical content")
        result = redact("note.docx", source.getvalue(), ["april dunning"])
        self.assertEqual(Document(io.BytesIO(result)).paragraphs[0].text, "[REDACTED] attended.")
        with ZipFile(io.BytesIO(result)) as archive:
            self.assertNotIn("[trash]/0001.dat", archive.namelist())
            self.assertNotIn(b"April Dunning", b"".join(archive.read(n) for n in archive.namelist()))

    def test_referenced_trash_and_other_binary_parts_are_held(self):
        document = Document()
        document.add_paragraph("April Dunning attended.")
        original = io.BytesIO()
        document.save(original)
        for part, relationship in [
            ("[trash]/0001.dat", True),
            ("word/unknown.bin", False),
        ]:
            with self.subTest(part=part):
                output = io.BytesIO()
                with ZipFile(io.BytesIO(original.getvalue())) as source, ZipFile(output, "w") as target:
                    for info in source.infolist():
                        data = source.read(info)
                        if relationship and info.filename == "_rels/.rels":
                            data = data.replace(b"</Relationships>", b'<Relationship Id="bad" '
                                                b'Type="urn:test" Target="%5Btrash%5D/0001.dat"/>'
                                                b"</Relationships>")
                        target.writestr(info, data)
                    target.writestr(part, b"binary")
                with self.assertRaises(IncompleteContent):
                    redact("note.docx", output.getvalue(), ["april dunning"])

    def test_duplicate_trash_entries_are_held(self):
        document = Document()
        document.add_paragraph("April Dunning attended.")
        stream = io.BytesIO()
        document.save(stream)
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", UserWarning)
            with ZipFile(stream, "a") as archive:
                archive.writestr("[trash]/0001.dat", b"first")
                archive.writestr("[trash]/0001.dat", b"second")
        with self.assertRaisesRegex(IncompleteContent, "duplicate"):
            redact("note.docx", stream.getvalue(), ["april dunning"])

    def test_text_replaces_names_without_changing_original(self):
        original = b"April Dunning and APRIL   DUNNING spoke."
        result = redact("note.txt", original, ["april dunning"])
        self.assertEqual(result, b"[REDACTED] and [REDACTED] spoke.")
        self.assertEqual(original, b"April Dunning and APRIL   DUNNING spoke.")

    def test_word_redacts_name_split_between_runs_and_footer(self):
        document = Document()
        paragraph = document.add_paragraph()
        paragraph.add_run("April ")
        paragraph.add_run("Dunning attended.")
        document.sections[0].footer.paragraphs[0].text = "April Dunning"
        stream = io.BytesIO()
        document.save(stream)
        result = redact("note.docx", stream.getvalue(), ["april dunning"])
        modified = Document(io.BytesIO(result))
        self.assertEqual(modified.paragraphs[0].text, "[REDACTED] attended.")
        self.assertEqual(modified.sections[0].footer.paragraphs[0].text, "[REDACTED]")

    def test_unlocated_name_and_unsupported_format_are_held(self):
        with self.assertRaisesRegex(IncompleteContent, "could not be located"):
            redact("note.txt", b"She attended.", ["april dunning"])
        with self.assertRaisesRegex(IncompleteContent, "not supported"):
            redact("note.pdf", b"contents", ["april dunning"])

    def test_excel_redacts_hidden_sheets_and_verifies_simple_formula_results(self):
        workbook = Workbook()
        source = workbook.active
        source.title = "Review log"
        source.append(["Name", "Type"])
        source.append(["April Dunning", "Health"])
        source.append(["Another person", "Other"])
        hidden = workbook.create_sheet("Historical")
        hidden.sheet_state = "hidden"
        hidden["A1"] = "April Dunning attended"
        summary = workbook.create_sheet("Summary")
        summary["A1"] = "=COUNTA('Review log'!A2:A3)"
        summary["A2"] = '=COUNTIF(\'Review log\'!B2:B3,"Health")'
        stream = io.BytesIO()
        workbook.save(stream)
        workbook.close()
        text = extract_bytes("review.xlsx", stream.getvalue())
        self.assertIn("=COUNTA('Review log'!A2:A3) = 2", text)
        self.assertIn('=COUNTIF(\'Review log\'!B2:B3,"Health") = 1', text)
        output = redact("review.xlsx", stream.getvalue(), ["april dunning"])
        result = load_workbook(io.BytesIO(output), data_only=False)
        try:
            self.assertEqual(result["Review log"]["A2"].value, "[REDACTED]")
            self.assertEqual(result["Historical"]["A1"].value, "[REDACTED] attended")
            self.assertEqual(result["Historical"].sheet_state, "hidden")
            self.assertEqual(result["Summary"]["A2"].value, '=COUNTIF(\'Review log\'!B2:B3,"Health")')
            self.assertTrue(result.calculation.fullCalcOnLoad)
        finally:
            result.close()
        with ZipFile(io.BytesIO(output)) as archive:
            summary_xml = archive.read("xl/worksheets/sheet3.xml")
            self.assertNotIn(b"<v>", summary_xml)
        self.assertNotIn("April Dunning", extract_bytes("review.xlsx", output))

    def test_excel_formula_dependencies_and_metadata_are_held(self):
        workbook = Workbook()
        workbook.active.title = "Review log"
        workbook.active["A1"] = "April Dunning"
        workbook.active["A2"] = "=1+1"
        workbook.create_sheet("Summary")["A1"] = "=COUNTA('Review log'!A1:A2)"
        stream = io.BytesIO()
        workbook.save(stream)
        workbook.close()
        with self.assertRaisesRegex(IncompleteContent, "formula"):
            redact("review.xlsx", stream.getvalue(), ["april dunning"])
        workbook = Workbook()
        workbook.active["A1"] = "April Dunning"
        workbook.properties.creator = "April Dunning"
        stream = io.BytesIO()
        workbook.save(stream)
        workbook.close()
        with self.assertRaisesRegex(IncompleteContent, "workbook component"):
            redact("review.xlsx", stream.getvalue(), ["april dunning"])

    def test_formula_with_redaction_name_becomes_redacted_text(self):
        workbook = Workbook()
        workbook.active["A1"] = "April Dunning attended"
        workbook.active["A2"] = '="April Dunning"'
        stream = io.BytesIO()
        workbook.save(stream)
        workbook.close()
        source = io.BytesIO()
        with ZipFile(io.BytesIO(stream.getvalue())) as original, ZipFile(source, "w") as modified:
            for info in original.infolist():
                data = original.read(info)
                if info.filename == "xl/worksheets/sheet1.xml":
                    root = etree.fromstring(data)
                    ns = {"s": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}
                    cell = root.xpath(".//s:c[@r='A2']", namespaces=ns)[0]
                    cell.set("t", "str")
                    cell.find("s:v", ns).text = "April Dunning"
                    data = etree.tostring(root, encoding="utf-8", xml_declaration=True)
                modified.writestr(info, data)
        text, unverified = extract_document_for_assessment(
            "review.xlsx", source.getvalue(), ignore_formulas=True)
        self.assertTrue(unverified)
        self.assertEqual(text.count("April Dunning"), 1)
        report = FormulaReport()
        assessed, _ = extract_document_for_assessment(
            "review.xlsx", source.getvalue(), ignore_formulas=True,
            inspect_formulas=True, formula_report=report)
        self.assertIn('="April Dunning"', assessed)
        self.assertIn("Saved result (may be stale): April Dunning", assessed)
        self.assertTrue(report.formulas_present)
        output = redact("review.xlsx", source.getvalue(), ["april dunning"],
                        ignore_excel_formulas=True)
        with ZipFile(io.BytesIO(output)) as archive:
            root = etree.fromstring(archive.read("xl/worksheets/sheet1.xml"))
            cell = root.xpath(".//s:c[@r='A2']", namespaces=ns)[0]
            self.assertIsNone(cell.find("s:f", ns))
            self.assertIsNone(cell.find("s:v", ns))
            self.assertEqual(cell.find("s:is/s:t", ns).text, '="[REDACTED]"')
        document = load_workbook(io.BytesIO(output), data_only=False)
        try:
            self.assertEqual(document.active["A1"].value, "[REDACTED] attended")
            self.assertEqual(document.active["A2"].value, '="[REDACTED]"')
            self.assertEqual(document.active["A2"].data_type, "s")
        finally:
            document.close()
        with self.assertRaises(IncompleteContent):
            redact("review.xlsx", source.getvalue(), ["april dunning"])

    def test_formula_metadata_and_hidden_array_formula_are_assessed(self):
        from openpyxl.formatting.rule import FormulaRule
        from openpyxl.worksheet.formula import ArrayFormula

        workbook = Workbook()
        workbook.active.conditional_formatting.add("A1", FormulaRule(formula=["1=1"]))
        hidden = workbook.create_sheet("Hidden")
        hidden.sheet_state = "hidden"
        hidden["A1"] = ArrayFormula("A1:A2", '="April Dunning"')
        stream = io.BytesIO()
        workbook.save(stream)
        workbook.close()
        report = FormulaReport()
        text, unverified = extract_document_for_assessment(
            "review.xlsx", stream.getvalue(), ignore_formulas=True,
            inspect_formulas=True, formula_report=report)
        self.assertTrue(report.formulas_present)
        self.assertTrue(unverified)
        self.assertIn("1=1", text)
        self.assertIn('="April Dunning"', text)
        result = redact("review.xlsx", stream.getvalue(), ["april dunning"],
                        ignore_excel_formulas=True)
        output = load_workbook(io.BytesIO(result))
        try:
            self.assertEqual(output["Hidden"]["A1"].value, '="[REDACTED]"')
            self.assertEqual(output["Hidden"]["A1"].data_type, "s")
        finally:
            output.close()

    def test_formula_metadata_alone_is_reported(self):
        from openpyxl.worksheet.datavalidation import DataValidation

        workbook = Workbook()
        validation = DataValidation(type="whole", formula1="5")
        workbook.active.add_data_validation(validation)
        validation.add("A1")
        stream = io.BytesIO()
        workbook.save(stream)
        workbook.close()
        report = FormulaReport()
        text, unverified = extract_document_for_assessment(
            "review.xlsx", stream.getvalue(), ignore_formulas=True,
            inspect_formulas=True, formula_report=report)
        self.assertTrue(report.formulas_present)
        self.assertTrue(unverified)
        self.assertIn("Other workbook formula", text)

    def test_uninspected_workbook_parts_do_not_report_no_formulas(self):
        workbook = Workbook()
        workbook.active["A1"] = "Example"
        stream = io.BytesIO()
        workbook.save(stream)
        workbook.close()
        source = io.BytesIO()
        with ZipFile(io.BytesIO(stream.getvalue())) as original, ZipFile(source, "w") as modified:
            for info in original.infolist():
                modified.writestr(info, original.read(info))
            modified.writestr("xl/pivotCache/uninspected.xml", "<example/>")
        report = FormulaReport()
        extract_document_for_assessment("review.xlsx", source.getvalue(), ignore_formulas=True,
                                        inspect_formulas=True, formula_report=report)
        self.assertIsNone(report.presence)

    def test_formula_with_name_only_in_cache_is_converted_other_formula_preserved(self):
        workbook = Workbook()
        workbook.active["A1"] = "=B1"
        workbook.active["A2"] = "=1+1"
        stream = io.BytesIO()
        workbook.save(stream)
        workbook.close()
        source = io.BytesIO()
        with ZipFile(io.BytesIO(stream.getvalue())) as original, ZipFile(source, "w") as modified:
            for info in original.infolist():
                data = original.read(info)
                if info.filename == "xl/worksheets/sheet1.xml":
                    root = etree.fromstring(data)
                    ns = {"s": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}
                    cell = root.xpath(".//s:c[@r='A1']", namespaces=ns)[0]
                    cell.set("t", "str")
                    cell.find("s:v", ns).text = "April Dunning"
                    data = etree.tostring(root, encoding="utf-8", xml_declaration=True)
                modified.writestr(info, data)
        result = redact("review.xlsx", source.getvalue(), ["april dunning"],
                        ignore_excel_formulas=True)
        output = load_workbook(io.BytesIO(result))
        try:
            self.assertEqual(output.active["A1"].value, "=B1")
            self.assertEqual(output.active["A1"].data_type, "s")
            self.assertEqual(output.active["A2"].value, "=1+1")
            self.assertEqual(output.active["A2"].data_type, "f")
        finally:
            output.close()

    def test_word_name_in_unhandled_metadata_is_held(self):
        document = Document()
        document.add_paragraph("April Dunning")
        document.core_properties.author = "April Dunning"
        stream = io.BytesIO()
        document.save(stream)
        with self.assertRaisesRegex(IncompleteContent, "unsupported Word component"):
            redact("note.docx", stream.getvalue(), ["april dunning"])


if __name__ == "__main__":
    unittest.main()
