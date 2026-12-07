from datetime import date
from unittest import TestCase

from core.duplicate_charges import find_repeated_charges, resolve_duplicate_credits
from core.parse_fields import CREDIT_MEMO_TYPE, DEMURRAGE_TYPE, FREIGHT_TYPE, INVOICE_PARSERS, STORAGE_TYPE


class DuplicateChargeTest(TestCase):
    def test_credit_clears_only_the_exact_duplicate_on_its_reference_invoice(self):
        charge = (
            "Type: All Purpose Demurrage\nNumber: DA-1\nDate: 07/05/26\nContract No.: 51207\n"
            "BAR1 Riverbend 06/01 07:00 06/02 07:00 06/03 07:00 06/11 07:00 1 8 9 8 1 $300.00 $300.00\n"
            "Total: $300.00"
        )
        credit = (
            "Type: Credit Memo\nNumber: CM-1\nDate: 09/05/26\nContract No.: 51207\n"
            "Reference invoice: DA-2\nBarge BAR1: trip released 06/11/2026 was billed twice.\n"
            "Credit amount: -$300.00"
        )

        def review(kind, text):
            invoice = INVOICE_PARSERS[kind](text)
            return {"invoice_type": kind, "invoice": invoice, "extraction": {"filename": f"{invoice['number']}.pdf"}}

        invoices = [
            review(DEMURRAGE_TYPE, charge),
            review(DEMURRAGE_TYPE, charge.replace("DA-1", "DA-2")),
        ]
        repeats = find_repeated_charges(invoices)
        for different_credit in (
            credit.replace("DA-2", "DA-3"),
            credit.replace("BAR1", "BAR2"),
            credit.replace("06/11/2026", "06/12/2026"),
            credit.replace("$300.00", "$299.00"),
        ):
            self.assertEqual(resolve_duplicate_credits([*invoices, review(CREDIT_MEMO_TYPE, different_credit)], repeats), {})
        credited = resolve_duplicate_credits([*invoices, review(CREDIT_MEMO_TYPE, credit)], repeats)
        self.assertEqual(credited, {("DA-2", 5): "CM-1"})
        self.assertEqual(find_repeated_charges(invoices, credited), {})

    def test_requires_the_same_printed_charge_on_different_invoices(self):
        charges = (
            (
                DEMURRAGE_TYPE,
                "BAR1 Riverbend 06/01 07:00 06/02 07:00 06/03 07:00 06/11 07:00 1 8 9 8 1 $300.00 $300.00",
                "Total: $300.00", "Riverbend", "Ohio Valley",
            ),
            (
                STORAGE_TYPE, "BAR1 06/01/2026 07:00 06/02/2026 07:00 1 $400.00 $400.00",
                "Total: $400.00", "06/02/2026", "06/03/2026",
            ),
            (
                FREIGHT_TYPE, "BAR1 06/01/2026 06/02/2026 $18.40 1500.00 1500.00 $27,600.00",
                "Total: 1500.00 $27,600.00", "06/02/2026", "06/03/2026",
            ),
            (
                FREIGHT_TYPE, "BAR1 06/01/2026 Escalator $3.70 1500.00 1500.00 $5,550.00",
                "Total: 1500.00 $5,550.00", "$3.70", "$3.71",
            ),
        )
        for kind, charge, total, printed, different in charges:
            with self.subTest(charge=charge):
                def review(number, month, line, extra=""):
                    text = (
                        f"Type: {kind}\nNumber: {number}\nDate: {month}/05/26\nContract No.: 51207\n"
                        f"{extra}{line}\n{total}"
                    )
                    return {
                        "invoice_type": kind,
                        "invoice": INVOICE_PARSERS[kind](text),
                        "extraction": {"filename": f"{number}.pdf"},
                    }

                first = review("INV-1", "06", charge)
                duplicate = review("INV-2", "07", charge.replace("BAR1", "bar1"), extra="\n")
                changed = review("INV-3", "07", charge.replace(printed, different))
                self.assertEqual(find_repeated_charges([first, first, changed]), {})
                self.assertEqual(find_repeated_charges([duplicate, changed, first]), {
                    ("INV-1", 5): {"original": "INV-1", "others": [("INV-2", date(2026, 7, 5), "INV-2.pdf")]},
                    ("INV-2", 6): {"original": "INV-1", "others": [("INV-1", date(2026, 6, 5), "INV-1.pdf")]},
                })
                order_tie = review("INV-10", "06", charge)
                self.assertEqual(find_repeated_charges([order_tie, first])[("INV-10", 5)]["original"], "INV-1")
                if kind in (DEMURRAGE_TYPE, STORAGE_TYPE):
                    one_minute_later = review("INV-4", "07", charge.replace("07:00", "07:01", 1))
                    self.assertEqual(find_repeated_charges([first, one_minute_later]), {})
