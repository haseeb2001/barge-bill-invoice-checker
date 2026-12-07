from decimal import Decimal
from unittest import TestCase

from core.dashboard import combine_charge_totals, summarize_dashboard


class CombinedChargesTest(TestCase):
    def test_disputes_full_duplicate_once_and_keeps_other_charge_differences(self):
        row = {
            "number": "DS-1",
            "printed_total": Decimal("620"),
            "calculated_total": Decimal("500"),
            "amount_field": "calculated_storage",
            "duplicate_lines": [{"amount": Decimal("400"), "calculated_storage": Decimal("300")}],
        }
        summary = summarize_dashboard([row], None, None, None)
        self.assertEqual(summary["pdf_billed"], Decimal("620"))
        self.assertEqual(summary["owed"], Decimal("200"))
        self.assertEqual(summary["disputes"], {"DS-1": Decimal("420")})

        summary = summarize_dashboard([{**row, "status": "Needs review"}], None, None, None)
        self.assertIsNone(summary["owed"])
        self.assertEqual(summary["dispute_total"], Decimal("400"))

        summary = summarize_dashboard([{
            **row, "duplicate_lines": [], "credited_duplicates": row["duplicate_lines"],
        }], None, None, None)
        self.assertEqual(summary["owed"], Decimal("200"))
        self.assertEqual(summary["disputes"], {"DS-1": Decimal("20")})

    def test_combines_separate_charge_types_and_preserves_dispute_scope(self):
        def charge(number, billed, calculated):
            return {
                "number": number,
                "printed_total": Decimal(billed),
                "calculated_total": Decimal(calculated) if calculated is not None else None,
            }

        sections = [
            [charge("FR-1", "100", "90"), charge("FR-1", "100", "90")],
            [charge("FR-1", "20", "25")],
            [charge("DA-1", "30", "25")],
            [charge("DS-1", "40", None)],
        ]
        summaries = [summarize_dashboard(rows, None, None, None) for rows in sections]
        self.assertEqual(combine_charge_totals(summaries), {
            "pdf_billed": Decimal("190"),
            "owed": Decimal("140"),
            "dispute_total": Decimal("15"),
            "pdf_count": 4,
            "checked_count": 3,
        })
