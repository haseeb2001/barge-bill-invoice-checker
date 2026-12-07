from datetime import datetime
from decimal import Decimal
from unittest import TestCase

from core.demurrage import demurrage_lines


class DemurrageIssueTest(TestCase):
    def test_distinguishes_cost_and_holiday_discrepancies(self):
        config = {
            "demurrage": {
                "free_days": 1,
                "rate_per_day": "300",
                "sundays_use_free_time": True,
                "holidays_use_free_time": False,
                "holidays_charged_after_free_time": False,
            },
            "time_counting": {"day_hours": 24, "part_day_is_full": True},
            "holidays": ["2026-05-25"],
        }
        line = {
            "barge": "TEST",
            "orig_place": datetime(2026, 5, 23, 7),
            "orig_release": datetime(2026, 5, 23, 7),
            "dest_place": datetime(2026, 5, 24, 7),
            "dest_release": datetime(2026, 5, 27, 7),
            "orig_days": 0,
            "dest_days": 3,
            "total_days": 3,
            "rate": Decimal("300"),
        }
        for days, amount, category in (
            (1, Decimal("300"), None),
            (1, Decimal("600"), "Issue in cost calculation."),
            (2, Decimal("600"), "Holiday rule difference."),
        ):
            with self.subTest(days=days, amount=amount):
                invoice = {
                    "number": "DA-TEST",
                    "date": datetime(2026, 6, 1),
                    "contract": "51219",
                    "total": amount,
                    "lines": [{**line, "net_days": days, "amount": amount}],
                }
                record, = demurrage_lines(invoice, "test.pdf", config)
                self.assertEqual(record["Satisfied"], category is None)
                if category:
                    self.assertEqual(len(record["issues"]), 1)
                    self.assertTrue(record["issues"][0].startswith(category))
