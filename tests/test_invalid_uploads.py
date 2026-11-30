"""Rejected uploads: wrong/missing/corrupt/oversize files leave no Work or media.

Contract (docs/MINI_CONTRACT.md):
  * only .docx/.pdf (case-insensitive) + content check;
  * max file bytes 10_485_760 inclusive;
  * empty/missing file 400;
  * wrong format 415, message ``Допустимые форматы: DOCX, PDF``;
  * oversize 413, message ``Размер файла превышает 10 МБ``;
  * corrupt/mismatched 422 with an appropriate message;
  * PDF without a text layer 422:
    ``В файле не найден текст. Загрузите файл с текстовым слоем``;
  * a failed upload leaves no Work and no media file.
"""
from __future__ import annotations

from works.models import Work
from tests.helpers import (
    DEMO_FILES,
    make_docx_bytes,
    make_text_only_pdf_bytes,
    media_snapshot,
    page_html,
    response_json,
    upload_api,
    upload_web,
)

FORMAT_MESSAGE = "Допустимые форматы: DOCX, PDF"
OVERSIZE_MESSAGE = "Размер файла превышает 10 МБ"
NO_TEXT_PDF_MESSAGE = "В файле не найден текст. Загрузите файл с текстовым слоем"
MAX_BYTES = 10_485_760


def _asssert_no_side_effects(before_works: int, before_media: set[str], context: str):
    assert Work.objects.count() == before_works, (
        f"{context}: a rejected upload created a Work row "
        f"({before_works} -> {Work.objects.count()})"
    )
    after_media = media_snapshot()
    new_files = after_media - before_media
    assert not new_files, f"{context}: rejected upload left media files behind: {sorted(new_files)}"


def _assert_json_error(response, expected_status: int, *, message_part: str | None = None):
    data = response_json(response)
    assert response.status_code == expected_status, (
        f"expected HTTP {expected_status}, got {response.status_code}; body={page_html(response)[:500]!r}"
    )
    assert isinstance(data, dict), (
        f"API error must be JSON object, got {response['Content-Type']!r}: {page_html(response)[:300]!r}"
    )
    assert isinstance(data.get("code"), str) and data["code"].strip(), (
        f"API error must contain non-empty 'code': {data!r}"
    )
    assert isinstance(data.get("message"), str) and data["message"].strip(), (
        f"API error must contain non-empty 'message': {data!r}"
    )
    if message_part is not None:
        assert message_part in data["message"], (
            f"message {data['message']!r} does not contain {message_part!r}"
        )
    return data


def test_txt_upload_via_api_rejected_415_and_no_work(student1):
    """DEMO step 7 (API): src_112.txt -> 415 with the format message."""
    before_works = Work.objects.count()
    before_media = media_snapshot()
    txt = DEMO_FILES["src_112.txt"].read_bytes()

    response = upload_api(student1, "src_112.txt", txt)
    data = _assert_json_error(response, 415, message_part=FORMAT_MESSAGE)
    assert data["code"]
    _asssert_no_side_effects(before_works, before_media, "src_112.txt API upload")


def test_txt_upload_via_web_form_shows_format_message_and_creates_no_work(student1):
    """DEMO step 7 (browser form): src_112.txt -> visible message, no new Work."""
    before_works = Work.objects.count()
    before_media = media_snapshot()
    txt = DEMO_FILES["src_112.txt"].read_bytes()

    response = upload_web(student1, "src_112.txt", txt)
    body = page_html(response)
    assert response.status_code in (200, 400, 415, 422), (
        f"unexpected status {response.status_code} for txt web upload: {body[:500]!r}"
    )
    assert FORMAT_MESSAGE in body, (
        f"browser upload of .txt must show {FORMAT_MESSAGE!r}; status={response.status_code}, "
        f"body excerpt={body[:600]!r}"
    )
    _asssert_no_side_effects(before_works, before_media, "src_112.txt web upload")


def test_missing_file_api_400_no_work(student1):
    before_works = Work.objects.count()
    before_media = media_snapshot()
    response = upload_api(student1, "missing.docx", omit_file=True)
    _assert_json_error(response, 400)
    _asssert_no_side_effects(before_works, before_media, "missing file API upload")


def test_missing_file_web_form_400_and_error_message(student1):
    before_works = Work.objects.count()
    before_media = media_snapshot()
    response = upload_web(student1, "missing.docx", omit_file=True)
    body = page_html(response)
    assert response.status_code in (200, 400, 422), (
        f"missing file web upload: unexpected status {response.status_code}"
    )
    if response.status_code == 400:
        pass
    else:
        # A 200 re-render must explain that a file is required.
        assert any(
            marker in body
            for marker in ("Выберите файл", "выберите файл", "Файл не выбран", "не выбран", "Файл обязателен")
        ), f"missing file web upload rendered without an error message: {body[:600]!r}"
    _asssert_no_side_effects(before_works, before_media, "missing file web upload")


def test_empty_file_rejected_no_work(student1):
    """Zero-byte upload: rejected with a clear error and no side effects.

    CONTRACT mentions "empty/missing file 400" and "document without text 422";
    a zero-byte file is at that boundary, so both 400 and 422 are accepted here
    (the exact contract message for a text-less document is checked separately).
    """
    before_works = Work.objects.count()
    before_media = media_snapshot()
    response = upload_api(student1, "empty.docx", b"")
    data = response_json(response)
    assert response.status_code in (400, 422), (
        f"zero-byte upload should be 400 or 422, got {response.status_code}: {data!r}"
    )
    assert isinstance(data, dict) and data.get("code") and data.get("message"), (
        f"zero-byte upload must return JSON code/message: {data!r}"
    )
    _asssert_no_side_effects(before_works, before_media, "empty file API upload")


def test_document_without_text_rejected_422_with_contract_message(student1):
    """A valid DOCX containing no text -> 422 «Файл не содержит текста»."""
    before_works = Work.objects.count()
    before_media = media_snapshot()
    content = make_docx_bytes([])  # valid OOXML package, zero paragraphs
    response = upload_api(student1, "empty_text.docx", content)
    data = _assert_json_error(response, 422, message_part="Файл не содержит текста")
    assert data["code"]
    _asssert_no_side_effects(before_works, before_media, "DOCX without text")


def test_corrupt_docx_rejected_422_no_work(student1):
    before_works = Work.objects.count()
    before_media = media_snapshot()
    response = upload_api(student1, "corrupt.docx", b"this is definitely not a docx archive " * 10)
    data = _assert_json_error(response, 422)
    assert data["code"]
    _asssert_no_side_effects(before_works, before_media, "corrupt DOCX upload")


def test_mismatched_extension_and_content_rejected_422_no_work(student1):
    """PDF bytes uploaded as .docx: extension/content mismatch -> 422."""
    before_works = Work.objects.count()
    before_media = media_snapshot()
    pdf_bytes = DEMO_FILES["ref_05.pdf"].read_bytes()
    response = upload_api(student1, "actually_a_pdf.docx", pdf_bytes)
    _assert_json_error(response, 422)
    _asssert_no_side_effects(before_works, before_media, "PDF bytes named .docx")

    response = upload_api(student1, "actually_a_docx.pdf", make_docx_bytes(["Обычный текст."]))
    _assert_json_error(response, 422)
    _asssert_no_side_effects(before_works, before_media, "DOCX bytes named .pdf")


def test_pdf_without_text_layer_rejected_422_with_message(student1):
    before_works = Work.objects.count()
    before_media = media_snapshot()
    pdf = make_text_only_pdf_bytes()
    response = upload_api(student1, "scanned_no_text.pdf", pdf)
    data = _assert_json_error(response, 422)
    assert NO_TEXT_PDF_MESSAGE in data["message"], (
        f"expected message {NO_TEXT_PDF_MESSAGE!r}, got {data['message']!r}"
    )
    _asssert_no_side_effects(before_works, before_media, "PDF without text layer")


def test_oversize_upload_rejected_413_and_boundary_is_inclusive(student1):
    """10_485_761 bytes -> 413; exactly 10_485_760 is NOT oversize (422 corrupt)."""
    before_works = Work.objects.count()
    before_media = media_snapshot()
    prefix = b"%PDF-1.4\n"
    oversize = prefix + b"0" * (MAX_BYTES + 1 - len(prefix))
    assert len(oversize) == MAX_BYTES + 1

    response = upload_api(student1, "oversize.pdf", oversize)
    data = _assert_json_error(response, 413, message_part=OVERSIZE_MESSAGE)
    assert data["code"]
    _asssert_no_side_effects(before_works, before_media, "oversize (10 MB + 1 byte) upload")

    # Exactly the limit is allowed past the size check; content is corrupt, so
    # the result must be a content error (422), never 413.
    at_limit = prefix + b"0" * (MAX_BYTES - len(prefix))
    assert len(at_limit) == MAX_BYTES
    response = upload_api(student1, "at_limit.pdf", at_limit)
    assert response.status_code != 413, (
        "max file size 10_485_760 bytes is inclusive; exactly 10 MB must not be rejected as oversize"
    )
    assert response.status_code in (415, 422), (
        f"exactly 10 MB of invalid PDF content should fail content validation (422), got {response.status_code}"
    )
    _asssert_no_side_effects(before_works, before_media, "at-limit corrupt PDF upload")


def test_web_corrupt_docx_shows_error_and_creates_no_work(student1):
    """Browser form: corrupt DOCX -> error message, no Work, no media."""
    before_works = Work.objects.count()
    before_media = media_snapshot()
    response = upload_web(student1, "broken.docx", b"PK\x03\x04 not really a zip")
    body = page_html(response)
    assert response.status_code in (200, 400, 422), (
        f"corrupt web upload: unexpected status {response.status_code}: {body[:400]!r}"
    )
    if response.status_code == 200:
        lowered = body.lower()
        assert any(
            marker in lowered
            for marker in ("ошибк", "поврежд", "не удалось", "некоррект", "формат")
        ), f"corrupt DOCX web upload rendered without an error message: {body[:600]!r}"
    _asssert_no_side_effects(before_works, before_media, "corrupt DOCX web upload")
