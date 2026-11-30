"""Shared helpers for the QA end-to-end tests.

Nothing in here touches application code; it only builds fixtures (DOCX/PDF
bytes, demo copies) and drives the application through the Django test client
and the public JSON API.
"""
from __future__ import annotations

import io
import json
import re
from pathlib import Path

from django.test import Client
from django.core.files.uploadedfile import SimpleUploadedFile

ROOT = Path(__file__).resolve().parent.parent
TMP = ROOT / ".tmp"
DEMO_INPUT = ROOT / "docs" / "demo" / "input"
DEMO_SOURCES = ROOT / "docs" / "demo" / "sources"

DOCX_MIME = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
PDF_MIME = "application/pdf"

# Demo credentials from docs/MINI_CONTRACT.md.
CREDENTIALS = {
    "student_test01": "Test#2026",
    "student_test02": "Test#2026",
    "student_test03": "Test#2026",
    "teacher_test01": "Teach#2026",
    "teacher_test02": "Teach#2026",
}

DEMO_FILES = {
    "ref_05.docx": DEMO_INPUT / "ref_05.docx",
    "ref_05.pdf": DEMO_INPUT / "ref_05.pdf",
    "ref_17.docx": DEMO_INPUT / "ref_17.docx",
    "original_01.docx": DEMO_INPUT / "original_01.docx",
    "src_112.txt": DEMO_SOURCES / "src_112.txt",
}

SOURCE_TITLE = "Наблюдения за влажностью в теплице"
SOURCE_URL = "local://src_112"
SEARCH_AREA = "Локальная база источников"

# The first quote of ref_05.docx (7 tokens), replaced by 7 new words for the
# DEMO step 6 copy.  Token count: Сегодня(1) наша(2) группа(3) завершила(4)
# сборку(5) деревянного(6) стеллажа(7).
REPLACEMENT_FIRST_QUOTE = "Сегодня наша группа завершила сборку деревянного стеллажа"

# Fabricated quotes copied from src_112: sentence 1 (7 tokens) and sentence 2
# (8 tokens).  Used to build arbitrary test documents with a known expected
# borrowed proportion.
QUOTE_7 = "Датчики измеряют влажность почвы каждые десять минут."
QUOTE_8 = "Контроллер сохраняет результаты измерений во внутренней памяти устройства."
QUOTE_29 = (
    "Вечером оператор станции сравнивает показания приборов за прошедшие сутки и "
    "отмечает резкие изменения температуры в журнале наблюдений. После проверки он "
    "передаёт сводку дежурному инженеру для дальнейшего анализа состояния теплицы."
)


# --- HTTP clients ---------------------------------------------------------
def anon_client() -> Client:
    return Client()


def login_client(username: str, password: str | None = None) -> Client:
    """Return a test client logged in through the real ``/login/`` view."""
    client = Client()
    password = password if password is not None else CREDENTIALS[username]
    response = client.post(
        "/login/", {"username": username, "password": password}, follow=False
    )
    assert response.status_code == 302, (
        f"login {username} failed: status={response.status_code} "
        f"body={response.content[:400]!r}"
    )
    return client


# --- DOCX / PDF fixture builders -----------------------------------------
def make_docx_bytes(paragraphs) -> bytes:
    """Build a real .docx in memory: one Word paragraph per list item."""
    from docx import Document

    doc = Document()
    for paragraph in paragraphs:
        doc.add_paragraph(paragraph)
    buffer = io.BytesIO()
    doc.save(buffer)
    return buffer.getvalue()


def demo_ref_05_paragraphs() -> list[str]:
    from docx import Document

    doc = Document(str(DEMO_INPUT / "ref_05.docx"))
    return [p.text for p in doc.paragraphs]


def ref_05_copy_replaced_first_quote_bytes() -> bytes:
    """ref_05.docx with the first quote replaced by the 7-word phrase."""
    paragraphs = demo_ref_05_paragraphs()
    first_quote = "Датчики измеряют влажность почвы каждые десять минут."
    assert paragraphs[1] == first_quote, f"unexpected ref_05 paragraph 1: {paragraphs[1]!r}"
    paragraphs[1] = REPLACEMENT_FIRST_QUOTE
    return make_docx_bytes(paragraphs)


def make_text_only_pdf_bytes() -> bytes:
    """A valid PDF page with no text layer (image-free blank page)."""
    import pymupdf

    pdf = pymupdf.open()
    page = pdf.new_page(width=595, height=842)
    page.draw_rect(pymupdf.Rect(50, 50, 200, 100), color=(0, 0, 0))
    data = pdf.tobytes()
    pdf.close()
    return data


# --- API helpers ----------------------------------------------------------
def guess_mime(filename: str) -> str:
    lower = filename.lower()
    if lower.endswith(".docx"):
        return DOCX_MIME
    if lower.endswith(".pdf"):
        return PDF_MIME
    if lower.endswith(".txt"):
        return "text/plain"
    return "application/octet-stream"


def read_content(filename_or_bytes) -> bytes:
    if isinstance(filename_or_bytes, (bytes, bytearray)):
        return bytes(filename_or_bytes)
    if isinstance(filename_or_bytes, Path):
        return filename_or_bytes.read_bytes()
    # A demo file name such as "ref_05.docx": read from docs/demo/input.
    path = DEMO_FILES.get(filename_or_bytes) or DEMO_INPUT / filename_or_bytes
    return Path(path).read_bytes()


def upload_api(
    client: Client,
    filename: str,
    content=None,
    *,
    kind: str = "referat",
    discipline: str = "ОКПО",
    title: str | None = None,
    content_type: str | None = None,
    omit_file: bool = False,
):
    """POST multipart to ``/api/v1/works`` and return the Django response."""
    if content is None and not omit_file:
        content = read_content(filename)
    data: dict = {"kind": kind, "discipline": discipline}
    if title is not None:
        data["title"] = title
    if not omit_file:
        data["file"] = SimpleUploadedFile(
            filename, content, content_type=content_type or guess_mime(filename)
        )
    return client.post("/api/v1/works", data)


def upload_ok(client: Client, filename: str, content=None, **kwargs):
    """POST a work expected to be accepted (201); returns ``(work_json, response)``."""
    response = upload_api(client, filename, content, **kwargs)
    data = response_json(response)
    assert response.status_code == 201, (
        f"upload {filename} expected 201, got {response.status_code}: {data!r}"
    )
    assert isinstance(data, dict) and data.get("id"), f"unexpected upload payload: {data!r}"
    return data, response


def upload_web(
    client: Client,
    filename: str,
    content=None,
    *,
    kind: str = "referat",
    discipline: str = "ОКПО",
    title: str | None = None,
    omit_file: bool = False,
):
    """POST multipart to the browser upload page ``/works/new/``."""
    if content is None and not omit_file:
        content = read_content(filename)
    data: dict = {"kind": kind, "discipline": discipline}
    if title is not None:
        data["title"] = title
    if not omit_file:
        data["file"] = SimpleUploadedFile(
            filename, content, content_type=guess_mime(filename)
        )
    return client.post("/works/new/", data)


def response_json(response):
    """Return parsed JSON or None (never raises on HTML/PDF responses)."""
    try:
        return response.json()
    except Exception:
        try:
            return json.loads(response.content.decode("utf-8"))
        except Exception:
            return None


def items_of(payload, keys=("results", "items", "works", "records", "data")):
    """Normalise a list API payload (bare list or paginated object)."""
    if isinstance(payload, list):
        return payload
    if isinstance(payload, dict):
        for key in keys:
            value = payload.get(key)
            if isinstance(value, list):
                return value
        nested = payload.get("data")
        if isinstance(nested, dict):
            return items_of(nested, keys)
    raise AssertionError(f"cannot find a list in API payload: {payload!r}")


def report_of(payload):
    """Return the report dict from a report API payload."""
    if isinstance(payload, dict):
        report = payload.get("report")
        if isinstance(report, dict):
            return report
        nested = payload.get("data")
        if isinstance(nested, dict):
            return report_of(nested)
    assert isinstance(payload, dict), f"report payload is not a dict: {payload!r}"
    return payload


def work_of(payload):
    """Return the work dict from a work-detail API payload."""
    if isinstance(payload, dict):
        for key in ("work", "data"):
            value = payload.get(key)
            if isinstance(value, dict):
                return work_of(value)
    assert isinstance(payload, dict), f"work payload is not a dict: {payload!r}"
    return payload


def decision_of(payload):
    if isinstance(payload, dict):
        value = payload.get("decision")
        if isinstance(value, dict):
            return value
        if isinstance(value, str):
            # Maybe {"decision": "admitted", ...} flat shape.
            return payload
        nested = payload.get("data")
        if isinstance(nested, dict):
            return decision_of(nested)
    return None


def delivery_of(payload):
    if isinstance(payload, dict):
        value = payload.get("delivery")
        if isinstance(value, dict):
            return value
        nested = payload.get("data")
        if isinstance(nested, dict):
            return delivery_of(nested)
    return None


def work_id_of(work_json) -> str:
    return str(work_json["id"])


def post_decision_api(client: Client, work_id: str, decision: str, comment: str = ""):
    """POST JSON to ``/api/v1/works/<id>/decision`` (CSRF disabled in tests)."""
    return client.post(
        f"/api/v1/works/{work_id}/decision",
        data=json.dumps({"decision": decision, "comment": comment}, ensure_ascii=False),
        content_type="application/json",
    )


def post_decision_web(client: Client, work_id: str, decision: str, comment: str = ""):
    """POST the browser decision form to ``/works/<id>/decision/``."""
    return client.post(
        f"/works/{work_id}/decision/",
        {"decision": decision, "comment": comment},
    )


def decision_fields(payload) -> dict:
    """Extract {decision, comment, revision, ...} from a decision API payload."""
    value = decision_of(payload)
    if isinstance(value, dict):
        # Nested serialized decision or flat payload carrying decision string.
        if isinstance(value.get("decision"), str):
            return value
        if value is payload:
            return payload
    if isinstance(payload, dict) and isinstance(payload.get("decision"), str):
        return payload
    return {}


# --- Text helpers ---------------------------------------------------------
def squash(text: str) -> str:
    """Collapse all whitespace so HTML/PDF line wrapping does not matter."""
    return re.sub(r"\s+", " ", text or "").strip()


def page_html(response) -> str:
    return response.content.decode("utf-8", errors="replace")


def percent_pattern(percent) -> re.Pattern:
    """Match '78 %', '78%', '78,0%' etc. in rendered HTML/PDF text."""
    if isinstance(percent, float) and not percent.is_integer():
        text = f"{percent:.2f}".rstrip("0").rstrip(".")
    else:
        text = str(int(percent))
    return re.compile(re.escape(text) + r"\s*%")


def pdf_text(pdf_bytes: bytes) -> str:
    import pymupdf

    doc = pymupdf.open(stream=pdf_bytes, filetype="pdf")
    try:
        return "\n".join(page.get_text() for page in doc)
    finally:
        doc.close()


def count_words(text: str) -> int:
    """Independent simple word count for test-authored plain Cyrillic docs."""
    return len(re.findall(r"[^\W\d_]+", text, flags=re.UNICODE))


def media_snapshot() -> set[str]:
    """Relative paths of all files currently stored under MEDIA_ROOT."""
    from django.conf import settings

    root = Path(settings.MEDIA_ROOT)
    if not root.exists():
        return set()
    return {
        str(path.relative_to(root)).replace("\\", "/")
        for path in root.rglob("*")
        if path.is_file()
    }
