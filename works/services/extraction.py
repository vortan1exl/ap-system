"""Validation and text extraction for uploaded work files.

This module is deliberately free of Django imports so it can be reused
standalone (e.g. from matching/QA scripts)::

    from works.services.extraction import extract_docx, extract_pdf
    result = extract_docx("docs/demo/input/ref_05.docx")
    result.text          # full original text, paragraphs joined by "\n\n"
    result.paragraphs    # [Paragraph(raw, start, end, ordinal), ...]
    result.page_count    # None for DOCX, real page count for PDF
    result.char_count    # len(result.text)

Both extractors return an :class:`ExtractionResult` and raise
:class:`ExtractError` (with ``.code``, ``.message``, ``.http_status``) for
invalid/corrupt/empty documents.  File-name/extension and byte-size checks are
exposed as reusable helpers as well.

Text model (shared with matching):
- ``text`` is the concatenation of paragraph ``raw`` strings with ``"\\n\\n"``
  between them; offsets are character positions in ``text``;
- each paragraph ``raw`` is stripped of leading/trailing whitespace;
- for PDF, soft line breaks *inside* a text block are preserved as ``"\\n"``
  so that ``matching.tokens.normalize_text`` can join hyphenated line breaks
  ("уникаль-\\nности" -> "уникальности"); the exact same text is used for the
  token stream and for report highlighting;
- for DOCX, body paragraphs and tables are emitted in document order (with
  nested tables and ``w:sdt`` content controls unwrapped); ``footnotes.xml``
  paragraphs are appended after the body when present;
- no page count is invented for DOCX (``page_count=None``, never estimated).
"""
from __future__ import annotations

import io
import os
import re
import zipfile
from dataclasses import dataclass, field
from pathlib import Path

# --- Limits and contract messages -----------------------------------------

MAX_FILE_SIZE = 10_485_760  # 10 MiB, inclusive

# Uncompressed OOXML safety limits (zip-bomb protection; generic, not file
# specific).  The prototype accepts <= 10 MiB files, so these are generous.
MAX_ZIP_ENTRIES = 5000
MAX_UNCOMPRESSED_SIZE = 100 * 1024 * 1024  # 100 MiB

MSG_NO_FILE = "Выберите файл"
MSG_INVALID_FORMAT = "Допустимые форматы: DOCX, PDF"
MSG_TOO_LARGE = "Размер файла превышает 10 МБ"
MSG_CORRUPT_PDF = "Файл повреждён или не является документом PDF"
MSG_CORRUPT_DOCX = "Файл повреждён или не является документом DOCX"
MSG_UNREADABLE = "Не удалось прочитать файл"
MSG_NO_TEXT = "Файл не содержит текста"
MSG_PDF_NO_TEXT = "В файле не найден текст. Загрузите файл с текстовым слоем"

ALLOWED_EXTENSIONS = {".docx": "docx", ".pdf": "pdf"}


class ExtractError(Exception):
    """A rejected upload/document with a stable machine code and RU message.

    Attributes:
        code: stable error code for JSON errors / ``Work.error_code``.
        message: user-facing Russian message (also ``str(exc)``).
        http_status: HTTP status to answer with (400/413/415/422 by default).
    """

    def __init__(self, code: str, message: str, http_status: int = 422):
        super().__init__(message)
        self.code = code
        self.message = message
        self.http_status = http_status

    def __str__(self) -> str:  # pragma: no cover - trivial
        return self.message


@dataclass
class Paragraph:
    """One paragraph of the extracted document.

    ``raw`` is the original paragraph text (only edge whitespace stripped);
    ``start``/``end`` are half-open character offsets in
    :attr:`ExtractionResult.text`, so ``result.text[start:end] == raw``.
    """

    raw: str
    start: int
    end: int
    ordinal: int = 0


@dataclass
class ExtractionResult:
    """Result of extracting one document."""

    text: str = ""
    paragraphs: list[Paragraph] = field(default_factory=list)
    page_count: int | None = None
    page_count_estimated: bool = False
    char_count: int = 0
    file_format: str = ""

    def paragraph_texts(self) -> list[str]:
        return [p.raw for p in self.paragraphs]


# --- Shared helpers --------------------------------------------------------

_SEPARATOR = "\n\n"
_ALNUM_RE = re.compile(r"[^\W_]", re.UNICODE)


def _has_textual_content(text: str) -> bool:
    """True when the text contains at least one letter/digit.

    Whitespace-only (or punctuation-only) documents carry no analysable text.
    """
    return bool(_ALNUM_RE.search(text or ""))


def _build_result(
    raw_paragraphs: list[str],
    *,
    file_format: str,
    page_count: int | None = None,
    page_count_estimated: bool = False,
) -> ExtractionResult:
    """Build the canonical ``ExtractionResult`` from cleaned paragraph texts."""
    paragraphs: list[Paragraph] = []
    cursor = 0
    for raw in raw_paragraphs:
        if not raw:
            continue
        if paragraphs:
            cursor += len(_SEPARATOR)
        start = cursor
        end = start + len(raw)
        paragraphs.append(
            Paragraph(raw=raw, start=start, end=end, ordinal=len(paragraphs))
        )
        cursor = end
    text = _SEPARATOR.join(p.raw for p in paragraphs)
    return ExtractionResult(
        text=text,
        paragraphs=paragraphs,
        page_count=page_count,
        page_count_estimated=bool(page_count_estimated),
        char_count=len(text),
        file_format=file_format,
    )


# --- Extension / size validation ------------------------------------------

def validate_extension(file_name: str) -> str:
    """Return ``"docx"``/``"pdf"`` for an allowed extension, else raise 415."""
    name = (file_name or "").strip()
    ext = os.path.splitext(name)[1].lower()
    fmt = ALLOWED_EXTENSIONS.get(ext)
    if fmt is None:
        raise ExtractError("INVALID_FORMAT", MSG_INVALID_FORMAT, 415)
    return fmt


def validate_size(size: int) -> None:
    """Raise 413 when the actual byte count exceeds the inclusive limit."""
    try:
        value = int(size)
    except (TypeError, ValueError):
        value = MAX_FILE_SIZE + 1
    if value > MAX_FILE_SIZE:
        raise ExtractError("FILE_TOO_LARGE", MSG_TOO_LARGE, 413)


# --- DOCX (OOXML) ----------------------------------------------------------

_W_NS = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"


def _w(tag: str) -> str:
    return f"{{{_W_NS}}}{tag}"


_W_BODY = _w("body")
_W_P = _w("p")
_W_TBL = _w("tbl")
_W_TR = _w("tr")
_W_TC = _w("tc")
_W_SDT = _w("sdt")
_W_SDT_CONTENT = _w("sdtContent")
_W_CUSTOM_XML = _w("customXml")
_W_T = _w("t")
_W_TAB = _w("tab")
_W_BR = _w("br")
_W_CR = _w("cr")
_W_NO_BREAK_HYPHEN = _w("noBreakHyphen")
_W_SOFT_HYPHEN = _w("softHyphen")
_W_PPR = _w("pPr")
_W_RPR = _w("rPr")
_W_DEL = _w("del")
_W_MOVE_FROM = _w("moveFrom")
_W_INSTR_TEXT = _w("instrText")
_W_DEL_TEXT = _w("delText")
_W_DRAWING = _w("drawing")
_W_PICT = _w("pict")
_W_OBJECT = _w("object")
_W_TXBX_CONTENT = _w("txbxContent")
_W_FLD_CHAR = _w("fldChar")
_W_FOOTNOTE = _w("footnote")
_W_ATTR_TYPE = _w("type")
_W_ATTR_ID = _w("id")

# Elements whose subtree must not contribute body text.
_SKIP_SUBTREES = {
    _W_PPR,
    _W_RPR,
    _W_DEL,
    _W_MOVE_FROM,
    _W_INSTR_TEXT,
    _W_DEL_TEXT,
    _W_DRAWING,
    _W_PICT,
    _W_OBJECT,
    _W_TXBX_CONTENT,
    _W_FLD_CHAR,
}


def _parse_xml(data: bytes):
    """Parse XML defensively (no external entities/network, no huge tree)."""
    from lxml import etree

    parser = etree.XMLParser(
        resolve_entities=False,
        no_network=True,
        huge_tree=False,
        recover=False,
        remove_comments=False,
    )
    return etree.fromstring(data, parser=parser)


def _paragraph_text(p_element) -> str:
    """Extract visible text of a single ``w:p`` element in document order."""
    parts: list[str] = []

    def walk(element):
        for child in element:
            tag = child.tag
            if tag == _W_T:
                parts.append(child.text or "")
            elif tag == _W_TAB:
                parts.append("\t")
            elif tag in (_W_BR, _W_CR):
                parts.append("\n")
            elif tag == _W_NO_BREAK_HYPHEN:
                parts.append("-")
            elif tag == _W_SOFT_HYPHEN:
                # Soft hyphen is invisible; keep the original visible word.
                continue
            elif tag in _SKIP_SUBTREES:
                continue
            else:
                # Runs (w:r), hyperlinks, smart tags, simple fields, ins, etc.
                walk(child)

    walk(p_element)
    text = "".join(parts).replace("\r\n", "\n").replace("\r", "\n")
    return text.strip()


def _iter_blocks(container):
    """Yield direct block children (paragraphs/tables) in document order.

    Unwraps ``w:sdt`` content controls and ``w:customXml`` wrappers so that
    paragraphs inside them are not lost.
    """
    for child in container:
        tag = child.tag
        if tag in (_W_P, _W_TBL):
            yield child
        elif tag == _W_SDT:
            content = child.find(_W_SDT_CONTENT)
            if content is not None:
                yield from _iter_blocks(content)
        elif tag == _W_CUSTOM_XML:
            yield from _iter_blocks(child)


def _iter_table_rows(container):
    for child in container:
        if child.tag == _W_TR:
            yield child
        elif child.tag == _W_SDT:
            content = child.find(_W_SDT_CONTENT)
            if content is not None:
                yield from _iter_table_rows(content)
        elif child.tag == _W_CUSTOM_XML:
            yield from _iter_table_rows(child)


def _iter_table_cells(tr):
    for child in tr:
        if child.tag == _W_TC:
            yield child
        elif child.tag == _W_SDT:
            content = child.find(_W_SDT_CONTENT)
            if content is not None:
                yield from _iter_table_cells(content)
        elif child.tag == _W_CUSTOM_XML:
            yield from _iter_table_cells(child)


def _iter_table_paragraphs(tbl):
    for tr in _iter_table_rows(tbl):
        for tc in _iter_table_cells(tr):
            yield from _iter_container_paragraphs(tc)


def _iter_container_paragraphs(container):
    """Yield paragraph texts from a body/cell/footnote container in order."""
    for block in _iter_blocks(container):
        if block.tag == _W_P:
            text = _paragraph_text(block)
            if text:
                yield text
        elif block.tag == _W_TBL:
            yield from _iter_table_paragraphs(block)


def _read_docx_zip_parts(path: str):
    """Open and validate a DOCX package; return (zipfile, names, document XML).

    Raises :class:`ExtractError` with contract codes/messages.
    """
    try:
        raw_bytes = Path(path).read_bytes()
    except OSError:
        raise ExtractError("CORRUPT_DOCX", MSG_UNREADABLE, 422)

    if not raw_bytes:
        raise ExtractError("NO_TEXT", MSG_NO_TEXT, 422)

    # A DOCX is a ZIP archive.  Truncated archives start with PK and fail the
    # zip open/read (-> "Не удалось прочитать файл"); other bytes are simply
    # not a DOCX package (-> "Файл повреждён или не является документом DOCX").
    if not raw_bytes.startswith((b"PK\x03\x04", b"PK\x05\x06", b"PK\x07\x08")):
        raise ExtractError("CORRUPT_DOCX", MSG_CORRUPT_DOCX, 422)

    try:
        zf = zipfile.ZipFile(io.BytesIO(raw_bytes))
    except zipfile.BadZipFile:
        raise ExtractError("CORRUPT_DOCX", MSG_UNREADABLE, 422)
    except Exception:
        raise ExtractError("CORRUPT_DOCX", MSG_UNREADABLE, 422)

    try:
        infos = zf.infolist()
    except Exception:
        zf.close()
        raise ExtractError("CORRUPT_DOCX", MSG_UNREADABLE, 422)

    if len(infos) > MAX_ZIP_ENTRIES or sum(max(0, i.file_size) for i in infos) > MAX_UNCOMPRESSED_SIZE:
        zf.close()
        raise ExtractError("CORRUPT_DOCX", MSG_UNREADABLE, 422)

    names = {info.filename for info in infos}
    if "[Content_Types].xml" not in names or "word/document.xml" not in names:
        zf.close()
        raise ExtractError("CORRUPT_DOCX", MSG_CORRUPT_DOCX, 422)

    try:
        content_types = zf.read("[Content_Types].xml")
        document_xml = zf.read("word/document.xml")
    except Exception:
        # Bad CRC, truncated member data, encrypted entries, zlib errors...
        zf.close()
        raise ExtractError("CORRUPT_DOCX", MSG_UNREADABLE, 422)

    if b"word/document.xml" not in content_types and b"wordprocessingml" not in content_types:
        zf.close()
        raise ExtractError("CORRUPT_DOCX", MSG_CORRUPT_DOCX, 422)

    return zf, names, document_xml


def extract_docx(path: str) -> ExtractionResult:
    """Extract paragraphs and tables from a ``.docx`` file in document order.

    Also appends footnote paragraphs from ``word/footnotes.xml`` when that
    part exists.  Raises :class:`ExtractError` for unreadable/corrupt files
    (422) and documents without text (422 ``NO_TEXT``).
    """
    zf, names, document_xml = _read_docx_zip_parts(path)
    try:
        try:
            doc_root = _parse_xml(document_xml)
        except Exception:
            raise ExtractError("CORRUPT_DOCX", MSG_UNREADABLE, 422)

        body = doc_root.find(_W_BODY)
        if body is None:
            raise ExtractError("CORRUPT_DOCX", MSG_UNREADABLE, 422)

        raw_paragraphs: list[str] = list(_iter_container_paragraphs(body))

        # Footnotes are optional; append them after the body in footnote-id
        # order when the part is present.
        if "word/footnotes.xml" in names:
            footnote_paragraphs: list[str] = []
            try:
                footnotes_xml = zf.read("word/footnotes.xml")
                footnotes_root = _parse_xml(footnotes_xml)
            except Exception:
                footnotes_root = None
            if footnotes_root is not None:
                notes = []
                for note in footnotes_root.findall(_W_FOOTNOTE):
                    if note.get(_W_ATTR_TYPE):
                        # separator / continuationSeparator / continuationNotice
                        continue
                    note_id = note.get(_W_ATTR_ID)
                    try:
                        note_id_int = int(note_id) if note_id is not None else 0
                    except (TypeError, ValueError):
                        note_id_int = 0
                    if note_id_int <= 0:
                        continue
                    notes.append((note_id_int, note))
                notes.sort(key=lambda pair: pair[0])
                for _, note in notes:
                    footnote_paragraphs.extend(_iter_container_paragraphs(note))
            raw_paragraphs.extend(footnote_paragraphs)
    finally:
        try:
            zf.close()
        except Exception:  # pragma: no cover - defensive
            pass

    if not raw_paragraphs or not _has_textual_content("\n".join(raw_paragraphs)):
        raise ExtractError("NO_TEXT", MSG_NO_TEXT, 422)

    return _build_result(
        raw_paragraphs,
        file_format="docx",
        page_count=None,
        page_count_estimated=False,
    )


# --- PDF (PyMuPDF text layer) ----------------------------------------------

def _import_pymupdf():
    try:
        import pymupdf  # type: ignore
        return pymupdf
    except ImportError:
        try:
            import fitz  # type: ignore
            return fitz
        except ImportError:
            return None


def _clean_pdf_block_text(text: str) -> str:
    """Clean one PyMuPDF text block while preserving line breaks.

    Lines are stripped individually and empty lines dropped; the break between
    lines is kept as ``"\\n"`` so hyphenated line breaks (``"уникаль-\\nности"``)
    survive for ``normalize_text``.
    """
    if not text:
        return ""
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    lines = []
    for line in text.split("\n"):
        stripped = line.strip()
        if stripped:
            lines.append(stripped)
    return "\n".join(lines)


def extract_pdf(path: str) -> ExtractionResult:
    """Extract the text layer of a ``.pdf`` using PyMuPDF blocks in order.

    Returns a real page count from the document.  Raises :class:`ExtractError`:
    corrupt/not-a-PDF -> 422 ``CORRUPT_PDF``; no text layer -> 422
    ``PDF_NO_TEXT``; zero-byte file -> 422 ``NO_TEXT``.
    """
    try:
        raw_bytes = Path(path).read_bytes()
    except OSError:
        raise ExtractError("CORRUPT_PDF", MSG_CORRUPT_PDF, 422)

    if not raw_bytes:
        raise ExtractError("NO_TEXT", MSG_NO_TEXT, 422)

    if b"%PDF-" not in raw_bytes[:1024]:
        raise ExtractError("CORRUPT_PDF", MSG_CORRUPT_PDF, 422)

    pymupdf = _import_pymupdf()
    if pymupdf is None:  # pragma: no cover - dependency is part of the venv
        raise ExtractError("CORRUPT_PDF", MSG_UNREADABLE, 422)

    try:
        doc = pymupdf.open(stream=raw_bytes, filetype="pdf")
    except Exception:
        raise ExtractError("CORRUPT_PDF", MSG_CORRUPT_PDF, 422)

    try:
        if getattr(doc, "needs_pass", False):
            raise ExtractError("CORRUPT_PDF", MSG_CORRUPT_PDF, 422)
        try:
            page_count = int(doc.page_count)
        except Exception:
            raise ExtractError("CORRUPT_PDF", MSG_CORRUPT_PDF, 422)
        if page_count < 0:
            raise ExtractError("CORRUPT_PDF", MSG_CORRUPT_PDF, 422)

        raw_paragraphs: list[str] = []
        for page_index in range(page_count):
            try:
                page = doc.load_page(page_index)
                # Reading order: blocks sorted top-to-bottom, left-to-right.
                blocks = page.get_text("blocks", sort=True)
            except ExtractError:
                raise
            except Exception:
                raise ExtractError("CORRUPT_PDF", MSG_CORRUPT_PDF, 422)
            for block in blocks or []:
                # PyMuPDF block: (x0, y0, x1, y1, text, block_no, block_type).
                if len(block) > 6 and block[6] != 0:
                    continue  # image block, no text
                block_text = block[4] if len(block) > 4 else ""
                cleaned = _clean_pdf_block_text(block_text or "")
                if cleaned:
                    raw_paragraphs.append(cleaned)
    finally:
        try:
            doc.close()
        except Exception:  # pragma: no cover - defensive
            pass

    if not raw_paragraphs or not _has_textual_content("\n".join(raw_paragraphs)):
        raise ExtractError("PDF_NO_TEXT", MSG_PDF_NO_TEXT, 422)

    return _build_result(
        raw_paragraphs,
        file_format="pdf",
        page_count=page_count,
        page_count_estimated=False,
    )


# --- Unified dispatcher ----------------------------------------------------

def extract_document(path: str, file_format: str | None = None) -> ExtractionResult:
    """Extract ``.docx`` or ``.pdf`` by explicit format or path extension."""
    fmt = (file_format or "").strip().lower().lstrip(".")
    if not fmt:
        fmt = validate_extension(os.path.basename(str(path)))
    if fmt == "docx":
        return extract_docx(str(path))
    if fmt == "pdf":
        return extract_pdf(str(path))
    raise ExtractError("INVALID_FORMAT", MSG_INVALID_FORMAT, 415)


__all__ = [
    "MAX_FILE_SIZE",
    "MSG_NO_FILE",
    "MSG_INVALID_FORMAT",
    "MSG_TOO_LARGE",
    "MSG_CORRUPT_PDF",
    "MSG_CORRUPT_DOCX",
    "MSG_UNREADABLE",
    "MSG_NO_TEXT",
    "MSG_PDF_NO_TEXT",
    "ExtractError",
    "Paragraph",
    "ExtractionResult",
    "validate_extension",
    "validate_size",
    "extract_docx",
    "extract_pdf",
    "extract_document",
]
