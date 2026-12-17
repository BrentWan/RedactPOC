import io
import unittest
from email.message import EmailMessage
from zipfile import ZipFile

from PIL import Image

from extract_content import IncompleteContent, MAX_BYTES, MAX_TEXT, extract_bytes
from powerpoint_document import sanitize_powerpoint_copy
from redact_email import redact_email
from redact_working_copy import redact


ART = "http://schemas.openxmlformats.org/drawingml/2006/main"
PPT = "http://schemas.openxmlformats.org/presentationml/2006/main"
REL = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
PKG = "http://schemas.openxmlformats.org/package/2006/relationships"


def powerpoint_fixture(*, image=False, private_parts=False, slide_text="Jane Example attended.",
                       notes_text="Private notes."):
    parts = {
        "[Content_Types].xml": (
            '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
            + ('<Default Extension="bin" '
               'ContentType="application/vnd.openxmlformats-officedocument.presentationml.printerSettings"/>'
               if private_parts else "") + "</Types>").encode(),
        "_rels/.rels": (f'<Relationships xmlns="{PKG}">' + (
            f'<Relationship Id="t" Type="{REL}/thumbnail" Target="docProps/thumbnail.jpeg"/>'
            if private_parts else "") + "</Relationships>").encode(),
        "ppt/presentation.xml": f'<p:presentation xmlns:p="{PPT}"/>'.encode(),
        "ppt/_rels/presentation.xml.rels": (f'<Relationships xmlns="{PKG}">' + (
            f'<Relationship Id="p" Type="{REL}/printerSettings" Target="printerSettings/printerSettings1.bin"/>'
            if private_parts else "") + "</Relationships>").encode(),
        "ppt/slides/slide1.xml": (
            f'<p:sld xmlns:p="{PPT}" xmlns:a="{ART}" xmlns:r="{REL}">'
            f'<p:sp><a:p><a:r><a:t>{slide_text}</a:t></a:r></a:p></p:sp>'
            + ('<p:pic><a:blip r:embed="img"/></p:pic>' if image else "")
            + "</p:sld>").encode(),
        "ppt/notesSlides/notesSlide1.xml": (
            f'<p:notes xmlns:p="{PPT}" xmlns:a="{ART}"><a:p><a:r><a:t>{notes_text}'
            '</a:t></a:r></a:p></p:notes>').encode(),
    }
    if private_parts:
        parts["ppt/printerSettings/printerSettings1.bin"] = b"private printer information"
        parts["docProps/thumbnail.jpeg"] = b"cached image"
    if image:
        stream = io.BytesIO()
        Image.new("RGB", (4, 4), "white").save(stream, "PNG")
        parts["ppt/media/image1.png"] = stream.getvalue()
        parts["ppt/slides/_rels/slide1.xml.rels"] = (
            f'<Relationships xmlns="{PKG}"><Relationship Id="img" '
            f'Type="{REL}/image" Target="../media/image1.png"/></Relationships>').encode()
    result = io.BytesIO()
    with ZipFile(result, "w") as archive:
        for path, content in parts.items():
            archive.writestr(path, content)
    return result.getvalue()


def replace_powerpoint_part(data, path, transform):
    output = io.BytesIO()
    with ZipFile(io.BytesIO(data)) as original, ZipFile(output, "w") as target:
        for entry in original.infolist():
            content = original.read(entry)
            target.writestr(entry, transform(content) if entry.filename == path else content)
    return output.getvalue()


class PowerPointTests(unittest.TestCase):
    def test_slide_and_notes_are_assessed_and_redacted(self):
        source = powerpoint_fixture(notes_text="Jane Example requested medication.")
        text = extract_bytes("report.pptx", source)
        self.assertIn("Jane Example attended.", text)
        self.assertIn("Jane Example requested medication.", text)
        output = redact("report.pptx", source, ["jane example"])
        text = extract_bytes("report.pptx", output)
        self.assertIn("[REDACTED] attended.", text)
        self.assertIn("[REDACTED] requested medication.", text)
        self.assertNotIn("Jane Example", text)

    def test_images_must_be_assessed_and_are_preserved(self):
        data = powerpoint_fixture(image=True)
        with self.assertRaisesRegex(IncompleteContent, "images require image assessment"):
            extract_bytes("report.pptx", data)
        images = []
        extract_bytes("report.pptx", data, assessment_images=images)
        output = redact("report.pptx", data, ["jane example"], allow_powerpoint_images=True)
        actual = []
        extract_bytes("report.pptx", output, assessment_images=actual)
        self.assertEqual(images, actual)
        with ZipFile(io.BytesIO(data)) as source, ZipFile(io.BytesIO(output)) as redacted:
            self.assertEqual(source.read("ppt/media/image1.png"), redacted.read("ppt/media/image1.png"))

    def test_hidden_slide_table_and_split_runs_are_not_skipped(self):
        data = powerpoint_fixture()
        data = replace_powerpoint_part(
            data, "ppt/slides/slide1.xml",
            lambda value: value.replace(b'<p:sld ', b'<p:sld show="0" ').replace(
                b"Jane Example attended.",
                b"Jane </a:t></a:r><a:r><a:t>Example attended.").replace(
                    b"</p:sld>",
                    b'<a:graphicData uri="http://schemas.openxmlformats.org/drawingml/2006/table">'
                    b'<a:tbl><a:tr><a:tc><a:txBody><a:p><a:r><a:t>Table text'
                    b'</a:t></a:r></a:p></a:txBody></a:tc></a:tr></a:tbl></a:graphicData></p:sld>'))
        self.assertIn("Table text", extract_bytes("report.pptx", data))
        redacted = redact("report.pptx", data, ["jane example"])
        self.assertIn("[REDACTED] attended.", extract_bytes("report.pptx", redacted))

    def test_metadata_and_hyperlink_targets_are_assessed(self):
        data = powerpoint_fixture(image=True)
        data = replace_powerpoint_part(
            data, "ppt/slides/slide1.xml",
            lambda value: value.replace(b"<p:sp>", b'<p:sp><a:hlinkClick tooltip="Hidden Example"/>'))
        data = replace_powerpoint_part(
            data, "ppt/slides/_rels/slide1.xml.rels",
            lambda value: value.replace(
                b"</Relationships>",
                (f'<Relationship Id="link" Type="{REL}/hyperlink" TargetMode="External" '
                 'Target="https://example.invalid/Private%20Person"/></Relationships>').encode()))
        text = extract_bytes("report.pptx", data, assessment_images=[])
        self.assertIn("Hidden Example", text)
        self.assertIn("Private Person", text)
        with self.assertRaisesRegex(IncompleteContent, "metadata or attributes"):
            redact("report.pptx", data, ["hidden example"], allow_powerpoint_images=True)

    def test_bad_image_link_unsupported_content_and_standalone_first_name_hold(self):
        missing_image = replace_powerpoint_part(
            powerpoint_fixture(image=True), "ppt/slides/_rels/slide1.xml.rels",
            lambda value: value.replace(b"image1.png", b"missing.png"))
        with self.assertRaisesRegex(IncompleteContent, "image content is unavailable"):
            extract_bytes("report.pptx", missing_image, assessment_images=[])
        unsupported = replace_powerpoint_part(
            powerpoint_fixture(), "ppt/slides/slide1.xml",
            lambda value: value.replace(b"</p:sld>", b'<p:oleObj/></p:sld>'))
        with self.assertRaisesRegex(IncompleteContent, "unsupported content"):
            extract_bytes("report.pptx", unsupported)
        with self.assertRaisesRegex(IncompleteContent, "first-name reference"):
            redact("report.pptx", powerpoint_fixture(notes_text="Jane spoke."), ["jane example"])

    def test_private_settings_and_thumbnail_are_safely_removed(self):
        data = powerpoint_fixture(private_parts=True)
        output, count = sanitize_powerpoint_copy(data)
        self.assertEqual(count, 2)
        self.assertIn("Jane Example", extract_bytes("report.pptx", output))
        with ZipFile(io.BytesIO(output)) as archive:
            self.assertNotIn("docProps/thumbnail.jpeg", archive.namelist())
            self.assertNotIn("ppt/printerSettings/printerSettings1.bin", archive.namelist())
            self.assertNotIn(b"printerSettings", archive.read("ppt/_rels/presentation.xml.rels"))
            self.assertNotIn(b"thumbnail", archive.read("_rels/.rels"))
        bad = replace_powerpoint_part(
            data, "ppt/presentation.xml",
            lambda value: value.replace(b"/>", b' other="ppt/printerSettings/printerSettings1.bin"/>'))
        with self.assertRaisesRegex(IncompleteContent, "additional private-part reference"):
            sanitize_powerpoint_copy(bad)
        bad_thumbnail = replace_powerpoint_part(
            data, "ppt/presentation.xml",
            lambda value: value.replace(b"/>", b' other="thumbnail.jpeg"/>'))
        with self.assertRaisesRegex(IncompleteContent, "additional private-part reference"):
            sanitize_powerpoint_copy(bad_thumbnail)

    def test_limits_apply_before_assessment(self):
        with self.assertRaisesRegex(IncompleteContent, "size limit"):
            extract_bytes("report.pptx", b"x" * (MAX_BYTES + 1))
        with self.assertRaisesRegex(IncompleteContent, "text exceeds"):
            extract_bytes("report.pptx", powerpoint_fixture(slide_text="x" * (MAX_TEXT + 1)))

    def test_presentation_attachment_is_extracted_and_redacted(self):
        message = EmailMessage()
        message.set_content("See attachment.")
        message.add_attachment(powerpoint_fixture(), maintype="application", subtype="octet-stream",
                               filename="report.pptx")
        data = message.as_bytes()
        self.assertIn("Jane Example attended.", extract_bytes("mail.eml", data))
        output = redact_email(data, ["jane example"], [], 5)
        self.assertNotIn("Jane Example", extract_bytes("mail.eml", output))

    def test_presentation_attachment_with_thumbnail_is_held(self):
        message = EmailMessage()
        message.set_content("See attachment.")
        message.add_attachment(powerpoint_fixture(private_parts=True), maintype="application",
                               subtype="octet-stream", filename="report.pptx")
        with self.assertRaisesRegex(IncompleteContent, "unsupported binary content|thumbnail"):
            extract_bytes("mail.eml", message.as_bytes())


if __name__ == "__main__":
    unittest.main()
