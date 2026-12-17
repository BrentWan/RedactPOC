import os
import tempfile
import unittest
from email.message import EmailMessage

import make_synthetic_corpus as corpus
from email_reader import is_truncated, read_email, walk


class EmailReaderTests(unittest.TestCase):
    def test_eml_fields_and_attachment_names(self):
        with tempfile.TemporaryDirectory() as tmp:
            corpus.OUT = tmp
            corpus.HERE = tmp
            corpus.main()
            path = os.path.join(tmp, "Emails", "Harbour View mailbox", "RE GP review for April Dunning.eml")
            mail = read_email(path)
        self.assertEqual(mail["subject"], "RE: GP review for April Dunning")
        self.assertIn("medication", mail["body"])
        self.assertEqual(mail["attachments"], ["falls log March 2019.xlsx"])

    def test_unsupported_type_rejected(self):
        with self.assertRaises(ValueError):
            read_email("file.docx")

    def _nested(self, levels):
        inner = EmailMessage()
        inner["Subject"] = f"level {levels}"
        inner.set_content("deep text")
        for level in range(levels - 1, -1, -1):
            outer = EmailMessage()
            outer["Subject"] = f"level {level}"
            outer.set_content("text")
            outer.add_attachment(inner)
            inner = outer
        return inner

    def _read_nested(self, levels, max_depth=5):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "n.eml")
            with open(path, "wb") as handle:
                handle.write(bytes(self._nested(levels)))
            return read_email(path, max_depth)

    def test_embedded_emails_read_to_depth_cap(self):
        mail = self._read_nested(5)
        self.assertEqual([m["subject"] for m in walk(mail)], [f"level {i}" for i in range(6)])
        self.assertFalse(is_truncated(mail))

    def test_beyond_cap_is_flagged_not_ignored(self):
        mail = self._read_nested(7)
        self.assertEqual(len(list(walk(mail))), 6)
        self.assertTrue(is_truncated(mail))


if __name__ == "__main__":
    unittest.main()
