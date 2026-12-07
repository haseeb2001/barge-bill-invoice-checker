"""Check whether a notice qualifies demurrage and storage for client billing."""

import csv
from collections import defaultdict
from datetime import date
from pathlib import Path

from core.overlap import match_storage_trips


def load_notices(path):
    with Path(path).open(encoding="utf-8-sig", newline="") as source:
        return parse_notices(source)


def parse_notices(source):
    notices = defaultdict(list)
    reader = csv.DictReader(source, strict=True)
    fields = {"Barge", "Released at destination", "Notice sent"}
    try:
        if not fields.issubset(reader.fieldnames or ()):
            raise ValueError("Notice file requires Barge, Released at destination, and Notice sent columns.")
        for row in reader:
            barge = (row["Barge"] or "").strip().casefold()
            try:
                release = date.fromisoformat((row["Released at destination"] or "").strip())
                sent = date.fromisoformat((row["Notice sent"] or "").strip())
                if not barge:
                    raise ValueError("Missing barge")
            except ValueError as exc:
                raise ValueError(f"Invalid notice on CSV row {reader.line_num}.") from exc
            notices[barge, release].append(sent)
    except csv.Error as exc:
        raise ValueError(f"Invalid CSV near row {reader.line_num}.") from exc
    return notices


def check_trip_notices(storage, demurrage, notices, notice_days):
    checks = {}
    for trip in demurrage:
        release = trip["dest_release"].date()
        sent_dates = notices.get((trip["barge"].casefold(), release), ())
        sent = min((day for day in sent_dates if day >= release), default=max(sent_dates, default=None))
        elapsed = (sent - release).days if sent is not None else None
        if elapsed is None:
            reason = "No notice for this barge and destination release date."
        elif elapsed < 0:
            reason = "Notice was sent before destination release."
        elif elapsed > notice_days:
            reason = f"Notice sent after the {notice_days}-day deadline."
        else:
            reason = f"Notice sent within {notice_days} calendar days."
        checks[trip["invoice_number"], trip["source_line"]] = {
            "eligible": elapsed is not None and 0 <= elapsed <= notice_days,
            "release": release, "sent": sent, "days": elapsed,
            "demurrage_invoice": trip["invoice_number"], "reason": reason,
        }
    for line, trip in match_storage_trips(storage, demurrage):
        if trip["orig_place"] <= line["fleet_in"] <= trip["dest_place"] and line["fleet_out"] <= trip["dest_release"]:
            checks[line["invoice_number"], line["source_line"]] = checks[trip["invoice_number"], trip["source_line"]]
    return checks
