"""PDF rendering of the report object via ReportLab.

``render_report_pdf(report) -> bytes`` consumes the same dict produced by
``reports.services.build_report`` (so screen, JSON and PDF always agree) and
returns valid PDF bytes.

Design notes:
  * A local Cyrillic font is embedded: ``reports/fonts/DejaVuSans.ttf`` (copied
    from ``C:\\Windows\\Fonts\\DejaVuSans.ttf`` at build time). If the bundled
    copy is missing, the Windows font path is used as a fallback; if neither
    exists a clear ``RuntimeError`` is raised. No internet fonts are used.
  * Long source links and long unbreakable tokens wrap (CJK character wrap
    for URLs + ``splitLongWords`` everywhere), so a long URL never overflows.
  * Header rows of the summary and sources tables repeat on every page
    (``repeatRows=1``); matches are rendered as blocks whose paragraphs split
    naturally across pages, so arbitrarily long quotes never break the layout.
  * The full highlighted work text is shown on the web screen; the PDF
    contains the report header, percentages, search area, sources with
    title/link/share and every included match with both quotes, kind label,
    source, spans and similarity (the key fields compared against the screen).
  * All user-controlled text is XML-escaped before being passed to
    ``Paragraph``; newlines become ``<br/>``.
"""
from __future__ import annotations

import io
import logging
import threading
from pathlib import Path

from reportlab.lib import colors
from reportlab.lib.enums import TA_LEFT
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle
from reportlab.lib.units import mm
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle
from xml.sax.saxutils import escape as xml_escape

from reports.services import SEARCH_AREA

logger = logging.getLogger(__name__)

FONT_DIR = Path(__file__).resolve().parent / "fonts"
FONT_REGULAR_NAME = "ReportDejaVu"
FONT_BOLD_NAME = "ReportDejaVu-Bold"

_FONT_CANDIDATES = (
    FONT_DIR / "DejaVuSans.ttf",
    Path(r"C:\Windows\Fonts\DejaVuSans.ttf"),
)
_BOLD_FONT_CANDIDATES = (
    FONT_DIR / "DejaVuSans-Bold.ttf",
    FONT_DIR / "DejaVuSans.ttf",
    Path(r"C:\Windows\Fonts\DejaVuSans-Bold.ttf"),
    Path(r"C:\Windows\Fonts\DejaVuSans.ttf"),
)

_fonts_lock = threading.Lock()
_fonts_ready = False
_font_paths = {}


# ---------------------------------------------------------------------------
# Fonts
# ---------------------------------------------------------------------------
def _first_existing(candidates):
    for candidate in candidates:
        try:
            if candidate and Path(candidate).is_file():
                return Path(candidate)
        except OSError:  # pragma: no cover - unreadable path
            continue
    return None


def ensure_fonts() -> dict:
    """Register the embedded DejaVu fonts once; return their file paths."""
    global _fonts_ready, _font_paths
    if _fonts_ready:
        return _font_paths
    with _fonts_lock:
        if _fonts_ready:
            return _font_paths
        regular = _first_existing(_FONT_CANDIDATES)
        if regular is None:
            raise RuntimeError(
                "Не найден кириллический шрифт DejaVuSans.ttf. Ожидается "
                f"{FONT_DIR / 'DejaVuSans.ttf'} (скопируйте из C:\\Windows\\Fonts) "
                "или C:\\Windows\\Fonts\\DejaVuSans.ttf."
            )
        bold = _first_existing(_BOLD_FONT_CANDIDATES) or regular
        pdfmetrics.registerFont(TTFont(FONT_REGULAR_NAME, str(regular)))
        pdfmetrics.registerFont(TTFont(FONT_BOLD_NAME, str(bold)))
        try:
            from reportlab.pdfbase.pdfmetrics import registerFontFamily

            registerFontFamily(
                FONT_REGULAR_NAME,
                normal=FONT_REGULAR_NAME,
                bold=FONT_BOLD_NAME,
                italic=FONT_REGULAR_NAME,
                boldItalic=FONT_BOLD_NAME,
            )
        except Exception:  # pragma: no cover - older reportlab
            logger.debug("registerFontFamily недоступен; <b> останется обычным шрифтом")
        _font_paths = {"regular": str(regular), "bold": str(bold)}
        _fonts_ready = True
        return _font_paths


# ---------------------------------------------------------------------------
# Text helpers
# ---------------------------------------------------------------------------
def _field(report, key, default=None):
    """Read a key from the report dict (or attribute for dataclass-like input)."""
    if isinstance(report, dict):
        return report.get(key, default)
    return getattr(report, key, default)


def _clean_text(value) -> str:
    if value is None:
        return ""
    text = str(value)
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    # Neutralise control characters ReportLab/XML cannot handle; keep \n, \t.
    text = "".join(
        ch for ch in text if ch in ("\n", "\t") or ord(ch) >= 32 or ch == ""
    )
    return text


def _paragraph_markup(value) -> str:
    """Escape arbitrary text for ReportLab Paragraph; preserve line breaks."""
    text = _clean_text(value).replace("\t", " ")
    escaped = xml_escape(text)
    # Collapse runs of 3+ newlines to a blank line; keep single/double breaks.
    while "\n\n\n" in escaped:
        escaped = escaped.replace("\n\n\n", "\n\n")
    escaped = escaped.replace("\n", "<br/>")
    return escaped


def _esc(value) -> str:
    """Single-line escaped text (for table cells / headings)."""
    return xml_escape(_clean_text(value).replace("\t", " ").replace("\n", " "))


def _p(value, style) -> Paragraph:
    return Paragraph(_paragraph_markup(value), style)


# ---------------------------------------------------------------------------
# Styles
# ---------------------------------------------------------------------------
_COLOR_NAVY = colors.HexColor("#1e3a5f")
_COLOR_MUTED = colors.HexColor("#6b7280")
_COLOR_TEXT = colors.HexColor("#111827")
_COLOR_EXACT = colors.HexColor("#166534")
_COLOR_PARAPHRASE = colors.HexColor("#9a3412")
_COLOR_BORDER = colors.HexColor("#d1d5db")
_COLOR_HEAD_BG = colors.HexColor("#e8eef5")
_COLOR_ROW_BG = colors.HexColor("#f8fafc")


def _build_styles() -> dict:
    ensure_fonts()
    base = ParagraphStyle(
        "ReportBody",
        fontName=FONT_REGULAR_NAME,
        fontSize=10,
        leading=14,
        textColor=_COLOR_TEXT,
        alignment=TA_LEFT,
        splitLongWords=1,
    )
    styles = {
        "title": ParagraphStyle(
            "ReportTitle",
            parent=base,
            fontName=FONT_BOLD_NAME,
            fontSize=18,
            leading=23,
            textColor=_COLOR_NAVY,
            spaceAfter=2,
        ),
        "subtitle": ParagraphStyle(
            "ReportSubtitle",
            parent=base,
            fontSize=10.5,
            leading=14,
            textColor=_COLOR_MUTED,
            spaceAfter=8,
        ),
        "work_title": ParagraphStyle(
            "ReportWorkTitle",
            parent=base,
            fontName=FONT_BOLD_NAME,
            fontSize=13,
            leading=17,
            textColor=_COLOR_TEXT,
            spaceAfter=8,
        ),
        "h2": ParagraphStyle(
            "ReportH2",
            parent=base,
            fontName=FONT_BOLD_NAME,
            fontSize=12.5,
            leading=16,
            textColor=_COLOR_NAVY,
            spaceBefore=12,
            spaceAfter=5,
        ),
        "h3": ParagraphStyle(
            "ReportH3",
            parent=base,
            fontName=FONT_BOLD_NAME,
            fontSize=10.5,
            leading=14,
            textColor=_COLOR_TEXT,
            spaceBefore=8,
            spaceAfter=3,
        ),
        "body": base,
        "muted": ParagraphStyle(
            "ReportMuted",
            parent=base,
            fontSize=9,
            leading=12,
            textColor=_COLOR_MUTED,
        ),
        "label": ParagraphStyle(
            "ReportLabel",
            parent=base,
            fontName=FONT_BOLD_NAME,
            fontSize=9.5,
            leading=13,
            textColor=_COLOR_MUTED,
        ),
        "value": ParagraphStyle(
            "ReportValue",
            parent=base,
            fontSize=10,
            leading=14,
            textColor=_COLOR_TEXT,
        ),
        "cell": ParagraphStyle(
            "ReportCell",
            parent=base,
            fontSize=9.5,
            leading=13,
            textColor=_COLOR_TEXT,
        ),
        "cell_bold": ParagraphStyle(
            "ReportCellBold",
            parent=base,
            fontName=FONT_BOLD_NAME,
            fontSize=9.5,
            leading=13,
            textColor=_COLOR_TEXT,
        ),
        "cell_center": ParagraphStyle(
            "ReportCellCenter",
            parent=base,
            fontSize=9.5,
            leading=13,
            textColor=_COLOR_TEXT,
            alignment=1,  # centre
        ),
        "cell_right": ParagraphStyle(
            "ReportCellRight",
            parent=base,
            fontName=FONT_BOLD_NAME,
            fontSize=9.5,
            leading=13,
            textColor=_COLOR_TEXT,
            alignment=2,  # right
        ),
        "head": ParagraphStyle(
            "ReportHead",
            parent=base,
            fontName=FONT_BOLD_NAME,
            fontSize=9.5,
            leading=12,
            textColor=_COLOR_NAVY,
        ),
        "head_center": ParagraphStyle(
            "ReportHeadCenter",
            parent=base,
            fontName=FONT_BOLD_NAME,
            fontSize=9.5,
            leading=12,
            textColor=_COLOR_NAVY,
            alignment=1,
        ),
        "head_right": ParagraphStyle(
            "ReportHeadRight",
            parent=base,
            fontName=FONT_BOLD_NAME,
            fontSize=9.5,
            leading=12,
            textColor=_COLOR_NAVY,
            alignment=2,
        ),
        "url": ParagraphStyle(
            "ReportUrl",
            parent=base,
            fontSize=8.5,
            leading=11,
            textColor=colors.HexColor("#1d4ed8"),
            wordWrap="CJK",
            splitLongWords=1,
        ),
        "big": ParagraphStyle(
            "ReportBig",
            parent=base,
            fontName=FONT_BOLD_NAME,
            fontSize=24,
            leading=28,
            alignment=1,
            textColor=_COLOR_NAVY,
        ),
        "big_orange": ParagraphStyle(
            "ReportBigOrange",
            parent=base,
            fontName=FONT_BOLD_NAME,
            fontSize=24,
            leading=28,
            alignment=1,
            textColor=colors.HexColor("#b45309"),
        ),
        "small_center": ParagraphStyle(
            "ReportSmallCenter",
            parent=base,
            fontSize=9,
            leading=12,
            alignment=1,
            textColor=_COLOR_MUTED,
        ),
        "quote": ParagraphStyle(
            "ReportQuote",
            parent=base,
            fontSize=9.5,
            leading=13.5,
            textColor=_COLOR_TEXT,
            leftIndent=10,
            borderPadding=4,
            backColor=_COLOR_ROW_BG,
            spaceAfter=4,
        ),
        "exact": ParagraphStyle(
            "ReportExact",
            parent=base,
            fontName=FONT_BOLD_NAME,
            fontSize=9.5,
            leading=13,
            textColor=_COLOR_EXACT,
        ),
        "paraphrase": ParagraphStyle(
            "ReportParaphrase",
            parent=base,
            fontName=FONT_BOLD_NAME,
            fontSize=9.5,
            leading=13,
            textColor=_COLOR_PARAPHRASE,
        ),
    }
    return styles


# ---------------------------------------------------------------------------
# Story building blocks
# ---------------------------------------------------------------------------
def _summary_table(report, styles):
    """Prominent uniqueness / borrowed / search-area table (header repeats)."""
    uniqueness_display = _esc(_field(report, "uniqueness_display", ""))
    borrowed_display = _esc(_field(report, "borrowed_display", ""))
    header = [
        Paragraph("Уникальность", styles["head_center"]),
        Paragraph("Заимствования", styles["head_center"]),
        Paragraph("Область поиска", styles["head_center"]),
    ]
    values = [
        Paragraph(uniqueness_display, styles["big"]),
        Paragraph(borrowed_display, styles["big_orange"]),
        Paragraph(_esc(_field(report, "search_area", SEARCH_AREA)), styles["value"]),
    ]
    table = Table(
        [header, values],
        colWidths=[165, 160, 165],
        repeatRows=1,
        hAlign="LEFT",
    )
    table.setStyle(
        TableStyle(
            [
                ("BACKGROUND", (0, 0), (-1, 0), _COLOR_HEAD_BG),
                ("BACKGROUND", (0, 1), (-1, -1), _COLOR_ROW_BG),
                ("BOX", (0, 0), (-1, -1), 0.6, _COLOR_BORDER),
                ("INNERGRID", (0, 0), (-1, -1), 0.4, _COLOR_BORDER),
                ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
                ("TOPPADDING", (0, 0), (-1, -1), 5),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 6),
                ("LEFTPADDING", (0, 0), (-1, -1), 6),
                ("RIGHTPADDING", (0, 0), (-1, -1), 6),
            ]
        )
    )
    return table


def _info_table(report, styles):
    rows = [
        ("Студент", _field(report, "student_name", "")),
        ("Группа", _field(report, "group_code", "") or "—"),
        ("Работа", _field(report, "title", "")),
        (
            "Тип работы / дисциплина",
            " · ".join(
                part
                for part in (
                    str(_field(report, "kind_display", "") or ""),
                    str(_field(report, "discipline", "") or ""),
                )
                if part.strip()
            )
            or "—",
        ),
        ("Файл", _field(report, "file_name", "") or "—"),
        ("Дата проверки", _field(report, "checked_at", "") or "—"),
        ("Область поиска", _field(report, "search_area", SEARCH_AREA)),
    ]
    data = []
    for label, value in rows:
        data.append(
            [
                Paragraph(_esc(label), styles["label"]),
                Paragraph(_esc(value if value not in (None, "") else "—"), styles["value"]),
            ]
        )
    table = Table(data, colWidths=[120, 370], hAlign="LEFT")
    table.setStyle(
        TableStyle(
            [
                ("VALIGN", (0, 0), (-1, -1), "TOP"),
                ("LINEBELOW", (0, 0), (-1, -1), 0.3, colors.HexColor("#e5e7eb")),
                ("TOPPADDING", (0, 0), (-1, -1), 3.5),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 3.5),
                ("LEFTPADDING", (0, 0), (-1, -1), 2),
                ("RIGHTPADDING", (0, 0), (-1, -1), 4),
            ]
        )
    )
    return table


def _sources_table(report, styles):
    sources = _field(report, "sources", []) or []
    header = [
        Paragraph("№", styles["head_center"]),
        Paragraph("Источник", styles["head"]),
        Paragraph("Ссылка", styles["head"]),
        Paragraph("Доля", styles["head_right"]),
    ]
    rows = [header]
    for index, source in enumerate(sources, start=1):
        code = source.get("code", "")
        title = source.get("title", "") or code
        title_markup = _paragraph_markup(title)
        if code and code not in (title or ""):
            title_markup += f'<br/><font size="8" color="#6b7280">{_esc(code)}</font>'
        url = (source.get("url") or "").strip()
        url_markup = _paragraph_markup(url) if url else "—"
        rows.append(
            [
                Paragraph(str(index), styles["cell_center"]),
                Paragraph(title_markup, styles["cell_bold"]),
                Paragraph(url_markup, styles["url"] if url else styles["cell"]),
                Paragraph(_esc(source.get("share_display", "")), styles["cell_right"]),
            ]
        )
    table = Table(rows, colWidths=[26, 175, 215, 74], repeatRows=1, hAlign="LEFT", splitInRow=1)
    table.setStyle(
        TableStyle(
            [
                ("BACKGROUND", (0, 0), (-1, 0), _COLOR_HEAD_BG),
                ("BOX", (0, 0), (-1, -1), 0.6, _COLOR_BORDER),
                ("INNERGRID", (0, 0), (-1, -1), 0.35, _COLOR_BORDER),
                ("VALIGN", (0, 0), (-1, -1), "TOP"),
                ("TOPPADDING", (0, 0), (-1, -1), 4),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
                ("LEFTPADDING", (0, 0), (-1, -1), 5),
                ("RIGHTPADDING", (0, 0), (-1, -1), 5),
            ]
        )
    )
    return table


def _totals_paragraph(report, styles):
    sources = _field(report, "sources", []) or []
    share_total = sum(int(source.get("share_bp", 0) or 0) for source in sources)
    uniqueness_bp = int(_field(report, "uniqueness_bp", 10000) or 0)
    borrowed_bp = int(_field(report, "borrowed_bp", 0) or 0)
    total = share_total + uniqueness_bp
    from works.models import format_basis_points

    text = (
        f"Сумма долей источников: {format_basis_points(share_total)} · "
        f"заимствовано: {format_basis_points(borrowed_bp)} · "
        f"уникальность: {format_basis_points(uniqueness_bp)} · "
        f"итого: {format_basis_points(total)}"
    )
    return Paragraph(_esc(text), styles["muted"])


def _matches_story(report, styles, story):
    matches = _field(report, "included_matches", None)
    if matches is None:
        all_matches = _field(report, "matches", []) or []
        matches = [match for match in all_matches if match.get("included", True)]
    if not matches:
        story.append(Paragraph("Совпадений не найдено", styles["h3"]))
        story.append(
            Paragraph(
                "Совпадений не найдено. Работа уникальна относительно локальной "
                "базы источников.",
                styles["body"],
            )
        )
        return

    story.append(
        Paragraph(
            f"Найденные совпадения ({len(matches)})",
            styles["h2"],
        )
    )
    story.append(
        Paragraph(
            "Для каждого совпадения приведены цитата из работы и соответствующий "
            "оригинальный отрывок источника. Прямые совпадения и предполагаемые "
            "перефразирования различаются подписью.",
            styles["muted"],
        )
    )
    story.append(Spacer(1, 4))
    for index, match in enumerate(matches, start=1):
        number = match.get("citation_number") or index
        kind = match.get("kind", "")
        kind_display = match.get("kind_display", "") or (
            "Прямое совпадение" if kind == "exact" else "Предполагаемое перефразирование"
        )
        story.append(
            Paragraph(
                f"Совпадение №{number} — "
                f'<font color="{"#166534" if kind == "exact" else "#9a3412"}">{_esc(kind_display)}</font>',
                styles["h3"],
            )
        )
        source_code = match.get("source_code", "") or ""
        source_title = match.get("source_title", "") or source_code
        work_span = match.get("work_span") or [0, 0]
        source_span = match.get("source_span") or [0, 0]
        meta_bits = [
            f"Источник: {_esc(source_code)} — {_esc(source_title)}",
            f"Слова работы: {work_span[0]}–{work_span[1]} (токены, полуинтервал [{work_span[0]}, {work_span[1]}))",
            f"Слова источника: {source_span[0]}–{source_span[1]} (полуинтервал [{source_span[0]}, {source_span[1]}))",
        ]
        similarity_percent = match.get("similarity_percent")
        if similarity_percent is not None:
            meta_bits.append(f"Сходство: {similarity_percent}%")
        share_bp = match.get("source_share_bp")
        if share_bp:
            from works.models import format_basis_points

            meta_bits.append(f"Доля источника: {format_basis_points(int(share_bp))}")
        story.append(Paragraph(_esc(" · ".join(meta_bits)), styles["muted"]))
        story.append(Spacer(1, 2))
        story.append(Paragraph("Цитата из работы:", styles["label"]))
        work_quote = match.get("work_quote", "") or ""
        if work_quote.strip():
            story.append(Paragraph(_paragraph_markup(work_quote), styles["quote"]))
        else:
            story.append(Paragraph("—", styles["muted"]))
        story.append(Paragraph("Цитата из источника:", styles["label"]))
        source_quote = match.get("source_quote", "") or ""
        if source_quote.strip():
            story.append(Paragraph(_paragraph_markup(source_quote), styles["quote"]))
        else:
            story.append(Paragraph("—", styles["muted"]))
        story.append(Spacer(1, 4))


def _footer(canvas, doc):
    """Page footer: report title / work id and page number."""
    ensure_fonts()
    canvas.saveState()
    width, _height = A4
    margin = 14 * mm
    y = 11 * mm
    canvas.setStrokeColor(_COLOR_BORDER)
    canvas.setLineWidth(0.4)
    canvas.line(margin, y + 8, width - margin, y + 8)
    canvas.setFont(FONT_REGULAR_NAME, 7.5)
    canvas.setFillColor(_COLOR_MUTED)
    canvas.drawString(margin, y, "Отчёт о проверке уникальности · Локальная база источников")
    canvas.drawRightString(width - margin, y, f"Стр. {doc.page}")
    canvas.restoreState()


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------
def render_report_pdf(report) -> bytes:
    """Render the shared report dict to PDF bytes (ReportLab, embedded font)."""
    if not isinstance(report, dict):
        report = dict(report) if hasattr(report, "items") else report
    ensure_fonts()
    styles = _build_styles()

    buffer = io.BytesIO()
    work_id = str(_field(report, "work_id", "") or "")
    title = _field(report, "title", "") or "Работа"
    doc = SimpleDocTemplate(
        buffer,
        pagesize=A4,
        leftMargin=14 * mm,
        rightMargin=14 * mm,
        topMargin=14 * mm,
        bottomMargin=18 * mm,
        title=f"Отчёт о проверке уникальности — {_clean_text(title)}",
        author="Проверка уникальности (прототип)",
        subject=SEARCH_AREA,
        creator="reports.pdf.render_report_pdf",
    )

    story = []
    story.append(Paragraph("Отчёт о проверке уникальности", styles["title"]))
    story.append(
        Paragraph(
            "Область поиска: "
            + _esc(_field(report, "search_area", SEARCH_AREA))
            + " · сумма долей источников и уникальности — 100%",
            styles["subtitle"],
        )
    )
    story.append(Paragraph(_paragraph_markup(title), styles["work_title"]))
    story.append(_summary_table(report, styles))
    story.append(Spacer(1, 8))
    story.append(_info_table(report, styles))

    # --- Sources ---------------------------------------------------------
    sources = _field(report, "sources", []) or []
    story.append(Paragraph("Источники", styles["h2"]))
    if sources:
        story.append(
            Paragraph(
                "Источники, с которыми совпали фрагменты работы, и их доля в "
                "заимствованном объёме. Сумма долей источников и уникальности "
                "составляет 100%.",
                styles["muted"],
            )
        )
        story.append(Spacer(1, 3))
        story.append(_sources_table(report, styles))
        story.append(Spacer(1, 3))
        story.append(_totals_paragraph(report, styles))
    else:
        story.append(
            Paragraph(
                "Совпадений не найдено: ни один источник локальной базы не дал "
                "совпадений с работой.",
                styles["body"],
            )
        )

    # --- Matches ---------------------------------------------------------
    _matches_story(report, styles, story)

    # --- Footer metadata -------------------------------------------------
    story.append(Spacer(1, 8))
    algorithm_version = _field(report, "algorithm_version", "") or "—"
    snapshot = _field(report, "source_snapshot", []) or []
    snapshot_bits = []
    for item in snapshot:
        if isinstance(item, dict):
            code = item.get("code", "")
            version = item.get("version", "")
            snapshot_bits.append(f"{code} v{version}")
        else:
            snapshot_bits.append(str(item))
    snapshot_text = ", ".join(snapshot_bits) if snapshot_bits else "нет данных"
    meta = (
        f"Версия алгоритма: {algorithm_version} · Снимок источников: {snapshot_text} · "
        f"Идентификатор работы: {work_id or '—'}"
    )
    story.append(Paragraph(_esc(meta), styles["muted"]))

    doc.build(story, onFirstPage=_footer, onLaterPages=_footer)
    return buffer.getvalue()


__all__ = ["render_report_pdf", "ensure_fonts"]
