from datetime import date
from decimal import Decimal
from unittest import TestCase

from core.client_billing import summarize_client_billing


class ClientBillingTest(TestCase):
    def test_marks_up_only_checked_eligible_costs_for_the_job(self):
        def charge(number, amount, contract="51207", **changes):
            return {
                "number": number,
                "date": date(2026, 7, 15),
                "contract": contract,
                "printed_total": Decimal(amount),
                "calculated_total": Decimal(amount),
                "amount_field": "contract_charge",
                **changes,
            }

        storage = charge("DS-1", "100.05")
        duplicate = {"amount": Decimal("300"), "contract_charge": Decimal("300")}
        credit = {"amount": Decimal("150"), "contract_charge": Decimal("150")}
        charges = {
            "Storage": [storage, storage, charge("DS-2", "80", "51219")],
            "Demurrage": [charge("DA-1", "750", duplicate_lines=[duplicate], credited_duplicates=[credit])],
            "Fuel Escalator": [charge("FR-1", "5", status="Needs review")],
            "Freight": [charge("FR-1", "10000")],
        }
        markups = dict.fromkeys(("Storage", "Demurrage", "Fuel Escalator"), Decimal("0.10"))

        rows, pending = summarize_client_billing(charges, "51207", markups)

        self.assertEqual(pending, 1)
        self.assertEqual([[source["number"] for source in row["sources"]] for row in rows], [["DA-1"], ["DS-1"]])
        self.assertEqual(
            [(row["month"], row["kind"], row["cost"], row["markup"], row["client_total"]) for row in rows],
            [
                ("2026-07", "Demurrage", Decimal("300"), Decimal("30.00"), Decimal("330.00")),
                ("2026-07", "Storage", Decimal("100.05"), Decimal("10.01"), Decimal("110.06")),
            ],
        )
