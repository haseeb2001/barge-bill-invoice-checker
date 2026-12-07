from datetime import datetime
from decimal import Decimal
from unittest import TestCase

from core.client_fuel import summarize_client_fuel
from core.config import load_config
from core.parse_fields import FREIGHT_TYPE


def freight(number, period, tons):
    line = {"source_line": 1, "barge": number, "billed_tons": Decimal(tons)}
    return {
        "invoice_type": FREIGHT_TYPE,
        "invoice": {
            "number": number, "contract": "51219", "date": datetime.fromisoformat(f"{period}-06"),
            "lines": [line, {**line, "source_line": 2, "ref_code": "Escalator"}],
        },
    }


class ClientFuelTest(TestCase):
    def setUp(self):
        self.rules = load_config()["jobs"]["51219"]["fuel"]

    def test_zero_month_counts_and_cap_is_partial_even_when_earlier_month_is_hidden(self):
        reviews = [
            freight("FR-3", "2026-07", "3000"),
            freight("FR-1", "2026-05", "50000"),
            freight("FR-2", "2026-06", "38000"),
            freight("FR-4", "2026-08", "1000"),
        ]
        rates = {"2026-05": "6", "2026-06": "4.90", "2026-07": "5.645", "2026-08": "4.155"}
        rows, pending = summarize_client_fuel(reviews, "51219", self.rules, rates, {"2026-07", "2026-08"}, set())
        self.assertEqual(pending, 0)
        self.assertEqual([row["client_total"] for row in rows], [Decimal("1600.00"), Decimal("0.00")])
        self.assertEqual([len(row["fuel_sources"]) for row in rows], [1, 1])
        july = rows[0]["fuel_sources"][0]
        self.assertEqual((july["tons"], july["eligible"], july["cap_used"]), (
            Decimal("3000"), Decimal("2000"), Decimal("40000"),
        ))

    def test_boundaries_and_credit(self):
        periods = ["2026-06", "2026-07", "2026-08"]
        reviews = [freight(f"FR-{i}", period, "1000") for i, period in enumerate(periods)]
        rates = dict(zip(periods, ("4.655", "5.145", "4.155")))
        rows, pending = summarize_client_fuel(reviews, "51219", self.rules, rates, set(periods), set())
        self.assertEqual(pending, 0)
        self.assertEqual([row["client_total"] for row in rows], [
            Decimal("0.00"), Decimal("0.00"), Decimal("-800.00"),
        ])

    def test_missing_index_reserves_known_tons_without_billing_them(self):
        reviews = [freight("FR-1", "2026-06", "38000"), freight("FR-2", "2026-07", "3000")]
        rows, pending = summarize_client_fuel(
            reviews, "51219", self.rules, {"2026-07": "5.645"}, {"2026-06", "2026-07"}, set(),
        )
        self.assertEqual(pending, 1)
        self.assertEqual([(row["month"], row["client_total"]) for row in rows], [("2026-07", Decimal("1600.00"))])
