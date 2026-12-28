"""PDF reader dependency failures, with no optional packages or private files required."""
import contextlib
import io
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from pypdf.errors import DependencyError, PdfReadError

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
from kai import pdfshim  # noqa: E402


class PdfCapabilityTest(unittest.TestCase):
    def test_doctor_reports_the_optional_reader_without_verifying_execution(self):
        from kai import report

        info = report._capabilities()["pdf_text_fallback"]
        self.assertEqual(info["package"], "pymupdf")
        self.assertEqual(info["extra"], "render-pymupdf")
        self.assertFalse(info["execution_verified"])


class PdfDependencyTest(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.src, self.dest = root / "part.pdf", root / "out.txt"
        self.src.write_bytes(b"%PDF-1.7 synthetic")
        self.cache = root / "cache"
        self.enterContext(mock.patch.object(pdfshim, "CACHE_ROOT", self.cache))
        self.reader = self.enterContext(mock.patch.object(pdfshim, "_reader",
                                                         side_effect=DependencyError("missing dependency")))
        self.backend = mock.MagicMock(PDF_PERM_COPY=16)
        self.enterContext(mock.patch.dict(sys.modules, {"pymupdf": self.backend}))
        self.doc = self.backend.open.return_value.__enter__.return_value
        self.doc.is_pdf, self.doc.needs_pass, self.doc.is_encrypted = True, False, False
        self.doc.permissions, self.doc.page_count = self.backend.PDF_PERM_COPY, 3
        self.doc.get_page_text.side_effect = lambda index: ["one", "two", "three"][index]
        self.out = self.enterContext(contextlib.redirect_stdout(io.StringIO()))
        self.err = self.enterContext(contextlib.redirect_stderr(io.StringIO()))

    def test_cached_text_preserves_mixed_line_endings(self):
        text = "A\rB\r\nC\nD Ω"
        self.reader.side_effect = None
        for flags in ([], ["-layout"]):
            with self.subTest(flags=flags):
                page = mock.Mock()
                page.extract_text.return_value = text
                self.reader.return_value.pages = [page]
                for _ in range(2):
                    with contextlib.redirect_stdout(io.StringIO()) as output:
                        self.assertEqual(pdfshim.pdftotext_main([*flags, str(self.src), "-"]), 0)
                    self.assertEqual(output.getvalue(), text + "\f")
                page.extract_text.assert_called_once()

    def test_dependency_error_uses_optional_reader_for_permitted_pages_only(self):
        self.reader.side_effect = None
        self.reader.return_value.pages.__len__.side_effect = DependencyError("missing dependency")
        rc = pdfshim.pdftotext_main(["-f", "2", "-l", "8", str(self.src), "-"])
        self.assertEqual(rc, 0, self.err.getvalue())
        self.assertEqual(self.out.getvalue(), "two\fthree\f")
        self.assertEqual(pdfshim.pdfinfo_main([str(self.src)]), 0)
        self.assertRegex(self.out.getvalue(), r"Pages:\s+3")
        self.assertEqual(self.doc.get_page_text.call_args_list, [mock.call(1), mock.call(2)])
        self.assertEqual(self.backend.open.return_value.__exit__.call_count, 2)
        self.assertFalse(list(self.cache.rglob("*.*")))

    def test_late_dependency_failure_is_not_cached_as_a_blank_page(self):
        self.reader.side_effect = None
        pages = self.reader.return_value.pages
        pages.__len__.return_value = 3
        pages[0].extract_text.side_effect = DependencyError("missing dependency")
        self.assertEqual(pdfshim.pdftotext_main([str(self.src), "-"]), 0)
        self.assertEqual(self.out.getvalue(), "one\ftwo\fthree\f")
        self.assertFalse(list(self.cache.rglob("*.txt")))

    def test_no_fallback_package_keeps_failure_and_identifies_setup_options(self):
        with mock.patch.dict(sys.modules, {"pymupdf": None}):
            self.assertEqual(pdfshim.pdftotext_main([str(self.src), "-"]), 1)
        self.assertEqual(self.out.getvalue(), "")
        for hint in ("missing dependency", "-WithPyMuPDF", "--with-pymupdf", "AGPL"):
            self.assertIn(hint, self.err.getvalue())

    def test_fallback_requires_a_pdf_open_for_copying_without_a_password(self):
        for attr, value in (("is_pdf", False), ("needs_pass", True), ("is_encrypted", True), ("permissions", 0)):
            with self.subTest(attr=attr), mock.patch.object(self.doc, attr, value):
                self.assertEqual(pdfshim.pdftotext_main([str(self.src), "-"]), 1)
                self.assertEqual(pdfshim.pdfinfo_main([str(self.src)]), 1)
        self.doc.get_page_text.assert_not_called()
        self.assertEqual(self.out.getvalue(), "")

    def test_read_errors_and_layout_do_not_switch_to_plain_text(self):
        self.assertEqual(pdfshim.pdftotext_main(["-layout", str(self.src), "-"]), 1)
        self.reader.side_effect = PdfReadError("bad PDF")
        self.assertEqual(pdfshim.pdftotext_main([str(self.src), "-"]), 1)
        self.backend.open.assert_not_called()
        self.assertEqual(self.out.getvalue(), "")

    def test_failed_fallback_does_not_publish_partial_output(self):
        self.dest.write_text("previous", encoding="utf-8")
        self.doc.get_page_text.side_effect = ["one", ValueError("page failed")]
        self.assertEqual(pdfshim.pdftotext_main([str(self.src), str(self.dest)]), 1)
        self.assertIn("page failed", self.err.getvalue())
        self.assertEqual(self.dest.read_text(encoding="utf-8"), "previous")
        self.assertFalse(list(self.cache.rglob("*.*")))
