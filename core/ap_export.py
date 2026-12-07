from collections import defaultdict
from contextlib import closing
from datetime import date
from decimal import Decimal, InvalidOperation

import openpyxl

MISSING_EVIDENCE = "Missing files or evidence"
AP_DISCREPANCIES = "AP discrepancies"

def _text(v):
    s = "" if v is None else str(v).strip()
    return None if s in ("", "NULL") else s

def _money(v):
    return Decimal(str(v)).quantize(Decimal("0.01"))

def _ap_date(value):
    try:
        return date.fromisoformat(str(value)[:10])
    except ValueError:
        return None

def _read_rows(sheet, header_row, required_columns):
    rows = sheet.iter_rows(min_row=header_row, values_only=True)
    headers = [str(value).strip() for value in next(rows, ())]
    if missing := required_columns.difference(headers):
        raise ValueError(f"{sheet.title} is missing columns: {', '.join(sorted(missing))}.")
    for row in rows:
        yield dict(zip(headers, row))


def load_ap(path):
    """Read a workbook path or binary file and return invoices by number and review issues."""
    entries = defaultdict(lambda: defaultdict(list))
    files = {}
    with closing(openpyxl.load_workbook(path, read_only=True, data_only=True)) as workbook:
        if missing := {"Attachment Map", "AP Lines"}.difference(workbook.sheetnames):
            raise ValueError(f"Workbook is missing sheets: {', '.join(sorted(missing))}.")

        for row in _read_rows(workbook["Attachment Map"], 1, {"UniqueAttchID", "FileName"}):
            if attachment_id := _text(row["UniqueAttchID"]):
                files[attachment_id] = _text(row["FileName"])

        required = {
            "APRef", "APCo", "APTrans", "InvTotal", "GrossAmt", "Job",
            "UniqueAttchID", "InvDate", "Description",
        }
        for row in _read_rows(workbook["AP Lines"], 2, required):
            if number := _text(row["APRef"]):
                entries[number][(row["APCo"], row["APTrans"])].append(row)

    invoices, problems = {}, []
    for number, trans in entries.items():
        first = next(iter(trans.values()))
        d = first[0]
        entry_totals = {key: _money(lines[0]["InvTotal"]) for key, lines in trans.items()}
        entry_jobs = {key: {_text(line["Job"]) for line in lines} for key, lines in trans.items()}
        entry_attachments = {
            key: {attachment_id: files.get(attachment_id) for line in lines
                  if (attachment_id := _text(line["UniqueAttchID"]))}
            for key, lines in trans.items()
        }
        entry_gross_totals = {}
        total = next(iter(entry_totals.values()))
        for key, lines in trans.items():
            try:
                gross_total = sum((_money(line["GrossAmt"]) for line in lines), Decimal("0.00"))
                if not gross_total.is_finite():
                    raise InvalidOperation
            except InvalidOperation:
                gross_total = None
                problems.append((number, f"GrossAmt missing or invalid, entry {key}"))
            entry_gross_totals[key] = gross_total
            if gross_total is not None and gross_total != entry_totals[key]:
                problems.append((number, f"AP lines do not add up to InvTotal, entry {key}"))
        if len(trans) > 1:
            totals = set(entry_totals.values())
            note = "same total, counted once" if len(totals) == 1 else "totals differ, needs review"
            problems.append((number, f"entered {len(trans)} times, {note}"))
        jobs = next(iter(entry_jobs.values())) - {None}
        file = files.get(_text(d["UniqueAttchID"]))
        if not jobs:
            problems.append((number, "no job code in AP export"))
        if not file:
            problems.append((number, "no PDF attached, amount cannot be checked"))
        invoices[number] = dict(
            number=number,
            date=_ap_date(d["InvDate"]),
            entry_dates={key: _ap_date(lines[0]["InvDate"]) for key, lines in trans.items()},
            entry_totals=entry_totals,
            entry_gross_totals=entry_gross_totals,
            entry_jobs=entry_jobs,
            entry_attachments=entry_attachments,
            total=total,
            job=jobs.pop() if len(jobs) == 1 else None,
            description=_text(d["Description"]),
            file=file)

    by_file = defaultdict(list)
    for inv in invoices.values():
        if inv["file"]:
            by_file[inv["file"]].append(inv["number"])
    for file, numbers in by_file.items():
        if len(numbers) > 1:
            for n in numbers:
                problems.append((n, f"shares {file} with " + ", ".join(x for x in numbers if x != n)))
    return invoices, problems


def ap_only_invoice_amounts(invoices, pdf_numbers):
    amounts = {}
    for number, invoice in invoices.items():
        if number not in pdf_numbers:
            totals = set(invoice.get("entry_totals", {}).values()) or {invoice["total"]}
            amounts[number] = next(iter(totals)) if len(totals) == 1 else None
    return amounts


def check_ap_references(invoices, pdf_references, jobs=None, failed_filenames=(), pdf_aliases=()):
    """Compare AP entries with printed PDF fields and check line allocations."""
    matched = set()
    problems = []
    pdf_numbers = defaultdict(set)
    for filename in failed_filenames:
        pdf_numbers[filename.casefold()].add(None)
    for filename, number in pdf_aliases:
        pdf_numbers[filename.casefold()].add(number)
    for number, filename, pdf_date, pdf_total, contract in pdf_references:
        pdf_numbers[filename.casefold()].add(number)
        if number in invoices:
            matched.add(number)
            invoice = invoices[number]
            dates = invoice.get("entry_dates", {None: invoice["date"]})
            totals = invoice.get("entry_totals", {next(iter(dates)): invoice["total"]})
            for entry, ap_date in dates.items():
                for field, ap_value, pdf_value in (
                    ("date", ap_date, pdf_date),
                    ("total", totals.get(entry), pdf_total),
                ):
                    if pdf_value is None:
                        problem = f"Can't check · PDF invoice {field} unavailable"
                    elif ap_value is None:
                        problem = f"AP invoice {field} missing or invalid"
                    elif ap_value != pdf_value:
                        problem = f"AP invoice {field} differs from PDF"
                    else:
                        continue
                    problems.append({
                        "Invoice number": number,
                        "PDF": filename,
                        "Problem": problem,
                        "Category": MISSING_EVIDENCE if pdf_value is None else AP_DISCREPANCIES,
                        "AP entry (company / transaction)": f"{entry[0]} / {entry[1]}" if entry else None,
                        f"AP invoice {field}": ap_value,
                        f"PDF invoice {field}": pdf_value,
                    })
                if jobs is not None:
                    expected = jobs.get(contract, {}).get("job")
                    recorded = invoice.get("entry_jobs", {}).get(entry, {invoice.get("job")})
                    if expected is None:
                        problem = "Can't check · PDF contract number missing or unmapped"
                    elif recorded == {expected}:
                        continue
                    elif None not in recorded:
                        problem = "AP job code differs from PDF contract"
                    elif recorded - {None, expected}:
                        problem = "AP job codes missing and incorrect"
                    else:
                        problem = "AP job code missing"
                    problems.append({
                        "Invoice number": number,
                        "PDF": filename,
                        "Problem": problem,
                        "Category": MISSING_EVIDENCE if expected is None else AP_DISCREPANCIES,
                        "AP entry (company / transaction)": f"{entry[0]} / {entry[1]}" if entry else None,
                        "PDF contract number": contract,
                        "AP job code": ", ".join(sorted(code or "(missing)" for code in recorded)),
                        "Expected job code": expected,
                    })
        else:
            problems.append({
                "Invoice number": number,
                "PDF": filename,
                "Problem": "PDF has no AP entry" if number else "PDF invoice number unavailable",
                "Category": MISSING_EVIDENCE,
            })

    for number, invoice in invoices.items():
        for entry, gross_total in invoice.get("entry_gross_totals", {}).items():
            entry_total = invoice["entry_totals"][entry]
            if gross_total is not None and gross_total == entry_total:
                continue
            problems.append({
                "Invoice number": number,
                "Problem": "Can't check · GrossAmt missing or invalid" if gross_total is None else "AP lines do not add up to InvTotal",
                "Category": AP_DISCREPANCIES,
                "AP entry (company / transaction)": f"{entry[0]} / {entry[1]}",
                "AP invoice total": entry_total,
                "GrossAmt line sum": gross_total,
                "GrossAmt minus InvTotal": gross_total - entry_total if gross_total is not None else None,
            })
        # Attachment checks give a more specific reason when entry-level data is available.
        if number not in matched and not invoice.get("entry_attachments"):
            problems.append({
                "Invoice number": number,
                "PDF": invoice["file"],
                "Problem": "Can't check · No uploaded PDF with this invoice number",
                "Category": MISSING_EVIDENCE,
            })
    problems.extend(_attachment_problems(invoices, pdf_numbers))
    return len(matched), problems


def _attachment_problems(invoices, pdf_numbers):
    linked = defaultdict(set)
    for number, invoice in invoices.items():
        for attachments in invoice.get("entry_attachments", {}).values():
            for filename in attachments.values():
                if filename:
                    linked[filename.casefold()].add(number)

    for number, invoice in invoices.items():
        for entry, attachments in invoice.get("entry_attachments", {}).items():
            evidence = {
                "Invoice number": number,
                "AP entry (company / transaction)": f"{entry[0]} / {entry[1]}",
            }
            if not attachments:
                yield {**evidence, "Problem": "No AP attachment", "Category": MISSING_EVIDENCE}
            for attachment_id, filename in attachments.items():
                attachment = {**evidence, "Attachment ID": attachment_id, "PDF": filename}
                if not filename:
                    yield {**attachment, "Problem": "Attachment ID has no filename in Attachment Map", "Category": MISSING_EVIDENCE}
                    continue
                filename_key = filename.casefold()
                other_refs = linked[filename_key] - {number}
                if other_refs:
                    yield {
                        **attachment,
                        "Problem": "Attachment shared by multiple AP references",
                        "Category": AP_DISCREPANCIES,
                        "Shared with APRef": ", ".join(sorted(other_refs)),
                    }

                numbers = pdf_numbers.get(filename_key, set())
                category = MISSING_EVIDENCE
                if not numbers:
                    problem = "Can't check · Attached PDF not uploaded"
                elif numbers == {None}:
                    problem = "Can't check · Attached PDF invoice number unavailable"
                elif len(numbers) > 1:
                    problem = "Can't check · Uploaded PDFs with this filename have conflicting invoice numbers"
                elif number not in numbers:
                    problem = "Attached PDF shows a different invoice number"
                    category = AP_DISCREPANCIES
                else:
                    continue
                yield {
                    **attachment,
                    "Problem": problem,
                    "Category": category,
                    "Printed PDF invoice number": ", ".join(sorted(value or "(unavailable)" for value in numbers)),
                }
