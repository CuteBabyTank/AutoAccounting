"""The billing statement PDF (PyMuPDF, A4 portrait): firm, client, lines, totals, how to pay + QR codes.

It is never an official receipt or sales invoice, and says so under the header and in every page's footer.
Pure apart from reading QR images that resolve inside the accounting root's billing folder.
"""

from datetime import date
from decimal import Decimal

import fitz

from app.services.accounting.billing import qr
from app.services.accounting.books_pdf import BOLD, FONT, _fit

PAGE = fitz.paper_rect("a4")
MARGIN = 48
WIDTH = PAGE.width - 2 * MARGIN
FOOTER_LINE = 10        # footer line height; the footer grows upward with the firm name's wrapped lines
QR_SIDE = 110
CURRENCY = "PHP "   # Helvetica (the built-in font) has no peso sign glyph
_MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")
GREY = (0.35, 0.35, 0.35)


def _clean(value) -> str:
    return " ".join("".join(c if c.isprintable() else " " for c in str(value or "")).split())


def _money(value) -> str:
    return f"{CURRENCY}{Decimal(str(value)):,.2f}"


def _date(d: date) -> str:
    return f"{_MONTHS[d.month - 1]} {d.day}, {d.year}"


def wrap(text: str, width: float, font: str = FONT, size: float = 9.5) -> list[str]:
    """Word-wrap ``text`` to lines no wider than ``width`` (a word too long for a line is split). Never truncates."""
    lines: list[str] = []
    current = ""
    for word in text.split():
        while fitz.get_text_length(word, fontname=font, fontsize=size) > width and len(word) > 1:
            cut = len(word)
            while cut > 1 and fitz.get_text_length(word[:cut], fontname=font, fontsize=size) > width:
                cut -= 1
            if current:
                lines.append(current)
                current = ""
            lines.append(word[:cut])
            word = word[cut:]
        candidate = f"{current} {word}" if current else word
        if current and fitz.get_text_length(candidate, fontname=font, fontsize=size) > width:
            lines.append(current)
            current = word
        else:
            current = candidate
    if current:
        lines.append(current)
    return lines


def not_official(firm_name: str) -> tuple[str, str]:
    """The required wording, as two lines so neither sentence wraps."""
    return ("This is not an official receipt or sales invoice.",
            f"{firm_name} will issue its BIR official receipt / invoice separately.")


class _Writer:
    def __init__(self, firm_name: str):
        self.doc = fitz.open()
        self.firm_name = firm_name
        self.page = None
        self.y = 0.0
        first, second = not_official(firm_name)
        self.footer = [first, *wrap(second, WIDTH, FONT, 7.5)]
        self.footer_y = PAGE.height - 30 - FOOTER_LINE * (len(self.footer) - 1)
        self.bottom = self.footer_y - 24
        self.new_page()

    def new_page(self) -> None:
        self.page = self.doc.new_page(width=PAGE.width, height=PAGE.height)
        y = self.footer_y
        self.page.draw_line((MARGIN, y - 12), (PAGE.width - MARGIN, y - 12), color=GREY, width=0.4)
        for line in self.footer:
            self.text(MARGIN, y, line, size=7.5, color=GREY)
            y += FOOTER_LINE
        self.y = MARGIN

    def room(self, height: float) -> None:
        if self.y + height > self.bottom:
            self.new_page()

    def text(self, x: float, y: float, value: str, *, bold: bool = False, size: float = 9.5, color=(0, 0, 0)):
        self.page.insert_text((x, y), value, fontname=BOLD if bold else FONT, fontsize=size, color=color)

    def right(self, x_right: float, y: float, value: str, *, bold: bool = False, size: float = 9.5):
        w = fitz.get_text_length(value, fontname=BOLD if bold else FONT, fontsize=size)
        self.text(x_right - w, y, value, bold=bold, size=size)

    def fitted(self, x: float, y: float, value: str, width: float, *, bold: bool = False, size: float = 9.5,
               color=(0, 0, 0)):
        self.text(x, y, _fit(_clean(value), width, BOLD if bold else FONT, size), bold=bold, size=size, color=color)


def render_statement(stmt, firm: dict, company: dict, methods: list[dict]) -> bytes:
    """``firm`` / ``company``: {name, address, tin}; ``methods``: [{label, details, qr_path}]."""
    firm_name = _clean(firm.get("name")) or "Your accountant"
    w = _Writer(firm_name)
    right_x = PAGE.width - MARGIN
    half = WIDTH / 2 - 10

    # Header: the firm on the left, the title and numbers on the right.
    w.y = MARGIN + 14
    w.fitted(MARGIN, w.y, firm_name, half, bold=True, size=14)
    w.right(right_x, w.y, "BILLING STATEMENT", bold=True, size=16)
    y_left = w.y + 16
    for line in (_clean(firm.get("address")), f"TIN {_clean(firm.get('tin'))}" if firm.get("tin") else ""):
        if line:
            w.fitted(MARGIN, y_left, line, half, size=9, color=GREY)
            y_left += 12
    y_right = w.y + 18
    for label, value in (("Statement no.", stmt.number), ("Date", _date(stmt.issue_date)),
                         ("Due date", _date(stmt.due_date))):
        w.right(right_x - 110, y_right, label, size=9)
        w.right(right_x, y_right, _clean(value), bold=True, size=9)
        y_right += 13
    w.y = max(y_left, y_right) + 6
    first, second = not_official(firm_name)
    w.text(MARGIN, w.y, first, bold=True, size=8.5)
    for line in wrap(second, WIDTH, BOLD, 8.5):
        w.y += 11
        w.text(MARGIN, w.y, line, bold=True, size=8.5)
    w.y += 23

    # Bill to.
    w.text(MARGIN, w.y, "BILL TO", bold=True, size=8, color=GREY)
    w.y += 14
    w.fitted(MARGIN, w.y, company.get("name"), WIDTH, bold=True, size=11)
    w.y += 13
    for line in (_clean(company.get("address")), f"TIN {_clean(company.get('tin'))}" if company.get("tin") else ""):
        if line:
            w.fitted(MARGIN, w.y, line, WIDTH, size=9)
            w.y += 12
    if stmt.period_label:
        w.y += 4
        w.fitted(MARGIN, w.y, f"Period: {stmt.period_label}", WIDTH, size=9)
        w.y += 12
    w.y += 14

    # Lines.
    def table_head():
        w.text(MARGIN, w.y, "DESCRIPTION", bold=True, size=8, color=GREY)
        w.right(right_x, w.y, "AMOUNT", bold=True, size=8)
        w.page.draw_line((MARGIN, w.y + 5), (right_x, w.y + 5), color=GREY, width=0.6)
        w.y += 19

    table_head()
    for line in stmt.lines or []:
        if w.y + 16 > w.bottom:
            w.new_page()
            table_head()
        w.fitted(MARGIN, w.y, line.get("description", ""), WIDTH - 130)
        w.right(right_x, w.y, _money(line.get("amount", "0")))
        w.y += 16
    w.room(70)
    w.page.draw_line((right_x - 230, w.y - 8), (right_x, w.y - 8), color=GREY, width=0.6)
    w.y += 6
    rows = [("Subtotal", _money(stmt.subtotal), False)]
    if Decimal(str(stmt.vat or 0)) > 0:
        rows.append(("VAT 12%", _money(stmt.vat), False))
    rows.append(("Total amount due", _money(stmt.total), True))
    for label, value, bold in rows:
        w.right(right_x - 120, w.y, label, bold=bold, size=10 if bold else 9.5)
        w.right(right_x, w.y, value, bold=bold, size=10 if bold else 9.5)
        w.y += 15
    w.y += 18

    # How to pay.
    if methods:
        w.room(40)
        w.text(MARGIN, w.y, "HOW TO PAY", bold=True, size=8, color=GREY)
        w.y += 16
    for method in methods:
        details = [_clean(part) for part in str(method.get("details") or "").splitlines() if _clean(part)][:12]
        path = qr.full_path(method.get("qr_path"))
        if path is not None and not path.is_file():
            path = None
        height = max(14 + 12 * len(details), QR_SIDE if path else 0) + 14
        w.room(height)
        top = w.y
        text_width = WIDTH - (QR_SIDE + 16 if path else 0)
        w.fitted(MARGIN, w.y, method.get("label", ""), text_width, bold=True, size=10)
        w.y += 14
        for part in details:
            w.fitted(MARGIN, w.y, part, text_width, size=9)
            w.y += 12
        if path is not None:
            rect = fitz.Rect(right_x - QR_SIDE, top - 9, right_x, top - 9 + QR_SIDE)
            try:
                w.page.insert_image(rect, filename=str(path), keep_proportion=True)
            except (RuntimeError, ValueError):   # unreadable file: leave the text, skip the code
                pass
        w.y = top + height
    data = w.doc.tobytes(garbage=3, deflate=True)
    w.doc.close()
    return data
