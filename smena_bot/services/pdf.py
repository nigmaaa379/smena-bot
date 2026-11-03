"""PDF документов (договор, акт, счёт, принятие оферты) на fpdf2 со шрифтом с кириллицей."""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from .errors import DomainError

# Шрифты с кириллицей: в Docker-образе — DejaVu (fonts-dejavu-core), иначе ищем распространённые.
FONT_CANDIDATES = (
    ("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf", "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"),
    ("/usr/share/fonts/dejavu/DejaVuSans.ttf", "/usr/share/fonts/dejavu/DejaVuSans-Bold.ttf"),
    ("/usr/share/fonts/dejavu-sans-fonts/DejaVuSans.ttf", "/usr/share/fonts/dejavu-sans-fonts/DejaVuSans-Bold.ttf"),
    ("/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
     "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf"),
    ("/usr/share/fonts/liberation-sans/LiberationSans-Regular.ttf",
     "/usr/share/fonts/liberation-sans/LiberationSans-Bold.ttf"),
    ("/usr/share/fonts/truetype/noto/NotoSans-Regular.ttf", "/usr/share/fonts/truetype/noto/NotoSans-Bold.ttf"),
    ("/Library/Fonts/Arial Unicode.ttf", "/Library/Fonts/Arial Unicode.ttf"),
)


class PdfUnavailable(DomainError):
    code = "method_unavailable"


def find_fonts(regular: str = "", bold: str = "") -> tuple[str, str] | None:
    if regular and os.path.isfile(regular):
        return regular, bold if bold and os.path.isfile(bold) else regular
    for reg, bld in FONT_CANDIDATES:
        if os.path.isfile(reg):
            return reg, bld if os.path.isfile(bld) else reg
    return None


@dataclass
class PdfSpec:
    """Документ как набор блоков. Блоки: ("h", текст), ("p", текст), ("small", текст),
    ("kv", [(подпись, значение), ...]), ("table", (заголовки, строки, ширины)), ("total", текст)."""

    title: str
    subtitle: str
    blocks: list[tuple[str, Any]]
    signatures: list[tuple[str, list[str]]] = field(default_factory=list)
    footer: str = ""
    created: datetime | None = None
    keywords: str = ""


def render_pdf(spec: PdfSpec, *, font_regular: str = "", font_bold: str = "") -> bytes:
    try:
        from fpdf import FPDF
        from fpdf.enums import XPos, YPos
    except ImportError as exc:  # pragma: no cover — зависимость в requirements.txt
        raise PdfUnavailable("PDF временно недоступен.") from exc
    fonts = find_fonts(font_regular, font_bold)
    if fonts is None:
        raise PdfUnavailable("PDF временно недоступен: на сервере нет шрифта с кириллицей.")

    footer_text = spec.footer

    class Doc(FPDF):
        def footer(self) -> None:  # noqa: D401 — переопределение fpdf
            self.set_y(-14)
            self.set_font("Main", size=7)
            self.set_text_color(110, 110, 110)
            self.multi_cell(0, 3.5, f"{footer_text}   Стр. {self.page_no()}/{{nb}}", align="L",
                            new_x=XPos.LMARGIN, new_y=YPos.NEXT)
            self.set_text_color(0, 0, 0)

    pdf = Doc(format="A4")
    pdf.set_margins(18, 16, 18)
    pdf.set_auto_page_break(True, margin=20)
    pdf.add_font("Main", "", fonts[0])
    pdf.add_font("Main", "B", fonts[1])
    pdf.alias_nb_pages()
    pdf.set_title(spec.title)
    pdf.set_author("НаСмену")
    pdf.set_creator("НаСмену")
    if spec.keywords:
        pdf.set_keywords(spec.keywords)
    if spec.created is not None:
        pdf.set_creation_date(spec.created)
    pdf.add_page()

    def line(text: str, size: float = 10, style: str = "", h: float = 5, align: str = "L") -> None:
        pdf.set_font("Main", style, size)
        pdf.multi_cell(0, h, text, align=align, new_x=XPos.LMARGIN, new_y=YPos.NEXT)

    line(spec.title, 14, "B", 7, "C")
    if spec.subtitle:
        line(spec.subtitle, 10, "", 5, "C")
    pdf.ln(4)

    for kind, value in spec.blocks:
        if kind == "h":
            pdf.ln(2)
            line(value, 11, "B", 6)
        elif kind == "p":
            line(value, 10, "", 5, "J")
            pdf.ln(1)
        elif kind == "small":
            pdf.set_text_color(90, 90, 90)
            line(value, 8, "", 4)
            pdf.set_text_color(0, 0, 0)
        elif kind == "total":
            pdf.ln(1)
            line(value, 11, "B", 6)
        elif kind == "kv":
            pdf.set_font("Main", "", 9)
            with pdf.table(col_widths=(55, 119), text_align=("LEFT", "LEFT"), first_row_as_headings=False,
                           line_height=4.6, padding=1.2, borders_layout="HORIZONTAL_LINES") as table:
                for label, text in value:
                    row = table.row()
                    row.cell(label)
                    row.cell(text or "—")
            pdf.ln(2)
        elif kind == "table":
            headers, rows, widths = value
            pdf.set_font("Main", "", 9)
            with pdf.table(col_widths=widths, line_height=4.6, padding=1.2, text_align="LEFT") as table:
                head = table.row()
                for title in headers:
                    head.cell(title)
                for cells in rows:
                    row = table.row()
                    for text in cells:
                        row.cell(str(text))
            pdf.ln(2)

    if spec.signatures:
        pdf.ln(3)
        if pdf.will_page_break(45):  # заголовок не отрывается от блоков подписей
            pdf.add_page()
        line("Подписи сторон", 11, "B", 6)
        for heading, lines in spec.signatures:
            if pdf.will_page_break(30):
                pdf.add_page()
            pdf.set_draw_color(60, 90, 200)
            top = pdf.get_y()
            pdf.set_x(pdf.l_margin + 3)
            pdf.set_font("Main", "B", 9)
            pdf.multi_cell(pdf.epw - 6, 4.6, heading, new_x=XPos.LMARGIN, new_y=YPos.NEXT)
            pdf.set_font("Main", "", 8.5)
            for text in lines:
                pdf.set_x(pdf.l_margin + 3)
                pdf.multi_cell(pdf.epw - 6, 4.2, text, new_x=XPos.LMARGIN, new_y=YPos.NEXT)
            bottom = pdf.get_y() + 1.5
            pdf.rect(pdf.l_margin, top - 1.5, pdf.epw, bottom - top + 1.5)
            pdf.set_y(bottom + 3)
            pdf.set_draw_color(0, 0, 0)
    return bytes(pdf.output())


# --- сумма прописью -------------------------------------------------------------------------------

_ONES = ("", "один", "два", "три", "четыре", "пять", "шесть", "семь", "восемь", "девять")
_ONES_F = ("", "одна", "две", "три", "четыре", "пять", "шесть", "семь", "восемь", "девять")
_TEENS = ("десять", "одиннадцать", "двенадцать", "тринадцать", "четырнадцать", "пятнадцать", "шестнадцать",
          "семнадцать", "восемнадцать", "девятнадцать")
_TENS = ("", "", "двадцать", "тридцать", "сорок", "пятьдесят", "шестьдесят", "семьдесят", "восемьдесят",
         "девяносто")
_HUNDREDS = ("", "сто", "двести", "триста", "четыреста", "пятьсот", "шестьсот", "семьсот", "восемьсот",
             "девятьсот")
_SCALES = ((("рубль", "рубля", "рублей"), False), (("тысяча", "тысячи", "тысяч"), True),
           (("миллион", "миллиона", "миллионов"), False), (("миллиард", "миллиарда", "миллиардов"), False))


def plural(n: int, forms: tuple[str, str, str]) -> str:
    n = abs(n) % 100
    if 11 <= n <= 19:
        return forms[2]
    n %= 10
    return forms[0] if n == 1 else forms[1] if 2 <= n <= 4 else forms[2]


def _triplet(n: int, feminine: bool) -> list[str]:
    words = [_HUNDREDS[n // 100]]
    rest = n % 100
    if 10 <= rest <= 19:
        words.append(_TEENS[rest - 10])
    else:
        words.append(_TENS[rest // 10])
        words.append((_ONES_F if feminine else _ONES)[rest % 10])
    return [w for w in words if w]


def rubles_in_words(amount: int) -> str:
    """2400 → «Две тысячи четыреста рублей 00 копеек»."""
    if amount == 0:
        return "Ноль рублей 00 копеек"
    parts: list[str] = []
    n = abs(amount)
    for index, (forms, feminine) in enumerate(_SCALES):
        chunk = n % 1000
        n //= 1000
        if index == 0:
            parts.insert(0, plural(chunk, forms))
            if chunk:
                parts[0:0] = _triplet(chunk, feminine)
        elif chunk:
            parts[0:0] = _triplet(chunk, feminine) + [plural(chunk, forms)]
        if n == 0:
            break
    text = " ".join(parts)
    return text[0].upper() + text[1:] + " 00 копеек"


def money(amount: int) -> str:
    return f"{amount:,}".replace(",", "\u00a0") + "\u00a0руб."  # знак ₽ есть не во всех шрифтах
