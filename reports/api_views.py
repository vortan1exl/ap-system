"""JSON API for the report, PDF download and teacher's decision.

Mounted under ``/api/v1/`` by config/urls.py (reports.api_urls), so the paths
are:
    GET  /api/v1/works/<uuid>/report
    GET  /api/v1/works/<uuid>/report.pdf
    POST /api/v1/works/<uuid>/decision

Error responses are JSON ``{code, message}`` with the HTTP status from the
contract:
    anonymous -> 401; unknown/foreign work -> 404; forbidden action on a
    visible work (e.g. student POST decision) -> 403; report/decision before
    ``checked`` -> 409; malformed JSON / invalid decision -> 400.
Django's normal CSRF middleware stays active for POST (the view is NOT
csrf_exempt); an API client using session auth must send the CSRF token
(header ``X-CSRFToken`` or form field ``csrfmiddlewaretoken``). A CSRF failure
is rejected by the middleware before this view runs (Django's standard 403).
"""
from __future__ import annotations

import json
import logging
import uuid
from functools import wraps

from django.http import HttpResponse, JsonResponse
from django.views.decorators.csrf import csrf_protect

from works.models import Work

from .services import (
    DecisionError,
    ReportNotAvailable,
    build_report,
    latest_delivery,
    save_decision,
    serialize_decision,
    serialize_delivery,
)

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def _json(data, status=200):
    return JsonResponse(
        data, status=status, json_dumps_params={"ensure_ascii": False}
    )


def _api_error(code, message, status):
    return _json({"code": code, "message": message}, status=status)


def api_methods(*allowed):
    """Restrict HTTP methods and answer wrong methods with JSON 405."""

    def decorator(view_func):
        @wraps(view_func)
        def wrapper(request, *args, **kwargs):
            if request.method not in allowed:
                response = _api_error(
                    "method_not_allowed", "Метод не поддерживается.", 405
                )
                response["Allow"] = ", ".join(allowed)
                return response
            return view_func(request, *args, **kwargs)

        return wrapper

    return decorator


def _payload_error(code, message, status=400):
    return _api_error(code, message, status)


def _require_auth(request):
    """Return an error response for anonymous API callers, else None."""
    if not getattr(request.user, "is_authenticated", False):
        return _api_error(
            "unauthorized",
            "Требуется авторизация: войдите в систему и повторите запрос.",
            401,
        )
    return None


def _load_work(work_id):
    try:
        parsed = uuid.UUID(str(work_id))
    except (ValueError, TypeError, AttributeError):
        return None
    return Work.objects.select_related("author", "group").filter(pk=parsed).first()


def _forbidden_or_missing(request, work):
    """404 for unknown/foreign works, None when the user may view the work."""
    if work is None or not request.user.can_view_work(work):
        return _api_error("not_found", "Работа не найдена.", 404)
    return None


def _parse_decision_body(request):
    """Parse the POST body -> (data_dict, error_response).

    Accepts JSON (primary, ``Content-Type: application/json``) and, as a
    convenience for HTML forms, urlencoded form fields. Empty/invalid JSON is
    a 400 ``invalid_json``.
    """
    content_type = (request.content_type or "").lower()
    raw_body = b""
    try:
        raw_body = request.body or b""
    except Exception:  # pragma: no cover - unreadable body
        raw_body = b""
    stripped = raw_body.strip()
    wants_json = "application/json" in content_type or stripped.startswith(b"{") or stripped.startswith(b"[")
    if wants_json:
        if not stripped:
            return None, _payload_error(
                "invalid_json", "Пустое тело запроса: ожидается JSON-объект."
            )
        try:
            data = json.loads(stripped.decode("utf-8-sig"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            return None, _payload_error(
                "invalid_json", f"Некорректный JSON в теле запроса: {exc}."
            )
        if not isinstance(data, dict):
            return None, _payload_error(
                "invalid_json", "Тело запроса должно быть JSON-объектом."
            )
        return data, None
    if request.POST:
        return request.POST.dict(), None
    return None, _payload_error(
        "invalid_json",
        "Ожидается JSON-объект с полями decision и comment.",
    )


# ---------------------------------------------------------------------------
# GET /api/v1/works/<uuid>/report
# ---------------------------------------------------------------------------
@api_methods("GET")
def api_report(request, work_id):
    auth_error = _require_auth(request)
    if auth_error is not None:
        return auth_error
    work = _load_work(work_id)
    error = _forbidden_or_missing(request, work)
    if error is not None:
        return error
    try:
        report = build_report(work)
    except ReportNotAvailable as exc:
        return _api_error(exc.code, exc.message, exc.status)
    return _json(report, status=200)


# ---------------------------------------------------------------------------
# GET /api/v1/works/<uuid>/report.pdf
# ---------------------------------------------------------------------------
@api_methods("GET")
def api_report_pdf(request, work_id):
    auth_error = _require_auth(request)
    if auth_error is not None:
        return auth_error
    work = _load_work(work_id)
    error = _forbidden_or_missing(request, work)
    if error is not None:
        return error
    try:
        report = build_report(work)
    except ReportNotAvailable as exc:
        return _api_error(exc.code, exc.message, exc.status)
    try:
        from .pdf import render_report_pdf

        pdf_bytes = render_report_pdf(report)
    except Exception:
        logger.exception("API: не удалось сформировать PDF отчёта для работы %s", work.pk)
        return _api_error(
            "pdf_error",
            "Не удалось сформировать PDF отчёта. Попробуйте повторить позже.",
            500,
        )
    response = HttpResponse(pdf_bytes, content_type="application/pdf")
    filename = f"report_{work.pk}.pdf"
    response["Content-Disposition"] = f'attachment; filename="{filename}"'
    response["Content-Length"] = str(len(pdf_bytes))
    return response


# ---------------------------------------------------------------------------
# POST /api/v1/works/<uuid>/decision
# ---------------------------------------------------------------------------
@csrf_protect
@api_methods("POST")
def api_decision(request, work_id):
    auth_error = _require_auth(request)
    if auth_error is not None:
        return auth_error
    work = _load_work(work_id)
    error = _forbidden_or_missing(request, work)
    if error is not None:
        return error
    # Visible work, but the caller may not decide (e.g. the student owner).
    if not request.user.can_decide_work(work):
        return _api_error(
            "forbidden",
            "Сохранять решение может только преподаватель группы работы или сотрудник.",
            403,
        )

    data, parse_error = _parse_decision_body(request)
    if parse_error is not None:
        return parse_error
    decision_value = data.get("decision")
    if isinstance(decision_value, str):
        decision_value = decision_value.strip()
    comment_value = data.get("comment", "")
    if comment_value is None:
        comment_value = ""
    if not isinstance(comment_value, str):
        return _api_error(
            "invalid_comment", "Поле comment должно быть строкой.", 400
        )
    comment_value = comment_value.strip()

    actor_is_staff = bool(
        getattr(request.user, "is_staff_role", False)
        or getattr(request.user, "is_staff", False)
        or getattr(request.user, "is_superuser", False)
    )
    try:
        saved = save_decision(
            work,
            request.user,
            decision_value,
            comment_value,
            actor_is_staff=actor_is_staff,
        )
    except DecisionError as exc:
        return _api_error(exc.code, exc.message, exc.status)

    delivery = getattr(saved, "_delivery", None) or latest_delivery(work, saved)
    decision_data = serialize_decision(saved)
    delivery_data = serialize_delivery(delivery)
    state = delivery.state if delivery is not None else ""
    state_display = delivery.get_state_display() if delivery is not None else ""
    payload = {
        # Flat decision fields + nested delivery/state (see module docstring
        # and the lead report for the exact shape). ``decision`` is the value
        # string; ``decision_data`` carries the full serialized record.
        "work_id": str(work.pk),
        "decision": saved.decision,
        "decision_value": saved.decision,
        "decision_display": saved.get_decision_display(),
        "comment": saved.comment or "",
        "revision": int(saved.revision or 1),
        "teacher": decision_data.get("teacher"),
        "created_at": decision_data.get("created_at"),
        "updated_at": decision_data.get("updated_at"),
        "updated_at_display": decision_data.get("updated_at_display"),
        "decision_record": decision_data,
        "delivery": delivery_data,
        "delivery_state": state,
        "delivery_state_display": state_display,
        "state": state,
        "message": "Решение сохранено.",
    }
    return _json(payload, status=200)
