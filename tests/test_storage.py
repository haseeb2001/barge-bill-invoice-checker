from datetime import datetime
from decimal import Decimal
from unittest import TestCase

from core.storage import storage_lines


class StorageCheckTest(TestCase):
    def test_uses_fleet_time_and_storage_free_days(self):
        config = {
            "storage": {"free_days": 1, "rate_per_day": "400"},
            "time_counting": {"day_hours": 24, "part_day_is_full": True},
            "holidays": ["2026-07-04"],
        }
        line = {
            "barge": "TEST",
            "fleet_in": datetime(2026, 7, 3, 7),
            "fleet_out": datetime(2026, 7, 5, 8),
            "days": 2,
            "rate": Decimal("400"),
            "amount": Decimal("800"),
        }
        invoice = {
            "number": "DS-TEST",
            "date": datetime(2026, 7, 6),
            "contract": "51207",
            "total": line["amount"],
            "lines": [line],
        }
        record, = storage_lines(invoice, "storage.pdf", config)
        self.assertEqual(record["calculated_total_days"], 3)
        self.assertEqual(record["calculated_net_days"], 2)
        self.assertEqual(record["calculated_storage"], Decimal("800"))
        self.assertTrue(record["Satisfied"])

        line["fleet_out"] = datetime(2026, 7, 3, 6)
        record, = storage_lines(invoice, "storage.pdf", config)
        self.assertIsNone(record["Satisfied"])
        self.assertIsNone(record["calculated_storage"])
        self.assertIn("Fleet out precedes fleet in.", record["calculation_error"])
