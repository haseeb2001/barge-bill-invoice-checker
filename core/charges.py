"""Shared invoice charge calculations and explanations."""

from datetime import timedelta
from decimal import Decimal


def charge_terms(config, charge):
    rules = config[charge]
    time_counting = config["time_counting"]
    block = timedelta(hours=time_counting["day_hours"])
    rate = Decimal(str(rules["rate_per_day"]))
    if block <= timedelta(0) or rules["free_days"] < 0 or not rate.is_finite() or rate < 0:
        raise ValueError(f"{charge.title()} requires a positive day length, nonnegative free days, and a valid rate.")
    return rules, block, time_counting["part_day_is_full"], rate


def count_time_blocks(start, end, block, round_partial, *, error="Release precedes placement."):
    if end < start:
        raise ValueError(error)
    whole_blocks, remainder = divmod(end - start, block)
    return whole_blocks + (round_partial and bool(remainder))


def printed_charge_issues(line, rate, days_field, days_label):
    issues = []
    if rate != line["rate"]:
        issues.append("Daily rate mismatch. The printed rate differs from the contract rate.")
    if line[days_field] * line["rate"] != line["amount"]:
        issues.append(
            f"Issue in cost calculation. Multiplying the printed {days_label} by the printed rate gives a different charge."
        )
    return issues


def charge_line_reason(line):
    """Explain a flagged or verified contract check using the checked line."""
    if issues := line["issues"]:
        return " ".join(dict.fromkeys(issues))
    rate = line.get("contract_rate")
    if rate is not None:
        if "contract_tons" in line:
            return (f"{line['contract_tons']:,.2f} tons at ${rate:,.2f}/ton. "
                    f"EIA index for {line['index_month']} was ${line['index_price']:f}/gal.")
        if (tons := line.get("calculated_billed_tons")) is not None:
            basis = "minimum" if tons > line["actual_tons"] else "actual"
            return f"{tons:,.2f} {basis} tons at ${rate:,.2f}/ton."
        if (days := line.get("calculated_net_days")) is not None:
            unit = "day" if days == 1 else "days"
            return f"{days} billable {unit} at ${rate:,.2f}/day."
    return "Matches contract."


def review_charge_line(charge, line):
    """Return the payable printed charge and the evidence behind it."""
    billed = line["amount"]
    source = line["source_line"]
    if line in charge["duplicate_lines"]:
        original = charge["repeat_matches"][source]["original"]
        return Decimal(0), f"Duplicate charge already billed on {original}."
    if memo := charge["credit_memos"].get(source):
        return billed, f"Duplicate charge covered by credit memo {memo}."
    expected = line[charge["amount_field"]]
    if charge["status"] == "Needs review" or expected is None:
        return None, charge_line_reason(line) if line["issues"] else "Charge needs verification."
    expected -= line.get("overlap_cost", 0)
    if expected < billed:
        reason = charge_line_reason(line) if line["issues"] else "Billed amount exceeds the contract charge."
        return expected, reason
    if line["issues"]:
        return billed, f"No overcharge. {charge_line_reason(line)}"
    if expected > billed:
        return billed, "Billed amount is below the contract charge."
    return billed, charge_line_reason(line)
