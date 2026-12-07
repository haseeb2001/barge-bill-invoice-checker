"""Locate printed invoice rows and render a PDF preview with a visual highlight."""

from functools import partial

from core.parse_fields import DEMURRAGE_TYPE, FREIGHT_TYPE, STORAGE_TYPE, parse_demurrage_row, parse_freight_row, parse_storage_row


def find_invoice_rows(pdf, lines, invoice_type):
    """Return the page and bounds of each uniquely matched row."""
    if not lines:
        return []
    if invoice_type == DEMURRAGE_TYPE:
        parse_row = partial(parse_demurrage_row, invoice_date=lines[0]["invoice_date"])
    else:
        parse_row = {STORAGE_TYPE: parse_storage_row, FREIGHT_TYPE: parse_freight_row}[invoice_type]
    matches = [[] for _ in lines]
    for page in pdf.pages:
        for visual_line in page.extract_text_lines(return_chars=False):
            try:
                candidate = parse_row(visual_line["text"])
            except ValueError:
                continue
            if candidate:
                for line, matches_for_line in zip(lines, matches):
                    if all(line.get(field) == value for field, value in candidate.items()):
                        bounds = tuple(visual_line[field] for field in ("x0", "top", "x1", "bottom"))
                        matches_for_line.append((page.page_number, bounds))
    return [match[0] for match in matches if len(match) == 1]


def render_pdf_page(page, boxes=()):
    """Render a page with translucent highlights over the matched text boxes."""
    image = page.to_image(resolution=144, antialias=True)
    for x0, top, x1, bottom in boxes:
        image.draw_rect(
            (x0 - 2, top - 2, x1 + 2, bottom + 2),
            fill=(255, 216, 64, 72),
            stroke=(166, 103, 0, 235),
            stroke_width=2,
        )
    return image.annotated
