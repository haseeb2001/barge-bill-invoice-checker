"""PDF text extraction with a per-page OCR fallback."""

from __future__ import annotations

import io
import json
import re
from contextlib import closing
from pathlib import Path
from typing import Any
from uuid import uuid4

import pdfplumber
import pypdfium2 as pdfium
import pytesseract
from pdfminer.pdfexceptions import PDFException
from pdfplumber.utils.exceptions import PdfminerException
from PIL import ImageOps


class PDFReadError(ValueError):
    pass


class PDFTextError(ValueError):
    pass


def _safe_name(filename: str) -> str:
    stem = Path(filename).stem
    return re.sub(r"[^A-Za-z0-9._-]+", "_", stem).strip("._") or "document"


def _ocr_page(pdf_bytes: bytes, index: int) -> str:
    with pdfium.PdfDocument(pdf_bytes) as document:
        with closing(document[index]) as page, closing(page.render(scale=300 / 72)) as bitmap:
            with ImageOps.grayscale(bitmap.to_pil()) as image:
                return pytesseract.image_to_string(image, config="--psm 6", timeout=30)


def extract_pdf_with_pdfplumber(
    pdf_bytes: bytes,
    filename: str,
    output_dir: str | Path = "temp",
) -> dict[str, Any]:
    """Extract text, fall back to OCR on sparse pages, and save review artifacts.

    Returns a dictionary containing run metadata, per-page text, and the
    locations of the saved PDF, JSON, and combined text files.
    """
    return save_pdf_extraction(pdf_bytes, filename, read_pdf_pages(pdf_bytes), output_dir)


def read_pdf_pages(pdf_bytes: bytes) -> list[dict[str, Any]]:
    pages = []
    try:
        with pdfplumber.open(io.BytesIO(pdf_bytes)) as pdf:
            for page_number, page in enumerate(pdf.pages, start=1):
                try:
                    text = page.extract_text() or ""
                except (PDFException, PdfminerException, UnicodeError):
                    text = ""
                method = "text"
                error = None
                if len(text.strip()) < 50:
                    try:
                        ocr_text = _ocr_page(pdf_bytes, page_number - 1)
                    except pytesseract.TesseractNotFoundError:
                        error = f"Page {page_number}: Install Tesseract OCR and add it to PATH."
                    except (OSError, RuntimeError) as exc:
                        error = f"Page {page_number}: Tesseract OCR failed. {exc}"
                    else:
                        if ocr_text.strip():
                            text, method = ocr_text, "ocr"
                pages.append({
                    "page": page_number,
                    "width": page.width,
                    "height": page.height,
                    "text": text,
                    "method": method,
                    "character_count": len(text),
                    "read_error": error,
                })
    except (PDFException, PdfminerException, OSError) as exc:
        raise PDFReadError(str(exc)) from exc

    if not any(page["text"].strip() for page in pages):
        reason = next((page["read_error"] for page in pages if page["read_error"]), None)
        raise PDFTextError(reason or ("Page 1: OCR returned no text." if pages else "The PDF contains no pages."))
    return pages


def save_pdf_extraction(pdf_bytes, filename, pages, output_dir):
    combined_parts = [f"=== Page {page['page']} ===\n{page['text']}" for page in pages]

    ocr_count = sum(page["method"] == "ocr" for page in pages)
    method = "pdfplumber"
    if ocr_count:
        method = "Tesseract OCR" if ocr_count == len(pages) else "pdfplumber + Tesseract OCR"

    filename = Path(filename.replace("\\", "/")).name
    if filename in {"", ".."}:
        filename = "document.pdf"
    run_name = f"{_safe_name(filename)}_{uuid4().hex[:8]}"
    run_dir = Path(output_dir) / run_name
    run_dir.mkdir(parents=True, exist_ok=True)

    pdf_path = run_dir / filename
    pdf_path.write_bytes(pdf_bytes)

    combined_text = "\n\n".join(combined_parts)
    text_path = run_dir / "extracted.txt"
    json_path = run_dir / "extracted.json"
    text_path.write_text(combined_text, encoding="utf-8")

    result: dict[str, Any] = {
        "method": method,
        "used_ocr": ocr_count > 0,
        "filename": filename,
        "run_name": run_name,
        "run_directory": str(run_dir),
        "source_path": str(pdf_path),
        "text_path": str(text_path),
        "json_path": str(json_path),
        "page_count": len(pages),
        "character_count": len(combined_text),
        "pages": pages,
    }
    json_path.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")

    return result
