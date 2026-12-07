from datetime import date
from decimal import Decimal
from unittest import TestCase

from core.charges import charge_line_reason
from core.freight import freight_lines, fuel_escalator_lines


class FreightCheckTest(TestCase):
    def test_escalator_uses_load_month_and_rounds_before_multiplying(self):
        config = {
            "locations": {"origins": {
                "riverbend": {"name": "Riverbend Quarry", "aliases": ["Riverbend Qry"]},
                "ohio_valley": {"name": "Ohio Valley Stone", "aliases": []},
            }},
            "freight": {"min_billed_tons": "1500"},
            "fuel_escalator": {
                "base_price": "2.50", "rate_decimals": 2,
                "gallons_per_ton": {"riverbend": "1.75", "ohio_valley": "1.40"},
            },
        }
        line = {
            "barge": "BAR1", "load_date": date(2026, 6, 30), "ref_code": "Escalator",
            "actual_tons": Decimal("1212.40"), "billed_tons": Decimal("1500"),
            "rate": Decimal("3.69"), "amount": Decimal("5535.00"),
        }
        invoice = {
            "date": date(2026, 7, 6), "origin": "Riverbend Qry",
            "lines": [line, {**line, "ref_code": None}],
        }
        row, = fuel_escalator_lines(invoice, {"2026-06": "4.606", "2026-07": "9.00"}, config)
        self.assertEqual(row["contract_rate"], Decimal("3.69"))
        self.assertEqual(row["contract_charge"], Decimal("5535.00"))
        self.assertTrue(row["Satisfied"])

        invoice["origin"] = "Ohio Valley Stone"
        row, = fuel_escalator_lines(invoice, {"2026-06": "4.606"}, config)
        self.assertEqual(row["contract_rate"], Decimal("2.95"))
        self.assertFalse(row["Satisfied"])
        for index in ("2.50", "2.49"):
            row, = fuel_escalator_lines(invoice, {"2026-06": index}, config)
            self.assertEqual(row["contract_charge"], Decimal("0"))
        row, = fuel_escalator_lines(invoice, {"2026-07": "9.00"}, config)
        self.assertIsNone(row["contract_charge"])
        self.assertIsNone(row["Satisfied"])

    def test_route_aliases_minimum_tons_and_escalator_exclusion(self):
        config = {
            "locations": {
                "origins": {"riverbend": {"name": "Riverbend Quarry", "aliases": ["Riverbend Qry"]}},
                "destinations": {"terminal": {"name": "Gulf Terminal Dock", "aliases": ["Cameron, LA"]}},
            },
            "freight": {
                "min_billed_tons": "1500",
                "routes": [{"origin": "riverbend", "dest": "terminal", "rate_per_ton": "18.45"}],
            },
        }
        line = {
            "barge": "BAR1", "actual_tons": Decimal("1212.40"), "billed_tons": Decimal("1500"),
            "rate": Decimal("18.45"), "amount": Decimal("27675.00"), "ref_code": None,
        }
        invoice = {
            "number": "FR-TEST", "date": date(2026, 7, 6), "contract": "51207",
            "origin": "Riverbend Qry [UM 52]", "destination": "Cameron, LA [GIWW 0.0]",
            "lines": [
                line,
                {**line, "ref_code": " ESCALATOR ", "amount": Decimal("100.00")},
                {**line, "actual_tons": Decimal("1500.10"), "billed_tons": Decimal("1500.10"),
                 "amount": Decimal("27676.85")},
            ],
        }
        low, high = freight_lines(invoice, "freight.pdf", config)
        self.assertEqual(low["calculated_billed_tons"], Decimal("1500"))
        self.assertEqual(high["calculated_billed_tons"], Decimal("1500.10"))
        self.assertEqual(high["calculated_freight"], Decimal("27676.85"))
        self.assertTrue(low["Satisfied"] and high["Satisfied"])
        self.assertEqual(charge_line_reason(low), "1,500.00 minimum tons at $18.45/ton.")
        self.assertEqual(charge_line_reason(high), "1,500.10 actual tons at $18.45/ton.")

        invoice["destination"] = "Unmapped dock"
        unmatched, _ = freight_lines(invoice, "freight.pdf", config)
        self.assertIsNone(unmatched["calculated_freight"])
        self.assertIsNone(unmatched["Satisfied"])
        self.assertIn("Contract route unavailable", unmatched["issues"][0])
