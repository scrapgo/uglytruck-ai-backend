"""
Seller Bill of Sale, filled from the lead's Quickbase data (our DB mirror of it) when the seller
accepts the offer. It is attached to the documents request email Diane sends the seller.

The document is ScrapGo's own 4-page Bill of Sale (templates/bill_of_sale/seller_bill_of_sale_blank.pdf):
page 1 agreement, page 2 Exhibit A (truck, price, pickup details), page 3 signatures, page 4 Direct
Deposit Agreement (left blank for the seller). The template already carries ScrapGo LLC, Dale Turken
(Managing Member), his signature and the logo. The template is the client's filled example, so the
sample values in it are the markers this code replaces (see MARKERS). Missing lead values print as a
blank line the seller can fill in by hand.
"""
from datetime import date
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import pymupdf as fitz

TEMPLATE_PATH = Path(__file__).resolve().parent / "templates" / "bill_of_sale" / "seller_bill_of_sale_blank.pdf"

BLANK = "______________"
FONT, FONT_BOLD = "tiro", "tibo"  # Times-Roman / Times-Bold: closest built-in fonts to the template's Cambria
MIN_FONT_SIZE = 6.0

# Sample values in the template that stand for the seller's data. If the client supplies a new
# template these must be checked; a marker that is not found raises so the tests catch it.
MARKERS = {
    "state": "{{State}}",
    "name": "Akash1 Muneshwar",
    "price": "$ 2,000",
    "date": "12/1/2026",
    "vin": "{{VIN}}",
    "year": "2012",
    "row_price": "$2,000",
    "total_price": "2,000",
    "pickup_address": "{{PickupAddress}}",
    "pickup_contact": "{{ContactName}}",
    "pickup_phone": "{{ContactNumber}}",
    "alternate": "None",
}


# --- values -------------------------------------------------------------------------------------

def _text(value) -> str:
    return "" if value is None else str(value).strip()


def _or_blank(value) -> str:
    return _text(value) or BLANK


def _price_digits(value) -> str:
    """4500.0 -> '4,500'; 4500.5 -> '4,500.50'; missing -> blank line."""
    try:
        amount = float(value)
    except (TypeError, ValueError):
        return BLANK
    return f"{amount:,.0f}" if amount == int(amount) else f"{amount:,.2f}"


def seller_name(row: Dict) -> str:
    return " ".join(p for p in (_text(row.get("first_name")), _text(row.get("last_name"))) if p)


def bill_of_sale_filename(record_id) -> str:
    return f"Seller Bill of Sale - REF ID {record_id}.pdf"


def bill_of_sale_values(row: Dict, sale_date: Optional[date] = None) -> Dict[str, str]:
    """What goes into the template, keyed like MARKERS."""
    sale_date = sale_date or date.today()
    name = _or_blank(seller_name(row))
    price = _price_digits(row.get("offer_price"))
    year = _text(row.get("year"))
    return {
        "state": _or_blank(row.get("state")),
        "name": name,
        "price": f"$ {price}",
        "date": f"{sale_date.month}/{sale_date.day}/{sale_date.year}",
        "vin": _or_blank(row.get("vin")),
        "year": year if year and year != "0" else BLANK,
        "row_price": f"${price}",
        "total_price": price,
        "pickup_address": _or_blank(row.get("pick_up_address")),
        # The seller is the pickup contact unless the lead names someone else.
        "pickup_contact": _or_blank(_text(row.get("pickup_contact")) or seller_name(row)),
        "pickup_phone": _or_blank(_text(row.get("pickup_phone")) or _text(row.get("seller_phone"))),
        "alternate_contact": _text(row.get("alternative_contact")) or _text(row.get("alternate_contact_pipeline")) or "None",
        "alternate_phone": _text(row.get("alternative_phone")) or _text(row.get("alternate_phone_pipeline")) or "None",
    }


# --- PDF editing --------------------------------------------------------------------------------

def _safe(text: str) -> str:
    # The built-in fonts cover WinAnsi (cp1252); anything else becomes "?" instead of breaking the PDF.
    return text.encode("cp1252", "replace").decode("cp1252")


def _rgb(color: int) -> Tuple[float, float, float]:
    return ((color >> 16) & 255) / 255, ((color >> 8) & 255) / 255, (color & 255) / 255


def _spans(page) -> List[Dict]:
    out = []
    for block in page.get_text("dict")["blocks"]:
        if block["type"] != 0:
            continue
        for line in block["lines"]:
            text = "".join(s["text"] for s in line["spans"])
            for span in line["spans"]:
                out.append({
                    "text": span["text"].strip(), "bbox": fitz.Rect(span["bbox"]), "origin": fitz.Point(span["origin"]),
                    "size": span["size"], "color": _rgb(span["color"]), "line_text": text.strip(),
                    "line_bbox": fitz.Rect(line["bbox"]),
                })
    out.sort(key=lambda s: (round(s["bbox"].y0), s["bbox"].x0))
    return out


def _find(spans: List[Dict], text: str, count: int = 1) -> List[Dict]:
    found = [s for s in spans if s["text"] == text]
    if len(found) != count:
        raise ValueError(f"Bill of Sale template: expected {count} x {text!r}, found {len(found)}")
    return found


def _find_line(spans: List[Dict], prefix: str) -> Dict:
    found = [s for s in spans if s["line_text"].startswith(prefix)]
    if not found:
        raise ValueError(f"Bill of Sale template: no line starting {prefix!r}")
    return found[0]


Segment = Tuple[str, str, bool]  # text, font, underline


def _fit_size(segments: List[Segment], size: float, max_width: float) -> float:
    while size > MIN_FONT_SIZE:
        width = sum(fitz.get_text_length(t, fontname=f, fontsize=size) for t, f, _ in segments)
        if width <= max_width:
            break
        size -= 0.5
    return size


def _wrap_lines(text: str, font: str, size: float, max_width: float) -> List[str]:
    lines, line = [], ""
    for word in text.split():
        candidate = f"{line} {word}" if line else word
        if line and fitz.get_text_length(candidate, fontname=font, fontsize=size) > max_width:
            lines.append(line)
            line = word
        else:
            line = candidate
    return lines + [line] if line else lines


def _write(page, origin: fitz.Point, segments: List[Segment], size: float, color, max_width: float, center_on: float = None,
           cell: Tuple[float, float] = None):
    """
    Write the segments on one line at origin (baseline), shrinking the font until they fit max_width.
    cell=(top, height): a table cell; a single value that does not fit on one line at the original
    size is wrapped onto up to two lines inside the cell instead of being shrunk to tiny text.
    """
    segments = [(_safe(t), f, u) for t, f, u in segments]
    if cell and len(segments) == 1:
        text, font, _ = segments[0]
        if fitz.get_text_length(text, fontname=font, fontsize=size) > max_width:
            top, height = cell
            wrap_size = min(size, 8.5)
            while wrap_size > MIN_FONT_SIZE:
                lines = _wrap_lines(text, font, wrap_size, max_width)
                line_height = wrap_size * 1.08
                if len(lines) <= 2 and 1.5 + len(lines) * line_height + 1.5 <= height:
                    break
                wrap_size -= 0.5
            if len(lines) > 2:
                # Longer than two lines even at the smallest size: keep two lines and mark the cut.
                lines = lines[:2]
                while lines[1] and fitz.get_text_length(lines[1] + "...", fontname=font, fontsize=wrap_size) > max_width:
                    lines[1] = lines[1][:-1].rstrip()
                lines[1] += "..."
            y = top + 1.5 + wrap_size * 0.78
            for line in lines:
                page.insert_text((origin.x, y), line, fontsize=wrap_size, fontname=font, color=color)
                y += line_height
            return
    size = _fit_size(segments, size, max_width)
    x, y = origin.x, origin.y
    if center_on is not None:
        x = center_on - sum(fitz.get_text_length(t, fontname=f, fontsize=size) for t, f, _ in segments) / 2
    for text, font, underline in segments:
        page.insert_text((x, y), text, fontsize=size, fontname=font, color=color)
        width = fitz.get_text_length(text, fontname=font, fontsize=size)
        if underline:
            page.draw_line((x, y + 1.5), (x + width, y + 1.5), color=color, width=0.6)
        x += width


class _PageEdits:
    """Collect replacements for one page, then white out the old text and write the new."""

    def __init__(self, page):
        self.page = page
        self.spans = _spans(page)
        self.rects: List[fitz.Rect] = []
        self.writes: List[Tuple] = []

    def replace_span(self, text: str, new_text: str, max_width: float, count: int = 1, values: List[str] = None,
                     cell_height: float = None):
        for i, span in enumerate(_find(self.spans, text, count)):
            self.rects.append(span["bbox"])
            value = values[i] if values else new_text
            # Exhibit A cells: the text sits 4pt below the cell's top border.
            cell = (span["bbox"].y0 - 4.0, cell_height) if cell_height else None
            self.writes.append((span["origin"], [(value, FONT, False)], span["size"], span["color"], max_width, None, cell))

    def replace_line(self, prefix: str, segments: List[Segment], max_width: float, center_on: float = None, x: float = None):
        span = _find_line(self.spans, prefix)
        # Take the template's own underline strokes (under the old name, price, date) with the text.
        self.rects.append(span["line_bbox"] + (0, 0, 0, 2.5))
        origin = fitz.Point(x if x is not None else span["origin"].x, span["origin"].y)
        self.writes.append((origin, segments, span["size"], span["color"], max_width, center_on, None))

    def apply(self):
        for rect in self.rects:
            self.page.add_redact_annot(rect + (0.3, 0, -0.3, 0))
        # Keep images (logo, signature) and any line art that is not fully inside a replaced area
        # (signature lines, table borders).
        self.page.apply_redactions(images=fitz.PDF_REDACT_IMAGE_NONE, graphics=fitz.PDF_REDACT_LINE_ART_REMOVE_IF_COVERED)
        for origin, segments, size, color, max_width, center_on, cell in self.writes:
            _write(self.page, origin, segments, size, color, max_width, center_on, cell)


def render_bill_of_sale(values: Dict[str, str], template_path: Path = TEMPLATE_PATH) -> bytes:
    doc = fitz.open(str(template_path))
    m = MARKERS
    page_right = doc[0].rect.width - 36  # 0.5" margin like the template

    # Page 1: agreement
    p1 = _PageEdits(doc[0])
    p1.replace_line("Bill of Sale (", [(f"Bill of Sale ({values['state']})", FONT, False)],
                    max_width=page_right - 36, center_on=doc[0].rect.width / 2)
    p1.replace_line("WITNESSETH", [
        ("WITNESSETH: ", FONT, False), (values["name"], FONT, True),
        (' ("Seller"), for and in consideration of the USD $ sum of ', FONT, False),
        (values["price"], FONT_BOLD, True), (" (as detailed in", FONT, False),
    ], max_width=page_right - 75.9, x=75.9)
    p1.replace_line("IN WITNESS WHEREOF, Seller and Buyer", [
        ("IN WITNESS WHEREOF, Seller and Buyer have caused this Bill of Sale to be executed on this ", FONT, False),
        (values["date"], FONT, True), (".", FONT, False),
    ], max_width=page_right - 58.5)
    p1.replace_span(m["name"], values["name"], max_width=150)
    p1.replace_span(m["date"], values["date"], max_width=100, count=2)
    p1.apply()

    # Page 2: Exhibit A
    p2 = _PageEdits(doc[1])
    p2.replace_span(m["vin"], values["vin"], max_width=138)
    p2.replace_span(m["year"], values["year"], max_width=150)
    p2.replace_span(m["row_price"], values["row_price"], max_width=105)
    ROW = 20.8  # Exhibit A row height
    p2.replace_span(m["pickup_address"], values["pickup_address"], max_width=150, cell_height=ROW)
    p2.replace_span(m["pickup_contact"], values["pickup_contact"], max_width=150, cell_height=ROW)
    p2.replace_span(m["pickup_phone"], values["pickup_phone"], max_width=150, cell_height=ROW)
    p2.replace_span(m["alternate"], "", max_width=150, count=2, values=[values["alternate_contact"], values["alternate_phone"]], cell_height=ROW)
    p2.replace_span(m["total_price"], values["total_price"], max_width=100)
    p2.apply()

    # Page 3: signatures
    p3 = _PageEdits(doc[2])
    p3.replace_span(m["name"], values["name"], max_width=150)
    p3.replace_span(m["date"], values["date"], max_width=100, count=2)
    p3.apply()

    # Page 4 (Direct Deposit Agreement) stays blank for the seller to fill in.
    out = doc.tobytes(garbage=3, deflate=True)
    doc.close()
    return out


def build_seller_bill_of_sale(row: Dict, sale_date: Optional[date] = None) -> Dict:
    """Attachment dict in the shape send_sendgrid_email expects."""
    return {
        "filename": bill_of_sale_filename(row.get("record_id")),
        "content": render_bill_of_sale(bill_of_sale_values(row, sale_date)),
        "content_type": "application/pdf",
    }
