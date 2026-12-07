"""Calculate contract storage from the time each barge spent in the fleet."""

if __package__:
    from .charges import charge_terms, count_time_blocks, printed_charge_issues
else:
    from charges import charge_terms, count_time_blocks, printed_charge_issues


def storage_lines(invoice, filename, config):
    rules, block, round_partial, rate = charge_terms(config, "storage")
    records = []
    for line in invoice["lines"]:
        issues = printed_charge_issues(line, rate, "days", "days")
        record = {
            **line,
            "invoice_number": invoice["number"],
            "invoice_date": invoice["date"],
            "contract": invoice["contract"],
            "filename": filename,
            "invoice_total": invoice["total"],
            "contract_free_days": rules["free_days"],
            "contract_rate": rate,
            "calculated_net_days": None,
            "calculated_storage": None,
            "issues": issues,
            "Satisfied": None,
        }
        try:
            elapsed = count_time_blocks(
                line["fleet_in"], line["fleet_out"], block, round_partial,
                error="Fleet out precedes fleet in.",
            )
        except ValueError as exc:
            record["calculation_error"] = str(exc)
            issues.append(f"Invalid timestamps. {exc}")
        else:
            free_days_used = min(elapsed, rules["free_days"])
            billed_days = elapsed - free_days_used
            if line["days"] != billed_days:
                issues.append(
                    f"Issue in days calculation. The invoice shows {line['days']} days. "
                    f"The fleet timestamps and contract give {billed_days} billable days."
                )
            record.update(
                calculated_total_days=elapsed,
                free_days_used=free_days_used,
                calculated_net_days=billed_days,
                calculated_storage=billed_days * rate,
                Satisfied=not issues,
            )
        records.append(record)
    return records
