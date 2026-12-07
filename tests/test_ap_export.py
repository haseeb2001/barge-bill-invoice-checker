from datetime import date
from decimal import Decimal
from unittest import TestCase
from unittest.mock import patch

from core.ap_export import AP_DISCREPANCIES, MISSING_EVIDENCE, check_ap_references, load_ap
from core.parse_fields import read_contract_number, read_invoice_date, read_invoice_number, read_invoice_total


class APReferenceTest(TestCase):
    def test_attachment_map_flags_shared_missing_and_mismatched_files_per_entry(self):
        template = {
            "APCo": 1, "InvTotal": "100.00", "GrossAmt": "100.00", "InvDate": date(2026, 6, 4),
            "Job": "3108.002", "Description": "Freight",
        }
        mapping = [
            {"UniqueAttchID": "A", "FileName": "SHARED.PDF"},
            {"UniqueAttchID": "B", "FileName": "shared.pdf"},
            {"UniqueAttchID": "C", "FileName": "scan.pdf"},
        ]
        rows = [
            {**template, "APRef": number, "APTrans": entry, "UniqueAttchID": attachment}
            for number, entry, attachment in (
                ("FR-1", 10, "A"), ("FR-1", 11, None), ("FR-2", 12, "B"),
                ("FR-3", 13, "unmapped"), ("FR-4", 14, "C"),
            )
        ]
        with patch("core.ap_export.openpyxl.load_workbook") as loader:
            loader.return_value.sheetnames = ["AP Lines", "Attachment Map"]
            with patch("core.ap_export._read_rows", side_effect=[mapping, rows]):
                invoices, _ = load_ap("sample.xlsx")

        _, problems = check_ap_references(invoices, [
            ("FR-1", "shared.pdf", template["InvDate"], Decimal("100"), None),
            ("FR-2", "correct-but-not-linked.pdf", template["InvDate"], Decimal("100"), None),
        ], failed_filenames=["scan.pdf"])
        shared = [p for p in problems if p["Problem"] == "Attachment shared by multiple AP references"]
        self.assertEqual({p["Invoice number"] for p in shared}, {"FR-1", "FR-2"})
        mismatch, = [p for p in problems if p["Problem"] == "Attached PDF shows a different invoice number"]
        self.assertEqual((mismatch["Invoice number"], mismatch["Printed PDF invoice number"]), ("FR-2", "FR-1"))
        self.assertEqual(mismatch["Category"], AP_DISCREPANCIES)
        missing, = [p for p in problems if p["Problem"] == "No AP attachment"]
        self.assertEqual(missing["AP entry (company / transaction)"], "1 / 11")
        self.assertEqual(missing["Category"], MISSING_EVIDENCE)
        self.assertFalse(any(p["Problem"] == "Can't check · No uploaded PDF with this invoice number" for p in problems))
        self.assertTrue(any(p["Problem"] == "Attachment ID has no filename in Attachment Map" for p in problems))
        self.assertTrue(any(p["Problem"] == "Can't check · Attached PDF invoice number unavailable" for p in problems))

    def test_checks_gross_split_per_entry_without_a_pdf(self):
        line = {
            "APRef": "FR26-1", "APCo": 1, "InvTotal": "100.00", "InvDate": date(2026, 6, 4),
            "Job": "3108.002", "UniqueAttchID": None, "Description": "Freight",
        }
        ap_rows = [
            {**line, "APTrans": 10, "GrossAmt": "40.00"},
            {**line, "APTrans": 10, "GrossAmt": "55.00"},
            {**line, "APTrans": 11, "GrossAmt": "105.00"},
            {**line, "APTrans": 12, "GrossAmt": "100.00"},
            {**line, "APTrans": 13, "GrossAmt": None},
        ]
        with patch("core.ap_export.openpyxl.load_workbook") as loader:
            loader.return_value.sheetnames = ["AP Lines", "Attachment Map"]
            with patch("core.ap_export._read_rows", side_effect=[[], ap_rows]):
                invoices, _ = load_ap("sample.xlsx")

        matched, problems = check_ap_references(invoices, [])
        self.assertEqual(matched, 0)
        split_rows = [row for row in problems if "GrossAmt line sum" in row]
        self.assertEqual(
            [(row["AP entry (company / transaction)"], row["GrossAmt minus InvTotal"]) for row in split_rows],
            [("1 / 10", Decimal("-5.00")), ("1 / 11", Decimal("5.00")), ("1 / 13", None)],
        )

    def test_joins_printed_numbers_and_reports_missing_evidence(self):
        invoices = {
            "CM26-1": {"file": "old-name.pdf", "date": date(2026, 6, 4), "total": Decimal("-600")},
            "DS26-2": {"file": "unavailable.pdf", "date": date(2026, 6, 4), "total": Decimal("400")},
        }
        credit = read_invoice_number("Type: Credit Memo\nBAYOU RIDGE Group Number: CM26-1")
        count, problems = check_ap_references(invoices, [
            (credit, "renamed.pdf", date(2026, 6, 4), read_invoice_total("Credit amount: -$600.00"), None),
            ("DA26-3", "extra.pdf", None, None, None),
            (None, "unreadable.pdf", None, None, None),
        ])
        self.assertEqual(count, 1)
        self.assertEqual(
            [(row["Invoice number"], row["Problem"]) for row in problems],
            [
                ("DA26-3", "PDF has no AP entry"),
                (None, "PDF invoice number unavailable"),
                ("DS26-2", "Can't check · No uploaded PDF with this invoice number"),
            ],
        )

    def test_compares_dates_for_each_matched_ap_entry(self):
        printed = read_invoice_date("Type: Credit Memo\nDate: 06/04/2026").date()
        unreadable = read_invoice_date("Date: 02/31/26")
        self.assertIsNone(unreadable)
        invoices = {
            "CM26-1": {
                "date": printed,
                "total": Decimal("-600"),
                "entry_dates": {(1, 10): printed, (1, 11): date(2026, 6, 5), (1, 12): None},
                "entry_totals": {(1, 10): Decimal("-600"), (1, 11): Decimal("-600"), (1, 12): Decimal("-600")},
            },
            "FR26-2": {"date": printed, "total": Decimal("500")},
        }
        count, problems = check_ap_references(invoices, [
            ("CM26-1", "credit.pdf", printed, Decimal("-600"), None),
            ("FR26-2", "unreadable.pdf", unreadable, Decimal("500"), None),
        ])
        self.assertEqual(count, 2)
        self.assertEqual([row["Problem"] for row in problems], [
            "AP invoice date differs from PDF",
            "AP invoice date missing or invalid",
            "Can't check · PDF invoice date unavailable",
        ])
        self.assertEqual(problems[0]["AP entry (company / transaction)"], "1 / 11")
        self.assertEqual(problems[0]["PDF invoice date"], date(2026, 6, 4))

    def test_compares_full_printed_total_with_each_ap_entry(self):
        printed = read_invoice_total("Subtotal: $27,600.00\nTotal: 1500.00 $33,135.00")
        self.assertEqual(printed, Decimal("33135.00"))
        invoice_date = date(2026, 6, 4)
        invoices = {"FR26-1": {
            "date": invoice_date,
            "total": printed,
            "entry_dates": {(1, 10): invoice_date, (1, 11): invoice_date},
            "entry_totals": {(1, 10): printed, (1, 11): Decimal("27600.00")},
        }}
        _, problems = check_ap_references(invoices, [("FR26-1", "freight.pdf", invoice_date, printed, None)])
        self.assertEqual(len(problems), 1)
        self.assertEqual(problems[0]["Problem"], "AP invoice total differs from PDF")
        self.assertEqual(problems[0]["AP entry (company / transaction)"], "1 / 11")
        self.assertEqual(problems[0]["AP invoice total"], Decimal("27600.00"))
        self.assertEqual(problems[0]["PDF invoice total"], printed)

    def test_checks_all_jobs_on_each_entry_against_the_pdf_contract(self):
        printed_date = date(2026, 6, 4)
        total = Decimal("100.00")
        entry_jobs = {
            (1, 10): {"3108.002"},
            (1, 11): {"3108.002", "3120.001"},
            (1, 12): {"3108.002", None},
        }
        ap = {"FR26-1": {
            "date": printed_date, "total": total,
            "entry_dates": dict.fromkeys(entry_jobs, printed_date),
            "entry_totals": dict.fromkeys(entry_jobs, total),
            "entry_jobs": entry_jobs,
        }}
        contract = read_contract_number("Contract No.: 51207")
        _, problems = check_ap_references(
            ap, [("FR26-1", "freight.pdf", printed_date, total, contract)], {"51207": {"job": "3108.002"}},
        )
        self.assertEqual([(r["AP entry (company / transaction)"], r["Problem"]) for r in problems], [
            ("1 / 11", "AP job code differs from PDF contract"),
            ("1 / 12", "AP job code missing"),
        ])
        self.assertEqual(problems[0]["AP job code"], "3108.002, 3120.001")
        self.assertEqual(problems[0]["Expected job code"], "3108.002")
