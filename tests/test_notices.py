from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from core.client_billing import summarize_client_billing
from core.notices import check_trip_notices, load_notices


class NoticeTest(TestCase):
    def test_links_storage_to_its_trip_and_enforces_calendar_deadline(self):
        day = timedelta(days=1)
        release = datetime(2026, 7, 1, 9)
        trip = {
            "invoice_number": "DA-1", "source_line": 5, "barge": "BAR1", "contract": "51219",
            "invoice_date": release, "orig_place": release - 6 * day, "orig_release": release - 4 * day,
            "dest_place": release - 2 * day, "dest_release": release,
        }
        later = {
            **trip, "invoice_number": "DA-2",
            **{field: trip[field] + 20 * day for field in (
                "orig_place", "orig_release", "dest_place", "dest_release",
            )},
        }
        store = {
            "invoice_number": "DS-1", "source_line": 7, "barge": "bar1", "contract": "51219",
            "fleet_in": release - 4 * day, "fleet_out": release - 2 * day,
        }
        with TemporaryDirectory() as directory:
            path = Path(directory) / "notices.csv"
            path.write_text(
                "Barge,Released at destination,Notice sent,Sent how\n"
                "BAR1,2026-07-01,2026-06-30,Email\n"
                "bar1,2026-07-01,2026-07-08,Email\n"
                "BAR1,2026-07-21,2026-07-29,Email\n",
                encoding="utf-8",
            )
            notices = load_notices(path)
        checks = check_trip_notices(
            [store, {**store, "invoice_number": "DS-WRONG", "contract": "51207"}],
            [later, trip], notices, 7,
        )
        self.assertTrue(checks["DA-1", 5]["eligible"])
        self.assertEqual(checks["DA-1", 5]["days"], 7)
        self.assertFalse(checks["DA-2", 5]["eligible"])
        self.assertEqual(checks["DA-2", 5]["days"], 8)
        self.assertEqual(checks["DS-1", 7]["demurrage_invoice"], "DA-1")
        self.assertNotIn(("DS-WRONG", 7), checks)

        def charge(number, line, amount):
            return {
                "number": number, "contract": "51219", "date": date(2026, 6, 30),
                "printed_total": Decimal(amount), "calculated_total": Decimal(amount),
                "amount_field": "checked_charge", "duplicate_lines": [], "credit_memos": {},
                "checked_lines": [{"source_line": line, "checked_charge": Decimal(amount)}],
            }

        rows, pending = summarize_client_billing({
            "Demurrage": [charge("DA-1", 5, "600"), charge("DA-2", 5, "300")],
            "Storage": [charge("DS-1", 7, "400"), charge("DS-NO-TRIP", 7, "400")],
        }, "51219", dict.fromkeys(("Demurrage", "Storage"), Decimal(0)), checks)
        self.assertEqual(pending, 0)
        self.assertEqual([row["client_total"] for row in rows], [Decimal("600"), Decimal("400")])
