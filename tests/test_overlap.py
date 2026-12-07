from datetime import datetime, timedelta
from decimal import Decimal
from unittest import TestCase

from core.config import load_config
from core.dashboard import charge_totals
from core.overlap import check_demurrage_overlaps


class StorageOverlapTest(TestCase):
    def test_recalculates_free_time_from_fleet_out_for_the_nearest_trip(self):
        config = load_config()
        day = timedelta(days=1)
        start = datetime(2026, 6, 19, 7)
        placement = start + day
        end = placement + 2 * day + timedelta(hours=5)
        line = {
            "invoice_number": "DS-1", "source_line": 5, "barge": "BAR1", "contract": "51207",
            "fleet_in": start, "fleet_out": end, "filename": "storage.pdf",
        }
        trip = {
            "invoice_number": "DA-1", "source_line": 10, "barge": "bar1", "contract": "51207",
            "filename": "demurrage.pdf", "invoice_date": end,
            "orig_place": start - 12 * day, "orig_release": start - 9 * day,
            "dest_place": placement, "dest_release": placement + 7 * day,
            "net_days": 2, "calculated_net_days": 2, "amount": Decimal("600"),
        }
        earlier = {**trip, "invoice_number": "DA-OLD", "dest_place": start - timedelta(hours=2)}
        self.assertEqual(check_demurrage_overlaps([line], [{**trip, "contract": "51219"}], config), {})
        self.assertEqual(check_demurrage_overlaps(
            [{**line, "fleet_out": placement}], [trip], config,
        ), {})
        self.assertEqual(check_demurrage_overlaps(
            [{**line, "fleet_out": placement + timedelta(hours=1)}], [trip], config,
        ), {})

        overlap = check_demurrage_overlaps([line], [earlier, trip], config)["DA-1", 10]
        self.assertEqual(overlap["invoice"], "DS-1")
        self.assertEqual(overlap["fleet_out"], end)
        self.assertEqual(overlap["duration"], timedelta(hours=53))
        self.assertEqual(overlap["days"], 2)
        self.assertEqual(overlap["net_days"], 0)
        self.assertEqual(charge_totals({
            "printed_total": Decimal("600"), "calculated_total": Decimal("600"),
            "overlap_adjustment": overlap["cost"],
        }), (Decimal("0"), Decimal("600")))
