"""Calculate contract demurrage and compare it with printed barge charges."""

from collections import defaultdict
from datetime import date

if __package__:
    from .charges import charge_terms, count_time_blocks, printed_charge_issues
else:
    from charges import charge_terms, count_time_blocks, printed_charge_issues


def calculate_days(line, rules, holidays, block, round_partial):
    free_remaining = rules["free_days"]
    billed_days = 0
    days_by_leg = {}
    calendar_adjustments = []
    for leg, start, end in (
        ("Origin", line["orig_place"], line["orig_release"]),
        ("Destination", line["dest_place"], line["dest_release"]),
    ):
        count = count_time_blocks(start, end, block, round_partial)
        days_by_leg[leg] = count
        for step in range(count):
            block_start = start + step * block
            day = block_start.date()
            is_holiday = day in holidays
            if free_remaining:
                if is_holiday:
                    uses_free_time = rules["holidays_use_free_time"]
                else:
                    uses_free_time = day.weekday() != 6 or rules["sundays_use_free_time"]
                if uses_free_time:
                    free_remaining -= 1
                treatment = "Used free time" if uses_free_time else "Excluded from free time"
                if not is_holiday and not uses_free_time:
                    calendar_adjustments.append((day, leg, "Sunday", treatment))
            else:
                chargeable = not is_holiday or rules["holidays_charged_after_free_time"]
                billed_days += int(chargeable)
                treatment = "Charged" if chargeable else "Excluded from charges"
            if is_holiday:
                calendar_adjustments.append((day, leg, "Holiday", treatment))
    return {
        "calculated_orig_days": days_by_leg["Origin"],
        "calculated_dest_days": days_by_leg["Destination"],
        "calculated_total_days": sum(days_by_leg.values()),
        "contract_free_days": rules["free_days"],
        "free_days_used": rules["free_days"] - free_remaining,
        "calculated_net_days": billed_days,
        "calendar_adjustments": calendar_adjustments,
    }


def _day_issues(line, calculation, rules, block, round_partial):
    billed_days = calculation["calculated_net_days"]
    net_days_differ = billed_days != line["net_days"]
    elapsed_days_differ = any(
        line[field] != calculation[f"calculated_{field}"]
        for field in ("orig_days", "dest_days", "total_days")
    )

    issues = []
    holiday_explains_difference = False
    if net_days_differ and any(rule == "Holiday" for _, _, rule, _ in calculation["calendar_adjustments"]):
        days_without_holidays = calculate_days(line, rules, set(), block, round_partial)["calculated_net_days"]
        holiday_explains_difference = days_without_holidays == line["net_days"]
        if holiday_explains_difference:
            issues.append(
                f"Holiday rule difference. The invoice shows {line['net_days']} net days. "
                f"Applying the contract holiday rules gives {billed_days}."
            )
        elif days_without_holidays != billed_days:
            issues.append(
                f"Holiday rule affects the calculation. Applying the contract holiday rules gives "
                f"{billed_days} net days, compared with {days_without_holidays} without them."
            )
    if elapsed_days_differ or (net_days_differ and not holiday_explains_difference):
        issues.append("Issue in days calculation. The printed day counts differ from the contract calculation.")
    return issues


def demurrage_lines(invoice, filename, config):
    """Check each printed line using the contract and the recorded placement and release times."""
    rules, block, round_partial, rate = charge_terms(config, "demurrage")
    holidays = {date.fromisoformat(str(day)) for day in config["holidays"]}

    records = []
    for line in invoice["lines"]:
        issues = printed_charge_issues(line, rate, "net_days", "net days")
        record = {
            **line,
            "invoice_number": invoice["number"],
            "invoice_date": invoice["date"],
            "contract": invoice["contract"],
            "destination": invoice.get("destination"),
            "filename": filename,
            "invoice_total": invoice["total"],
            "contract_rate": rate,
            "calculated_net_days": None,
            "calculated_demurrage": None,
            "issues": issues,
            "Satisfied": None,
        }
        try:
            calculation = calculate_days(line, rules, holidays, block, round_partial)
        except ValueError as exc:
            record["calculation_error"] = str(exc)
            issues.append(f"Invalid timestamps. {exc}")
        else:
            billed_days = calculation["calculated_net_days"]
            issues.extend(_day_issues(line, calculation, rules, block, round_partial))
            record.update(
                calculation,
                calculated_demurrage=billed_days * rate,
                Satisfied=not issues,
            )
        records.append(record)
    return records


def index_by_barge(lines):
    """Group line records by barge, keeping repeated trips and their invoice references."""
    by_barge = defaultdict(list)
    for line in lines:
        by_barge[line["barge"]].append(line)
    return dict(by_barge)
