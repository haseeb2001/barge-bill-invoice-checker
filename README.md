# PDF Text Extractor

A small Streamlit app for extracting PDF text and reviewing barge invoices.

## Current version

- Review dashboard totals for billed, owed, disputed, and unchecked Demurrage, plus signed AP billing for the configured invoice-date period.
- Review combined PDF billed, calculated, and dispute totals across base freight, fuel escalator, demurrage, and storage. Use **Show dispute details** to open highlighted source PDFs.
- Upload multiple invoice PDFs in the browser, then click **Add invoices**.
- See which PDFs failed text extraction and why. Readable PDFs in the same batch continue to invoice review.
- Extract text with `pdfplumber` and use Tesseract OCR on pages with fewer than 50 characters of PDF text.
- Detect the invoice type and parse Freight, All Purpose Demurrage, and Storage invoices.
- Show payment terms, billing contacts, and the notes and billing details printed on each invoice type.
- Display the line items for the detected type and flag discrepancies with the printed total.
- Compare printed Demurrage charges with amounts calculated from placement and release times and the rules in `utils/contract.yaml`. Review the invoice totals and each barge's `Satisfied` result.
- Check Storage charges using fleet-in and fleet-out times, contract free days, and the daily storage rate. Review Storage totals in the dashboard.
- Check base Freight using the route rate in `utils/contract.yaml` and the higher of actual tons or the contract minimum for each barge.
- Select Fuel Escalator for its own invoice table and calculation popup, using the saved EIA price for the load month.
- Select a Freight, Demurrage, or Storage invoice row to open its calculations and source PDF in a modal. Flagged rows are highlighted together on each page.
- Select an invoice to see its parsed details and review each extracted page.
- Download the selected invoice's combined text from the sidebar.
- Save the source PDF, page JSON, and combined text under `temp/<document>_<run-id>/`.
- Fetch published 2026 monthly Gulf Coast No. 2 diesel retail prices from EIA.
- Upload an AP export workbook to review unique invoices, PDF attachment names, and import issues.

## Setup

Create and activate a virtual environment, then install dependencies:

```bash
python -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

Run the app:

```bash
streamlit run app.py
```

The dashboard opens on June through August 2026 using the bundled PDFs in
`data/invoices/`, `data/ap_export.xlsx`, `data/notices_ascension.csv`, and the saved
diesel index. The app caches the bundled PDF extraction across sessions. Uploads
affect the current session. Adding a dated invoice also adds its month to the
active filter when needed.

For the **Fetch monthly diesel prices** button, set `EIA_API_KEY` in the project
`.env` next to `app.py`, or export it in the environment running Streamlit.
An exported value takes precedence. The app loads monthly prices in USD per gallon
from `data/diesel_index_2026.csv`. The fetch button appears when the file is missing.
A successful fetch saves the file for future sessions. The bundled snapshot is
from EIA series `EMD_EPD2D_PTE_R30_DPG` and was saved on December 4, 2026.

Use **Upload AP export (.xlsx)** in the sidebar for a workbook with the `AP Lines` and
`Attachment Map` sheets. Use **Ascension notices** to upload a replacement CSV with
`Barge`, `Released at destination`, and `Notice sent` columns and ISO dates.
Removing either upload restores its bundled file.

`core.config.load_config()` defaults to `utils/contract.yaml`. The Ascension
notice CSV path is relative to the YAML file.

## OCR setup

Install the Tesseract executable and make sure `tesseract` is on `PATH`.
On macOS, use `brew install tesseract`.

The app labels OCR documents and pages. OCR charge discrepancies require manual
review before their calculated amounts contribute to the dashboard owed or
dispute totals.
