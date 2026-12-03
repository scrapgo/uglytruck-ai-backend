"""
Seller Bill of Sale, generated from the lead's Quickbase data (our DB mirror of it) when the seller
accepts the offer. It is attached to the documents request email Diane sends the seller.

The PDF is written by hand (text and lines only) so no PDF library is needed in the image.
Blank values print as a line the seller can fill in by hand.
"""
from datetime import date
from typing import Dict, List, Optional, Tuple

BLANK = "______________________________"
DEFAULT_BUYER_NAME = "UglyTruck.ai"

PAGE_WIDTH, PAGE_HEIGHT = 612, 792  # US Letter, points
LEFT, RIGHT = 60, 552


def _text(value) -> str:
    if value is None:
        return ""
    return str(value).strip()


def _or_blank(value) -> str:
    return _text(value) or BLANK


def _price(value) -> str:
    try:
        return f"${float(value):,.2f}"
    except (TypeError, ValueError):
        return BLANK


def _mileage(value) -> str:
    try:
        return f"{int(float(value)):,}"
    except (TypeError, ValueError):
        return BLANK


def seller_name(row: Dict) -> str:
    return " ".join(p for p in (_text(row.get("first_name")), _text(row.get("last_name"))) if p)


def seller_address(row: Dict) -> str:
    pickup = _text(row.get("pick_up_address"))
    if pickup:
        return pickup
    return ", ".join(p for p in (_text(row.get("location_city")), _text(row.get("state"))) if p)


def bill_of_sale_filename(record_id) -> str:
    return f"Seller Bill of Sale - REF ID {record_id}.pdf"


def bill_of_sale_lines(row: Dict, buyer_name: str = DEFAULT_BUYER_NAME, sale_date: Optional[date] = None) -> List[Tuple[str, str]]:
    """The document as (style, text) lines. Styles: title, heading, text, small, gap, rule."""
    sale_date = sale_date or date.today()
    lines = [
        ("title", "BILL OF SALE - MOTOR VEHICLE"),
        ("small", f"REF ID: {_text(row.get('record_id'))}        Date: {sale_date.strftime('%B %d, %Y')}"),
        ("rule", ""),
        ("heading", "SELLER"),
        ("text", f"Name: {_or_blank(seller_name(row))}"),
        ("text", f"Address: {_or_blank(seller_address(row))}"),
        ("text", f"Phone: {_or_blank(row.get('seller_phone'))}"),
        ("text", f"Email: {_or_blank(row.get('seller_email'))}"),
        ("gap", ""),
        ("heading", "BUYER"),
        ("text", f"Name: {buyer_name}"),
        ("gap", ""),
        ("heading", "VEHICLE"),
        ("text", f"Year: {_or_blank(row.get('year'))}"),
        ("text", f"Make: {_or_blank(row.get('make'))}"),
        ("text", f"Model: {_or_blank(row.get('model'))}"),
        ("text", f"VIN: {_or_blank(row.get('vin'))}"),
        ("text", f"Odometer (miles): {_mileage(row.get('mileage'))}"),
        ("gap", ""),
        ("heading", "SALE PRICE"),
        ("text", f"Amount: {_price(row.get('offer_price'))}"),
        ("gap", ""),
        ("heading", "TERMS"),
    ]
    terms = (
        "The Seller sells and transfers the vehicle described above to the Buyer for the sale price shown. "
        "The Seller states that they are the legal owner of the vehicle, that it is free of all liens and "
        "claims, and that the odometer reading is correct to the best of their knowledge. "
        "The vehicle is sold AS IS, with no warranties of any kind."
    )
    lines += [("text", part) for part in _wrap(terms, 92)]
    lines += [
        ("gap", ""),
        ("heading", "SIGNATURES"),
        ("text", f"Seller signature: {BLANK}     Date: ______________"),
        ("text", f"Seller printed name: {_or_blank(seller_name(row))}"),
        ("gap", ""),
        ("text", f"Buyer signature: {BLANK}      Date: ______________"),
        ("text", f"Buyer printed name: {buyer_name}"),
    ]
    return lines


def _wrap(text: str, width: int) -> List[str]:
    out, line = [], ""
    for word in text.split():
        if line and len(line) + 1 + len(word) > width:
            out.append(line)
            line = word
        else:
            line = f"{line} {word}" if line else word
    if line:
        out.append(line)
    return out


def _pdf_string(text: str) -> str:
    # Standard fonts use WinAnsi; anything outside Latin-1 becomes "?" rather than breaking the PDF.
    safe = text.encode("latin-1", "replace").decode("latin-1")
    return "(" + safe.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)") + ")"


def _content_stream(lines: List[Tuple[str, str]]) -> str:
    ops, y = [], PAGE_HEIGHT - 72
    styles = {"title": ("F2", 16, 26), "heading": ("F2", 11, 18), "text": ("F1", 10, 15), "small": ("F1", 9, 14)}
    for style, text in lines:
        if style == "gap":
            y -= 8
            continue
        if style == "rule":
            ops.append(f"0.5 w {LEFT} {y + 4} m {RIGHT} {y + 4} l S")
            y -= 14
            continue
        font, size, step = styles[style]
        ops.append(f"BT /{font} {size} Tf {LEFT} {y} Td {_pdf_string(text)} Tj ET")
        y -= step
    return "\n".join(ops)


def render_pdf(lines: List[Tuple[str, str]]) -> bytes:
    stream = _content_stream(lines).encode("latin-1")
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        (f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 {PAGE_WIDTH} {PAGE_HEIGHT}] "
         f"/Resources << /Font << /F1 4 0 R /F2 5 0 R >> >> /Contents 6 0 R >>").encode(),
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica /Encoding /WinAnsiEncoding >>",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica-Bold /Encoding /WinAnsiEncoding >>",
        b"<< /Length " + str(len(stream)).encode() + b" >>\nstream\n" + stream + b"\nendstream",
    ]
    out = bytearray(b"%PDF-1.4\n")
    offsets = []
    for number, body in enumerate(objects, start=1):
        offsets.append(len(out))
        out += f"{number} 0 obj\n".encode() + body + b"\nendobj\n"
    xref = len(out)
    out += f"xref\n0 {len(objects) + 1}\n0000000000 65535 f \n".encode()
    for offset in offsets:
        out += f"{offset:010d} 00000 n \n".encode()
    out += f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode()
    return bytes(out)


def build_seller_bill_of_sale(row: Dict, buyer_name: str = DEFAULT_BUYER_NAME, sale_date: Optional[date] = None) -> Dict:
    """Attachment dict in the shape send_sendgrid_email expects."""
    return {
        "filename": bill_of_sale_filename(row.get("record_id")),
        "content": render_pdf(bill_of_sale_lines(row, buyer_name, sale_date)),
        "content_type": "application/pdf",
    }
