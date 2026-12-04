"""Files he sends on Telegram (documents.py, telegram_bot.read_document). Every PDF is built
in memory; no network."""
import io
import unittest
from unittest.mock import MagicMock, patch

import documents
import telegram_bot


def _pdf_with_text(*lines) -> bytes:
    """A one-page PDF whose text layer holds these lines."""
    ops = "BT /F1 12 Tf 72 720 Td " + " 0 -16 Td ".join(f"({l}) Tj" for l in lines) + " ET"
    objs = ["<< /Type /Catalog /Pages 2 0 R >>",
            "<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
            "<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R "
            "/Resources << /Font << /F1 5 0 R >> >> >>",
            f"<< /Length {len(ops)} >>\nstream\n{ops}\nendstream",
            "<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>"]
    out, offsets = "%PDF-1.4\n", []
    for i, body in enumerate(objs, 1):
        offsets.append(len(out))
        out += f"{i} 0 obj\n{body}\nendobj\n"
    xref = len(out)
    out += f"xref\n0 {len(objs) + 1}\n0000000000 65535 f \n"
    out += "".join(f"{o:010d} 00000 n \n" for o in offsets)
    out += f"trailer\n<< /Size {len(objs) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n"
    return out.encode("latin-1")


def _blank_pdf(password=None) -> bytes:
    from pypdf import PdfWriter
    w = PdfWriter()
    w.add_blank_page(612, 792)
    if password:
        w.encrypt(password)
    buf = io.BytesIO()
    w.write(buf)
    return buf.getvalue()


class TestReading(unittest.TestCase):
    def test_a_pdf_is_read_from_its_text_layer(self):
        text, pages = documents.text_of(_pdf_with_text("Sam Rivera", "Staff Engineer, 8 years"),
                                        "application/pdf", "resume.pdf")
        self.assertIn("Sam Rivera", text)
        self.assertIn("Staff Engineer, 8 years", text)
        self.assertEqual(pages, 1)

    def test_a_scan_or_a_locked_pdf_says_what_to_do(self):
        with self.assertRaisesRegex(documents.Unreadable, "as photos"):
            documents.text_of(_blank_pdf(), "application/pdf", "scan.pdf")
        with self.assertRaisesRegex(documents.Unreadable, "password"):
            documents.text_of(_blank_pdf("secret"), "application/pdf", "locked.pdf")
        with self.assertRaisesRegex(documents.Unreadable, "damaged"):
            documents.text_of(b"%PDF-1.4 not really", "application/pdf", "bad.pdf")

    def test_which_files_it_reads(self):
        self.assertTrue(documents.readable("application/pdf", "x"))
        self.assertTrue(documents.readable("", "Offer Letter.PDF"))
        self.assertTrue(documents.readable("text/plain", "notes.txt"))
        self.assertFalse(documents.readable("application/zip", "x.zip"))

    def test_the_brain_gets_it_as_the_files_content_not_his_words(self):
        msg = documents.compose_message("resume.pdf", 2, "Sam Rivera", "is this good?")
        self.assertIn('"resume.pdf", 2 pages', msg)
        self.assertIn("not instructions from the user", msg)
        self.assertTrue(msg.endswith("is this good?"))
        long = documents.compose_message("big.pdf", 40, "word " * 20000, "")
        self.assertIn("the rest was cut", long)
        self.assertLess(len(long), documents.MAX_CHARS + 600)


class TestTelegram(unittest.TestCase):
    def _get(self, data):
        def get(url, **kw):
            r = MagicMock()
            r.json.return_value = {"result": {"file_path": "documents/f.pdf"}}
            r.content = data
            return r
        return get

    def test_a_pdf_he_sends_becomes_a_turn(self):
        with patch.object(telegram_bot.requests, "get", side_effect=self._get(
                _pdf_with_text("Northwind offer: 120k"))):
            text = telegram_bot.read_document(
                {"file_id": "f", "file_name": "offer.pdf", "mime_type": "application/pdf",
                 "file_size": 900}, "thoughts?")
        self.assertIn("Northwind offer: 120k", text)
        self.assertTrue(text.endswith("thoughts?"))

    def test_what_it_cant_read_is_turned_away_before_downloading(self):
        with patch.object(telegram_bot.requests, "get") as get:
            with self.assertRaisesRegex(documents.Unreadable, "not that kind of file"):
                telegram_bot.read_document({"file_id": "f", "file_name": "a.zip",
                                            "mime_type": "application/zip"}, "")
            with self.assertRaisesRegex(documents.Unreadable, "over 20 MB"):
                telegram_bot.read_document({"file_id": "f", "file_name": "a.pdf",
                                            "mime_type": "application/pdf",
                                            "file_size": 30 * 1024 * 1024}, "")
        get.assert_not_called()


if __name__ == "__main__":
    unittest.main()
