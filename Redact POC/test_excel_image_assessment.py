import io
import unittest
from email.message import EmailMessage
from zipfile import ZipFile

from openpyxl import Workbook, load_workbook
from openpyxl.drawing.image import Image as ExcelImage
from openpyxl.chart import BarChart, Reference
from PIL import Image

from extract_content import (FormulaReport, IncompleteContent, extract_bytes,
                             extract_document_for_assessment)
from test_word_image_assessment import replace_part
from word_image_assessment import office_media_bytes


def workbook_with_image(text="Routine service totals.", *, formula=False, hidden_image=False):
    workbook = Workbook()
    workbook.active["A1"] = text
    workbook.active["A2"] = '="Jane Example"' if formula else 17
    image = io.BytesIO()
    Image.new("RGB", (4, 4), "white").save(image, "PNG")
    sheet = workbook.create_sheet("History") if hidden_image else workbook.active
    sheet.add_image(ExcelImage(io.BytesIO(image.getvalue())), "C3")
    if hidden_image:
        sheet.sheet_state = "hidden"
    output = io.BytesIO()
    workbook.save(output)
    workbook.close()
    return output.getvalue()


class ExcelImageExtractionTests(unittest.TestCase):
    def test_extracts_workbook_text_and_images_including_hidden_sheets(self):
        for hidden in (False, True):
            with self.subTest(hidden=hidden):
                data = workbook_with_image(hidden_image=hidden)
                images = []
                text, unverified = extract_document_for_assessment(
                    "report.xlsx", data, assessment_images=images)
                self.assertIn("Routine service totals.", text)
                self.assertIn("17", text)
                self.assertFalse(unverified)
                self.assertEqual(len(images), 1)
                self.assertEqual(images[0][0], "image/png")
                with self.assertRaisesRegex(IncompleteContent, "unsupported"):
                    extract_bytes("report.xlsx", data)

    def test_formula_policy_is_preserved_with_images(self):
        data = workbook_with_image(formula=True)
        report, images = FormulaReport(), []
        text, unverified = extract_document_for_assessment(
            "report.xlsx", data, assessment_images=images, ignore_formulas=True,
            inspect_formulas=True, formula_report=report)
        self.assertIn('="Jane Example"', text)
        self.assertTrue(unverified)
        self.assertTrue(report.formulas_present)
        self.assertEqual(len(images), 1)

    def test_image_metadata_is_included_in_assessment(self):
        data = replace_part(workbook_with_image(), "xl/drawings/drawing1.xml",
                            lambda value: value.replace(b'name="Image 1"', b'name="Jane Example"'))
        text, _ = extract_document_for_assessment("report.xlsx", data, assessment_images=[])
        self.assertIn("Jane Example", text)

    def test_standard_office_picture_rendering_extensions_are_supported(self):
        extension = (
            b'<a:extLst><a:ext uri="{28A0092B-C50C-407E-A947-70E740481C1C}">'
            b'<a14:useLocalDpi xmlns:a14="http://schemas.microsoft.com/office/drawing/2010/main" '
            b'val="0"/></a:ext></a:extLst>')
        data = replace_part(
            workbook_with_image(), "xl/drawings/drawing1.xml",
            lambda value: value.replace(b'r:embed="rId1"/>',
                                        b'r:embed="rId1">' + extension + b"</a:blip>"))
        with ZipFile(io.BytesIO(data)) as archive:
            self.assertIn(extension, archive.read("xl/drawings/drawing1.xml"))
        images = []
        extract_document_for_assessment("report.xlsx", data, assessment_images=images)
        self.assertEqual(len(images), 1)

    def test_damaged_and_external_images_are_not_silently_ignored(self):
        cases = [
            replace_part(workbook_with_image(), "xl/media/image1.png", lambda _: b"invalid image"),
            replace_part(workbook_with_image(), "xl/drawings/_rels/drawing1.xml.rels",
                         lambda value: value.replace(b'Type=', b'TargetMode="External" Type=')),
            replace_part(workbook_with_image(), "xl/drawings/_rels/drawing1.xml.rels",
                         lambda value: value.replace(b"image1.png", b"missing.png")),
            replace_part(workbook_with_image(), "xl/drawings/drawing1.xml",
                         lambda value: value.replace(b"<pic>", b"<sp>").replace(b"</pic>", b"</sp>")),
        ]
        for data in cases:
            with self.subTest(case=cases.index(data)), self.assertRaises(IncompleteContent):
                extract_document_for_assessment("report.xlsx", data, assessment_images=[])

    def test_chart_is_not_mistaken_for_a_decorative_image(self):
        workbook = load_workbook(io.BytesIO(workbook_with_image()))
        chart = BarChart()
        chart.add_data(Reference(workbook.active, min_col=1, min_row=2, max_row=2))
        workbook.active.add_chart(chart, "E1")
        output = io.BytesIO()
        workbook.save(output)
        workbook.close()
        with self.assertRaisesRegex(IncompleteContent, "unsupported drawing"):
            extract_document_for_assessment("report.xlsx", output.getvalue(), assessment_images=[])

    def test_embedded_objects_and_links_still_require_review(self):
        for part in ("xl/embeddings/object.bin", "xl/externalLinks/externalLink1.xml",
                     "xl/activeX/activeX1.bin"):
            with self.subTest(part=part):
                output = io.BytesIO()
                with ZipFile(io.BytesIO(workbook_with_image())) as source, ZipFile(output, "w") as target:
                    for entry in source.infolist():
                        target.writestr(entry, source.read(entry))
                    target.writestr(part, b"unsupported")
                with self.assertRaisesRegex(IncompleteContent, "unsupported"):
                    extract_document_for_assessment("report.xlsx", output.getvalue(), assessment_images=[])

    def test_nested_email_office_images_use_the_same_assessment_collection(self):
        from test_word_image_assessment import word_with_image

        child = EmailMessage()
        child.set_content("See both documents.")
        for name, data in (("totals.xlsx", workbook_with_image()), ("notes.docx", word_with_image())):
            child.add_attachment(data, maintype="application", subtype="octet-stream", filename=name)
        message = EmailMessage()
        message.set_content("Forwarded.")
        message.add_attachment(child)
        images = []
        text = extract_bytes("email.eml", message.as_bytes(), assessment_images=images)
        self.assertEqual(len(images), 2)
        self.assertIn("Routine service totals.", text)
        self.assertIn("A routine meeting.", text)

    def test_text_redaction_preserves_raw_images_and_drawings(self):
        from redact_working_copy import redact

        data = workbook_with_image("Jane Example attended.", hidden_image=True)
        output = redact("report.xlsx", data, ["Jane Example"], allow_excel_images=True)
        text, _ = extract_document_for_assessment("report.xlsx", output, assessment_images=[])
        self.assertIn("[REDACTED] attended.", text)
        self.assertNotIn("Jane Example", text)
        self.assertEqual(office_media_bytes(output, "xl"), office_media_bytes(data, "xl"))
        workbook = load_workbook(io.BytesIO(output))
        try:
            self.assertEqual(workbook["History"].sheet_state, "hidden")
            self.assertEqual(len(workbook["History"]._images), 1)
        finally:
            workbook.close()


if __name__ == "__main__":
    unittest.main()
