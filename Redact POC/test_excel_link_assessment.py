import io
import unittest
from email.message import EmailMessage
from unittest.mock import patch
from zipfile import ZipFile

from lxml import etree
from openpyxl import Workbook
from openpyxl.comments import Comment

from excel_link_assessment import inspect_external_workbook
from extract_content import FormulaReport, IncompleteContent, extract_bytes, extract_document_for_assessment
from redact_working_copy import redact
from test_word_image_assessment import replace_part


def workbook_with_external_link():
    workbook = Workbook()
    workbook.active["A1"] = "Routine data"
    workbook.active["A2"] = "=[1]Sheet1!A1"
    workbook.active["A3"].comment = Comment("A note", "Author")
    output = io.BytesIO()
    workbook.save(output)
    workbook.close()
    data = output.getvalue()
    main = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
    office_rel = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
    package_rel = "http://schemas.openxmlformats.org/package/2006/relationships"
    link_type = office_rel + "/externalLink"
    link_path_type = office_rel + "/externalLinkPath"
    result = io.BytesIO()
    with ZipFile(io.BytesIO(data)) as source, ZipFile(result, "w") as target:
        for info in source.infolist():
            contents = source.read(info)
            if info.filename == "xl/workbook.xml":
                root = etree.fromstring(contents)
                references = etree.Element(f"{{{main}}}externalReferences")
                etree.SubElement(references, f"{{{main}}}externalReference",
                                 {f"{{{office_rel}}}id": "rIdExternal"})
                root.insert(list(root).index(root.find(f"{{{main}}}calcPr")), references)
                names = root.find(f"{{{main}}}definedNames")
                etree.SubElement(names, f"{{{main}}}definedName", name="LinkedName").text = "[1]Sheet1!$A$1"
                contents = etree.tostring(root)
            elif info.filename == "xl/_rels/workbook.xml.rels":
                root = etree.fromstring(contents)
                etree.SubElement(root, f"{{{package_rel}}}Relationship", Id="rIdExternal",
                                 Type=link_type, Target="externalLinks/externalLink1.xml")
                contents = etree.tostring(root)
            elif info.filename == "[Content_Types].xml":
                root = etree.fromstring(contents)
                etree.SubElement(root, "{http://schemas.openxmlformats.org/package/2006/content-types}Override",
                                 PartName="/xl/externalLinks/externalLink1.xml",
                                 ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.externalLink+xml")
                contents = etree.tostring(root)
            target.writestr(info, contents)
        target.writestr("xl/externalLinks/externalLink1.xml", f'''
            <externalLink xmlns="{main}" xmlns:r="{office_rel}">
              <externalBook r:id="rId1">
                <sheetNames><sheetName val="Sheet1"/></sheetNames>
                <sheetDataSet><sheetData sheetId="0"><row r="1">
                  <cell r="A1" t="str"><v>Cached person text</v></cell>
                </row></sheetData></sheetDataSet>
              </externalBook>
            </externalLink>''')
        target.writestr("xl/externalLinks/_rels/externalLink1.xml.rels", f'''
            <Relationships xmlns="{package_rel}">
              <Relationship Id="rId1" Type="{link_path_type}" Target="file:///C:/other.xlsx" TargetMode="External"/>
            </Relationships>''')
    return result.getvalue()


class ExternalWorkbookTests(unittest.TestCase):
    def test_explicit_opt_in_inspects_cache_and_comment_without_fetching_link(self):
        data = workbook_with_external_link()
        with self.assertRaisesRegex(IncompleteContent, "unsupported embedded or external"):
            extract_document_for_assessment("report.xlsx", data, ignore_formulas=True, assessment_images=[])
        report = FormulaReport()
        with patch("urllib.request.urlopen", side_effect=AssertionError("External fetch attempted")):
            text, unverified = extract_document_for_assessment(
                "report.xlsx", data, ignore_formulas=True, assessment_images=[],
                formula_report=report, allow_external_links=True)
        self.assertIn("Cached person text", text)
        self.assertIn("LinkedName", text)
        self.assertIn("A note", text)
        self.assertIn("Sheet1!A1", text)
        self.assertTrue(report.external_links_present)
        self.assertTrue(unverified)

    def test_unsupported_external_content_and_unpaired_relationship_are_held(self):
        data = workbook_with_external_link()
        changed = (
            replace_part(data, "xl/externalLinks/externalLink1.xml",
                         lambda value: value.replace(b"</externalBook>", b"<ddeLink/></externalBook>")),
            replace_part(data, "xl/externalLinks/_rels/externalLink1.xml.rels",
                         lambda value: value.replace(b'rId1', b'rId2')),
            replace_part(data, "xl/drawings/commentsDrawing1.vml",
                         lambda value: value.replace(b'ObjectType="Note"', b'ObjectType="Button"')),
        )
        for item in changed:
            with self.subTest(case=changed.index(item)), self.assertRaises(IncompleteContent):
                inspect_external_workbook(item)

    def test_linked_attachment_and_name_redaction_are_still_held(self):
        data = workbook_with_external_link()
        message = EmailMessage()
        message.set_content("See the workbook.")
        message.add_attachment(data, maintype="application", subtype="octet-stream", filename="report.xlsx")
        with self.assertRaises(IncompleteContent):
            extract_bytes("message.eml", message.as_bytes(), ignore_excel_formulas=True, assessment_images=[])
        with self.assertRaises(IncompleteContent):
            redact("report.xlsx", data, ["person"], ignore_excel_formulas=True)


if __name__ == "__main__":
    unittest.main()
