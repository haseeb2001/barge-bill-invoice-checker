"""Calculate monthly client fuel adjustments with a cumulative tonnage cap."""

from collections import defaultdict
from datetime import date
from decimal import Decimal, ROUND_HALF_UP

from core.config import D
from core.freight import is_escalator
from core.parse_fields import FREIGHT_TYPE


FUEL_ADJUSTMENT = "Fuel adjustment"
ZERO = Decimal(0)


def client_fuel_band(rules):
    base, band = D(rules["base_price_p1"]), D(rules["band"])
    return base, base * (1 - band), base * (1 + band)


def summarize_client_fuel(reviews, contract, rules, index, months, excluded):
    first_day = date.fromisoformat(str(rules["cap_start"]))
    cap = remaining = D(rules["cap_tons"])
    base, lower, upper = client_fuel_band(rules)
    gallons = D(rules["gallons_per_ton"])
    invoices = {}
    for review in reviews:
        invoice = review["invoice"]
        if review["invoice_type"] == FREIGHT_TYPE and invoice and invoice["contract"] == contract:
            invoices.setdefault(invoice["number"], review)
    ordered = sorted(invoices.values(), key=lambda review: (review["invoice"]["date"], review["invoice"]["number"]))

    monthly = defaultdict(list)
    pending = set()
    for review in ordered:
        invoice = review["invoice"]
        invoice_date = invoice["date"].date()
        if invoice_date < first_day:
            continue
        month = invoice_date.strftime("%Y-%m")
        p2 = D(index[month]) if month in index else None
        boundary = min(max(p2, lower), upper) if p2 is not None else None
        rate = gallons * (p2 - boundary) if boundary is not None else None
        for line in invoice["lines"]:
            if is_escalator(line) or (invoice["number"], line["source_line"]) in excluded:
                continue
            tons = line[rules["tons"]]
            eligible = min(tons, remaining)
            remaining -= eligible
            if month not in months:
                continue
            reason = "Above band" if rate and rate > 0 else "Below band · client credit" if rate else "Within band"
            if not eligible and tons:
                reason = "Cap exhausted"
            elif eligible < tons:
                reason += " · partial cap"
            if eligible and (rate is None or review.get("upload_issues")):
                reason = "Awaiting monthly EIA price" if rate is None else "Freight invoice needs review"
                pending.add(invoice["number"])
                adjustment = None
            else:
                adjustment = eligible * (rate or ZERO)
            monthly[month].append({
                "review": review, "line": line, "tons": tons, "eligible": eligible,
                "cap_used": cap - remaining, "p2": p2, "rate": rate,
                "adjustment": adjustment, "reason": reason,
            })

    rows = []
    for month, sources in sorted(monthly.items()):
        if not any(source["adjustment"] is not None for source in sources):
            continue
        unrounded = amount = ZERO
        for source in sources:
            if source["adjustment"] is not None:
                # Keep line amounts reconciled to the rounded monthly adjustment.
                unrounded += source["adjustment"]
                updated = unrounded.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
                source["adjustment"] = updated - amount
                amount = updated
        rows.append({
            "month": month, "kind": FUEL_ADJUSTMENT, "cost": amount, "rate": ZERO,
            "markup": ZERO, "client_total": amount, "fuel_sources": sources,
            "fuel_terms": {"base": base, "lower": lower, "upper": upper, "gallons": gallons, "cap": cap},
        })
    return rows, len(pending)
