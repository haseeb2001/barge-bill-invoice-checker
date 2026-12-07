"""Export reviewed charges into the supplied results workbook."""

from collections import defaultdict
from decimal import Decimal
from io import BytesIO
from pathlib import Path
from textwrap import wrap

from openpyxl import load_workbook
from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE
from openpyxl.styles import Alignment

from core.charges import charge_line_reason
from core.dashboard import group_invoice_charges
from core.parse_fields import DEMURRAGE_TYPE, STORAGE_TYPE


TEMPLATE = Path(__file__).resolve().parents[1] / "utils" / "results_template.xlsx"


def invoice_line_results(charge_rows):
    results = []
    pending = 0
    for charges in group_invoice_charges(charge_rows):
        lines = sorted(
            ((row, line) for row in charges.values() for line in row["checked_lines"]),
            key=lambda entry: entry[1]["source_line"],
        )
        needs_review = not lines
        for number, (row, line) in enumerate(lines, 1):
            billed = line["amount"]
            source_line = line["source_line"]
            expected = line[row["amount_field"]]
            if line in row["duplicate_lines"]:
                owed = Decimal(0)
                original = row["repeat_matches"][source_line]["original"]
                reason = f"Duplicate charge already billed on {original}."
            elif memo := row["credit_memos"].get(source_line):
                owed = billed
                reason = f"Duplicate charge covered by credit memo {memo}."
            elif row["status"] == "Needs review" or expected is None:
                needs_review = True
                continue
            else:
                expected -= line.get("overlap_cost", 0)
                owed = min(billed, expected)
                if owed < billed:
                    reason = charge_line_reason(line) if line["issues"] else "Billed amount exceeds the contract charge."
                elif line["issues"]:
                    reason = f"No overcharge. {charge_line_reason(line)}"
                elif expected > billed:
                    reason = "Billed amount is below the contract charge."
                else:
                    reason = charge_line_reason(line)
            decision = "Dispute" if owed < billed else "Accept"
            results.append((row["number"], number, line["barge"], billed, decision, owed, reason))
        pending += needs_review
    return results, pending


def client_billing_results(jobs, months, client_billing):
    results = []
    zero = Decimal(0)
    for contract, job in jobs.items():
        label = f"{job['job']} {job['name']}"
        if job["client_contract"] == "lump_sum":
            results.extend((label, month, zero, zero, zero, "Lump-sum contract. No charges pass through.") for month in months)
            continue

        result = client_billing.get(contract)
        if result is None:
            results.extend((label, month, None, None, None, "Client billing rules unavailable.") for month in months)
            continue

        idle_by_month, fuel_by_month = defaultdict(Decimal), defaultdict(Decimal)
        for row in result["rows"]:
            amounts = idle_by_month if row["kind"] in (DEMURRAGE_TYPE, STORAGE_TYPE) else fuel_by_month
            amounts[row["month"]] += row["client_total"]

        idle_pending = result.get("pending") or result.get("error")
        fuel_pending = result.get("fuel_pending") or (result.get("pending") and job["fuel"]["method"] == "escalator_pass_through")
        for month in months:
            idle = idle_by_month.get(month, None if idle_pending else zero)
            fuel = fuel_by_month.get(month, None if fuel_pending else zero)
            reasons = []
            if month in idle_by_month:
                terms = job["idle_time"]
                if terms["notice_required"]:
                    reasons.append(f"Idle time requires notice within {terms['notice_days']} days of destination release.")
                else:
                    reasons.append(f"Idle time includes {Decimal(terms['markup']):.0%} markup.")
            if month in fuel_by_month:
                terms = job["fuel"]
                if terms["method"] == "monthly_band":
                    reasons.append(f"Fuel uses the invoice-month diesel index and a {Decimal(terms['cap_tons']):,.0f}-ton cap.")
                else:
                    reasons.append(f"Fuel escalator includes {Decimal(terms['markup']):.0%} markup.")
                if fuel < 0:
                    reasons.append("Fuel credit to the client.")
            if result.get("error"):
                reasons.append("Idle time notices unavailable.")
            if result.get("pending") or fuel_pending:
                reasons.append("Some charges in the selected period are awaiting verification.")
            if not reasons:
                reasons.append("No billable charges in this month.")
            total = (idle or zero) + (fuel or zero)
            if (idle is None or fuel is None) and month not in idle_by_month and month not in fuel_by_month:
                total = None
            results.append((label, month, idle, fuel, total, " ".join(reasons)))
    return results


def export_results(rows, client_rows=(), ap_problems=()):
    workbook = load_workbook(TEMPLATE)
    sheet = workbook["Invoice lines"]
    middle = Alignment(vertical="center")
    reason_alignment = Alignment(wrap_text=True, vertical="center")
    for row in rows:
        sheet.append([ILLEGAL_CHARACTERS_RE.sub("", value) if isinstance(value, str) else value for value in row])
        cells = sheet[sheet.max_row]
        for cell in cells:
            cell.alignment = middle
        for index in (0, 2, 4, 6):
            cells[index].data_type = "s"
        for index in (3, 5):
            cells[index].number_format = "#,##0.00"
        cells[6].alignment = reason_alignment
        if len(lines := wrap(row[6], width=55)) > 1:
            sheet.row_dimensions[sheet.max_row].height = 15 * len(lines)
    if rows:
        sheet.auto_filter.ref = sheet.dimensions
    for validation in sheet.data_validations.dataValidation:
        if validation.formula1 == '"Accept,Dispute"':
            validation.add(f"E2:E{max(sheet.max_row, 2)}")
    if client_rows:
        sheet = workbook["Client billing"]
        for row_number, row in enumerate(client_rows, 2):
            for column, value in enumerate(row, 1):
                cell = sheet.cell(row_number, column)
                cell.value = value
                cell.alignment = reason_alignment if column == 6 else middle
                if column in (3, 4, 5):
                    cell.number_format = "#,##0.00"
                else:
                    cell.data_type = "s"
            if len(lines := wrap(row[5], width=55)) > 1:
                sheet.row_dimensions[row_number].height = 15 * len(lines)
        if sheet.max_row > len(client_rows) + 1:
            sheet.delete_rows(len(client_rows) + 2, sheet.max_row - len(client_rows) - 1)
    if ap_problems:
        sheet = workbook["Problems"]
        for issue in ap_problems:
            evidence = " | ".join(filter(None, (issue["PDF or AP attachment"], issue["Details"])))
            problem = f"{issue['Problem']}\n{evidence}" if evidence else issue["Problem"]
            values = (issue["Invoice number"], problem, issue["Action"])
            sheet.append([ILLEGAL_CHARACTERS_RE.sub("", value) for value in values])
            for cell in sheet[sheet.max_row]:
                cell.data_type = "s"
                cell.alignment = reason_alignment
            lines = max(
                sum(len(wrap(line, width)) for line in value.splitlines())
                for value, width in zip(values, (15, 55, 45))
            )
            if lines > 1:
                sheet.row_dimensions[sheet.max_row].height = min(15 * lines, 409)
        sheet.auto_filter.ref = sheet.dimensions
    output = BytesIO()
    workbook.save(output)
    return output.getvalue()
