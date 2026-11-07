"""Upload orchestration: validate -> extract -> persist -> run check.

Django-dependent (models, storage, transactions); the pure extraction lives in
:mod:`works.services.extraction` and stays importable without Django.

Order of checks (each rejection leaves no Work row and no media file):
1. file present with a non-empty base name      -> 400 ``NO_FILE``
2. metadata: kind / title / discipline lengths  -> 400
3. extension ``.docx`` / ``.pdf`` (case-insens.) -> 415 ``INVALID_FORMAT``
4. actual bytes read in chunks, <= 10_485_760   -> 413 ``FILE_TOO_LARGE``
5. zero bytes                                   -> 422 ``NO_TEXT``
6. extraction from a temporary file             -> 422 ``CORRUPT_*`` / ``NO_TEXT`` /
                                                   ``PDF_NO_TEXT``
7. Work + stored file + paragraph Fragments saved atomically (status
   ``extracted``), then status ``checking`` and ``matching.services.run_check``.
"""
from __future__ import annotations

import hashlib
import logging
import os
import re
import tempfile
import unicodedata
from pathlib import Path

from django.core.files.base import ContentFile
from django.db import transaction

from works.models import Fragment, Work
from works.services.extraction import (
    ExtractError,
    MAX_FILE_SIZE,
    MSG_NO_FILE,
    MSG_NO_TEXT,
    MSG_TOO_LARGE,
    extract_document,
    validate_extension,
)

logger = logging.getLogger(__name__)

MAX_TITLE_LEN = 255
MAX_DISCIPLINE_LEN = 255
MAX_FILE_NAME_LEN = 255

#: Contract kind codes plus the Russian labels accepted from API clients/forms.
KIND_ALIASES = {
    "referat": Work.Kind.REFERAT,
    "реферат": Work.Kind.REFERAT,
    "coursework": Work.Kind.COURSEWORK,
    "курсовая": Work.Kind.COURSEWORK,
    "курсовая работа": Work.Kind.COURSEWORK,
    "thesis": Work.Kind.THESIS,
    "дипломная": Work.Kind.THESIS,
    "дипломная работа": Work.Kind.THESIS,
    "диплом": Work.Kind.THESIS,
}

_MSG_CHECK_FAILED = "Не удалось выполнить проверку. Попробуйте повторить позже."
_MSG_CHECK_UNAVAILABLE = (
    "Модуль проверки временно недоступен. Попробуйте повторить проверку позже."
)


# --- Field normalization ---------------------------------------------------

def normalize_kind(value, default: str = Work.Kind.REFERAT) -> str:
    """Map a kind code or Russian label to a valid ``Work.Kind`` value."""
    raw = (value or "").strip()
    if not raw:
        return default
    code = KIND_ALIASES.get(raw.casefold())
    if code is None:
        raise ExtractError(
            "INVALID_KIND",
            "Недопустимый тип работы. Допустимые типы: Реферат, Курсовая работа, "
            "Дипломная работа.",
            400,
        )
    return code


def sanitize_file_name(name: str) -> str:
    """Return a safe base file name (no directories/control chars), <= 255."""
    raw = str(name or "").replace("\\", "/")
    base = os.path.basename(raw).strip()
    base = base.replace("\x00", "")
    base = "".join(ch for ch in base if ch >= " " and ch != "\x7f").strip()
    if base in ("", ".", ".."):
        return ""
    if len(base) > MAX_FILE_NAME_LEN:
        stem, ext = os.path.splitext(base)
        if not ext or len(ext) > 16:
            stem, ext = base, ""
        stem = stem[: MAX_FILE_NAME_LEN - len(ext)]
        base = f"{stem}{ext}"
    return base


def _fallback_normalize_text(text: str) -> str:
    """Local copy of the contract normalization (used only if matching.tokens
    is not importable or fails during development)."""
    text = unicodedata.normalize("NFC", text or "")
    text = text.lower()
    text = re.sub(r"(?<=[^\W\d_])-\s*\n\s*(?=[^\W\d_])", "", text)
    text = re.sub(r"\s+", " ", text)
    return text.strip()


def normalize_fragment_text(raw: str) -> str:
    """Normalize a fragment via ``matching.tokens.normalize_text``.

    If that shared function is unavailable (matching not yet written) or
    raises, fall back to the identical local implementation and log it, so a
    parallel-development hiccup never breaks upload.  Once matching lands the
    shared function is always used.
    """
    try:
        from matching.tokens import normalize_text
    except Exception:
        logger.warning(
            "matching.tokens.normalize_text is unavailable; using local normalization fallback"
        )
        return _fallback_normalize_text(raw)
    try:
        return normalize_text(raw)
    except Exception:
        logger.warning(
            "matching.tokens.normalize_text raised; using local normalization fallback",
            exc_info=True,
        )
        return _fallback_normalize_text(raw)


def title_from_file_name(file_name: str) -> str:
    """Fallback work title: the file stem (without the last extension)."""
    stem = Path(file_name or "").stem.strip()
    if not stem or stem in (".", ".."):
        stem = (file_name or "").strip()
    return stem[:MAX_TITLE_LEN]


# --- Reading uploaded bytes ------------------------------------------------

def _make_temp_upload_file(suffix: str) -> tuple[int, str]:
    """Create a temporary file for extraction, avoiding repo-root clutter.

    Prefers the project ``.tmp/`` directory when it exists (gitignored), then
    the OS temp directory.  On hosts/sandboxes where the OS temp directory is
    not writable ``tempfile`` falls back to the current directory, so the
    project ``.tmp/`` preference keeps transient ``ap_upload_*`` files out of
    the repository root.  The file is always removed in ``process_upload``.
    """
    candidates: list[str] = []
    try:
        from django.conf import settings

        candidates.append(str(Path(settings.BASE_DIR) / ".tmp"))
    except Exception:  # pragma: no cover - defensive
        pass
    try:
        candidates.append(tempfile.gettempdir())
    except Exception:  # pragma: no cover - defensive
        pass
    for directory in candidates:
        if directory and os.path.isdir(directory) and os.access(directory, os.W_OK):
            try:
                return tempfile.mkstemp(
                    prefix="ap_upload_", suffix=suffix, dir=directory
                )
            except OSError:
                continue
    return tempfile.mkstemp(prefix="ap_upload_", suffix=suffix)


def read_upload_bytes(uploaded_file, max_size: int = MAX_FILE_SIZE) -> bytes:
    """Read the uploaded file chunk by chunk and enforce the byte limit.

    The limit is checked against the actual bytes read (inclusive maximum),
    not against a client-declared size.  Raises 413 as soon as the limit is
    exceeded.
    """
    try:
        uploaded_file.seek(0)
    except Exception:
        pass

    chunks: list[bytes] = []
    total = 0
    try:
        if hasattr(uploaded_file, "chunks"):
            iterator = uploaded_file.chunks()
        else:  # pragma: no cover - defensive for non-Django file objects
            iterator = iter(lambda: uploaded_file.read(64 * 1024), b"")
        for chunk in iterator:
            if not chunk:
                continue
            total += len(chunk)
            if total > max_size:
                raise ExtractError("FILE_TOO_LARGE", MSG_TOO_LARGE, 413)
            chunks.append(chunk)
    except ExtractError:
        raise
    except Exception:
        logger.exception("Не удалось прочитать загруженный файл")
        raise ExtractError("UPLOAD_READ_ERROR", "Не удалось прочитать файл", 422)
    return b"".join(chunks)


# --- Check wrapper ---------------------------------------------------------

def _mark_work_failed(work: Work, code: str, message: str) -> Work:
    """Persist a clear failed state on the work (without touching text/file)."""
    work.status = Work.Status.FAILED
    work.error_code = (str(code or "CHECK_FAILED"))[:64]
    work.error_message = str(message or _MSG_CHECK_FAILED)
    work.save(update_fields=["status", "error_code", "error_message"])
    return work


def run_check_for_work(work: Work) -> Work:
    """Call ``matching.services.run_check(work)`` lazily and gracefully.

    Agreed contract with matching:
    - success: persists Check + Matches + ``work.status='checked'``; returns
      the Check instance;
    - domain failure (``NO_SOURCES`` / ``NO_TEXT`` / ``TEXT_TOO_SHORT``):
      persists ``work.status='failed'`` + ``error_code`` + ``error_message``
      and returns ``None`` -- we never overwrite that state;
    - unexpected exception: propagated; we log it and store a generic failed
      state instead of returning HTTP 500 (the Work + extracted text remain).

    The upload itself already succeeded, so callers still answer 201/redirect
    with the failed status visible in the card.
    """
    try:
        from matching.services import run_check
    except Exception as exc:  # module/function not yet available
        logger.warning("matching.services.run_check is unavailable: %r", exc)
        return _mark_work_failed(work, "CHECK_UNAVAILABLE", _MSG_CHECK_UNAVAILABLE)

    try:
        result = run_check(work)
    except Exception as exc:
        logger.exception("Проверка работы %s завершилась непредвиденной ошибкой", work.pk)
        try:
            work.refresh_from_db()
        except Exception:  # pragma: no cover - defensive
            pass
        if work.status == Work.Status.FAILED and work.error_code:
            # run_check managed to persist its own domain failure before raising.
            return work
        code = getattr(exc, "code", None) or "CHECK_FAILED"
        message = getattr(exc, "message", None) or _MSG_CHECK_FAILED
        return _mark_work_failed(work, str(code), str(message))

    work.refresh_from_db()
    if work.status in (Work.Status.CHECKED, Work.Status.FAILED):
        # Success, or a domain failure already persisted by run_check
        # (NO_SOURCES / NO_TEXT / TEXT_TOO_SHORT with its own message).
        return work

    if result is None:
        # Contract says domain failures persist failed first; fallback only.
        return _mark_work_failed(work, "CHECK_FAILED", _MSG_CHECK_FAILED)

    # run_check returned a Check but the work status was not persisted:
    # reconcile defensively when the Check is finished.
    try:
        check = work.check
    except Exception:
        check = None
    if check is not None and getattr(check, "finished_at", None) is not None:
        work.status = Work.Status.CHECKED
        work.error_code = ""
        work.error_message = ""
        work.save(update_fields=["status", "error_code", "error_message"])
        return work
    return _mark_work_failed(work, "CHECK_FAILED", _MSG_CHECK_FAILED)


# --- Main upload flow ------------------------------------------------------

def process_upload(
    uploaded_file,
    *,
    author,
    title: str = "",
    kind: str = "",
    discipline: str = "",
) -> Work:
    """Validate, extract and persist one uploaded work; then run its check.

    Raises :class:`ExtractError` for every rejected upload; in that case no
    ``Work`` row, no media file and no temporary file remain.  Returns the
    persisted :class:`~works.models.Work` whose status is ``checked`` or
    ``failed`` (the check runs synchronously after extraction).
    """
    # 1. File presence (a missing/empty filename part is a 400, not a 422).
    if uploaded_file is None:
        raise ExtractError("NO_FILE", MSG_NO_FILE, 400)
    file_name = sanitize_file_name(getattr(uploaded_file, "name", "") or "")
    if not file_name:
        raise ExtractError("NO_FILE", MSG_NO_FILE, 400)

    # 2. Metadata validation (kind accepts codes and Russian labels).
    kind_code = normalize_kind(kind)
    title_raw = (title or "").strip()
    discipline_clean = (discipline or "").strip()
    if len(title_raw) > MAX_TITLE_LEN:
        raise ExtractError(
            "TITLE_TOO_LONG",
            "Название работы не должно превышать 255 символов.",
            400,
        )
    if len(discipline_clean) > MAX_DISCIPLINE_LEN:
        raise ExtractError(
            "DISCIPLINE_TOO_LONG",
            "Дисциплина не должна превышать 255 символов.",
            400,
        )
    title_final = title_raw or title_from_file_name(file_name) or "Без названия"
    title_final = title_final.strip()[:MAX_TITLE_LEN] or "Без названия"

    # 3. Extension (case-insensitive) -> 415 before touching the content.
    file_format = validate_extension(file_name)

    # 4. Actual bytes -> 413 when > 10_485_760; zero bytes -> 422 no text.
    data = read_upload_bytes(uploaded_file)
    if not data:
        raise ExtractError("NO_TEXT", MSG_NO_TEXT, 422)

    # 5. Extract from a temporary file before creating any Work row/media file.
    tmp_fd, tmp_path = _make_temp_upload_file(f".{file_format}")
    try:
        try:
            with os.fdopen(tmp_fd, "wb") as handle:
                handle.write(data)
        except Exception:
            try:
                os.close(tmp_fd)
            except OSError:
                pass
            raise ExtractError("UPLOAD_READ_ERROR", "Не удалось прочитать файл", 422)
        result = extract_document(tmp_path, file_format)
    finally:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass

    if not result.paragraphs:
        message = (
            "В файле не найден текст. Загрузите файл с текстовым слоем"
            if file_format == "pdf"
            else MSG_NO_TEXT
        )
        raise ExtractError(
            "PDF_NO_TEXT" if file_format == "pdf" else "NO_TEXT", message, 422
        )

    # Normalized paragraph copies are computed before any DB write so a
    # normalization problem cannot leave a half-created Work.
    normalized_paragraphs = [
        normalize_fragment_text(paragraph.raw) for paragraph in result.paragraphs
    ]

    sha256 = hashlib.sha256(data).hexdigest()
    size = len(data)

    work = Work(
        author=author,
        group_id=getattr(author, "study_group_id", None),
        title=title_final,
        kind=kind_code,
        discipline=discipline_clean,
        file_name=file_name,
        file_format=file_format,
        size=size,
        sha256=sha256,
        status=Work.Status.EXTRACTED,
        extracted_text=result.text,
        page_count=result.page_count if file_format == "pdf" else None,
        page_count_estimated=False,
        char_count=result.char_count,
        error_code="",
        error_message="",
    )

    stored_name = None
    try:
        with transaction.atomic():
            # FileField.save(..., save=False) stores the file under
            # media/works/<uuid>/<file_name> (Work.file upload_to default) and
            # sets work.file.name; then one atomic DB write for Work.
            stored_name = work.file.save(file_name, ContentFile(data), save=False)
            work.save()
            Fragment.objects.bulk_create(
                [
                    Fragment(
                        work=work,
                        ordinal=paragraph.ordinal,
                        raw=paragraph.raw,
                        normalized=normalized,
                        start_offset=paragraph.start,
                        end_offset=paragraph.end,
                    )
                    for paragraph, normalized in zip(
                        result.paragraphs, normalized_paragraphs
                    )
                ]
            )
    except Exception:
        logger.exception("Не удалось сохранить работу %s; очистка файла", work.pk)
        try:
            cleanup_name = stored_name or (work.file.name if work.file else None)
            if cleanup_name:
                work.file.storage.delete(cleanup_name)
        except Exception:  # pragma: no cover - defensive
            logger.warning("Не удалось удалить файл после ошибки сохранения", exc_info=True)
        raise

    # 6. extracted -> checking -> (checked | failed); the check runs synchronously.
    work.status = Work.Status.CHECKING
    work.save(update_fields=["status"])

    return run_check_for_work(work)


__all__ = [
    "KIND_ALIASES",
    "normalize_kind",
    "sanitize_file_name",
    "normalize_fragment_text",
    "title_from_file_name",
    "read_upload_bytes",
    "run_check_for_work",
    "process_upload",
]
