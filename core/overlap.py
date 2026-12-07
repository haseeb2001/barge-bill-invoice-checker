"""Correct destination demurrage when the barge was still in storage."""

from collections import defaultdict
from datetime import date

from core.charges import charge_terms
from core.demurrage import calculate_days


def match_storage_trips(storage, demurrage):
    trips = defaultdict(list)
    for trip in demurrage:
        if trip["orig_place"] <= trip["orig_release"] <= trip["dest_place"] <= trip["dest_release"]:
            trips[trip["barge"].casefold(), trip["contract"]].append(trip)

    for line in storage:
        start, end = line["fleet_in"], line["fleet_out"]
        candidates = [
            trip for trip in trips[line["barge"].casefold(), line["contract"]]
            if trip["orig_place"] <= end and trip["dest_release"] >= start
        ]
        if not candidates:
            continue
        yield line, min(candidates, key=lambda trip: (
            trip["dest_place"] < start,
            abs(trip["dest_place"] - end),
            trip["invoice_date"], trip["invoice_number"], trip["source_line"],
        ))


def check_demurrage_overlaps(storage, demurrage, config):
    if not storage or not demurrage:
        return {}
    rules, block, round_partial, rate = charge_terms(config, "demurrage")
    holidays = {date.fromisoformat(str(day)) for day in config["holidays"]}
    matches = {}
    for line, trip in match_storage_trips(storage, demurrage):
        start, end = line["fleet_in"], line["fleet_out"]
        if not (trip["orig_place"] <= start <= trip["dest_place"] < end <= trip["dest_release"]):
            continue
        key = (trip["invoice_number"], trip["source_line"])
        if key not in matches or end > matches[key][1]["fleet_out"]:
            matches[key] = (trip, line)

    overlaps = {}
    for key, (trip, line) in matches.items():
        end = line["fleet_out"]
        corrected = calculate_days({**trip, "dest_place": end}, rules, holidays, block, round_partial)
        net_days = corrected["calculated_net_days"]
        removed_days = trip["calculated_net_days"] - net_days
        if removed_days > 0:
            overlaps[key] = {
                "days": removed_days,
                "cost": removed_days * rate,
                "net_days": net_days,
                "duration": end - trip["dest_place"],
                "fleet_out": end,
                "invoice": line["invoice_number"],
                "pdf": line["filename"],
            }
    return overlaps
