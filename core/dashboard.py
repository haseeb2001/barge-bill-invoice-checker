"""Aggregate invoice and AP amounts for the dashboard."""

from decimal import Decimal


ZERO = Decimal("0")


def sum_known_invoice_amounts(amounts):
    known = [amount for amount in amounts.values() if amount is not None and amount.is_finite()]
    return (sum(known, ZERO) if known or not amounts else None), len(known)


def duplicate_billed_total(row):
    return sum((line["amount"] for line in row.get("duplicate_lines", ())), ZERO)


def charge_totals(row):
    """Return contract amount owed and dispute after removing extra copies."""
    duplicates = row.get("duplicate_lines", ())
    credited = row.get("credited_duplicates", ())
    duplicate_billed = duplicate_billed_total(row)
    calculated = row["calculated_total"]
    if calculated is None or row.get("status") == "Needs review":
        return None, duplicate_billed if duplicates else None
    if duplicates or credited:
        calculated -= sum(line[row["amount_field"]] for line in (*duplicates, *credited))
    calculated -= row.get("overlap_adjustment", ZERO)
    billed = row["printed_total"]
    if billed is None:
        return calculated, duplicate_billed if duplicates else None
    credited_billed = sum((line["amount"] for line in credited), ZERO)
    return calculated, duplicate_billed + max(ZERO, billed - duplicate_billed - credited_billed - calculated)


def summarize_dashboard(charge_rows, ap_invoices, date_from, date_to, prefix="DA"):
    """Combine unique PDF invoices with the AP export's signed invoice totals."""
    read = {}
    for row in charge_rows:
        if row["number"] is not None and row["printed_total"] is not None:
            read.setdefault(row["number"], row)

    totals = {number: charge_totals(row) for number, row in read.items()}
    checked = {number: owed for number, (owed, _) in totals.items() if owed is not None}
    disputes = {number: dispute for number, (_, dispute) in totals.items() if dispute}
    unchecked = {number: None for number in read if number not in checked}
    ap_billed = None
    ap_count = 0
    if ap_invoices is not None:
        period_entries = [
            entry for entry in ap_invoices.values()
            if entry["date"] is not None and date_from <= entry["date"] <= date_to
        ]
        ap_billed = sum((entry["total"] for entry in period_entries), ZERO)
        ap_count = len(period_entries)
        unchecked.update({
            number: entry["total"]
            for number, entry in ap_invoices.items()
            if number.startswith(prefix) and number not in checked
        })

    return {
        "pdf_billed": sum((row["printed_total"] for row in read.values()), ZERO) if read else None,
        "pdf_count": len(read),
        "owed": sum(checked.values(), ZERO) if checked else None,
        "checked_count": len(checked),
        "dispute_total": sum(disputes.values(), ZERO) if checked or disputes else None,
        "disputes": disputes,
        "unchecked": unchecked,
        "ap_billed": ap_billed,
        "ap_count": ap_count,
    }


def combine_charge_totals(summaries):
    """Combine charge subtotals while retaining the scope of the checked amounts."""
    totals = {}
    for field in ("pdf_billed", "owed", "dispute_total"):
        amounts = [summary[field] for summary in summaries if summary[field] is not None]
        totals[field] = sum(amounts, ZERO) if amounts else None
    totals["pdf_count"] = sum(summary["pdf_count"] for summary in summaries)
    totals["checked_count"] = sum(summary["checked_count"] for summary in summaries)
    return totals


def group_invoice_charges(charge_rows):
    """Keep all charges from the first uploaded PDF for each invoice number."""
    groups = {}
    sources = {}
    for label, charges in charge_rows.items():
        for row in charges:
            if "review_id" not in row:
                continue
            source = row["review_id"]
            if row["number"] and sources.setdefault(row["number"], source) != source:
                continue
            groups.setdefault(source, {})[label] = row
    return groups.values()
