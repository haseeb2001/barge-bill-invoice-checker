from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock

from core.parse_fields import FREIGHT_TYPE, parse_freight_row
from core.pdf_preview import find_invoice_rows


class PDFPreviewTest(TestCase):
    def test_finds_grouped_rows_on_each_page_without_guessing_ambiguous_matches(self):
        first = "BAR1 06/11/2026 Escalator $3.70 1500.00 1500.00 $5,550.00"
        second = first.replace("BAR1", "BAR2")
        ambiguous = first.replace("BAR1", "BAR3")

        def text_line(text, top):
            return {"text": text, "x0": 30, "top": top, "x1": 250, "bottom": top + 10}

        page1 = SimpleNamespace(page_number=1, extract_text_lines=Mock(return_value=[
            text_line(first, 30), text_line(ambiguous, 50),
        ]))
        page2 = SimpleNamespace(page_number=2, extract_text_lines=Mock(return_value=[
            text_line(second, 70), text_line(ambiguous, 90),
        ]))
        pdf = SimpleNamespace(pages=[page1, page2])

        self.assertEqual(find_invoice_rows(pdf, [parse_freight_row(text) for text in (first, second, ambiguous)], FREIGHT_TYPE), [
            (1, (30, 30, 250, 40)), (2, (30, 70, 250, 80)),
        ])
        page1.extract_text_lines.assert_called_once_with(return_chars=False)
        page2.extract_text_lines.assert_called_once_with(return_chars=False)
