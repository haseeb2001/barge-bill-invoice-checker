from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

from core.extract import PDFReadError, PDFTextError, extract_pdf_with_pdfplumber


class ExtractTextTest(TestCase):
    def test_invalid_pdf_fails_before_saving_artifacts(self):
        with TemporaryDirectory() as output, patch("core.extract._ocr_page") as ocr:
            with self.assertRaises(PDFReadError):
                extract_pdf_with_pdfplumber(b"not a PDF", "invalid.pdf", output)
            ocr.assert_not_called()
            self.assertEqual(list(Path(output).iterdir()), [])

    def test_ocr_runs_only_on_sparse_pages(self):
        native = SimpleNamespace(extract_text=lambda: "A" * 50, width=612, height=792)
        scan = SimpleNamespace(extract_text=lambda: " ", width=612, height=792)
        with (
            TemporaryDirectory() as output,
            patch("core.extract.pdfplumber.open") as open_pdf,
            patch("core.extract._ocr_page", return_value="Recognized invoice text") as ocr,
        ):
            open_pdf.return_value.__enter__.return_value.pages = [native, scan]
            result = extract_pdf_with_pdfplumber(b"sample", "mixed.pdf", output)
            ocr.assert_called_once_with(b"sample", 1)
            self.assertEqual([page["method"] for page in result["pages"]], ["text", "ocr"])
            self.assertTrue(result["used_ocr"])

    def test_empty_ocr_fails_before_saving_extraction_artifacts(self):
        page = SimpleNamespace(extract_text=lambda: " \n ", width=612, height=792)
        with (
            TemporaryDirectory() as output,
            patch("core.extract.pdfplumber.open") as open_pdf,
            patch("core.extract._ocr_page", return_value=" \n "),
        ):
            open_pdf.return_value.__enter__.return_value.pages = [page]
            with self.assertRaises(PDFTextError) as failure:
                extract_pdf_with_pdfplumber(b"", "scan.pdf", output)
            self.assertEqual(str(failure.exception), "Page 1: OCR returned no text.")
            self.assertEqual(list(Path(output).iterdir()), [])
