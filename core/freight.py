"""Check base freight against the contract route rate and minimum tonnage."""

from decimal import Decimal, ROUND_HALF_UP

if __package__:
    from .config import D, freight_rate, location_key
else:
    from config import D, freight_rate, location_key


def freight_charge(tons, rate):
    return (tons * rate).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def is_escalator(line):
    return (line.get("ref_code") or "").strip().casefold() == "escalator"


def freight_lines(invoice, filename, config):
    minimum = D(config["freight"]["min_billed_tons"])
    route_error = None
    rate = None
    try:
        origin = location_key(config, "origins", invoice.get("origin") or "")
        destination = location_key(config, "destinations", invoice.get("destination") or "")
        rate = freight_rate(config, origin, destination)
    except ValueError as exc:
        route_error = f"Contract route unavailable. {exc}"

    records = []
    for line in invoice["lines"]:
        if is_escalator(line):
            continue
        tons = max(minimum, line["actual_tons"])
        issues = []
        if line["billed_tons"] != tons:
            issues.append("Billed tonnage mismatch. Check actual tons against the contract minimum.")
        if freight_charge(line["billed_tons"], line["rate"]) != line["amount"]:
            issues.append("Issue in cost calculation. Printed billed tons multiplied by the printed rate gives a different charge.")
        if route_error:
            issues.append(route_error)
        elif line["rate"] != rate:
            issues.append("Freight rate mismatch. The printed rate differs from the contract route rate.")
        records.append({
            **line,
            "invoice_number": invoice["number"],
            "invoice_date": invoice["date"],
            "contract": invoice["contract"],
            "filename": filename,
            "origin": invoice.get("origin"),
            "destination": invoice.get("destination"),
            "minimum_tons": minimum,
            "contract_rate": rate,
            "calculated_billed_tons": tons,
            "calculated_freight": freight_charge(tons, rate) if rate is not None else None,
            "issues": issues,
            "Satisfied": not issues if rate is not None else None,
        })
    return records


def fuel_escalator_lines(invoice, index, config):
    lines = [line for line in invoice["lines"] if is_escalator(line)]
    if not lines:
        return []
    rules = config["fuel_escalator"]
    base = D(rules["base_price"])
    minimum = D(config["freight"]["min_billed_tons"])
    rate_precision = Decimal(1).scaleb(-rules["rate_decimals"])
    factor = origin_name = None
    try:
        origin = location_key(config, "origins", invoice.get("origin") or "")
        origin_name = config["locations"]["origins"][origin]["name"]
        gallons = rules["gallons_per_ton"].get(origin)
        if gallons is not None:
            factor = D(gallons)
    except ValueError:
        pass

    records = []
    for line in lines:
        month = line["load_date"].strftime("%Y-%m")
        price = D(index[month]) if month in index else None
        tons = max(minimum, line["actual_tons"])
        issues = []
        rate = charge = None
        if price is None:
            issues.append(f"EIA price unavailable for load month {month}.")
        if factor is None:
            issues.append("Fuel factor unavailable for the printed origin.")
        if price is not None and factor is not None:
            rate = (max(price - base, Decimal(0)) * factor).quantize(rate_precision, rounding=ROUND_HALF_UP)
            charge = freight_charge(tons, rate)
            if line["rate"] != rate:
                issues.append(
                    f"Printed fuel escalator rate ${line['rate']:,.2f}/ton. Contract rate ${rate:,.2f}/ton "
                    f"using the {month} EIA index of ${price:f}/gal and {origin_name}'s {factor:.2f} gal/ton factor."
                )
        if line["billed_tons"] != tons:
            issues.append("Printed billed tons differ from the contract tonnage.")
        if freight_charge(line["billed_tons"], line["rate"]) != line["amount"]:
            issues.append("Printed tons × printed rate differs from the printed charge.")
        records.append({
            **line,
            "index_month": month,
            "index_price": price,
            "base_price": base,
            "fuel_factor": factor,
            "fuel_origin": origin_name,
            "contract_rate": rate,
            "contract_tons": tons,
            "contract_charge": charge,
            "issues": issues,
            "Satisfied": not issues if charge is not None else None,
        })
    return records
