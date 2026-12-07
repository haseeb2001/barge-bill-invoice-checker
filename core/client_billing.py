"""Summarize checked costs and client markups by invoice month."""

from collections import defaultdict
from decimal import Decimal, ROUND_HALF_UP

from core.dashboard import charge_totals


def client_line_cost(charge, line):
    """Return the checked line cost after duplicate, credit, overlap, and notice rules."""
    if line in charge["duplicate_lines"] or line["source_line"] in charge["credit_memos"]:
        return Decimal(0)
    if "notice_checks" in charge and not charge["notice_checks"].get(line["source_line"], {}).get("eligible"):
        return Decimal(0)
    return line[charge["amount_field"]] - line.get("overlap_cost", 0)


def summarize_client_billing(charge_rows, contract, markups, notice_checks=None):
    monthly_sources = defaultdict(list)
    pending = 0
    for kind in markups:
        invoices = {}
        for row in charge_rows[kind]:
            if row["contract"] == contract and row["number"]:
                invoices.setdefault(row["number"], row)
        for row in invoices.values():
            owed, _ = charge_totals(row)
            if owed is None or row["date"] is None:
                pending += 1
                continue
            if notice_checks is not None:
                row = {**row, "notice_checks": {
                    line["source_line"]: notice_checks.get((row["number"], line["source_line"]), {})
                    for line in row["checked_lines"]
                }}
                owed = sum((client_line_cost(row, line) for line in row["checked_lines"]), Decimal(0))
            monthly_sources[(row["date"].strftime("%Y-%m"), kind)].append((row, owed))

    rows = []
    for (month, kind), sources in sorted(monthly_sources.items()):
        cost = sum(owed for _, owed in sources)
        rate = markups[kind]
        markup = (cost * rate).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        rows.append({
            "month": month,
            "kind": kind,
            "cost": cost,
            "rate": rate,
            "markup": markup,
            "client_total": cost + markup,
            "sources": [row for row, _ in sources],
        })
    return rows, pending
