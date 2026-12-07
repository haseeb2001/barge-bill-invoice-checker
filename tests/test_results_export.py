from decimal import Decimal
from io import BytesIO
from unittest import TestCase

from openpyxl import load_workbook

from core.client_fuel import FUEL_ADJUSTMENT
from core.config import load_config
from core.parse_fields import DEMURRAGE_TYPE, STORAGE_TYPE
from core.results_export import TEMPLATE, client_billing_results, export_results, invoice_line_results


class ResultsExportTest(TestCase):
    def test_client_billing_exports_idle_time_marked_up_fuel_and_signed_adjustments(self):
        def amount(kind, value):
            return {"month": "2026-06", "kind": kind, "client_total": Decimal(value)}

        client_billing = {
            "51207": {"rows": [amount(DEMURRAGE_TYPE, "330.00"), amount(STORAGE_TYPE, "440.00"),
                               amount("Fuel Escalator", "55.50")]},
            "51219": {"rows": [amount(STORAGE_TYPE, "400.00"), amount(FUEL_ADJUSTMENT, "-125.20")],
                      "fuel_pending": 1},
        }
        rows = client_billing_results(load_config()["jobs"], ["2026-06", "2026-08"], client_billing)
        workbook = load_workbook(BytesIO(export_results([], rows)))
        sheet = workbook["Client billing"]
        records = list(sheet.values)
        self.assertEqual(records[0], ("Job", "Month", "Idle time ($)", "Fuel ($)", "Total ($)", "Reason"))
        self.assertEqual([row[1] for row in records[1:]], ["2026-06", "2026-08"] * 3)
        self.assertEqual(records[1][:5], ("3108.002 Sabine Pass", "2026-06", 770, 55.5, 825.5))
        self.assertIn("10% markup", records[1][5])
        self.assertEqual(records[3][:5], ("3115.006 Ascension", "2026-06", 400, -125.2, 274.8))
        self.assertIn("Fuel credit to the client.", records[3][5])
        self.assertEqual(records[4][2:5], (0, None, None))
        self.assertIn("awaiting verification", records[4][5])
        self.assertEqual(records[6][:5], ("3120.001 Tensas", "2026-08", 0, 0, 0))
        self.assertEqual(sheet["D4"].number_format, "#,##0.00")
        self.assertEqual(list(workbook["Problems"].values), list(load_workbook(TEMPLATE)["Problems"].values))

    def test_recombines_freight_rows_in_printed_order_and_keeps_template_tabs(self):
        def line(source, amount, expected, **fields):
            return {"source_line": source, "barge": "BAR1", "amount": Decimal(amount),
                    "checked_amount": Decimal(expected) if expected is not None else None,
                    "issues": [], **fields}

        def charge(lines, **fields):
            return {"review_id": "test", "number": "FR-1", "checked_lines": lines,
                    "amount_field": "checked_amount", "status": "Matches contract", "duplicate_lines": [],
                    "credit_memos": {}, **fields}

        rows, pending = invoice_line_results({
            "Freight": [charge([line(11, "120.00", "120.00"), line(25, "30.00", None), line(30, "50.00", "50.00")])],
            "Fuel Escalator": [charge([line(12, "40.00", "35.00", issues=["Printed rate differs."]),
                                       line(31, "10.00", "12.00")])],
            "Storage": [{**charge([line(7, "400.00", "400.00", barge="=1+1")]),
                         "review_id": "storage", "number": "DS-1", "credit_memos": {7: "CM-1"}}],
        })
        self.assertEqual(pending, 1)
        self.assertEqual([row[1] for row in rows], [1, 2, 4, 5, 1])
        self.assertEqual(rows[1][3:], (Decimal("40.00"), "Dispute", Decimal("35.00"), "Printed rate differs."))
        self.assertEqual(rows[3][3:], (
            Decimal("10.00"), "Accept", Decimal("10.00"), "Billed amount is below the contract charge.",
        ))
        self.assertEqual(rows[-1][3:], (
            Decimal("400.00"), "Accept", Decimal("400.00"), "Duplicate charge covered by credit memo CM-1.",
        ))

        workbook = load_workbook(BytesIO(export_results(rows)))
        original = load_workbook(TEMPLATE)
        self.assertEqual(workbook.sheetnames, ["Invoice lines", "Client billing", "Problems"])
        for name in workbook.sheetnames[1:]:
            self.assertEqual(list(workbook[name].values), list(original[name].values))
        sheet = workbook["Invoice lines"]
        self.assertEqual(tuple(cell.value for cell in sheet[1]), (
            "Invoice", "Line", "Barge", "Billed ($)", "Decision", "Owed ($)", "Reason",
        ))
        self.assertEqual((sheet["D3"].value, sheet["F3"].value, sheet["F3"].number_format), (40, 35, "#,##0.00"))
        self.assertEqual((sheet["C6"].value, sheet["C6"].data_type), ("=1+1", "s"))
        decision_list, = sheet.data_validations.dataValidation
        self.assertEqual(decision_list.formula1, '"Accept,Dispute"')

    def test_exports_duplicate_and_overlap_with_existing_adjustments(self):
        duplicate = {"source_line": 8, "barge": "BAR1", "amount": Decimal(600), "calculated_demurrage": Decimal(600)}
        overlap = {**duplicate, "source_line": 9, "overlap_cost": Decimal(300), "issues": ["Overlaps storage."]}
        charge = {"review_id": "test", "number": "DA-1", "checked_lines": [duplicate, overlap],
                  "amount_field": "calculated_demurrage", "status": "Review discrepancy", "duplicate_lines": [duplicate],
                  "repeat_matches": {8: {"original": "DA-EARLIER"}}, "credit_memos": {}}
        rows, pending = invoice_line_results({"Demurrage": [charge]})
        self.assertEqual(pending, 0)
        self.assertEqual([row[4:] for row in rows], [
            ("Dispute", Decimal(0), "Duplicate charge already billed on DA-EARLIER."),
            ("Dispute", Decimal(300), "Overlaps storage."),
        ])
