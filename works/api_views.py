"""JSON API for works (under ``/api/v1/``, included via ``works.api_urls``).

Endpoints (CONTRACT.md; no trailing slash in the canonical paths, trailing
slash aliases also accepted):
- ``POST /api/v1/works``                -- multipart upload -> 201;
- ``GET  /api/v1/works``                -- paginated permitted list + filters;
- ``GET  /api/v1/works/<uuid>``         -- metadata, status, text, decision,
                                          available actions;
- ``GET  /api/v1/works/<uuid>/fragments`` -- ``[{ordinal, raw, normalized}]``.

Errors are always JSON ``{code, message}``; anonymous API -> 401 JSON (never a
login redirect); foreign/unknown work -> 404 JSON; forbidden upload -> 403.
Django CSRF stays enabled for POST (session auth); there is no ``csrf_exempt``.
"""
from __future__ import annotations

import logging
import uuid
from functools import wraps

from django.core.exceptions import ObjectDoesNotExist
from django.http import JsonResponse

from works.models import Work
from works.services.extraction import ExtractError
from works.services.listing import (
    author_display_name,
    filter_works,
    paginate_items,
    parse_filters,
)
from works.services.uploads import process_upload

logger = logging.getLogger(__name__)

DEFAULT_PAGE_SIZE = 20
MAX_PAGE_SIZE = 100


# --- Helpers ---------------------------------------------------------------

def _error(code: str, message: str, status: int) -> JsonResponse:
    return JsonResponse({"code": code, "message": message}, status=status)


def api_login_required(view):
    """API variant of ``login_required``: JSON 401 instead of a redirect."""

    @wraps(view)
    def wrapper(request, *args, **kwargs):
        user = getattr(request, "user", None)
        if user is None or not user.is_authenticated:
            return _error("UNAUTHORIZED", "Требуется аутентификация.", 401)
        return view(request, *args, **kwargs)

    return wrapper


def _safe_related(instance, attr):
    try:
        return getattr(instance, attr)
    except ObjectDoesNotExist:
        return None


def _author_payload(author) -> dict:
    return {
        "id": author.pk,
        "username": author.username,
        "first_name": author.first_name,
        "last_name": author.last_name,
        "full_name": author_display_name(author),
        "display_name": author.display_name,
    }


def _group_payload(group) -> dict | None:
    if group is None:
        return None
    return {"id": group.pk, "code": group.code, "title": group.title}


def _decision_label(work: Work, decision) -> str:
    if decision is None:
        return "Ожидает решения"
    return decision.get_decision_display()


def _decision_payload(decision) -> dict | None:
    if decision is None:
        return None
    return {
        "decision": decision.decision,
        "decision_label": decision.get_decision_display(),
        "comment": decision.comment,
        "revision": decision.revision,
        "teacher": _author_payload(decision.teacher),
        "created_at": decision.created_at.isoformat(),
        "updated_at": decision.updated_at.isoformat(),
    }


def _check_payload(check) -> dict | None:
    if check is None:
        return None
    return {
        "algorithm_version": check.algorithm_version,
        "started_at": check.started_at.isoformat() if check.started_at else None,
        "finished_at": check.finished_at.isoformat() if check.finished_at else None,
        "tokens_n": check.tokens_n,
        "covered_c": check.covered_c,
        "borrowed_bp": check.borrowed_bp,
        "uniqueness_bp": check.uniqueness_bp,
        "uniqueness_display": check.uniqueness_display,
        "borrowed_display": check.borrowed_display,
        "source_snapshot": check.source_snapshot,
    }


def _serialize_summary(work: Work) -> dict:
    check = _safe_related(work, "check")
    decision = _safe_related(work, "decision")
    author = work.author
    return {
        "id": str(work.id),
        "title": work.title,
        "kind": work.kind,
        "kind_display": work.kind_display,
        "discipline": work.discipline,
        "file_name": work.file_name,
        "file_format": work.file_format,
        "format_display": work.get_file_format_display(),
        "size": work.size,
        "status": work.status,
        "status_display": work.status_display,
        "created_at": work.created_at.isoformat(),
        "author": _author_payload(author),
        "student_name": author_display_name(author),
        "group_code": work.group.code if work.group_id else None,
        "group": _group_payload(work.group),
        "decision_label": _decision_label(work, decision),
        "uniqueness_bp": check.uniqueness_bp if check is not None else None,
        "borrowed_bp": check.borrowed_bp if check is not None else None,
        # Numeric percent (same convention as reports.build_report);
        # *_display is the formatted Russian UI string ("78%").
        "uniqueness": (check.uniqueness_bp / 100.0) if check is not None else None,
        "borrowed": (check.borrowed_bp / 100.0) if check is not None else None,
        "uniqueness_display": check.uniqueness_display if check is not None else None,
        "borrowed_display": check.borrowed_display if check is not None else None,
        "has_report": work.status == Work.Status.CHECKED,
        "detail_url": f"/api/v1/works/{work.id}",
        "fragments_url": f"/api/v1/works/{work.id}/fragments",
        "report_url": f"/api/v1/works/{work.id}/report",
        "pdf_url": f"/api/v1/works/{work.id}/report.pdf",
        "report_screen_url": f"/works/{work.id}/report/",
        "pdf_screen_url": f"/works/{work.id}/report.pdf",
    }


def _serialize_detail(work: Work, user) -> dict:
    check = _safe_related(work, "check")
    decision = _safe_related(work, "decision")
    author = work.author
    is_checked = work.status == Work.Status.CHECKED
    can_decide = bool(is_checked and user.can_decide_work(work))
    actions = {
        "view_report": bool(is_checked),
        "download_pdf": bool(is_checked),
        "decide": can_decide,
    }
    available_actions = [name for name, allowed in actions.items() if allowed]
    payload = _serialize_summary(work)
    payload.update(
        {
            "sha256": work.sha256,
            "status_changed_at": work.status_changed_at.isoformat()
            if work.status_changed_at
            else None,
            "extracted_text": work.extracted_text,
            "text": work.extracted_text,
            "char_count": work.char_count,
            "page_count": work.page_count,
            "page_count_estimated": work.page_count_estimated,
            "error_code": work.error_code,
            "error_message": work.error_message,
            "fragments_count": work.fragments.count(),
            "decision": _decision_payload(decision),
            "decision_label": _decision_label(work, decision),
            "check": _check_payload(check),
            "actions": actions,
            "available_actions": available_actions,
            "can_decide": can_decide,
            "can_view_report": bool(is_checked),
            "report_url": f"/api/v1/works/{work.id}/report",
            "pdf_url": f"/api/v1/works/{work.id}/report.pdf",
            "report_screen_url": f"/works/{work.id}/report/",
            "pdf_screen_url": f"/works/{work.id}/report.pdf",
        }
    )
    return payload


def _get_visible_work(request, raw_work_id: str) -> Work | None:
    """Resolve a UUID and apply work visibility; None -> 404 JSON.

    Foreign and unknown works are indistinguishable (both None -> 404).
    """
    try:
        work_uuid = uuid.UUID(str(raw_work_id))
    except (ValueError, AttributeError, TypeError):
        return None
    try:
        work = (
            Work.objects.select_related("author", "group", "check", "decision")
            .get(pk=work_uuid)
        )
    except Work.DoesNotExist:
        return None
    if not request.user.can_view_work(work):
        return None
    return work


def _parse_positive_int(raw, default: int, *, name: str, code: str, max_value=None):
    if raw is None or str(raw).strip() == "":
        return default
    try:
        value = int(str(raw).strip())
    except (TypeError, ValueError):
        raise ExtractError(code, f"Некорректное значение параметра {name}.", 400)
    if value < 1:
        raise ExtractError(code, f"Параметр {name} должен быть положительным целым числом.", 400)
    if max_value is not None and value > max_value:
        value = max_value
    return value


# --- Views -----------------------------------------------------------------

@api_login_required
def works_collection(request):
    """``GET /api/v1/works`` (list) and ``POST /api/v1/works`` (upload)."""
    if request.method == "GET":
        return _list_works(request)
    if request.method == "POST":
        return _create_work(request)
    return _error("METHOD_NOT_ALLOWED", "Метод не поддерживается.", 405)


def _list_works(request) -> JsonResponse:
    filters = parse_filters(request.GET)
    try:
        page = _parse_positive_int(
            request.GET.get("page"), 1, name="page", code="INVALID_PAGE"
        )
        page_size = _parse_positive_int(
            request.GET.get("page_size"),
            DEFAULT_PAGE_SIZE,
            name="page_size",
            code="INVALID_PAGE_SIZE",
            max_value=MAX_PAGE_SIZE,
        )
    except ExtractError as exc:
        return _error(exc.code, exc.message, exc.http_status)

    works = filter_works(request.user, filters)
    page_items, meta = paginate_items(works, page, page_size)
    payload = {
        "count": meta["count"],
        "total": meta["count"],
        "page": meta["page"],
        "page_size": meta["page_size"],
        "pages": meta["pages"],
        "total_pages": meta["pages"],
        "has_next": meta["has_next"],
        "has_previous": meta["has_previous"],
        "filters": filters,
        "results": [_serialize_summary(work) for work in page_items],
    }
    return JsonResponse(payload)


def _create_work(request) -> JsonResponse:
    user = request.user
    if not (getattr(user, "is_student", False) or getattr(user, "is_staff_role", False)):
        return _error(
            "FORBIDDEN", "Загрузка работы доступна только студентам.", 403
        )
    uploaded = request.FILES.get("file")
    try:
        work = process_upload(
            uploaded,
            author=user,
            title=request.POST.get("title", ""),
            kind=request.POST.get("kind", ""),
            discipline=request.POST.get("discipline", ""),
        )
    except ExtractError as exc:
        return _error(exc.code, exc.message, exc.http_status)
    except Exception:
        logger.exception("Непредвиденная ошибка при загрузке работы")
        return _error("INTERNAL_ERROR", "Внутренняя ошибка сервера.", 500)

    payload = _serialize_detail(work, user)
    response = JsonResponse(payload, status=201)
    response["Location"] = f"/api/v1/works/{work.id}"
    return response


@api_login_required
def work_detail_api(request, work_id):
    """``GET /api/v1/works/<uuid>``."""
    if request.method != "GET":
        return _error("METHOD_NOT_ALLOWED", "Метод не поддерживается.", 405)
    work = _get_visible_work(request, work_id)
    if work is None:
        return _error("NOT_FOUND", "Работа не найдена.", 404)
    return JsonResponse(_serialize_detail(work, request.user))


@api_login_required
def work_fragments(request, work_id):
    """``GET /api/v1/works/<uuid>/fragments`` -> ``[{ordinal, raw, normalized}]``."""
    if request.method != "GET":
        return _error("METHOD_NOT_ALLOWED", "Метод не поддерживается.", 405)
    work = _get_visible_work(request, work_id)
    if work is None:
        return _error("NOT_FOUND", "Работа не найдена.", 404)
    fragments = work.fragments.all().order_by("ordinal", "id")
    data = [
        {"ordinal": fragment.ordinal, "raw": fragment.raw, "normalized": fragment.normalized}
        for fragment in fragments
    ]
    return JsonResponse(data, safe=False)
