"""Find identical printed barge charges on different invoices."""

import re
from collections import defaultdict

from core.freight import is_escalator
from core.parse_fields import CREDIT_MEMO_TYPE, FREIGHT_TYPE


def _normalized(value):
    return " ".join(value.casefold().split()) if isinstance(value, str) else value


def _invoice_order(evidence):
    number, invoice_date, _ = evidence
    # shortcut: same-day invoices use printed number order, until invoice timestamps are available
    number_parts = tuple(
        int(part) if index % 2 else part
        for index, part in enumerate(re.split(r"([0-9]+)", number.casefold()))
    )
    return invoice_date, number_parts, number


def find_repeated_charges(reviews, credited=()):
    groups = defaultdict(list)
    seen_numbers = set()
    for review in reviews:
        if review["invoice_type"] == CREDIT_MEMO_TYPE or (invoice := review["invoice"]) is None:
            continue
        number = invoice["number"]
        if number.casefold() in seen_numbers:
            continue
        seen_numbers.add(number.casefold())
        invoice_type = review["invoice_type"]
        route = tuple(_normalized(invoice.get(field)) for field in ("origin", "destination", "commodity"))
        evidence = (number, invoice["date"].date(), review["extraction"]["filename"])
        for line in invoice["lines"]:
            if (number, line["source_line"]) in credited:
                continue
            fuel = invoice_type == FREIGHT_TYPE and is_escalator(line)
            fields = tuple(
                (field, _normalized(value)) for field, value in sorted(line.items())
                if field != "source_line"
            )
            groups[invoice_type, fuel, route, fields].append((line["source_line"], evidence))

    matches = {}
    for lines in groups.values():
        invoices = {evidence[0]: evidence for _, evidence in lines}
        if len(invoices) > 1:
            original = min(invoices.values(), key=_invoice_order)[0]
            for source_line, (number, _, _) in lines:
                matches[number, source_line] = {
                    "original": original,
                    "others": [evidence for other, evidence in invoices.items() if other != number],
                }
    return matches


def resolve_duplicate_credits(reviews, repeats):
    invoices = {}
    memos = {}
    for review in reviews:
        if (invoice := review["invoice"]) is None:
            continue
        if review["invoice_type"] == CREDIT_MEMO_TYPE and review.get("upload_issues"):
            continue
        by_number = memos if review["invoice_type"] == CREDIT_MEMO_TYPE else invoices
        by_number.setdefault(invoice["number"].casefold(), invoice)

    credited = {}
    for memo in memos.values():
        invoice = invoices.get(memo["reference_invoice"].casefold())
        if not invoice:
            continue
        candidates = []
        for line in invoice["lines"]:
            key = (invoice["number"], line["source_line"])
            if key not in repeats or line["amount"] != -memo["total"]:
                continue
            if memo["barge"] and _normalized(memo["barge"]) != _normalized(line["barge"]):
                continue
            released = line.get("dest_release") or line.get("fleet_out") or line.get("unload_date")
            if hasattr(released, "date"):
                released = released.date()
            if memo["release_date"] and memo["release_date"] != released:
                continue
            candidates.append(key)
        if len(candidates) == 1:
            credited.setdefault(candidates[0], memo["number"])
    return credited
