import io
import unittest
from zipfile import ZipFile

from extract_content import IncompleteContent
from test_word_image_assessment import replace_part, word_with_image
from word_cid_image import remove_cid_image_links
from word_image_assessment import extract_word_for_assessment, word_media_bytes


def word_with_cid_link(text="A routine meeting."):
    data = word_with_image(text)
    with ZipFile(io.BytesIO(data)) as archive:
        xml = archive.read("word/document.xml")
    self_closing = b'r:embed="rId9"'
    if self_closing not in xml:
        raise AssertionError("Synthetic picture relationship changed")
    data = replace_part(data, "word/document.xml", lambda value: value.replace(
        self_closing, self_closing + b' r:link="rId42"'))
    return replace_part(data, "word/_rels/document.xml.rels", lambda value: value.replace(
        b"</Relationships>",
        b'<Relationship Id="rId42" '
        b'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/image" '
        b'Target="cid:picture@example.invalid" TargetMode="External"/></Relationships>'))


class CidImageTests(unittest.TestCase):
    def test_removes_only_cid_link_and_preserves_embedded_image(self):
        data = word_with_cid_link()
        cleaned, count = remove_cid_image_links(data)
        self.assertEqual(count, 1)
        self.assertEqual(word_media_bytes(data), word_media_bytes(cleaned))
        text, images = extract_word_for_assessment(cleaned)
        self.assertIn("A routine meeting.", text)
        self.assertEqual(len(images), 1)
        with ZipFile(io.BytesIO(cleaned)) as archive:
            self.assertNotIn(b"rId42", archive.read("word/document.xml"))
            self.assertNotIn(b"rId42", archive.read("word/_rels/document.xml.rels"))
        self.assertEqual(remove_cid_image_links(cleaned), (cleaned, 0))

    def test_missing_or_unreferenced_replacement_is_held(self):
        data = word_with_cid_link()
        for changed in (
                replace_part(data, "word/document.xml", lambda value: value.replace(b'r:embed="rId9"', b'')),
                replace_part(data, "word/document.xml", lambda value: value.replace(b' r:link="rId42"', b'')),
                replace_part(data, "word/_rels/document.xml.rels",
                             lambda value: value.replace(b"media/image1.png", b"media/missing.png"))):
            with self.subTest(case=changed), self.assertRaises(IncompleteContent):
                remove_cid_image_links(changed)

    def test_non_cid_external_image_is_not_removed(self):
        data = replace_part(word_with_cid_link(), "word/_rels/document.xml.rels",
                            lambda value: value.replace(b"cid:picture@example.invalid",
                                                        b"https://example.invalid/image.png"))
        self.assertEqual(remove_cid_image_links(data), (data, 0))
        with self.assertRaises(IncompleteContent):
            extract_word_for_assessment(data)

    def test_external_image_references_in_other_attributes_are_held(self):
        data = replace_part(word_with_cid_link(), "word/document.xml",
                            lambda value: value.replace(b'r:link="rId42"', b'r:id="rId42"'))
        with self.assertRaises(IncompleteContent):
            remove_cid_image_links(data)

    def test_email_attachment_remains_held(self):
        from email.message import EmailMessage
        from extract_content import extract_bytes

        message = EmailMessage()
        message.set_content("See the document.")
        message.add_attachment(word_with_cid_link(), maintype="application",
                               subtype="octet-stream", filename="document.docx")
        with self.assertRaises(IncompleteContent):
            extract_bytes("message.eml", message.as_bytes(), assessment_images=[])


if __name__ == "__main__":
    unittest.main()
