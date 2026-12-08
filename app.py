"""Streamlit interface for PDF text extraction and invoice review."""

from collections import Counter, defaultdict
from datetime import date
from decimal import Decimal, InvalidOperation
from hashlib import sha256
from io import BytesIO, StringIO
from pathlib import Path

import pandas as pd
import pdfplumber
import streamlit as st

from core.ap_export import AP_DISCREPANCIES, MISSING_EVIDENCE, ap_only_invoice_amounts, check_ap_references, load_ap
from core.charges import charge_line_reason, review_charge_line
from core.client_billing import client_line_cost, summarize_client_billing
from core.client_fuel import client_fuel_band, summarize_client_fuel
from core.config import DATA_DIR, D, load_config
from core.dashboard import (
    charge_totals, combine_charge_totals, group_invoice_charges,
    sum_known_invoice_amounts, summarize_dashboard,
)
from core.demurrage import demurrage_lines, index_by_barge
from core.duplicate_charges import find_repeated_charges, resolve_duplicate_credits
from core.eia import EIAIndexError, INDEX_YEAR, fetch_index, load_index
from core.extract import PDFReadError, PDFTextError, read_pdf_pages, save_pdf_extraction
from core.freight import freight_charge, freight_lines, fuel_escalator_lines
from core.overlap import check_demurrage_overlaps
from core.notices import check_trip_notices, load_notices, parse_notices
from core.parse_fields import (
    CREDIT_MEMO_TYPE, DEMURRAGE_TYPE, FREIGHT_TYPE, INVOICE_PARSERS, STORAGE_TYPE,
    get_invoice_type, read_checks, read_contract_number, read_invoice_date, read_invoice_number, read_invoice_total,
)
from core.pdf_preview import find_invoice_rows, render_pdf_page
from core.results_export import client_billing_results, export_results, invoice_line_results
from core.storage import storage_lines


CHARGE_CHECKS = {
    DEMURRAGE_TYPE: ("Demurrage", "DA", demurrage_lines),
    STORAGE_TYPE: ("Storage", "DS", storage_lines),
    FREIGHT_TYPE: ("Freight", "FR", freight_lines),
}
FUEL_ESCALATOR = "Fuel Escalator"
CLIENT_BILLING_CONTRACT = "51207"
ASCENSION_CONTRACT = "51219"

CHARGE_QUANTITIES = {
    DEMURRAGE_TYPE: ("net_days", "calculated_net_days", "billable days"),
    STORAGE_TYPE: ("days", "calculated_net_days", "billable days"),
    FREIGHT_TYPE: ("billed_tons", "calculated_billed_tons", "billed tons"),
}

LINE_COLUMNS = {
    "Freight": {
        "load_date": "Load date",
        "unload_date": "Unload date",
        "ref_code": "Ref. code",
        "actual_tons": "Actual tons",
        "billed_tons": "Billed tons",
    },
    DEMURRAGE_TYPE: {
        "origin": "Origin",
        "orig_place": "Origin placement",
        "orig_release": "Origin release",
        "dest_place": "Destination placement",
        "dest_release": "Destination release",
        "orig_days": "Origin days",
        "dest_days": "Destination days",
        "total_days": "Total days",
        "free_days": "Free days",
        "net_days": "Net days",
    },
    STORAGE_TYPE: {"fleet_in": "Fleet in", "fleet_out": "Fleet out", "days": "Days"},
}

DETAIL_FIELDS = {
    "Freight": {
        "origin": "Origin",
        "destination": "Destination",
        "commodity": "Commodity",
        "rate_basis": "Rate basis",
        "loading_month": "Loading month",
    },
    DEMURRAGE_TYPE: {
        "destination": "Destination",
        "billing_method": "Billing method",
        "free_time_terms": "Free time",
        "calendar_rules": "Calendar rules",
    },
    STORAGE_TYPE: {
        "storage_description": "Storage description",
        "storage_terms": "Storage terms",
    },
}

AP_PROBLEM_DETAILS = {
    "AP entry (company / transaction)": "AP entry",
    "Attachment ID": "Attachment ID",
    "PDF contract number": "Contract",
    "AP job code": "AP job",
    "Expected job code": "Expected job",
    "AP invoice date": "AP date",
    "PDF invoice date": "PDF date",
    "AP invoice total": "AP total",
    "PDF invoice total": "PDF total",
    "GrossAmt line sum": "AP line sum",
    "GrossAmt minus InvTotal": "Line sum − AP total",
    "Shared with APRef": "Shared with",
    "Printed PDF invoice number": "PDF shows",
    "AP entry count": "Entries",
    "AP entries and totals": "AP entries and totals",
}

AP_PROBLEM_ACTIONS = {
    "AP job code missing": "Code the AP entry to the expected job.",
    "AP job code differs from PDF contract": "Recode the AP entry to the expected job.",
    "AP job codes missing and incorrect": "Fill in missing job codes and correct the others to the expected job.",
    "AP invoice date differs from PDF": "Correct the AP date to match the invoice.",
    "AP invoice date missing or invalid": "Enter the date printed on the invoice.",
    "AP invoice total differs from PDF": "Verify the printed total and correct the AP entry.",
    "AP invoice total missing or invalid": "Enter the total printed on the invoice.",
    "AP lines do not add up to InvTotal": "Check the AP line splits against InvTotal and correct the allocation.",
    "Can't check · GrossAmt missing or invalid": "Correct the missing or invalid GrossAmt on the AP lines.",
    "No AP attachment": "Find the invoice or request a copy from Pelican, then attach it to the AP entry.",
    "Attachment ID has no filename in Attachment Map": "Fix the attachment mapping and confirm the PDF opens.",
    "Attachment shared by multiple AP references": "Compare each AP reference with the PDF and correct any wrong links.",
    "Attached PDF shows a different invoice number": "Verify APRef against the printed number and attach the correct invoice.",
    "Can't check · Attached PDF not uploaded": "Upload the PDF listed in the Attachment Map.",
    "Can't check · No uploaded PDF with this invoice number": "Find and upload the PDF with this invoice number.",
    "Can't check · Attached PDF invoice number unavailable": "Open the attached PDF and verify its number. Request a readable copy if needed.",
    "Can't check · Uploaded PDFs with this filename have conflicting invoice numbers": "Identify the correct PDF and fix the attachment link.",
    "PDF invoice number unavailable": "Verify the number on the PDF or request a readable copy.",
    "PDF has no AP entry": "Check for a mistyped AP reference before creating an entry.",
    "Can't check · PDF invoice date unavailable": "Check the date on the PDF or request a readable copy.",
    "Can't check · PDF invoice total unavailable": "Check the printed total or request a readable copy.",
    "Can't check · PDF contract number missing or unmapped": "Verify the invoice contract number and confirm its job mapping.",
    "AP invoice entered more than once": "Verify which AP entry is valid and correct the duplicate before payment.",
}

AP_DATE_TOTAL_PROBLEMS = {
    "AP invoice date differs from PDF",
    "AP invoice date missing or invalid",
    "AP invoice total differs from PDF",
    "AP invoice total missing or invalid",
}


def read_ap_upload(bundled_ap):
    st.session_state.pop("ap_export_error", None)
    uploaded = st.session_state.get("ap_export_upload")
    if uploaded is None:
        if bundled_ap is None:
            st.session_state.pop("ap_export", None)
        else:
            st.session_state["ap_export"] = bundled_ap
        return

    try:
        invoices, problems = load_ap(BytesIO(uploaded.getvalue()))
    except Exception as exc:
        st.session_state["ap_export_error"] = f"Could not read the AP export: {exc}"
    else:
        st.session_state["ap_export"] = {"invoices": invoices, "problems": problems}


def show_ap_export():
    if "bundled_ap_export" not in st.session_state:
        st.session_state["bundled_ap_export"] = None
        try:
            invoices, problems = load_ap(DATA_DIR / "ap_export.xlsx")
        except FileNotFoundError:
            pass
        except Exception as exc:
            st.session_state["bundled_ap_error"] = f"Could not load the bundled AP export: {exc}"
        else:
            st.session_state["bundled_ap_export"] = {"invoices": invoices, "problems": problems}
    bundled_ap = st.session_state["bundled_ap_export"]
    if bundled_ap is not None:
        st.session_state.setdefault("ap_export", bundled_ap)
    st.subheader("AP export")
    uploaded = st.file_uploader(
        "Upload AP export (.xlsx)", type=["xlsx"], key="ap_export_upload",
        on_change=read_ap_upload, args=(bundled_ap,),
        help="Replaces the AP workbook for this session. Remove the upload to restore the bundled workbook.",
    )
    if uploaded is not None and any(
        not {"entry_gross_totals", "entry_jobs", "entry_attachments"}.issubset(invoice)
        for invoice in st.session_state.get("ap_export", {}).get("invoices", {}).values()
    ):
        read_ap_upload(bundled_ap)
    if error := st.session_state.get("ap_export_error"):
        st.error(error)
    if st.session_state.get("ap_export") is None and (error := st.session_state.get("bundled_ap_error")):
        st.error(error)


def read_notice_upload():
    st.session_state.pop("notice_upload_error", None)
    uploaded = st.session_state.get("notice_upload")
    if uploaded is None:
        st.session_state.pop("ascension_notice_override", None)
        return
    try:
        notices = parse_notices(StringIO(uploaded.getvalue().decode("utf-8-sig"), newline=""))
    except ValueError as exc:
        st.session_state["notice_upload_error"] = f"Could not read Ascension notices: {exc}"
    else:
        st.session_state["ascension_notice_override"] = (uploaded.name, notices)


def show_notice_upload():
    with st.expander("Ascension notices"):
        st.file_uploader(
            "Upload notices (.csv)", type=["csv"], key="notice_upload", on_change=read_notice_upload,
            help="Replaces the notices for this session. Remove the upload to restore the bundled notices.",
        )
        if error := st.session_state.get("notice_upload_error"):
            st.error(error)
        override = st.session_state.get("ascension_notice_override")
        st.caption(f"Using {override[0]}" if override else "Using bundled notices")


def show_contract_rules(config):
    with st.expander("Contract rules"):
        locations = config.get("locations", {})
        origins = locations.get("origins", {})
        if freight := config.get("freight"):
            st.markdown("**Freight**")
            st.caption(f"Minimum billed weight is {D(freight['min_billed_tons']):,} tons per barge.")
            destinations = locations["destinations"]
            st.dataframe([
                {
                    "Route": f"{origins[route['origin']]['name']} → {destinations[route['dest']]['name']}",
                    "USD/ton": f"{D(route['rate_per_ton']):.2f}",
                }
                for route in freight["routes"]
            ], hide_index=True)

        if fuel := config.get("fuel_escalator"):
            st.markdown("**Fuel escalator**")
            st.caption(f"Use the load-month EIA diesel index less {D(fuel['base_price']):.2f} USD/gal, then apply the origin factor.")
            st.dataframe([
                {"Origin": origins[origin]["name"], "Gal/ton": f"{D(factor):.2f}"}
                for origin, factor in fuel["gallons_per_ton"].items()
            ], hide_index=True)

        time_charges = [
            {"Charge": label, "Free days": rules["free_days"], "USD/day": f"{D(rules['rate_per_day']):.2f}"}
            for label in ("Demurrage", "Storage") if (rules := config.get(label.lower()))
        ]
        if time_charges:
            st.markdown("**Demurrage and storage**")
            st.dataframe(time_charges, hide_index=True)
            clock = config["time_counting"]
            partial = "Partial blocks count as full days." if clock["part_day_is_full"] else "Only full blocks count."
            st.caption(f"Time is counted in {clock['day_hours']}-hour blocks. {partial}")
            if demurrage := config.get("demurrage"):
                sunday = "use" if demurrage["sundays_use_free_time"] else "are excluded from"
                holiday = "use" if demurrage["holidays_use_free_time"] else "are excluded from"
                charged = "are charged" if demurrage["holidays_charged_after_free_time"] else "are excluded from charges"
                st.caption(f"For demurrage, Sundays {sunday} free time. Holidays {holiday} free time and {charged} after free time ends.")
                if holidays := config.get("holidays"):
                    st.caption("Contract holidays · " + ", ".join(f"{date.fromisoformat(str(day)):%b %d, %Y}" for day in holidays))


def show_ap_export_details(invoices, selected_months):
    if export := st.session_state.get("ap_export"):
        problems = [
            (number, issue) for number, issue in export["problems"]
            if not selected_months or number in invoices
        ]
        st.caption(f"{len(invoices)} unique invoices · {len(problems)} issues to review")
        if invoices:
            with st.expander("AP invoices"):
                st.dataframe(
                    [
                        {
                            "Invoice number": invoice["number"],
                            "Invoice date": invoice["date"],
                            "AP total (USD)": f"{invoice['total']:,.2f}",
                            "Job": invoice["job"],
                            "Description": invoice["description"],
                            "Attached PDF": invoice["file"],
                        }
                        for invoice in invoices.values()
                    ],
                    hide_index=True,
                )
        if problems:
            with st.expander("AP import issues"):
                st.dataframe(
                    [{"Invoice number": number, "Issue": issue} for number, issue in problems],
                    hide_index=True,
                )


def show_invoice(invoice_type, invoice, checked_lines=None):
    st.subheader("Invoice")
    if invoice_type is None:
        st.warning("No invoice type was detected in the extracted text.")
        return

    st.text(f"Invoice type: {invoice_type}")
    if invoice_type not in INVOICE_PARSERS:
        st.info("Parsing is unavailable for this invoice type.")
        return

    if invoice is None:
        st.warning("The required invoice fields could not be parsed from the extracted text.")
        return

    number, date, contract, total = st.columns(4)
    number.metric("Invoice number", invoice["number"])
    date.metric("Invoice date", invoice["date"].strftime("%m/%d/%Y"))
    contract.metric("Contract number", invoice["contract"])
    total.metric("Printed total", f"${invoice['total']:,.2f}")

    details = {"terms": "Payment terms", **DETAIL_FIELDS[invoice_type], "note": "Note"}
    for field, label in details.items():
        if invoice.get(field):
            st.text(f"{label}: {invoice[field]}")
    if invoice_type == "Freight":
        st.text(f"Printed billed tons: {invoice['billed_tons']:,.2f}")
    if invoice.get("invoice_amount") is not None:
        st.text(f"Printed invoice amount: ${invoice['invoice_amount']:,.2f}")

    if invoice.get("issuer") or invoice.get("bill_to"):
        with st.expander("Billing contacts"):
            if invoice.get("issuer"):
                st.text(f"From: {invoice['issuer']}\n{invoice['issuer_address']}\n{invoice['issuer_phone']}")
            if invoice.get("bill_to"):
                st.text(f"Bill to: {invoice['bill_to']}\n{invoice['bill_to_address']}")

    for issue in read_checks(invoice):
        st.warning(issue)

    if not invoice["lines"]:
        st.warning("No barge line items were parsed.")
        return
    if invoice_type == FREIGHT_TYPE and checked_lines == []:
        st.info("No base freight lines were available to check.")
        return

    columns = LINE_COLUMNS[invoice_type]
    rows = []
    for line in invoice["lines"] if checked_lines is None else checked_lines:
        row = {"Barge": line["barge"]}
        if checked_lines is not None:
            row["Check"] = "Matches contract" if line["Satisfied"] else "⚠️ Possible issue"
        row.update({
            **{label: line[field] for field, label in columns.items()},
            "Rate": f"${line['rate']:,.2f}",
            "Amount": f"${line['amount']:,.2f}",
            "Source line": line["source_line"],
        })
        if checked_lines is not None:
            label = CHARGE_CHECKS[invoice_type][0]
            _, quantity_field, _ = CHARGE_QUANTITIES[invoice_type]
            amount_field = f"calculated_{label.lower()}"
            expected = line[amount_field]
            row.update({
                ("Contract billed tons" if invoice_type == FREIGHT_TYPE else "Contract net days"): line[quantity_field],
                "Contract rate": format_usd(line["contract_rate"]),
                "Contract amount": f"${expected:,.2f}" if expected is not None else None,
                "Satisfied": line["Satisfied"],
                "Reason": charge_line_reason(line),
            })
            if error := line.get("calculation_error"):
                st.warning(f"{line['barge']}: {error}")
        rows.append(row)
    st.dataframe(rows, hide_index=True)


def parse_invoice_review(result):
    text = "\n".join(page["text"] for page in result["pages"])
    number = read_invoice_number(text)
    invoice_date = read_invoice_date(text)
    total = read_invoice_total(text)
    contract = read_contract_number(text)
    issues = [
        f"Missing {field}." for field, value in (
            ("date", invoice_date), ("contract number", contract), ("printed total", total),
        ) if value is None
    ]
    issues.extend(page["read_error"] for page in result["pages"] if page.get("read_error"))
    invoice_type = get_invoice_type(text)
    parser = INVOICE_PARSERS.get(invoice_type)
    invoice = None
    if parser and all(value is not None for value in (number, invoice_date, contract, total)):
        try:
            invoice = parser(text)
        except (AttributeError, ValueError, InvalidOperation) as exc:
            issues.append(str(exc) if invoice_type == CREDIT_MEMO_TYPE else "Could not parse the invoice lines.")
        else:
            if invoice_type != CREDIT_MEMO_TYPE and read_checks(invoice):
                issues.append("Lines and total differ.")
            if invoice_type != CREDIT_MEMO_TYPE and not invoice["lines"]:
                issues.append("No charge lines found.")
    elif not parser:
        issues.append("Invoice type missing or unsupported.")
    reference = (number, result["filename"], invoice_date.date() if invoice_date else None, total, contract)
    return {
        "extraction": result,
        "invoice_type": invoice_type,
        "invoice": invoice,
        "reference": reference,
        "upload_issues": issues,
    }


def collect_invoice_reviews(files, reviews):
    results = []
    extraction_errors = []
    by_hash = {}
    by_number = {}
    for (_, digest), review in reviews.items():
        number = invoice_pdf_reference(review)[0]
        if number:
            by_hash.setdefault(digest, review)
            by_number.setdefault(number.casefold(), review)
    for filename, pdf_bytes in files:
        digest = sha256(pdf_bytes).hexdigest()
        outcome = {"PDF": filename, "Invoice number": None, "Status": "Rejected"}
        results.append(outcome)
        if earlier := by_hash.get(digest):
            number = invoice_pdf_reference(earlier)[0]
            if filename != earlier["extraction"]["filename"]:
                earlier.setdefault("aliases", set()).add(filename)
            outcome.update({"Invoice number": number, "Status": "Skipped", "Message": "Already uploaded."})
            continue
        try:
            pages = read_pdf_pages(pdf_bytes)
            review = parse_invoice_review({"filename": filename, "pages": pages})
            number = review["reference"][0]
            outcome["Invoice number"] = number
            if not number:
                message = "No invoice number found."
            elif earlier := by_number.get(number.casefold()):
                outcome.update({
                    "Status": "Needs review",
                    "Message": f"Differs from the earlier upload. Kept {earlier['extraction']['filename']}.",
                })
                continue
            else:
                review["extraction"] = save_pdf_extraction(pdf_bytes, filename, pages, Path(__file__).parent / "temp")
                reviews[(filename, digest)] = review
                by_hash[digest] = by_number[number.casefold()] = review
                if issues := review["upload_issues"]:
                    outcome.update({"Status": "Needs review", "Message": " ".join(issues)})
                else:
                    outcome.update({"Status": "Accepted", "Message": "Added."})
                continue
        except PDFReadError:
            message = "Not a readable PDF."
        except PDFTextError as exc:
            message = f"Could not read any text. {exc}"
        except Exception as exc:
            message = f"Could not process PDF. {exc}"
        outcome["Message"] = message
        extraction_errors.append((filename, message))
    return results, extraction_errors


@st.cache_data(show_spinner="Preparing bundled invoices...")
def load_bundled_invoices(sources):
    reviews, files, errors = {}, [], []
    for filename, _modified in sources:
        path = Path(filename)
        try:
            files.append((path.name, path.read_bytes()))
        except OSError:
            errors.append((path.name, "Could not read bundled PDF."))
    _, extraction_errors = collect_invoice_reviews(files, reviews)
    return reviews, errors + extraction_errors


def add_invoices(uploaded_files, reviews):
    previous = set(reviews)
    with st.spinner("Extracting invoice text..."):
        files = ((uploaded.name, uploaded.getvalue()) for uploaded in uploaded_files)
        results, extraction_errors = collect_invoice_reviews(files, reviews)
    if selected_months := st.session_state.get("invoice_months"):
        added_months = {
            invoice_date.strftime("%Y-%m")
            for key in reviews.keys() - previous
            if (invoice_date := reviews[key]["reference"][2])
        }
        if added_months - set(selected_months):
            st.session_state["invoice_months"] = sorted(set(selected_months) | added_months)
    st.session_state["invoice_extraction_errors"] = extraction_errors
    st.session_state["invoice_upload_results"] = results


def failed_pdf_filenames():
    return {
        filename
        for key in ("bundled_invoice_errors", "invoice_extraction_errors")
        for filename, _ in st.session_state.get(key, [])
    }


def show_extraction(result):
    st.subheader("Extraction review")
    pages, characters, method = st.columns(3)
    pages.metric("Pages", result["page_count"])
    characters.metric("Characters", result["character_count"])
    method.metric("Method", result["method"])
    st.caption(f"Saved under: `{result['run_directory']}`")

    if result["pages"]:
        tabs = st.tabs([
            f"Page {page['page']} · OCR" if page.get("method") == "ocr" else f"Page {page['page']}"
            for page in result["pages"]
        ])
        for tab, page in zip(tabs, result["pages"]):
            with tab:
                st.text_area(
                    "Extracted text",
                    value=page["text"] or "[No text detected]",
                    height=360,
                    key=f"page_{result['run_name']}_{page['page']}",
                )

    st.sidebar.download_button(
        "Download combined text",
        data=Path(result["text_path"]).read_bytes(),
        file_name=f"{Path(result['filename']).stem}_pdfplumber.txt",
        mime="text/plain",
    )


def check_batch_charges(reviews, ap_invoices, uploaded_filenames, config, invoice_type):
    label, prefix, check_lines = CHARGE_CHECKS[invoice_type]
    amount_field = f"calculated_{label.lower()}"
    rows = []
    barge_lines = []
    parsed_numbers = set()
    for review in reviews:
        if review["invoice_type"] != invoice_type:
            continue
        invoice = review["invoice"]
        result = review["extraction"]
        filename = result["filename"]
        number, _, invoice_date, reference_total, contract = invoice_pdf_reference(review)
        upload_issues = review.get("upload_issues", [])
        if number:
            parsed_numbers.add(number)
        ocr_pages = [page["page"] for page in result["pages"] if page.get("method") == "ocr"]
        if invoice is not None:
            review["checked_lines"] = check_lines(invoice, filename, config)
        lines = review.get("checked_lines", [])
        barge_lines.extend(lines)
        source_lines = invoice["lines"] if invoice else []
        printed_lines_total = sum((line["amount"] for line in source_lines), Decimal("0")) if source_lines else None
        invoice_total = invoice["total"] if invoice else reference_total
        printed_total = invoice_total
        fuel = {}
        if invoice_type == FREIGHT_TYPE:
            printed_total = sum((line["amount"] for line in lines), Decimal("0")) if lines else None
            fuel_lines = fuel_escalator_lines(invoice, st.session_state.get("eia_index") or {}, config) if invoice else []
            if fuel_lines:
                fuel = {"lines": fuel_lines, "printed_total": sum(line["amount"] for line in fuel_lines)}
                if any(line["Satisfied"] is None for line in fuel_lines):
                    fuel["status"] = "Check unavailable"
                else:
                    fuel["contract_total"] = sum(line["contract_charge"] for line in fuel_lines)
                    fuel["status"] = "Matches contract" if all(line["Satisfied"] for line in fuel_lines) else "Possible issue"
        invoice_total_issue = (
            printed_lines_total is not None and printed_lines_total != invoice_total
        )
        calculated = None
        if not invoice:
            status = "PDF fields unavailable"
        elif not lines or any(line["Satisfied"] is None for line in lines):
            status = "Contract check unavailable"
        else:
            calculated = sum((line[amount_field] for line in lines), Decimal("0"))
            matches = calculated == printed_total and all(line["Satisfied"] for line in lines) and not invoice_total_issue
            status = "Matches contract" if matches else "Review discrepancy"
        if upload_issues or (ocr_pages and status != "Matches contract"):
            status = "Needs review"
        rows.append(
            {
                "number": number,
                "date": invoice_date,
                "filename": filename,
                "contract": contract,
                "printed_total": printed_total,
                "invoice_total": invoice_total,
                "calculated_total": calculated,
                "printed_lines_total": printed_lines_total,
                "invoice_total_issue": invoice_total_issue,
                "status": status,
                "issue_lines": [line for line in lines if line["Satisfied"] is not True],
                "checked_lines": lines,
                "amount_field": amount_field,
                "review_id": result["run_name"],
                "source_path": result["source_path"],
                "invoice_type": invoice_type,
                "ocr_pages": ocr_pages,
                "upload_issues": upload_issues,
                "fuel": fuel,
            }
        )

    failed_filenames = failed_pdf_filenames()
    for number, invoice in ap_invoices.items():
        filename = invoice["file"]
        if not number.startswith(prefix) or number in parsed_numbers:
            continue
        if not filename:
            status = "No PDF attached in AP export"
        elif filename in uploaded_filenames:
            status = "Invoice number unverified in uploaded PDF"
        elif filename in failed_filenames:
            status = "Text extraction failed"
        else:
            continue
        rows.append(
            {
                "number": number,
                "filename": filename,
                "contract": None,
                "printed_total": None,
                "calculated_total": None,
                "status": status,
            }
        )

    st.session_state[f"{label.lower()}_by_barge"] = index_by_barge(barge_lines)
    return rows


def format_usd(amount):
    return f"${amount:,.2f}" if amount is not None else "—"


def show_charge_metrics(label, summary, ap_invoices):
    billed, owed, dispute, unchecked = st.columns(4)
    is_freight = label == FREIGHT_TYPE
    scope = "Base freight" if is_freight else label
    with billed:
        st.metric(f"{scope} billed · PDFs read", format_usd(summary["pdf_billed"]))
        st.caption(f"{summary['pdf_count']} unique invoices read")
    with owed:
        st.metric(f"{scope} owed · provisional", format_usd(summary["owed"]))
        st.caption(f"{summary['checked_count']} invoices checked against the contract")
    with dispute:
        st.metric(f"{scope} to dispute · provisional", format_usd(summary["dispute_total"]))
        if summary["disputes"]:
            st.caption(", ".join(summary["disputes"]))

    with unchecked:
        amounts = summary["unchecked"]
        ap_amounts = [amount for amount in amounts.values() if amount is not None]
        if is_freight:
            st.metric("Freight invoices awaiting a check", len(amounts) if ap_invoices is not None or amounts else "—")
        else:
            st.metric(f"{label} awaiting a check · AP amount", format_usd(sum(ap_amounts) if ap_amounts else None))
        if not amounts and ap_invoices is not None:
            st.caption(f"All {label} AP invoices checked.")


def month_label(month):
    return date.fromisoformat(f"{month}-01").strftime("%B %Y")


def toggle_dispute_workspace():
    st.session_state["review_section"] = "Disputes" if st.session_state["show_dispute_details"] else "Dashboard"
    st.session_state["headline_detail"] = None


def show_dashboard(
    charge_rows, ap_invoices, selected_months, breakdown,
    pdf_amounts, ap_only_amounts, jobs, client_billing,
):
    st.subheader("Dashboard")
    summaries = {
        invoice_type: summarize_dashboard(charge_rows[invoice_type], ap_invoices, date.min, date.max, prefix)
        for invoice_type, (_, prefix, _) in CHARGE_CHECKS.items()
    }
    summaries[FUEL_ESCALATOR] = summarize_dashboard(charge_rows[FUEL_ESCALATOR], None, date.min, date.max)
    combined = combine_charge_totals(summaries.values())
    pdf_billed, pdf_count = sum_known_invoice_amounts(pdf_amounts)
    ap_only_billed, ap_only_count = sum_known_invoice_amounts(ap_only_amounts)
    billed = (pdf_billed or Decimal(0)) + (ap_only_billed or Decimal(0)) if pdf_count or ap_only_count else None
    disputed = {number for summary in summaries.values() for number in summary["disputes"]}
    client_rows = [row for result in client_billing.values() for row in result["rows"]]
    client_total = sum(row["client_total"] for row in client_rows) if client_rows else None
    total, dispute, cannot_check, client = (column.container(border=True) for column in st.columns(4))
    total.metric("Total Pelican billed", format_usd(billed))
    if ap_invoices is None:
        total.caption(f"{pdf_count} from PDFs, after credits")
    else:
        total.caption(f"{pdf_count} from PDFs + {ap_only_count} from AP, after credits")
    if pdf_count < len(pdf_amounts):
        total.caption(f"{len(pdf_amounts) - pdf_count} PDF totals unavailable")
    total.button(
        "View billed invoices", key="view_billed_invoices",
        on_click=st.session_state.update,
        args=({"review_section": "Invoices", "invoice_charge_type": "Billed sources", "headline_detail": None},),
        disabled=not (pdf_amounts or ap_only_amounts),
    )
    dispute.metric("To dispute", format_usd(combined["dispute_total"]))
    dispute.caption(f"{len(disputed)} {'invoice' if len(disputed) == 1 else 'invoices'}")
    dispute.toggle("Review disputes", key="show_dispute_details", on_change=toggle_dispute_workspace)
    cannot_check.metric("Can’t check", format_usd(ap_only_billed if ap_invoices is not None else None))
    if ap_invoices is not None:
        count = len(ap_only_amounts)
        cannot_check.caption(f"{count} {'invoice' if count == 1 else 'invoices'} without a matching PDF")
        if ap_only_count < count:
            cannot_check.caption(f"{count - ap_only_count} AP totals missing or conflicting")
    else:
        cannot_check.caption("Upload the AP export")
    cannot_check.button(
        "View AP-only invoices", key="view_ap_only_invoices",
        on_click=st.session_state.update, args=({"headline_detail": "ap_only"},),
        disabled=not ap_only_amounts,
    )
    client.metric("Billable to clients", format_usd(client_total))
    if client_billing:
        months = ", ".join(map(month_label, sorted(selected_months))) if selected_months else "All months"
        names = " and ".join(
            jobs[contract]["name"] for contract, result in client_billing.items()
            if result["rows"] or not result.get("error")
        )
        if names:
            client.caption(f"{names} · {months}")
    client.button(
        "View client breakdown", key="view_client_breakdown", on_click=st.session_state.update,
        args=({
            "review_section": "Client billing", "client_billing_contract": None,
            "client_billing_month": None, "headline_detail": None,
        },),
        disabled=not client_rows,
    )

    with breakdown.expander("Charge breakdown"):
        pdf_col, contract_col = st.columns(2)
        pdf_col.metric("Total billed · uploaded PDFs", format_usd(pdf_billed if pdf_count else None))
        contract_col.metric("Owed per contract", format_usd(combined["owed"]))
        if combined["checked_count"] < combined["pdf_count"]:
            contract_col.caption(f"{combined['checked_count']} of {combined['pdf_count']} charge groups checked")
        for invoice_type, (label, _, _) in CHARGE_CHECKS.items():
            show_charge_metrics(label, summaries[invoice_type], ap_invoices)
    return summaries


def calculate_client_billing(charge_rows, job):
    idle_time, fuel = job["idle_time"], job["fuel"]
    markups = {}
    if idle_time["billable"] and not idle_time["notice_required"]:
        markups = dict.fromkeys((DEMURRAGE_TYPE, STORAGE_TYPE), D(idle_time["markup"]))
    if fuel["method"] == "escalator_pass_through":
        markups[FUEL_ESCALATOR] = D(fuel["markup"])

    return summarize_client_billing(charge_rows, CLIENT_BILLING_CONTRACT, markups)


def calculate_ascension_billing(charge_rows, job, evidence):
    idle_time = job["idle_time"]
    try:
        override = st.session_state.get("ascension_notice_override")
        notices = override[1] if override else load_notices(idle_time["notice_file"])
    except (OSError, ValueError) as exc:
        return {"rows": [], "pending": 0, "error": f"Could not load Ascension notices: {exc}"}
    checks = check_trip_notices(
        [line for line in evidence[STORAGE_TYPE] if line["contract"] == ASCENSION_CONTRACT],
        [line for line in evidence[DEMURRAGE_TYPE] if line["contract"] == ASCENSION_CONTRACT],
        notices, idle_time["notice_days"],
    )
    markups = dict.fromkeys((DEMURRAGE_TYPE, STORAGE_TYPE), D(idle_time["markup"]))
    rows, pending = summarize_client_billing(charge_rows, ASCENSION_CONTRACT, markups, checks)
    return {"rows": rows, "pending": pending}


def client_billing_rule(job):
    idle, fuel = job["idle_time"], job["fuel"]
    if job["client_contract"] == "lump_sum":
        return "Lump sum. No pass-through charges."
    if fuel["method"] == "monthly_band":
        _, lower, upper = client_fuel_band(fuel)
        return (f"Idle time needs notice within {idle['notice_days']} days of destination release. "
                f"Fuel band ${lower:.3f}–${upper:.3f}/gal, {D(fuel['cap_tons']):,.0f}-ton cap.")
    idle_markup, fuel_markup = D(idle["markup"]), D(fuel["markup"])
    if idle_markup == fuel_markup:
        return f"Eligible idle time and fuel escalator at cost plus {idle_markup:.0%}."
    return f"Idle time at cost plus {idle_markup:.0%}. Fuel escalator at cost plus {fuel_markup:.0%}."


def show_monthly_client_billing(jobs, months, client_billing):
    jobs = {
        contract: job for contract, job in jobs.items()
        if contract in client_billing or job.get("client_contract") == "lump_sum"
    }
    if not jobs or not months:
        return
    st.subheader("Billable by client and month")
    month_columns = {month_label(month): month for month in sorted(months)}
    monthly_totals = defaultdict(Decimal)
    lump_sum_contracts = {contract for contract, job in jobs.items() if job.get("client_contract") == "lump_sum"}
    rows = []
    for contract, job in jobs.items():
        if contract in lump_sum_contracts:
            amounts, job_total = dict.fromkeys(month_columns, "$0.00"), "$0.00"
        else:
            result = client_billing[contract]
            subtotals = defaultdict(Decimal)
            for row in result["rows"]:
                subtotals[row["month"]] += row["client_total"]
                monthly_totals[row["month"]] += row["client_total"]
            amounts = {label: format_usd(subtotals.get(month)) for label, month in month_columns.items()}
            job_total = "Notices unavailable" if result.get("error") and not subtotals else format_usd(
                sum(subtotals.values()) if subtotals else None
            )
        rows.append({
            "Client job": f"{job['name']} · {job['job']}",
            **amounts,
            "Total": job_total,
            "Billing rule": client_billing_rule(job),
        })
    rows.append({
        "Client job": "Total",
        **{label: format_usd(monthly_totals.get(month)) for label, month in month_columns.items()},
        "Total": format_usd(sum(monthly_totals.values()) if monthly_totals else None),
        "Billing rule": "",
    })
    contracts = [*jobs, None]
    actions = {
        (index, column): (contract, month_columns.get(column))
        for index, (contract, row) in enumerate(zip(contracts, rows))
        for column in (*month_columns, "Total")
        if row[column].startswith("$")
    }
    if actions:
        version = st.session_state.get("client_grid_version", 0)
        grid_key = f"monthly_client_grid_{version}"

        def open_amount(cell):
            contract, month = actions[cell]
            st.session_state.update({
                "review_section": "Client billing",
                "client_billing_contract": contract,
                "client_billing_month": month,
                "headline_detail": None,
                "client_grid_version": version + 1,
            })

        def select_amount():
            cells = st.session_state[grid_key]["selection"]["cells"]
            if cells and (cell := tuple(cells[0])) in actions:
                st.session_state["client_breakdown_picker"] = cell
                open_amount(cell)

        styled = pd.DataFrame(rows).style.format(
            lambda amount: f"{amount} ›" if amount.startswith("$") else amount,
            subset=[*month_columns, "Total"],
        )
        st.caption("Select an amount marked › to see its charges and source invoices.")
        st.dataframe(styled, hide_index=True, key=grid_key, selection_mode="single-cell", on_select=select_amount)
        picker, action = st.columns([3, 1], vertical_alignment="bottom")
        selected = picker.selectbox(
            "Client and month", list(actions), index=None, key="client_breakdown_picker",
            format_func=lambda cell: f"{rows[cell[0]]['Client job']} · {cell[1]} · {rows[cell[0]][cell[1]]}",
            placeholder="Choose a client amount",
        )
        action.button(
            "Open billing details", key="open_client_amount", on_click=open_amount,
            args=(selected,), disabled=selected is None,
        )
    else:
        st.dataframe(rows, hide_index=True)
    pending = sum(result["pending"] + result.get("fuel_pending", 0) for result in client_billing.values())
    if pending:
        st.caption(f"{pending} charge {'group is' if pending == 1 else 'groups are'} awaiting verification or fuel prices.")


def show_client_billing(contract, jobs, client_billing, month):
    st.subheader("Client billing")
    job = jobs.get(contract)
    if contract and job is None:
        st.warning(f"Client billing rules for contract {contract} are unavailable.")
        return
    if job:
        st.caption(f"{job['name']} · Job {job['job']} · Contract {contract}")
        st.caption(client_billing_rule(job).replace("$", r"\$"))
        if job["fuel"]["method"] == "monthly_band":
            st.caption("Fuel uses the freight invoice month’s EIA price.")
    if month:
        st.caption(month_label(month))
        st.button(
            "Show all selected months", on_click=st.session_state.update,
            args=({"client_billing_month": None},),
        )
    if job and job.get("client_contract") == "lump_sum":
        st.metric("Total to bill client", "$0.00")
        return
    results = client_billing.items() if contract is None else [(contract, client_billing.get(contract, {}))]
    rows, pending = [], 0
    for job_contract, result in results:
        if error := result.get("error"):
            st.warning(error)
        if fuel_pending := result.get("fuel_pending"):
            st.warning(f"{fuel_pending} freight invoice(s) awaiting a verified fuel adjustment in the selected months.")
        pending += result.get("pending", 0)
        rows.extend(
            {**row, "client_name": jobs[job_contract]["name"], "contract": job_contract}
            for row in result.get("rows", ()) if not month or row["month"] == month
        )
    if pending and not month:
        st.warning(f"{pending} invoice charge groups are awaiting a complete check or invoice date.")
    if not rows:
        st.info("No checked client-billable charges in this view.")
        return

    base, markup, total = st.columns(3)
    base.metric("Billable cost", format_usd(sum(row["cost"] for row in rows)))
    markup.metric("Client markup", format_usd(sum(row["markup"] for row in rows)))
    rates = {row["rate"] for row in rows}
    show_rate_in_table = contract is None or len(rates) > 1
    if not show_rate_in_table:
        markup.caption(f"Markup rate · {next(iter(rates)):.2%}")
    total.metric("Total to bill client", format_usd(sum(row["client_total"] for row in rows)))
    st.caption("Markup is rounded to cents on each monthly charge subtotal.")
    st.caption("Select Review to see the source lines and PDFs for a charge subtotal.")
    show_review_table([{"client_charge": row} for row in rows], [
        {
            "Invoice month": month_label(row["month"]),
            "Contract": f"{row['client_name']} · {row['contract']}",
            "Charge type": CHARGE_CHECKS[row["kind"]][0] if row["kind"] in CHARGE_CHECKS else row["kind"],
            "Billable cost": format_usd(row["cost"]),
            **({"Markup rate": f"{row['rate']:.2%}"} if show_rate_in_table else {}),
            "Markup": format_usd(row["markup"]),
            "Client total": format_usd(row["client_total"]),
        }
        for row in rows
    ], "client_billing")


def show_batch_charges(rows, label):
    if not rows:
        return
    st.subheader(f"{label} by invoice")
    pdf_count = sum("review_id" in row for row in rows)
    st.caption(f"{pdf_count} uploaded PDFs with {label.lower()} charges. Select Review to open an invoice.")
    charge_label = "base freight" if label == FREIGHT_TYPE else label.lower()
    if label == FREIGHT_TYPE:
        st.caption("Base freight subtotals cover transportation lines only.")
    show_review_table(
        rows,
        [
            {
                "Invoice number": row["number"],
                "PDF": row["filename"],
                ("Base freight status" if label == FREIGHT_TYPE else "Status"): (
                    "Duplicate charge" if row["duplicate_lines"] else (
                        "⚠️ Possible issue"
                        if has_charge_issue(row) and row["status"] != "Needs review"
                        else "Duplicate credited" if row["credit_memos"] and row["status"] == "Matches contract"
                        else row["status"]
                    )
                ),
                "Text source": ("OCR" if row.get("ocr_pages") else "PDF text") if "review_id" in row else None,
                "Contract": row["contract"],
                f"Printed {charge_label} total": format_usd(row["printed_total"]) if row["printed_total"] is not None else None,
                f"Contract {charge_label}": format_usd(
                    charge_totals(row)[0]
                    if row["duplicate_lines"] or row["credit_memos"] or row.get("overlap_adjustment")
                    else row["calculated_total"]
                ),
                "Matching charge lines": len(row["repeat_matches"]),
            }
            for row in rows
        ],
        label.lower(),
    )


def show_review_table(rows, display_rows, key):
    click_key = f"{key}_review_click"

    def select_invoice():
        click = st.session_state[click_key]
        if click is not None and 0 <= click["row"] < len(rows):
            st.session_state.pop("open_pdf_preview", None)
            st.session_state["invoice_review_to_open"] = rows[click["row"]]

    st.dataframe(
        [{"Action": "Review", **row} for row in display_rows],
        hide_index=True,
        key=f"{key}_invoice_table",
        column_config={"Action": st.column_config.ButtonColumn(
            width=30, type="primary", key=click_key, on_click=select_invoice,
            help="Open the details for this row.",
        )},
    )


def show_dispute_details(charge_rows, summaries):
    entries = []
    pdf_charges = defaultdict(list)
    for invoice_type, charges in charge_rows.items():
        label = FUEL_ESCALATOR if invoice_type == FUEL_ESCALATOR else CHARGE_CHECKS[invoice_type][0]
        disputes = summaries[invoice_type]["disputes"]
        seen = set()
        for row in charges:
            if not row.get("source_path"):
                continue
            if row["number"] and row["printed_total"] is not None:
                if row["number"] in seen:
                    continue
                seen.add(row["number"])
            calculated, _ = charge_totals(row)
            dispute = disputes.get(row["number"])
            if dispute is None and not has_charge_issue(row) and row["status"] == "Matches contract":
                continue
            reasons = [
                f"{line['barge']} matches the charge on {row['repeat_matches'][line['source_line']]['original']}."
                for line in row["duplicate_lines"]
            ]
            reasons.extend(row["upload_issues"])
            reasons.extend(charge_line_reason(line) for line in row["issue_lines"] if line["issues"])
            if row["invoice_total_issue"] and "Lines and total differ." not in reasons:
                reasons.append("The printed invoice total differs from the sum of the parsed lines.")
            if not reasons:
                reasons.append(row["status"])
            if dispute is None and calculated is not None and row["printed_total"] is not None:
                dispute = Decimal(0)
            pdf_charges[row["review_id"]].append(row)
            entries.append((dispute, row, {
                "Invoice number": row["number"],
                "Charge type": label,
                "PDF": row["filename"],
                "Printed charge": format_usd(row["printed_total"]),
                "Owed": format_usd(calculated),
                "Dispute amount": format_usd(dispute),
                "Reason": " ".join(dict.fromkeys(reasons)),
                "Status": "Dispute" if dispute else "Needs review",
            }))
    total = combine_charge_totals(summaries.values())["dispute_total"]
    st.metric("Dispute table total", format_usd(total))
    if entries:
        entries.sort(key=lambda entry: entry[0] if entry[0] is not None else Decimal("-1"), reverse=True)
        st.caption("Select Review to see the calculation and highlighted PDF rows.")
        show_review_table(
            [{**row, "pdf_charges": pdf_charges[row["review_id"]]} for _, row, _ in entries],
            [display for _, _, display in entries],
            "dispute_details",
        )
    else:
        st.info("There are no flagged charges in the uploaded PDFs.")


def document_review_row(review, status):
    number, filename, _, _, _ = invoice_pdf_reference(review)
    result = review["extraction"]
    return {
        "document_preview": True,
        "number": number,
        "filename": filename,
        "status": status,
        "source_path": result["source_path"],
        "review_id": result["run_name"],
        "ocr_pages": [page["page"] for page in result["pages"] if page.get("method") == "ocr"],
        "upload_issues": review.get("upload_issues", []),
    }


def show_billed_sources(detail, reviews, pdf_amounts, ap_invoices, ap_only_amounts, invoice_groups):
    ap_only = detail == "ap_only"
    st.subheader("AP-only invoices" if ap_only else "Total Pelican billed · invoice records")
    if ap_only:
        st.button("Close invoice details", on_click=st.session_state.update, args=({"headline_detail": None},))
    rows, display = [], []
    if not ap_only:
        by_pdf = {next(iter(group.values()))["review_id"]: group for group in invoice_groups}
        shown = set()
        for review in reviews:
            number, filename, invoice_date, _, _ = invoice_pdf_reference(review)
            if number not in pdf_amounts or number in shown:
                continue
            shown.add(number)
            amount = pdf_amounts[number]
            amount = amount if amount is not None and amount.is_finite() else None
            group = by_pdf.get(review["extraction"]["run_name"])
            source = "Credit memo PDF" if review["invoice_type"] == CREDIT_MEMO_TYPE else "Invoice PDF"
            status = "Included" if amount is not None else "Printed total unavailable"
            if group:
                rows.append({"invoice": next(iter(group.values())), "charges": group})
            else:
                rows.append(document_review_row(review, status))
            display.append({
                "Invoice number": number, "Invoice date": invoice_date, "PDF or AP attachment": filename,
                "Source": source, "Billed amount": format_usd(amount), "Status": status,
            })
    for number, amount in ap_only_amounts.items():
        invoice = ap_invoices[number]
        amount = amount if amount is not None and amount.is_finite() else None
        rows.append({
            "number": number, "filename": invoice["file"],
            "status": f"Can’t check · AP InvTotal {format_usd(amount)} · No matching uploaded PDF",
        })
        display.append({
            "Invoice number": number, "Invoice date": invoice["date"], "PDF or AP attachment": invoice["file"],
            "Source": "AP only", "Billed amount": format_usd(amount), "Status": "Can’t check",
        })
    if rows:
        amounts = ap_only_amounts if ap_only else pdf_amounts | ap_only_amounts
        total, count = sum_known_invoice_amounts(amounts)
        st.caption(f"{count} invoices with recorded amounts · {format_usd(total)}")
        show_review_table(rows, display, f"headline_{detail}")
    else:
        st.info("No matching invoice records in this view.")


def show_credit_memos(reviews, applied_memos):
    st.subheader("Credit memos")
    rows, display = [], []
    for review in reviews:
        if review["invoice_type"] != CREDIT_MEMO_TYPE:
            continue
        number, filename, invoice_date, total, _ = invoice_pdf_reference(review)
        memo = review["invoice"] or {}
        issues = review.get("upload_issues", [])
        if issues:
            status = " ".join(issues)
        elif number in applied_memos:
            status = "Duplicate credited"
        else:
            status = "No uniquely matching duplicate in uploads"
        rows.append(document_review_row(review, status))
        display.append({
            "Invoice number": number,
            "Invoice date": invoice_date,
            "PDF": filename,
            "Reference invoice": memo.get("reference_invoice"),
            "Barge": memo.get("barge"),
            "Credit amount": format_usd(total),
            "Status": status,
        })
    if rows:
        show_review_table(rows, display, "credit_memos")
    else:
        st.info("No credit memos in this view.")


def has_charge_issue(row):
    return bool(row.get("issue_lines") or row.get("invoice_total_issue") or row.get("duplicate_lines"))


def describe_matching_invoices(matches):
    return ", ".join(f"{number} ({invoice_date:%Y-%m-%d}, {filename})" for number, invoice_date, filename in matches)


def invoice_review_amounts(invoice, charges):
    totals = [charge_totals(charge) for charge in charges.values()]
    disputes = [dispute for _, dispute in totals if dispute is not None]
    dispute = sum(disputes, Decimal(0)) if disputes else None
    billed = invoice["invoice_total"]
    if billed is not None:
        billed -= sum((line["amount"] for charge in charges.values() for line in charge["credited_duplicates"]), Decimal(0))
    fully_checked = (
        billed is not None and dispute is not None and all(owed is not None for owed, _ in totals)
        and not any(charge["invoice_total_issue"] for charge in charges.values())
    )
    return billed, billed - dispute if fully_checked else None, dispute if fully_checked or dispute else None


def show_invoice_overview(invoice_groups):
    st.subheader("By invoice")
    entries = []
    for charges in invoice_groups:
        invoice = next(iter(charges.values()))
        billed, owed, dispute = invoice_review_amounts(invoice, charges)

        if dispute:
            status = "Dispute · duplicate charge" if any(charge["duplicate_lines"] for charge in charges.values()) else "Dispute"
        elif owed is None or any(has_charge_issue(charge) for charge in charges.values()):
            status = "Needs review"
        elif any(charge["credited_duplicates"] for charge in charges.values()):
            status = "Duplicate charge covered by credit memo"
        elif any(charge["repeat_matches"] for charge in charges.values()):
            status = "Matching charge kept"
        else:
            status = "Matches contract"
        entries.append((dispute or Decimal(0), {"invoice": invoice, "charges": charges}, {
            "Invoice number": invoice["number"],
            "Invoice date": invoice["date"],
            "Billed total": format_usd(billed),
            "Owed": format_usd(owed),
            "Dispute": format_usd(dispute),
            "Status": status,
            "PDF": invoice["filename"],
        }))
    if not entries:
        st.info("No uploaded invoices in this view.")
        return
    entries.sort(key=lambda entry: entry[0], reverse=True)
    st.caption(
        "Billed totals reflect credits applied to each invoice. Owed shows the payable amount for fully checked invoices. "
        "Select Review to see the charges and PDF."
    )
    show_review_table([row for _, row, _ in entries], [display for _, _, display in entries], "invoice_overview")


def show_ap_invoice_comparison(invoice_groups, ap_invoices):
    rows = []
    for charges in invoice_groups:
        invoice = next(iter(charges.values()))
        entry = ap_invoices.get(invoice["number"])
        if entry is None:
            continue
        conflicting = len(set(entry.get("entry_totals", {}).values())) > 1
        ap_total = entry["total"] if not conflicting and entry["total"].is_finite() else None
        contract_amounts = [charge_totals(charge)[0] for charge in charges.values()]
        contract_total = sum(contract_amounts, Decimal(0)) if all(amount is not None for amount in contract_amounts) else None
        difference = ap_total - contract_total if ap_total is not None and contract_total is not None else None
        rows.append({
            "Invoice number": invoice["number"],
            "AP InvTotal": "Conflicting totals" if conflicting else format_usd(ap_total),
            "Owed per contract": format_usd(contract_total),
            "AP InvTotal − calculated": format_usd(difference),
        })
    if rows:
        with st.expander("AP totals compared with contract amounts"):
            st.caption("Differences are shown for matched invoices with a complete contract check and a single AP total.")
            st.dataframe(rows, hide_index=True)


def show_barge_overview(invoice_groups):
    st.subheader("By barge")
    barges = defaultdict(list)
    for charges in invoice_groups:
        for label, charge in charges.items():
            for line in charge["checked_lines"]:
                barges[line["barge"].casefold()].append((label, charge, line))
    rows, display = [], []
    for barge_key in sorted(barges):
        entries = barges[barge_key]
        billed = defaultdict(Decimal)
        differences = []
        for label, charge, line in entries:
            billed[label] += line["amount"]
            calculated = line[charge["amount_field"]]
            if line["source_line"] in charge["credit_memos"]:
                continue
            if line in charge["duplicate_lines"]:
                differences.append(line["amount"])
            elif calculated is not None and charge["status"] != "Needs review":
                differences.append(max(Decimal(0), line["amount"] - calculated + line.get("overlap_cost", 0)))
        barge = entries[0][2]["barge"]
        rows.append({"barge": barge, "lines": entries})
        display.append({
            "Barge": barge,
            "Contract number": ", ".join(sorted({charge["contract"] for _, charge, _ in entries if charge["contract"]})) or "—",
            **{
                f"{label} billed": format_usd(billed.get(label))
                for label in (FREIGHT_TYPE, FUEL_ESCALATOR, "Demurrage", STORAGE_TYPE)
            },
            "Dispute · checked lines": format_usd(sum(differences) if differences else None),
            "Matching charge lines": sum(line["source_line"] in charge["repeat_matches"] for _, charge, line in entries),
        })
    if not rows:
        st.info("No barge charge lines in this view.")
        return
    st.caption("Select Review to see a barge’s charge lines and source PDFs. Disputes include duplicate charges and positive differences on other checked lines.")
    st.caption("Exact matches are checked across all uploaded invoices, including months outside this view.")
    show_review_table(rows, display, "barge_overview")


def show_combined_invoice_review(invoice, charges):
    heading = [invoice["number"], invoice["filename"]]
    if len(charges) == 1:
        heading.extend(charges)
    st.caption(" · ".join(filter(None, heading)))
    if invoice["ocr_pages"]:
        st.caption("OCR extracted this invoice. Use the source PDF to verify the text.")
    billed, owed, dispute = invoice_review_amounts(invoice, charges)
    billed_col, owed_col, dispute_col, pdf_button = st.columns(4, vertical_alignment="center")
    billed_col.metric("Billed", format_usd(billed))
    owed_col.metric("Owed", format_usd(owed))
    dispute_col.metric("Dispute", format_usd(dispute))
    show_invoice_group_issues(invoice, charges.values(), button_area=pdf_button)

    entries = []
    line_disputes = Decimal(0)
    for label, charge in charges.items():
        for line in charge["checked_lines"]:
            billed = line["amount"]
            owed, reason = review_charge_line(charge, line)
            if line["source_line"] in charge["credit_memos"]:
                billed = owed = Decimal(0)
                status = "Credit applied"
            elif owed is None:
                status = "Needs review"
            elif billed > owed:
                status = "Dispute"
            elif line["issues"]:
                status = "Needs review"
            else:
                status = "Accept"
            difference = billed - owed if owed is not None else None
            line_disputes += difference or 0
            priority = {"Dispute": 0, "Needs review": 1}.get(status, 2)
            entries.append((priority, label, line, charge["invoice_type"], {
                **({"Charge": label} if len(charges) > 1 else {}),
                "Barge": line["barge"],
                "Billed": format_usd(billed),
                "Owed": format_usd(owed),
                "Dispute": format_usd(difference),
                "Status": status,
                "Reason": reason,
            }))
    if not entries:
        st.info("No charge lines were extracted from this invoice.")
        return

    entries.sort(key=lambda entry: (entry[0], entry[2]["source_line"]))
    st.dataframe([display for _, _, _, _, display in entries], hide_index=True)
    if any(charge["credited_duplicates"] for charge in charges.values()):
        st.caption("Billed amounts reflect applied credit memos.")
    if dispute is not None and line_disputes != dispute:
        st.caption("The invoice dispute total accounts for offsets within each charge type.")
    for priority, label, line, invoice_type, _ in entries:
        if priority < 2:
            with st.expander(f"{label} calculation · {line['barge']} · extracted line {line['source_line']}"):
                show_charge_comparison(line, FUEL_ESCALATOR if label == FUEL_ESCALATOR else invoice_type)


def show_invoice_group_issues(invoice, charges, *, button_area=None):
    repeats = {source: match for charge in charges for source, match in charge["repeat_matches"].items()}
    issues = [line for charge in charges for line in charge["issue_lines"]]
    entries = [(charge, line) for charge in charges for line in charge["checked_lines"]]
    show_pdf_issues(
        {**invoice, "repeat_matches": repeats}, issues, repeat_lines=[line for _, line in entries],
        button_area=button_area, charge_entries=entries,
    )


def show_barge_review(barge, entries):
    st.subheader(f"Barge {barge}")
    st.dataframe([
        {
            "Invoice number": charge["number"],
            "Contract number": charge["contract"] or "—",
            "Invoice date": charge["date"],
            "PDF": charge["filename"],
            "Charge": label,
            "Line": line["source_line"],
            "Billed": format_usd(line["amount"]),
            "Calculated": format_usd(
                Decimal(0) if line in charge["duplicate_lines"] or line["source_line"] in charge["credit_memos"]
                else None if line[charge["amount_field"]] is None
                else line[charge["amount_field"]] - line.get("overlap_cost", 0)
            ),
            "Check": (
                f"Credited by {charge['credit_memos'][line['source_line']]}" if line["source_line"] in charge["credit_memos"]
                else "Duplicate charge" if line in charge["duplicate_lines"]
                else charge_line_reason(line)
            ),
            "Matching invoices": describe_matching_invoices(charge["repeat_matches"].get(line["source_line"], {}).get("others", [])),
        }
        for label, charge, line in entries
    ], hide_index=True)
    show_grouped_charge_pdf([(charge, line) for _, charge, line in entries], f"barge_source_{barge}")


def select_invoice_pdf(entries, key):
    by_invoice = defaultdict(list)
    labels = {}
    for row, line in entries:
        review_id = row["review_id"]
        by_invoice[review_id].append((row, line))
        labels.setdefault(review_id, " · ".join(value for value in (row["number"], row["filename"]) if value))
    if len(by_invoice) <= 1:
        return next(iter(by_invoice.values()), [])
    selected = st.selectbox(
        "Source PDF", list(by_invoice), index=None, format_func=labels.get, key=key,
    )
    return by_invoice.get(selected, [])


def show_grouped_charge_pdf(entries, key):
    if not (selected := select_invoice_pdf(entries, key)):
        return
    invoice = selected[0][0].copy()
    lines = [line for _, line in selected]
    issues = [line for charge, line in selected if line in charge["issue_lines"]]
    invoice["repeat_matches"] = {
        line["source_line"]: match
        for charge, line in selected if (match := charge["repeat_matches"].get(line["source_line"]))
    }
    if invoice["ocr_pages"]:
        st.caption("OCR extracted this invoice. Use the source PDF to verify the text.")
    show_pdf_issues(invoice, issues, repeat_lines=lines, preview_lines=lines, charge_entries=selected)


def show_pdf_issues(row, lines, repeat_lines=None, preview_lines=None, extraction=None, *, button_area=None, charge_entries=None):
    if upload_issues := row.get("upload_issues"):
        st.warning(" ".join(upload_issues))
    if lines:
        reasons = "\n".join(f"- **{line['barge']}** — {charge_line_reason(line)}" for line in lines)
        st.error(reasons.replace("$", r"\$"))
    if row["invoice_total_issue"]:
        st.error("Invoice total mismatch. The printed invoice total differs from the sum of the parsed line amounts.")
    repeats = [
        line for line in (repeat_lines if repeat_lines is not None else row["checked_lines"])
        if line["source_line"] in row["repeat_matches"]
    ]
    for line in repeats:
        match = row["repeat_matches"][line["source_line"]]
        is_original = row["number"] == match["original"]
        title = "Charge kept" if is_original else "Duplicate charge disputed"
        alert = st.info if is_original else st.warning
        alert(
            f"**{title} · {line['barge']} · {format_usd(line['amount'])}**\n\n"
            f"An identical charge appears on {describe_matching_invoices(match['others'])}. "
            f"Kept invoice: {match['original']}."
        )
    highlights = {line["source_line"]: line for line in (preview_lines if preview_lines is not None else [*lines, *repeats])}
    entries = charge_entries if charge_entries is not None else [(row, line) for line in row["checked_lines"]]
    show_pdf_on_request(
        row, list(highlights.values()), extraction=extraction, button_area=button_area,
        charge_entries=[(charge, line) for charge, line in entries if line["source_line"] in highlights],
    )


def show_client_fuel_sources(billing):
    terms = billing["fuel_terms"]
    st.metric("Client fuel adjustment", format_usd(billing["client_total"]))
    st.caption(
        f"P1 {format_usd(terms['base'])} per gallon · Band ${terms['lower']:,.3f}–${terms['upper']:,.3f} · "
        f"{terms['gallons']} gallons per ton · {terms['cap']:,.0f}-ton cap"
    )
    sources = billing["fuel_sources"]
    st.dataframe([
        {
            "Invoice number": source["review"]["invoice"]["number"],
            "Invoice date": source["review"]["invoice"]["date"].date(),
            "PDF": source["review"]["extraction"]["filename"],
            "Barge": source["line"]["barge"],
            "Billed tons": f"{source['tons']:,.2f}",
            "Eligible tons": f"{source['eligible']:,.2f}",
            "Cap used after line": f"{source['cap_used']:,.2f}",
            "P2 · EIA USD/gal": str(source["p2"]) if source["p2"] is not None else "—",
            "Adjustment USD/ton": f"{source['rate']:,.4f}" if source["rate"] is not None else "—",
            "Adjustment": format_usd(source["adjustment"]),
            "Reason": source["reason"],
        }
        for source in sources
    ], hide_index=True)
    selected = select_invoice_pdf([
        (document_review_row(source["review"], source["reason"]) | {"invoice_type": FREIGHT_TYPE}, source["line"])
        for source in sources
    ], f"client_fuel_source_{billing['month']}")
    if selected:
        preview = selected[0][0]
        if issues := preview["upload_issues"]:
            st.warning(" ".join(issues))
        if preview["ocr_pages"]:
            st.caption("OCR extracted this invoice. Use the source PDF to verify the text.")
        show_pdf_on_request(preview, [line for _, line in selected])


def show_client_charge_sources(billing):
    kind = billing["kind"]
    label = CHARGE_CHECKS[kind][0] if kind in CHARGE_CHECKS else kind
    st.caption(f"{billing['client_name']} · {month_label(billing['month'])} · {label}")
    if "fuel_sources" in billing:
        show_client_fuel_sources(billing)
        return
    cost, markup, total = st.columns(3)
    cost.metric("Billable cost", format_usd(billing["cost"]))
    markup.metric(f"Markup · {billing['rate']:.2%}", format_usd(billing["markup"]))
    total.metric("Client total", format_usd(billing["client_total"]))

    entries = [(charge, line) for charge in billing["sources"] for line in charge["checked_lines"]]
    display = []
    for charge, line in entries:
        checked = line[charge["amount_field"]]
        billed = client_line_cost(charge, line)
        if memo := charge["credit_memos"].get(line["source_line"]):
            reason = f"Credited by {memo}"
        elif line in charge["duplicate_lines"]:
            reason = "Duplicate charge excluded"
        else:
            reason = charge_line_reason(line)
        notice_details = {}
        if "notice_checks" in charge:
            notice = charge["notice_checks"][line["source_line"]]
            notice_details = {
                "Matched demurrage": notice.get("demurrage_invoice"),
                "Destination release": notice.get("release"),
                "Notice sent": notice.get("sent"),
                "Notice days": notice.get("days"),
            }
            if line not in charge["duplicate_lines"] and line["source_line"] not in charge["credit_memos"]:
                reason = (
                    f"{notice['reason']} {reason}" if notice.get("eligible")
                    else notice.get("reason", "No matching demurrage trip.")
                )
        display.append({
            "Invoice number": charge["number"],
            "Invoice date": charge["date"],
            "PDF": charge["filename"],
            "Barge": line["barge"],
            "Printed charge": format_usd(line["amount"]),
            "Checked cost": format_usd(checked),
            "Billable cost": format_usd(billed),
            **notice_details,
            "Reason": reason,
        })
    st.dataframe(display, hide_index=True)
    show_grouped_charge_pdf(entries, f"client_source_{billing['client_name']}_{billing['month']}_{kind}")


@st.dialog("Invoice review", width="large")
def show_charge_review(row):
    if row.get("document_preview"):
        st.caption(f"{row['number']} · {row['filename']}")
        if issues := row.get("upload_issues"):
            st.warning(" ".join(issues))
        else:
            st.info(row["status"])
        show_pdf_on_request(row, [])
        return
    if "client_charge" in row:
        show_client_charge_sources(row["client_charge"])
        return
    if "charges" in row:
        show_combined_invoice_review(row["invoice"], row["charges"])
        return
    if "barge" in row:
        show_barge_review(row["barge"], row["lines"])
        return
    st.caption(" · ".join(value for value in (row["number"], row["filename"]) if value))
    if not row.get("source_path"):
        st.info(row["status"])
        return
    if row["ocr_pages"]:
        st.caption("OCR extracted this invoice. Use the source PDF to verify the text.")
    fuel_only = row.get("fuel_only")
    lines = row["issue_lines"]
    if pdf_charges := row.get("pdf_charges"):
        show_invoice_group_issues(row, pdf_charges)
    else:
        show_pdf_issues(row, lines)
    if fuel_only:
        show_fuel_calculation(row["fuel"])
        if row["invoice_total_issue"]:
            printed, lines_total = st.columns(2)
            printed.metric("Printed full invoice total", format_usd(row["invoice_total"]))
            lines_total.metric("Sum of printed line amounts", format_usd(row["printed_lines_total"]))
        return

    invoice_type = row["invoice_type"]
    label = CHARGE_CHECKS[invoice_type][0]
    is_freight = invoice_type == FREIGHT_TYPE
    with st.container():
        st.caption(row["status"])
        columns = st.columns(3 if is_freight else 2)
        printed, calculated = columns[:2]
        printed.metric("Printed base freight subtotal" if is_freight else "Printed invoice total", format_usd(row["printed_total"]))
        calculated.metric(
            "Contract base freight" if is_freight else "Contract invoice total",
            format_usd(
                charge_totals(row)[0]
                if row["duplicate_lines"] or row["credit_memos"] or row.get("overlap_adjustment")
                else row["calculated_total"]
            ),
        )
        if is_freight:
            checked_lines = row["checked_lines"]
            rate = checked_lines[0]["contract_rate"] if checked_lines else None
            columns[2].metric("Contract route rate per ton", format_usd(rate))
        for line in lines:
            st.markdown(f"**Barge {line['barge']} · Extracted line {line['source_line']}**")
            show_charge_comparison(line, invoice_type)
        if row["invoice_total_issue"]:
            if is_freight:
                st.metric("Printed full invoice total", format_usd(row["invoice_total"]))
            st.metric("Sum of printed line amounts", format_usd(row["printed_lines_total"]))
        elif not lines and row["checked_lines"]:
            printed_field, contract_field, quantity_label = CHARGE_QUANTITIES[invoice_type]
            amount_field = f"calculated_{label.lower()}"
            st.dataframe(
                [
                    {
                        "Barge": checked["barge"],
                        f"Printed {quantity_label}": checked[printed_field],
                        f"Contract {quantity_label}": checked[contract_field],
                        "Printed charge": format_usd(checked["amount"]),
                        "Contract charge": format_usd(checked[amount_field]),
                        "Reason": charge_line_reason(checked)
                        if checked not in row["duplicate_lines"] and checked["source_line"] not in row["credit_memos"]
                        else None,
                    }
                    for checked in row["checked_lines"]
                ],
                hide_index=True,
            )


def show_fuel_calculation(fuel):
    printed, calculated = st.columns(2)
    printed.metric("Printed fuel subtotal", format_usd(fuel["printed_total"]))
    calculated.metric("Contract fuel subtotal", format_usd(fuel.get("contract_total")))
    st.caption("Subtract the base price, apply the origin factor, round the rate to cents, then multiply by contract billed tons.")
    st.dataframe(
        [
            {
                "Barge": line["barge"],
                "Load date": line["load_date"],
                "EIA month": line["index_month"],
                "EIA (USD/gal)": str(line["index_price"]) if line["index_price"] is not None else "—",
                "Base (USD/gal)": format_usd(line["base_price"]),
                "Factor (gal/ton)": line["fuel_factor"],
                "Actual tons": line["actual_tons"],
                "Printed billed tons": line["billed_tons"],
                "Contract billed tons": line["contract_tons"],
                "Printed rate": format_usd(line["rate"]),
                "Contract rate": format_usd(line["contract_rate"]),
                "Printed charge": format_usd(line["amount"]),
                "Contract charge": format_usd(line["contract_charge"]),
                "Check": charge_line_reason(line),
            }
            for line in fuel["lines"]
        ],
        hide_index=True,
    )


def show_disputed_contract_checks(entries):
    checks = []
    for charge, line in entries:
        owed, reason = review_charge_line(charge, line)
        amount = line["amount"]
        if owed is None or owed >= amount:
            continue
        kind = FUEL_ESCALATOR if charge.get("fuel_only") else CHARGE_CHECKS[charge["invoice_type"]][0]
        rate = line["contract_rate"]
        if line in charge["duplicate_lines"]:
            rule = reason
        elif kind == FUEL_ESCALATOR:
            price, base, factor = line["index_price"], line["base_price"], line["fuel_factor"]
            if price <= base:
                calculation = f"The EIA price of ${price:f}/gal was at or below the ${base:.2f}/gal base, so the rate is $0.00/ton."
            else:
                calculation = f"(${price:f} − ${base:.2f}) × {factor:.2f} = ${rate:.2f}/ton after rounding."
            rule = (f"{line['index_month']} load month, {line['fuel_origin']} factor {factor:.2f} gal/ton. "
                    f"{calculation} The invoice shows ${line['rate']:.2f}/ton and {line['billed_tons']:,.2f} billed tons. "
                    f"The contract uses {line['contract_tons']:,.2f} tons.")
        elif kind == FREIGHT_TYPE:
            rule = (f"Use the greater of {line['actual_tons']:,.2f} actual tons and {line['minimum_tons']:,.2f} minimum tons. "
                    f"{line['calculated_billed_tons']:,.2f} tons × ${rate:.2f}/ton. "
                    f"The invoice shows {line['billed_tons']:,.2f} tons at ${line['rate']:.2f}/ton.")
        else:
            overlap = line.get("demurrage_overlap")
            days = overlap["net_days"] if overlap else line["calculated_net_days"]
            printed_days = line["days"] if kind == STORAGE_TYPE else line["net_days"]
            rule = (f"{line['contract_free_days']} free days allowed. {days} billable days × ${rate:.2f}/day. "
                    f"The invoice shows {printed_days} billable days at ${line['rate']:.2f}/day.")
            if overlap:
                rule += f" Demurrage starts at Fleet Out on storage invoice {overlap['invoice']} to avoid overlapping charges."
            for day, leg, calendar_rule, treatment in line.get("calendar_adjustments", ()):
                if treatment.startswith("Excluded"):
                    rule += f" {day:%b %d} ({leg.lower()} {calendar_rule.lower()}) was {treatment.lower()}."
        checks.append((charge["contract"], kind, line["barge"], rule, amount, owed))

    if checks:
        with st.container(border=True):
            st.markdown("#### Contract check")
            for contract, kind, barge, rule, amount, owed in checks:
                st.markdown(f"**Contract {contract} · {kind} · {barge}**")
                st.markdown(rule.replace("$", r"\$"))
                st.caption(
                    f"Printed {format_usd(amount)} · Owed {format_usd(owed)} · Dispute {format_usd(amount - owed)}"
                    .replace("$", r"\$")
                )


def show_pdf_on_request(row, lines, extraction=None, *, button_area=None, charge_entries=()):
    key = f"pdf_preview_{row['review_id']}"
    is_open = st.session_state.get("open_pdf_preview") == key
    (button_area if button_area is not None else st).button(
        "Hide PDF" if is_open else "View PDF", key=key, on_click=st.session_state.update,
        args=({"open_pdf_preview": None if is_open else key},),
    )
    if is_open:
        show_disputed_contract_checks(charge_entries)
        show_invoice_pdf(row, lines)
        if extraction is not None:
            show_extraction(extraction)


def show_invoice_pdf(row, lines):
    try:
        with pdfplumber.open(row["source_path"]) as pdf:
            if not pdf.pages:
                st.info("The source PDF has no pages to preview.")
                return
            highlights = {}
            for page_number, bounds in find_invoice_rows(pdf, lines, row.get("invoice_type")):
                highlights.setdefault(page_number, []).append(bounds)
            if sum(map(len, highlights.values())) < len(lines):
                st.info("Some rows could not be matched uniquely in the PDF.")

            page_number = min(highlights) if highlights else (row["ocr_pages"] or [1])[0]
            if len(pdf.pages) > 1:
                if highlights:
                    st.caption(f"Pages with highlights · {', '.join(map(str, sorted(highlights)))}")
                line_key = lines[0]["source_line"] if lines else "total"
                page_number = st.number_input(
                    "PDF page", min_value=1, max_value=len(pdf.pages), value=page_number, step=1,
                    key=f"issue_pdf_page_{row['review_id']}_{line_key}",
                )
            page = pdf.pages[page_number - 1]
            boxes = highlights.get(page_number, [])
            if boxes:
                st.caption(f"Page {page_number} · {len(boxes)} row{'s' if len(boxes) != 1 else ''} highlighted")
            preview = render_pdf_page(page, boxes)
    except Exception:
        st.warning("The source PDF preview is unavailable.")
    else:
        st.image(preview)


def show_charge_comparison(line, invoice_type):
    if error := line.get("calculation_error"):
        st.warning(error)

    if invoice_type == FUEL_ESCALATOR:
        comparison = [
            ("Load date", line["load_date"], None),
            ("EIA month", None, line["index_month"]),
            ("EIA price per gallon", None, line["index_price"]),
            ("Base price per gallon", None, format_usd(line["base_price"])),
            ("Fuel factor (gal/ton)", None, line["fuel_factor"]),
            ("Actual tons", line["actual_tons"], line["actual_tons"]),
            ("Billed tons", line["billed_tons"], line["contract_tons"]),
            ("Rate per ton", format_usd(line["rate"]), format_usd(line["contract_rate"])),
            ("Charge", format_usd(line["amount"]), format_usd(line["contract_charge"])),
        ]
        printed_quantity, quantity_label = line["billed_tons"], "billed tons"
        printed_math = freight_charge(printed_quantity, line["rate"])
    elif invoice_type == FREIGHT_TYPE:
        st.caption(f"{line['origin'] or 'Origin unavailable'} → {line['destination'] or 'Destination unavailable'}")
        comparison = [
            ("Actual tons", line["actual_tons"], line["actual_tons"]),
            ("Minimum billed tons", None, line["minimum_tons"]),
            ("Billed tons", line["billed_tons"], line["calculated_billed_tons"]),
            ("Rate per ton", format_usd(line["rate"]), format_usd(line["contract_rate"])),
            ("Charge", format_usd(line["amount"]), format_usd(line["calculated_freight"])),
        ]
        printed_quantity, quantity_label = line["billed_tons"], "billed tons"
        printed_math = freight_charge(printed_quantity, line["rate"])
    elif invoice_type == STORAGE_TYPE:
        st.caption(f"Fleet in {line['fleet_in']:%m/%d/%Y %H:%M} · Fleet out {line['fleet_out']:%m/%d/%Y %H:%M}")
        comparison = [
            ("Elapsed days", None, line.get("calculated_total_days")),
            ("Contract free days", None, line["contract_free_days"]),
        ]
        printed_quantity, quantity_label, amount_field = line["days"], "billed days", "calculated_storage"
    else:
        comparison = [
            ("Origin days", line["orig_days"], line.get("calculated_orig_days")),
            ("Destination days", line["dest_days"], line.get("calculated_dest_days")),
            ("Total days", line["total_days"], line.get("calculated_total_days")),
            ("Free days (printed / contract allowance)", line["free_days"], line.get("contract_free_days")),
        ]
        printed_quantity, quantity_label, amount_field = line["net_days"], "net days", "calculated_demurrage"
    if invoice_type not in (FREIGHT_TYPE, FUEL_ESCALATOR):
        comparison.extend([
            ("Free days used", None, line.get("free_days_used")),
            (quantity_label.capitalize(), printed_quantity, line["calculated_net_days"]),
            ("Daily rate", format_usd(line["rate"]), format_usd(line["contract_rate"])),
            ("Charge", format_usd(line["amount"]), format_usd(line[amount_field])),
        ])
        printed_math = printed_quantity * line["rate"]
    st.table([
        {
            "Field": label,
            "Invoice": str(printed) if printed is not None else "—",
            "Our calculation": str(calculated) if calculated is not None else "—",
        }
        for label, printed, calculated in comparison
    ])

    if printed_math != line["amount"]:
        st.caption(
            f"The invoice’s {printed_quantity} {quantity_label} × {format_usd(line['rate'])} gives "
            f"{format_usd(printed_math)}. The printed charge is {format_usd(line['amount'])}."
        )
    if adjustments := line.get("calendar_adjustments"):
        st.table([
            {"Date": day.isoformat(), "Leg": leg, "Calendar rule": rule, "Treatment": treatment}
            for day, leg, rule, treatment in adjustments
        ])
    if overlap := line.get("demurrage_overlap"):
        st.caption(f"Storage source · {overlap['invoice']} · {overlap['pdf']}")
        st.table([{
            "Printed destination placement": f"{line['dest_place']:%Y-%m-%d %H:%M}",
            "Corrected placement (Fleet Out)": f"{overlap['fleet_out']:%Y-%m-%d %H:%M}",
            "Corrected net days": overlap["net_days"],
            "Corrected charge": format_usd(line["calculated_demurrage"] - overlap["cost"]),
        }])


def show_invoice_upload(reviews):
    files = st.file_uploader(
        "Upload invoice PDFs", type=["pdf"], accept_multiple_files=True, key="invoice_uploads",
    )
    if st.button("Add invoices", type="primary", disabled=not files, use_container_width=True):
        add_invoices(files, reviews)
    with st.expander("View invoices (add/remove)"):
        st.caption(f"{len(reviews)} invoice PDF{'s' if len(reviews) != 1 else ''} available for review")
        if reviews:
            references = {
                key: invoice_pdf_reference(review)[:2]
                for key, review in reviews.items()
            }
            ordered = sorted(references, key=lambda key: (references[key][0] or "", references[key][1]))
            table_key = sha256(repr(ordered).encode()).hexdigest()
            rows = st.data_editor(
                [{"Remove": False, "Invoice number": references[key][0], "PDF": references[key][1]} for key in ordered],
                hide_index=True, height=220, disabled=["Invoice number", "PDF"],
                column_config={"Remove": st.column_config.CheckboxColumn("✕ Remove", help="Mark this PDF for removal.")},
                key=f"invoice_removal_{table_key}",
            )
            selected = [key for key, row in zip(ordered, rows) if row["Remove"]]
            if st.button("Remove selected invoices", key="remove_invoices", disabled=not selected):
                for key in selected:
                    reviews.pop(key, None)
                st.session_state.pop("open_pdf_preview", None)
                st.session_state.pop("invoice_review_to_open", None)
                st.rerun()

    if results := st.session_state.get("invoice_upload_results"):
        statuses = Counter(row["Status"] for row in results)
        if statuses["Rejected"]:
            st.error(f"{statuses['Rejected']} rejected in the latest batch.")
        if statuses["Needs review"]:
            st.warning(f"{statuses['Needs review']} need review in the latest batch.")
        with st.expander("Latest upload results"):
            st.dataframe(results, hide_index=True, column_order=["PDF", "Invoice number", "Status", "Message"])
    ocr_review_files = []
    for review in reviews.values():
        result, invoice = review["extraction"], review["invoice"]
        if "upload_issues" not in review and result.get("used_ocr") and (
            invoice is None or not invoice["lines"] or read_checks(invoice)
        ):
            ocr_review_files.append(result["filename"])
    if ocr_review_files:
        st.warning(f"OCR invoice fields or line totals need review for {', '.join(ocr_review_files)}.")


def ap_problem_table_row(problem):
    details = []
    for key, label in AP_PROBLEM_DETAILS.items():
        value = problem.get(key)
        if value is not None and value != "":
            display = format_usd(value) if isinstance(value, Decimal) else str(value)
            details.append(f"{label}: {display}")
    return {
        "Invoice number": problem["Invoice number"] or "",
        "PDF or AP attachment": problem.get("PDF") or "",
        "Problem": problem["Problem"],
        "Details": " | ".join(details),
        "Action": AP_PROBLEM_ACTIONS.get(problem["Problem"], "Review with Accounts Payable."),
    }


def show_ap_problem_section(title, rows):
    if rows:
        st.markdown(f"#### {title} ({len(rows)})")
        st.dataframe(
            rows,
            hide_index=True,
            column_config={
                "Details": st.column_config.TextColumn(width="large"),
                "Action": st.column_config.TextColumn(width="large"),
            },
        )


def ap_problem_sections(ap_invoices, visible_ap, pdf_references, visible_pdfs, jobs, pdf_aliases, missing_pdfs):
    if ap_invoices is None:
        return 0, {}, []

    failed_filenames = failed_pdf_filenames()
    # Match the full batch so a date discrepancy across months keeps its PDF evidence.
    _, problems = check_ap_references(ap_invoices, pdf_references, jobs, failed_filenames, pdf_aliases)
    pdf_numbers = {number for number, *_ in pdf_references if number}
    matched = len(visible_ap.keys() & pdf_numbers)
    problems = [
        problem for problem in problems
        if problem["Invoice number"] in visible_ap
        or (problem["Invoice number"], problem.get("PDF")) in visible_pdfs
    ]
    duplicates = []
    for number, invoice in visible_ap.items():
        entry_totals = invoice.get("entry_totals", {})
        if len(entry_totals) > 1:
            duplicates.append({
                "Invoice number": number,
                "PDF": invoice["file"],
                "Problem": "AP invoice entered more than once",
                "AP entry count": len(entry_totals),
                "AP entries and totals": ", ".join(
                    f"{company} / {transaction} ({format_usd(amount)})"
                    for (company, transaction), amount in entry_totals.items()
                ),
            })
    missing_ap = {}
    for number, filename, _, total, _ in pdf_references:
        if number and number not in ap_invoices and (number, filename) in visible_pdfs:
            missing_ap.setdefault(number, total)

    missing_pdf_rows, missing_ap_rows, typos, other = [], [], [], []
    for problem in problems:
        number = problem["Invoice number"]
        if problem["Problem"] == "PDF has no AP entry":
            missing_ap_rows.append({**problem, "PDF invoice total": missing_ap[number]})
        elif number in missing_pdfs and (
            problem["Category"] == MISSING_EVIDENCE
            or problem["Problem"] == "Attached PDF shows a different invoice number"
        ):
            missing_pdf_rows.append({**problem, "AP invoice total": missing_pdfs[number]})
        elif problem["Problem"] in AP_DATE_TOTAL_PROBLEMS:
            typos.append(problem)
        else:
            other.append(problem)
    sections = [
        ("Missing PDFs · Can't check", missing_pdf_rows),
        ("PDFs missing from AP · Missing", missing_ap_rows),
        ("Entered more than once", duplicates),
        ("Date and total mismatches", typos),
    ]
    sections.extend((category, [problem for problem in other if problem["Category"] == category])
                    for category in (MISSING_EVIDENCE, AP_DISCREPANCIES))
    return matched, missing_ap, [
        (title, [ap_problem_table_row(problem) for problem in rows]) for title, rows in sections if rows
    ]


def show_ap_problems(visible_ap, matched, missing_pdfs, missing_ap, sections):
    st.subheader("AP reconciliation problems")
    st.caption("Invoice number, date, printed total, AP line split, job code, and attachment checks")
    if visible_ap is None:
        st.info("Upload the AP export to compare it with the invoice PDFs.")
        return
    st.caption(f"{matched} of {len(visible_ap)} AP references matched to uploaded PDFs")

    pdf_col, ap_col = st.columns(2)
    for column, label, amount_label, amounts in (
        (pdf_col, "Missing PDFs · Can't check", "AP InvTotal", missing_pdfs),
        (ap_col, "PDFs missing from AP · Missing", "Printed PDF total", missing_ap),
    ):
        total, known_count = sum_known_invoice_amounts(amounts)
        column.metric(label, len(amounts))
        column.caption(f"{amount_label} · {format_usd(total)}")
        excluded = len(amounts) - known_count
        if excluded:
            column.caption(f"{excluded} with missing or conflicting totals excluded from the amount.")

    if not sections:
        st.success("All AP checks passed.")
    for title, rows in sections:
        show_ap_problem_section(title, rows)


def invoice_pdf_reference(review):
    if "reference" in review:
        return review["reference"]
    result = review["extraction"]
    text = "\n".join(page["text"] for page in result["pages"])
    pdf_date = read_invoice_date(text)
    return (
        read_invoice_number(text), result["filename"],
        pdf_date.date() if pdf_date else None, read_invoice_total(text), read_contract_number(text),
    )


def time_charge_evidence(reviews, repeated, credited, config):
    evidence = {STORAGE_TYPE: [], DEMURRAGE_TYPE: []}
    seen = set()
    for review in reviews:
        kind = review["invoice_type"]
        if kind not in evidence or not review["invoice"] or review.get("upload_issues"):
            continue
        invoice, source = review["invoice"], review["extraction"]
        if invoice["number"] in seen:
            continue
        seen.add(invoice["number"])
        check_lines = CHARGE_CHECKS[kind][2]
        lines = check_lines(invoice, source["filename"], config)
        if source.get("used_ocr") and (read_checks(invoice) or any(not line["Satisfied"] for line in lines)):
            continue
        for line in lines:
            key = (line["invoice_number"], line["source_line"])
            repeat = repeated.get(key)
            if line["calculated_net_days"] is not None and key not in credited and (not repeat or repeat["original"] == key[0]):
                evidence[kind].append(line)
    return evidence


def apply_demurrage_overlaps(demurrage_rows, evidence, config):
    overlaps = check_demurrage_overlaps(evidence[STORAGE_TYPE], evidence[DEMURRAGE_TYPE], config)
    for row in demurrage_rows:
        if charge_totals(row)[0] is None:
            continue
        for line in row["checked_lines"]:
            if overlap := overlaps.get((row["number"], line["source_line"])):
                line["demurrage_overlap"] = overlap
                line["overlap_cost"] = overlap["cost"]
                hours = overlap["duration"].total_seconds() / 3600
                line["issues"].append(
                    f"Destination demurrage starts {hours:g} hours before Fleet Out for {line['barge']} "
                    f"on storage invoice {overlap['invoice']} ({overlap['pdf']}). "
                    f"Starting at Fleet Out removes {overlap['days']} billable demurrage day(s) "
                    f"({format_usd(overlap['cost'])})."
                )
                if line not in row["issue_lines"]:
                    row["issue_lines"].append(line)
                row["overlap_adjustment"] = row.get("overlap_adjustment", 0) + overlap["cost"]


def show_invoice_review(ap_details, export, reviews, section, config):
    month_filter = st.container()
    dashboard = st.container()
    client_grid = st.container()
    headline_details = st.container()
    disputes = st.container()
    workspace = st.container()
    breakdown = st.container()
    for key, review in reviews.items():
        if (review["invoice_type"] or "").casefold() == CREDIT_MEMO_TYPE.casefold() and not review["invoice"]:
            if "upload_issues" not in review or not review["upload_issues"]:
                reviews[key] = parse_invoice_review(review["extraction"]) | {
                    "aliases": review.get("aliases", set()),
                }

    ap_invoices = st.session_state.get("ap_export", {}).get("invoices")
    period = config["dashboard"]
    first, last = period["default_from"], period["default_to"]
    default_months = [
        f"{year:04d}-{month:02d}"
        for year in range(first.year, last.year + 1)
        for month in range(1, 13)
        if (first.year, first.month) <= (year, month) <= (last.year, last.month)
    ]
    references = {key: invoice_pdf_reference(review) for key, review in reviews.items()}
    pdf_dates = defaultdict(set)
    for number, _, invoice_date, _, _ in references.values():
        if number and invoice_date:
            pdf_dates[number].add(invoice_date)
    months = sorted(set(default_months) | {
        invoice_date.strftime("%Y-%m")
        for invoice_date in (
            [reference[2] for reference in references.values()]
            + [invoice["date"] for invoice in (ap_invoices or {}).values()]
        )
        if invoice_date
    })
    previous_months = st.session_state.setdefault("invoice_months", default_months)
    available_months = [month for month in previous_months if month in months]
    if available_months != previous_months:
        st.session_state["invoice_months"] = available_months
    selected_months = month_filter.multiselect(
        "Invoice months",
        months,
        format_func=month_label,
        placeholder="All months",
        help="Months are based on invoice dates. Clear the selection to show all months and review undated PDFs.",
        key="invoice_months",
    )

    def in_month(invoice_date):
        return not selected_months or (invoice_date and invoice_date.strftime("%Y-%m") in selected_months)

    visible_reviews = {key: review for key, review in reviews.items() if in_month(references[key][2])}
    pdf_amounts = {}
    visible_credit_memos = {}
    for key, review in visible_reviews.items():
        number, _, _, amount, _ = references[key]
        if not number or number in pdf_amounts:
            continue
        if review["invoice_type"] == CREDIT_MEMO_TYPE and amount is not None:
            if amount < 0:
                visible_credit_memos[number] = review["invoice"] or {}
            else:
                amount = None
        pdf_amounts[number] = amount
    visible_ap = ap_booked = None
    if ap_invoices is not None:
        ap_booked = {number: invoice for number, invoice in ap_invoices.items() if in_month(invoice["date"])}
        visible_ap = {
            number: invoice for number, invoice in ap_invoices.items()
            if any(in_month(invoice_date) for invoice_date in (pdf_dates.get(number) or [invoice["date"]]))
        }
    with ap_details:
        show_ap_export_details(ap_booked, selected_months)

    pdf_numbers = {reference[0] for reference in references.values() if reference[0]}
    ap_only_amounts = ap_only_invoice_amounts(visible_ap or {}, pdf_numbers)
    pdf_aliases = [
        (alias, references[key][0])
        for key, review in reviews.items() for alias in review.get("aliases", ())
    ]
    uploaded_filenames = {reference[1] for reference in references.values()} | {alias for alias, _ in pdf_aliases}
    charge_rows = {
        invoice_type: check_batch_charges(
            visible_reviews.values(), visible_ap or {}, uploaded_filenames, config, invoice_type,
        )
        for invoice_type in CHARGE_CHECKS
    }
    charge_rows[FUEL_ESCALATOR] = [
        {
            **row,
            "printed_total": fuel["printed_total"],
            "calculated_total": fuel.get("contract_total"),
            "status": "Needs review" if row["upload_issues"] or (row["ocr_pages"] and (
                fuel["status"] != "Matches contract" or row["invoice_total_issue"]
            )) else fuel["status"],
            "issue_lines": [line for line in fuel["lines"] if line["issues"]],
            "checked_lines": fuel["lines"],
            "amount_field": "contract_charge",
            "invoice_total_issue": row["invoice_total_issue"],
            "fuel_only": True,
        }
        for row in charge_rows[FREIGHT_TYPE]
        if (fuel := row.get("fuel"))
    ]
    repeated_charges = find_repeated_charges(reviews.values())
    credited = resolve_duplicate_credits(reviews.values(), repeated_charges)
    if credited:
        repeated_charges = find_repeated_charges(reviews.values(), credited)
    for rows in charge_rows.values():
        for row in rows:
            lines = row.get("checked_lines", ())
            row["credit_memos"] = {
                line["source_line"]: memo
                for line in lines
                if (memo := credited.get((row["number"], line["source_line"])))
            }
            row["credited_duplicates"] = [line for line in lines if line["source_line"] in row["credit_memos"]]
            if row["credited_duplicates"]:
                row["issue_lines"] = [line for line in row["issue_lines"] if line["source_line"] not in row["credit_memos"]]
                if (
                    not row["issue_lines"] and not row["invoice_total_issue"] and not row["upload_issues"]
                    and row["calculated_total"] is not None
                ):
                    row["status"] = "Matches contract"
            row["repeat_matches"] = {
                line["source_line"]: matches
                for line in lines
                if (matches := repeated_charges.get((row["number"], line["source_line"])))
            }
            row["duplicate_lines"] = [
                line for line in lines
                if (match := row["repeat_matches"].get(line["source_line"])) and row["number"] != match["original"]
            ]
    evidence = time_charge_evidence(reviews.values(), repeated_charges, credited, config)
    apply_demurrage_overlaps(charge_rows[DEMURRAGE_TYPE], evidence, config)
    jobs = config.get("jobs", {})
    client_billing = {}
    sabine = jobs.get(CLIENT_BILLING_CONTRACT, {})
    if sabine.get("cost_basis") == "contract_amount_owed":
        rows, pending = calculate_client_billing(charge_rows, sabine)
        client_billing[CLIENT_BILLING_CONTRACT] = {"rows": rows, "pending": pending}
    ascension = jobs.get(ASCENSION_CONTRACT, {})
    idle_time = ascension.get("idle_time", {})
    if (
        ascension.get("client_contract") == "unit_price"
        and ascension.get("cost_basis") == "contract_amount_owed"
        and idle_time.get("billable") and idle_time.get("notice_required")
    ):
        client_billing[ASCENSION_CONTRACT] = calculate_ascension_billing(charge_rows, ascension, evidence)
    fuel = ascension.get("fuel", {})
    if ascension.get("client_contract") == "unit_price" and fuel.get("method") == "monthly_band":
        excluded = credited.keys() | {
            key for key, match in repeated_charges.items() if key[0] != match["original"]
        }
        fuel_rows, fuel_pending = summarize_client_fuel(
            reviews.values(), ASCENSION_CONTRACT, fuel, st.session_state.get("eia_index") or {},
            set(selected_months or months), excluded,
        )
        result = client_billing.setdefault(ASCENSION_CONTRACT, {"rows": [], "pending": 0})
        result["rows"] = sorted([*result["rows"], *fuel_rows], key=lambda row: (row["month"], row["kind"]))
        result["fuel_pending"] = fuel_pending
    export_rows, pending_invoices = invoice_line_results(charge_rows)
    applied_memos = set(credited.values())
    for number, memo in visible_credit_memos.items():
        amount = pdf_amounts[number]
        barge = memo.get("barge") or ""
        reference = memo.get("reference_invoice")
        if number in applied_memos and barge:
            reason = f"Credits the duplicate {barge} line on {reference}."
        elif reference:
            reason = f"Credits invoice {reference}."
        else:
            reason = "Credit memo. Reference invoice unavailable."
        export_rows.append((number, 1, barge, amount, "Accept", amount, reason))
    visible_pdfs = {references[key][:2] for key in visible_reviews}
    matched, missing_ap, ap_sections = ap_problem_sections(
        ap_invoices, visible_ap, references.values(), visible_pdfs, jobs, pdf_aliases, ap_only_amounts,
    )
    ap_problems = [problem for _, problems in ap_sections for problem in problems]
    has_results = bool(export_rows or ap_problems) or any(result["rows"] for result in client_billing.values())
    with export:
        st.download_button(
            "Export results",
            data=export_results(
                export_rows, client_billing_results(jobs, selected_months or months, client_billing), ap_problems,
            )
            if has_results else b"",
            file_name="results_template.xlsx", mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            key="export_results", on_click="ignore", disabled=not has_results,
            help="Downloads invoice decisions, client billing, and AP problems for the selected months.",
        )
    if pending_invoices:
        month_filter.caption(f"Invoices with unverified charges omitted in whole or in part: {pending_invoices}.")
    with dashboard:
        summaries = show_dashboard(
            charge_rows, visible_ap, selected_months, breakdown,
            pdf_amounts, ap_only_amounts, jobs, client_billing,
        )
    if section in ("Dashboard", "Client billing") and (reviews or ap_invoices):
        with client_grid:
            show_monthly_client_billing(jobs, selected_months or months, client_billing)
    if section == "Client billing":
        with client_grid:
            month = st.session_state.get("client_billing_month")
            if month and month not in (selected_months or months):
                st.session_state.pop("client_billing_month", None)
                month = None
            contract = st.session_state.get("client_billing_contract", CLIENT_BILLING_CONTRACT)
            show_client_billing(contract, jobs, client_billing, month)
    headline_detail = st.session_state.get("headline_detail")
    invoice_type = st.session_state.get("invoice_charge_type", "All charges")
    if section in ("Invoices", "Barges", "AP Problems"):
        invoice_groups = group_invoice_charges({
            label: charge_rows[kind] for kind, (label, _, _) in CHARGE_CHECKS.items()
        } | {FUEL_ESCALATOR: charge_rows[FUEL_ESCALATOR]})
    else:
        invoice_groups = ()
    if headline_detail == "ap_only":
        with headline_details:
            show_billed_sources(
                headline_detail, visible_reviews.values(), pdf_amounts, visible_ap or {},
                ap_only_amounts, invoice_groups,
            )
    if section == "Disputes":
        with disputes:
            st.subheader("Disputes")
            show_dispute_details(charge_rows, summaries)
    if row := st.session_state.pop("invoice_review_to_open", None):
        show_charge_review(row)
    with workspace:
        if section == "Invoices":
            invoice_type = st.radio(
                "Invoice view",
                options=["All charges", "Billed sources", *CHARGE_CHECKS, FUEL_ESCALATOR, CREDIT_MEMO_TYPE],
                format_func=lambda kind: CHARGE_CHECKS[kind][0] if kind in CHARGE_CHECKS else kind,
                horizontal=True,
                key="invoice_charge_type",
            )
        else:
            # Preserve the invoice filter while its widget is off screen.
            st.session_state["invoice_charge_type"] = invoice_type
        if section == "AP Problems":
            show_ap_problems(visible_ap, matched, ap_only_amounts, missing_ap, ap_sections)
            if visible_ap:
                show_ap_invoice_comparison(invoice_groups, visible_ap)
            return
        if section in ("Dashboard", "Client billing", "Disputes"):
            if section == "Dashboard" and not reviews and ap_invoices is None:
                st.info("Upload invoice PDFs or an AP export in the sidebar to begin.")
            return
        if section == "Invoices" and invoice_type == "Billed sources":
            show_billed_sources(
                "billed", visible_reviews.values(), pdf_amounts, visible_ap or {}, ap_only_amounts, invoice_groups,
            )
            return
        if section == "Invoices" and invoice_type == CREDIT_MEMO_TYPE:
            show_credit_memos(visible_reviews.values(), applied_memos)
            return
        if section == "Barges" or invoice_type == "All charges":
            if section == "Barges":
                show_barge_overview(invoice_groups)
            else:
                show_invoice_overview(invoice_groups)
            return
        if invoice_type == FUEL_ESCALATOR:
            label = FUEL_ESCALATOR
            empty_message = "Add Freight invoices with Escalator lines to see them here."
        else:
            label = CHARGE_CHECKS[invoice_type][0]
            empty_message = f"Add {label} invoices to see them here."
        rows = charge_rows[invoice_type]
        if rows:
            show_batch_charges(rows, label)
        else:
            st.info(f"No {label} invoices for the selected months." if selected_months else empty_message)
        if amounts := summaries.get(invoice_type, {}).get("unchecked"):
            with st.expander(f"{label} invoices awaiting a check ({len(amounts)})"):
                for number, amount in amounts.items():
                    st.text(number if invoice_type == FREIGHT_TYPE else f"{number} · AP amount {format_usd(amount)}")
        if not visible_reviews or invoice_type == FUEL_ESCALATOR:
            return

        labels = {}
        for key, review in visible_reviews.items():
            if review["invoice_type"] == CREDIT_MEMO_TYPE:
                continue
            if review["invoice_type"] in CHARGE_CHECKS and review["invoice_type"] != invoice_type:
                continue
            result = review["extraction"]
            filename = result["filename"]
            invoice = review["invoice"]
            labels[key] = f"{invoice['number']} · {filename}" if invoice else filename
            if result.get("used_ocr"):
                labels[key] += " · OCR"
        if not labels:
            return
        counts = Counter(labels.values())
        selected = st.selectbox(
            "View an invoice",
            options=list(labels),
            index=None,
            placeholder="Select an invoice",
            format_func=lambda key: f"{labels[key]} ({key[1][:8]})" if counts[labels[key]] > 1 else labels[key],
            key=f"selected_invoice_{label.lower()}",
        )
        if selected is not None:
            review = visible_reviews[selected]
            show_invoice(review["invoice_type"], review["invoice"], review.get("checked_lines"))
            preview = document_review_row(review, "")
            charge = next(
                (row for row in charge_rows.get(invoice_type, ()) if row.get("review_id") == preview["review_id"]),
                None,
            )
            if charge:
                show_pdf_issues(charge, charge["issue_lines"], extraction=review["extraction"])
            else:
                if upload_issues := review.get("upload_issues"):
                    st.warning(" ".join(upload_issues))
                show_pdf_on_request(preview, [], extraction=review["extraction"])


st.set_page_config(page_title="Barge Invoice Review", page_icon="📄", layout="wide", initial_sidebar_state="expanded")
st.title("Barge Invoice Review")
navigation, export = st.columns([4, 1], vertical_alignment="bottom")
section = navigation.radio(
    "Workspace", ["Dashboard", "Disputes", "Client billing", "AP Problems", "Invoices", "Barges"],
    horizontal=True, key="review_section", on_change=st.session_state.update,
    args=({"headline_detail": None},),
)
st.session_state["show_dispute_details"] = section == "Disputes"

if "invoice_reviews" not in st.session_state:
    sources = tuple((str(path), path.stat().st_mtime_ns) for path in sorted((DATA_DIR / "invoices").glob("*.pdf")))
    reviews, bundled_invoice_errors = load_bundled_invoices(sources)
    st.session_state["invoice_reviews"] = reviews
    st.session_state["bundled_invoice_errors"] = bundled_invoice_errors
reviews = st.session_state["invoice_reviews"]
config = load_config()
with st.sidebar:
    show_invoice_upload(reviews)
    for filename, error in st.session_state.get("bundled_invoice_errors", []):
        st.error(f"{filename}: {error}")
    show_ap_export()
    ap_details = st.container()
    show_notice_upload()
    show_contract_rules(config)

    with st.expander("EIA diesel index"):
        st.caption(f"{INDEX_YEAR} Gulf Coast No. 2 diesel retail prices")
        rates = None
        try:
            rates = load_index()
            if rates is None and st.button("Fetch monthly diesel prices", key="fetch_eia_index"):
                with st.spinner("Fetching EIA prices..."):
                    rates = fetch_index()
                st.rerun()
        except EIAIndexError as exc:
            st.error(str(exc))

        st.session_state["eia_index"] = rates
        if rates is not None:
            st.caption(f"{len(rates)} saved monthly prices")
            st.dataframe(
                [{"Month": month, "USD per gallon": price} for month, price in rates.items()],
                hide_index=True,
            )

show_invoice_review(ap_details, export, reviews, section, config)
