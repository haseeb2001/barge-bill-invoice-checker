"""Fetch published monthly diesel prices from the EIA Open Data API."""

import csv
import os
import re
import shlex
from decimal import Decimal, InvalidOperation
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Lock

import requests


INDEX_YEAR = 2026
DIESEL_SERIES = "EMD_EPD2D_PTE_R30_DPG"
EIA_URL = "https://api.eia.gov/v2/petroleum/pri/gnd/data/"
ENV_FILE = Path(__file__).resolve().parents[1] / ".env"
INDEX_FILE = ENV_FILE.parent / "data" / f"diesel_index_{INDEX_YEAR}.csv"
INDEX_MONTHS = [f"{INDEX_YEAR}-{month:02d}" for month in range(1, 13)]
INDEX_HEADER = ("month", "usd_per_gallon")
_index_lock = Lock()


class EIAIndexError(Exception):
    """An EIA fetch failure with a message safe to display in the app."""


def _api_key() -> str:
    key = os.environ.get("EIA_API_KEY", "").strip()
    if key:
        return key
    try:
        text = ENV_FILE.read_text(encoding="utf-8-sig")
        match = re.search(r"^[ \t]*(?:export[ \t]+)?EIA_API_KEY[ \t]*=(.*)$", text, re.MULTILINE)
        if match:
            parts = shlex.split(match.group(1), comments=True)
            if len(parts) == 1:
                return parts[0].strip()
    except FileNotFoundError:
        pass
    except (OSError, ValueError):
        raise EIAIndexError("Could not read EIA_API_KEY from the project .env file.") from None
    return ""


def load_index() -> dict[str, str] | None:
    """Read the saved index. Return None when the file is missing."""
    try:
        with INDEX_FILE.open(encoding="utf-8", newline="") as index:
            reader = csv.reader(index)
            if tuple(next(reader, ())) != INDEX_HEADER:
                raise ValueError("Unexpected index header")
            rates = {}
            for month, price in reader:
                if month in rates or month not in INDEX_MONTHS or not Decimal(price).is_finite():
                    raise ValueError("Invalid monthly price")
                rates[month] = price
            if not rates:
                raise ValueError("Empty index")
    except FileNotFoundError:
        return None
    except (OSError, ValueError, InvalidOperation, csv.Error):
        raise EIAIndexError(f"Could not read the saved EIA rates in {INDEX_FILE.name}.") from None
    return dict(sorted(rates.items()))


def fetch_index() -> dict[str, str]:
    """Return the saved rates or fetch and save them when the file is missing."""
    with _index_lock:
        existing = load_index()
        if existing is not None:
            return existing
        rates = _fetch_monthly_prices()
        if not rates:
            raise EIAIndexError(f"EIA returned no published monthly prices for {INDEX_YEAR}.")
        try:
            INDEX_FILE.parent.mkdir(parents=True, exist_ok=True)
            with TemporaryDirectory(dir=INDEX_FILE.parent) as directory:
                draft = Path(directory) / INDEX_FILE.name
                with draft.open("w", encoding="utf-8", newline="") as index:
                    writer = csv.writer(index)
                    writer.writerow(INDEX_HEADER)
                    writer.writerows(rates.items())
                # Publish the completed CSV atomically, with no overwrite of an existing file.
                os.link(draft, INDEX_FILE)
        except FileExistsError:
            if existing := load_index():
                return existing
            raise EIAIndexError("The saved EIA rates file changed. Try again.") from None
        except OSError:
            raise EIAIndexError(f"Could not save the EIA rates in {INDEX_FILE.name}.") from None
        return rates


def _fetch_monthly_prices() -> dict[str, str]:
    api_key = _api_key()
    if not api_key:
        raise EIAIndexError("Set EIA_API_KEY in the project .env file or the environment running Streamlit.")

    try:
        response = requests.get(
            EIA_URL,
            params={
                "api_key": api_key,
                "frequency": "monthly",
                "data[0]": "value",
                "facets[series][]": DIESEL_SERIES,
                "start": INDEX_MONTHS[0],
                "end": INDEX_MONTHS[-1],
                "length": len(INDEX_MONTHS),
            },
            timeout=20,
        )
        response.raise_for_status()
    except requests.Timeout:
        raise EIAIndexError("The EIA request timed out. Try again.") from None
    except requests.RequestException:
        raise EIAIndexError("Could not fetch EIA rates. Check your API key and connection.") from None

    try:
        rows = response.json()["response"]["data"]
    except (KeyError, TypeError, ValueError):
        raise EIAIndexError("EIA returned an unexpected response.") from None
    if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
        raise EIAIndexError("EIA returned an unexpected response.")

    rates = {}
    for row in rows:
        period, value = row.get("period"), row.get("value")
        if period in INDEX_MONTHS and value is not None:
            try:
                price = Decimal(str(value))
            except InvalidOperation:
                continue
            if price.is_finite():
                rates[period] = str(value)
    return dict(sorted(rates.items()))
