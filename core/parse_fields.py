import re, math
from datetime import datetime
from decimal import Decimal
import pdfplumber

DEMURRAGE_TYPE = "All Purpose Demurrage"
FREIGHT_TYPE = "Freight"
STORAGE_TYPE = "Storage"
CREDIT_MEMO_TYPE = "Credit Memo"
DT = r"(\d\d/\d\d \d\d:\d\d)"
FULL_DATE = r"\d{2}/\d{2}/\d{4}"
DECIMAL = r"[\d,]+\.\d{2}"
MONEY = rf"\$({DECIMAL})"
ROW = re.compile(
    rf"^(?P<barge>\S+)\s+(?P<origin>.+?)\s+{DT}\s+{DT}\s+{DT}\s+{DT}\s+"
    rf"(\d+)\s+(\d+)\s+(\d+)\s+(\d+)\s+(\d+)\s+{MONEY}\s+{MONEY}$")
FREIGHT_ROW = re.compile(
    rf"(\S+)\s+({FULL_DATE})(?:\s+({FULL_DATE}))?(?:\s+([^$]+?))?"
    rf"\s+{MONEY}\s+({DECIMAL})\s+({DECIMAL})\s+{MONEY}"
)
STORAGE_ROW = re.compile(
    rf"(\S+)\s+({FULL_DATE} \d{{2}}:\d{{2}})\s+({FULL_DATE} \d{{2}}:\d{{2}})"
    rf"\s+(\d+)\s+{MONEY}\s+{MONEY}"
)
TYPE_LINE = re.compile(r"^[ \t]*Type[ \t]*:[ \t]*([^\r\n]*)", re.MULTILINE | re.IGNORECASE)

def money(s):
    return Decimal(s.replace(",", ""))

def stamp(s, inv_date):
    d = datetime.strptime(f"{inv_date.year}/{s}", "%Y/%m/%d %H:%M")
    # a month later than the invoice month belongs to the previous year
    return d.replace(year=d.year - 1) if d.month > inv_date.month else d

def _optional_line(text, pattern):
    match = re.search(pattern, text, re.MULTILINE)
    return match.group(1).strip() if match else None

def read_invoice_number(text):
    return _optional_line(text, r"\bNumber:[ \t]*(\S+)")


def read_contract_number(text):
    return _optional_line(text, r"\bContract No\.:\s*(\d+)")


def read_invoice_total(text):
    match = re.search(
        rf"^[ \t]*(?:Total:[ \t]*(?:{DECIMAL}[ \t]+)?|Credit amount:[ \t]*)(-?){MONEY}[ \t]*\r?$",
        text,
        re.MULTILINE | re.IGNORECASE,
    )
    return money("".join(match.groups())) if match else None


def read_invoice_date(text):
    value = _optional_line(text, r"\bDate:\s*(\d{2}/\d{2}/(?:\d{4}|\d{2}))\b")
    if value:
        try:
            return datetime.strptime(value, "%m/%d/%Y" if len(value) == 10 else "%m/%d/%y")
        except ValueError:
            pass
    return None


def _invoice_header(text):
    number = read_invoice_number(text)
    if number is None:
        raise ValueError("Invoice number is missing.")
    inv_date = read_invoice_date(text)
    if inv_date is None:
        raise ValueError("Invoice date is missing or invalid.")
    contract = read_contract_number(text)
    if contract is None:
        raise ValueError("Contract number is missing.")
    invoice = dict(
        number=number, date=inv_date, contract=contract,
        terms=_optional_line(text, r"\bTerms:[ \t]*([^\r\n]+)"),
    )
    issuer = re.search(
        r"^([^\r\n]+)\r?\n([^\r\n]+)\r?\n([^\r\n]+)\r?\n"
        r"(\d{3}-\d{3}-\d{4})[ \t]*\r?\n[ \t]*Type[ \t]*:",
        text, re.MULTILINE | re.IGNORECASE,
    )
    if issuer:
        street, name, city, phone = (value.strip() for value in issuer.groups())
        invoice.update(issuer=name, issuer_address=f"{street}\n{city}", issuer_phone=phone)

    bill_to = re.search(
        r"^([^\r\n]+?)[ \t]+Number:[^\r\n]+\r?\n"
        r"([^\r\n]+?)[ \t]+Date:[^\r\n]+\r?\n"
        r"([^\r\n]+?)[ \t]+Terms:[^\r\n]+",
        text, re.MULTILINE,
    )
    if bill_to:
        name, street, city = (value.strip() for value in bill_to.groups())
        invoice.update(bill_to=name, bill_to_address=f"{street}\n{city}")
    return invoice

def parse_demurrage_row(text, invoice_date):
    match = ROW.match(text.strip())
    if match is None:
        return None
    values = match.groups()
    orig_place, orig_release, dest_place, dest_release = (
        stamp(value, invoice_date) for value in values[2:6]
    )
    return dict(
        barge=values[0], origin=values[1],
        orig_place=orig_place, orig_release=orig_release,
        dest_place=dest_place, dest_release=dest_release,
        orig_days=int(values[6]), dest_days=int(values[7]), total_days=int(values[8]),
        free_days=int(values[9]), net_days=int(values[10]),
        rate=money(values[11]), amount=money(values[12]),
    )

def parse_demurrage(text):
    invoice = _invoice_header(text)
    total = money(re.search(rf"Total:\s*{MONEY}", text).group(1))
    invoice_amount = _optional_line(text, rf"^Invoice Amount:?[ \t]+{MONEY}")
    invoice.update(
        note=_optional_line(text, r"^Note:?[ \t]+([^\r\n]+)"),
        destination=_optional_line(text, r"^Dest\.?:[ \t]*([^\r\n]+)"),
        billing_method=_optional_line(text, r"^Type[ \t]+([^:\r\n]+)"),
        free_time_terms=_optional_line(text, r"^(\d+[ \t]+free days[^\r\n]*)"),
        calendar_rules=_optional_line(text, r"^((?:Sundays|Holidays) are[^\r\n]+)"),
        invoice_amount=money(invoice_amount) if invoice_amount is not None else None,
    )
    lines = []
    for source_line, raw in enumerate(text.splitlines(), 1):
        if row := parse_demurrage_row(raw, invoice["date"]):
            lines.append({"source_line": source_line, **row})
    return dict(invoice, total=total, lines=lines)

def parse_freight_row(text):
    match = FREIGHT_ROW.fullmatch(text.strip())
    if match is None:
        return None
    barge, load_date, unload_date, ref_code, rate, actual, billed, amount = match.groups()
    return dict(
        barge=barge,
        load_date=datetime.strptime(load_date, "%m/%d/%Y").date(),
        unload_date=datetime.strptime(unload_date, "%m/%d/%Y").date() if unload_date else None,
        ref_code=ref_code, rate=money(rate), actual_tons=money(actual),
        billed_tons=money(billed), amount=money(amount),
    )

def parse_freight(text):
    invoice = _invoice_header(text)
    billed_tons, total = re.search(rf"^Total:[ \t]+({DECIMAL})[ \t]+{MONEY}", text, re.MULTILINE).groups()
    route = re.search(r"^Origin:[ \t]*(.+?)\s+Dest\.?:[ \t]*(.+)$", text, re.MULTILINE)
    commodity = re.search(r"^Cmdty:[ \t]*(.+?)[ \t]+Type:[ \t]*(.+)$", text, re.MULTILINE)
    lines = []
    for source_line, raw in enumerate(text.splitlines(), 1):
        if row := parse_freight_row(raw):
            lines.append({"source_line": source_line, **row})
    if route:
        invoice["origin"], invoice["destination"] = route.groups()
    if commodity:
        invoice["commodity"], invoice["rate_basis"] = commodity.groups()
    invoice.update(
        note=_optional_line(text, r"^Note:?[ \t]+([^\r\n]+)"),
        loading_month=_optional_line(text, r"^LOADED IN[ \t]+([^\r\n]+)"),
    )
    return dict(invoice, total=money(total), billed_tons=money(billed_tons), lines=lines)

def parse_storage_row(text):
    match = STORAGE_ROW.fullmatch(text.strip())
    if match is None:
        return None
    barge, fleet_in, fleet_out, days, rate, amount = match.groups()
    return dict(
        barge=barge,
        fleet_in=datetime.strptime(fleet_in, "%m/%d/%Y %H:%M"),
        fleet_out=datetime.strptime(fleet_out, "%m/%d/%Y %H:%M"),
        days=int(days), rate=money(rate), amount=money(amount),
    )

def parse_storage(text):
    invoice = _invoice_header(text)
    total = money(re.search(rf"^Total:[ \t]+{MONEY}", text, re.MULTILINE).group(1))
    invoice.update(
        storage_description=_optional_line(text, r"^(Storage at[ \t]+[^\r\n]+)"),
        storage_terms=_optional_line(text, r"^([^\r\n]*\bstorage,[ \t]+\d+[ \t]+free days[^\r\n]*)"),
    )
    lines = []
    for source_line, raw in enumerate(text.splitlines(), 1):
        if row := parse_storage_row(raw):
            lines.append({"source_line": source_line, **row})
    return dict(invoice, total=total, lines=lines)

def parse_credit_memo(text):
    invoice = _invoice_header(text)
    reference = _optional_line(text, r"(?i)^[ \t]*Reference invoice:[ \t]*(\S+)")
    if reference is None:
        raise ValueError("Missing reference invoice.")
    total = read_invoice_total(text)
    if total is None or total >= 0:
        raise ValueError("Credit amount must be negative.")
    barge = _optional_line(text, r"(?i)^[ \t]*Barge[ \t]+([^\s:]+)")
    released = _optional_line(text, rf"(?i)\btrip released[ \t]+({FULL_DATE})")
    try:
        release_date = datetime.strptime(released, "%m/%d/%Y").date() if released else None
    except ValueError as exc:
        raise ValueError("Invalid trip release date.") from exc
    return dict(invoice, total=total, reference_invoice=reference, barge=barge, release_date=release_date, lines=[])


INVOICE_PARSERS = {
    FREIGHT_TYPE: parse_freight,
    DEMURRAGE_TYPE: parse_demurrage,
    STORAGE_TYPE: parse_storage,
    CREDIT_MEMO_TYPE: parse_credit_memo,
}

def get_invoice_type(text):
    match = TYPE_LINE.search(text)
    invoice_type = " ".join(match.group(1).split()) if match else ""
    return next(
        (kind for kind in INVOICE_PARSERS if kind.casefold() == invoice_type.casefold()),
        invoice_type or None,
    )

def block_days(start, end):
    return math.ceil((end - start).total_seconds() / 86400)

def read_checks(inv):
    """Did we read the page correctly?"""
    s = sum(l["amount"] for l in inv["lines"])
    return [] if s == inv["total"] else [f"lines add to {s}, printed total {inv['total']}"]

if __name__ == "__main__":
    import sys

    if __package__:
        from .config import load_config
        from .demurrage import demurrage_lines
        from .freight import freight_lines
        from .storage import storage_lines
    else:
        from config import load_config
        from demurrage import demurrage_lines
        from freight import freight_lines
        from storage import storage_lines

    config = None
    checks = {
        DEMURRAGE_TYPE: (demurrage_lines, "calculated_demurrage"),
        FREIGHT_TYPE: (freight_lines, "calculated_freight"),
        STORAGE_TYPE: (storage_lines, "calculated_storage"),
    }
    for p in sys.argv[1:]:
        with pdfplumber.open(p) as pdf:
            text = "\n".join(pg.extract_text() or "" for pg in pdf.pages)
        invoice_type = get_invoice_type(text)
        parser = INVOICE_PARSERS.get(invoice_type)
        if parser is None:
            print(p, f"Unsupported invoice type: {invoice_type}" if invoice_type else "No invoice type detected")
            continue
        inv = parser(text)
        if invoice_type == CREDIT_MEMO_TYPE:
            print(inv["number"], inv["contract"], inv["total"], f"Reference invoice: {inv['reference_invoice']}")
            continue
        print(inv["number"], inv["contract"], len(inv["lines"]), inv["total"], read_checks(inv) or "read OK")
        if invoice_type not in checks:
            continue
        if config is None:
            config = load_config()
        check_lines, amount_field = checks[invoice_type]
        for line in check_lines(inv, p, config):
            if line["Satisfied"] is False:
                print(f"  {line['barge']}: printed {line['amount']}, contract {line[amount_field]}")
            elif error := line.get("calculation_error"):
                print(f"  {line['barge']}: {error}")
