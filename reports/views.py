"""Web views for reports, PDF download and the teacher's decision.

Routes (see reports/urls.py, included at the site root by config/urls.py):
    GET  /works/<uuid>/report/       report screen (student/teacher/staff)
    GET  /works/<uuid>/report.pdf    attachment report_<id>.pdf
    POST /works/<uuid>/decision/     teacher/staff saves a decision
    GET  /sources/<code>/            gated view of a local source excerpt

Access rules follow docs/MINI_CONTRACT.md and accounts.User helpers:
    anonymous -> redirect to /login/?next=... (browser);
    student -> own works only; teacher -> works of taught groups; staff -> all;
    unknown or foreign object -> 404;
    forbidden action on a visible object -> 403;
    report/PDF/decision before status ``checked`` -> 409 with a clear message.
"""
from __future__ import annotations

import logging
import uuid

from django.conf import settings
from django.contrib import messages
from django.contrib.auth.views import redirect_to_login
from django.http import HttpResponse
from django.shortcuts import redirect, render
from django.views.decorators.http import require_GET, require_POST

from works.models import Decision, Delivery, Match, Source, Work

from .services import (
    DecisionError,
    InvalidDecision,
    ReportNotAvailable,
    build_report,
    format_local_datetime,
    latest_delivery,
    save_decision,
)

logger = logging.getLogger(__name__)

REPORTS_TEMPLATE = "reports/report.html"
ERROR_TEMPLATE = "reports/error.html"
SOURCE_TEMPLATE = "reports/source.html"


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def _login_redirect(request):
    return redirect_to_login(request.get_full_path(), settings.LOGIN_URL)


def _display_name(user) -> str:
    """Russian ФИО order «Фамилия Имя» (fallback full name / username)."""
    if user is None:
        return ""
    last = (getattr(user, "last_name", "") or "").strip()
    first = (getattr(user, "first_name", "") or "").strip()
    if last and first:
        return f"{last} {first}"
    full = (user.get_full_name() or "").strip() if hasattr(user, "get_full_name") else ""
    if full:
        return full
    return (getattr(user, "display_name", "") or getattr(user, "username", "") or "").strip()


def _user_is_teacher_like(user) -> bool:
    return bool(
        getattr(user, "is_authenticated", False)
        and (
            getattr(user, "is_teacher_like", False)
            or getattr(user, "is_teacher", False)
            or getattr(user, "is_staff_role", False)
            or getattr(user, "is_staff", False)
        )
    )


def _default_back(user):
    """Default back link target/label for the current user's cabinet."""
    if _user_is_teacher_like(user):
        return "/teacher/works/", "К работам студентов"
    if getattr(user, "is_authenticated", False):
        return "/works/", "Мои работы"
    return settings.LOGIN_URL, "Войти"


def _parse_uuid(value):
    try:
        return uuid.UUID(str(value))
    except (ValueError, TypeError, AttributeError):
        return None


def _load_work(work_id):
    """Fetch the Work by UUID (with author/group) or return None."""
    parsed = _parse_uuid(work_id)
    if parsed is None:
        return None
    return Work.objects.select_related("author", "group").filter(pk=parsed).first()


def _fetch_decision(work):
    try:
        return Decision.objects.select_related("teacher").get(work=work)
    except Decision.DoesNotExist:
        return None


def _back_url_for_work(user, work, *, to_report=False):
    """Back link for error pages: work card (or report) inside user's cabinet."""
    if to_report and work is not None:
        return f"/works/{work.pk}/report/", "К отчёту"
    if work is not None:
        return f"/works/{work.pk}/", "К работе"
    return _default_back(user)


def _error_page(
    request,
    *,
    status,
    title,
    message,
    work=None,
    back_url=None,
    back_label=None,
):
    if back_url is None or back_label is None:
        default_url, default_label = _default_back(request.user)
        back_url = back_url or default_url
        back_label = back_label or default_label
    context = {
        "error_title": title,
        "error_message": message,
        "error_status": status,
        "work": work,
        "back_url": back_url,
        "back_label": back_label,
    }
    return render(request, ERROR_TEMPLATE, context, status=status)


def _report_context(
    request,
    work,
    *,
    report=None,
    decision=None,
    delivery=None,
    form_error="",
    form_decision="",
    form_comment="",
):
    """Context for reports/report.html (keys from the mini-contract)."""
    user = request.user
    if report is None:
        report = build_report(work)
    if decision is None:
        decision = _fetch_decision(work)
    if delivery is None:
        delivery = latest_delivery(work, decision)
    can_decide = bool(user.is_authenticated and user.can_decide_work(work))
    current_decision = (
        form_decision
        if form_error
        else (decision.decision if decision is not None else "")
    )
    current_comment = (
        form_comment
        if form_error
        else (decision.comment if decision is not None else "")
    )
    delivery_state = delivery.state if delivery is not None else ""
    context = {
        "report": report,
        "work": work,
        "is_teacher": _user_is_teacher_like(user),
        "can_decide": can_decide,
        "decision": decision,
        "delivery": delivery,
        "decision_choices": list(Decision.DECISION_CHOICES),
        "decision_state_display": (
            decision.get_decision_display() if decision is not None else "Ожидает решения"
        ),
        "decision_state": decision.decision if decision is not None else "",
        "delivery_state": delivery_state,
        "delivery_state_display": (
            delivery.get_state_display() if delivery is not None else ""
        ),
        "decision_updated_display": (
            format_local_datetime(decision.updated_at) if decision is not None else ""
        ),
        "decision_teacher_display": (
            _display_name(decision.teacher)
            if decision is not None and getattr(decision, "teacher", None) is not None
            else ""
        ),
        "delivery_updated_display": (
            format_local_datetime(delivery.updated_at) if delivery is not None else ""
        ),
        "current_decision": current_decision,
        "current_comment": current_comment,
        "form_error": form_error,
        "role": getattr(user, "role", ""),
    }
    return context


def _render_report(request, work, *, status=200, **overrides):
    report = overrides.pop("report", None)
    if report is None:
        report = build_report(work)
    context = _report_context(request, work, report=report, **overrides)
    return render(request, REPORTS_TEMPLATE, context, status=status)


# ---------------------------------------------------------------------------
# GET /works/<uuid>/report/
# ---------------------------------------------------------------------------
@require_GET
def report_view(request, work_id):
    if not request.user.is_authenticated:
        return _login_redirect(request)
    work = _load_work(work_id)
    default_url, default_label = _default_back(request.user)
    if work is None or not request.user.can_view_work(work):
        return _error_page(
            request,
            status=404,
            title="Работа не найдена",
            message="Работа не найдена или недоступна для вашей учётной записи.",
            back_url=default_url,
            back_label=default_label,
        )
    try:
        report = build_report(work)
    except ReportNotAvailable as exc:
        return _error_page(
            request,
            status=exc.status,
            title="Отчёт пока недоступен",
            message=exc.message,
            work=work,
            back_url=f"/works/{work.pk}/",
            back_label="К работе",
        )
    return _render_report(request, work, report=report)


# ---------------------------------------------------------------------------
# GET /works/<uuid>/report.pdf
# ---------------------------------------------------------------------------
@require_GET
def report_pdf_view(request, work_id):
    if not request.user.is_authenticated:
        return _login_redirect(request)
    work = _load_work(work_id)
    default_url, default_label = _default_back(request.user)
    if work is None or not request.user.can_view_work(work):
        return _error_page(
            request,
            status=404,
            title="Работа не найдена",
            message="Работа не найдена или недоступна для вашей учётной записи.",
            back_url=default_url,
            back_label=default_label,
        )
    try:
        report = build_report(work)
    except ReportNotAvailable as exc:
        return _error_page(
            request,
            status=exc.status,
            title="Отчёт пока недоступен",
            message=exc.message,
            work=work,
            back_url=f"/works/{work.pk}/",
            back_label="К работе",
        )
    try:
        from .pdf import render_report_pdf

        pdf_bytes = render_report_pdf(report)
    except Exception:
        logger.exception("Не удалось сформировать PDF отчёта для работы %s", work.pk)
        return _error_page(
            request,
            status=500,
            title="Не удалось сформировать PDF",
            message=(
                "При формировании PDF произошла ошибка. Попробуйте повторить "
                "позже или обратитесь к администратору."
            ),
            work=work,
            back_url=f"/works/{work.pk}/report/",
            back_label="К отчёту",
        )
    response = HttpResponse(pdf_bytes, content_type="application/pdf")
    filename = f"report_{work.pk}.pdf"
    response["Content-Disposition"] = f'attachment; filename="{filename}"'
    response["Content-Length"] = str(len(pdf_bytes))
    return response


# ---------------------------------------------------------------------------
# POST /works/<uuid>/decision/
# ---------------------------------------------------------------------------
@require_POST
def decision_view(request, work_id):
    if not request.user.is_authenticated:
        return _login_redirect(request)
    work = _load_work(work_id)
    default_url, default_label = _default_back(request.user)
    if work is None or not request.user.can_view_work(work):
        return _error_page(
            request,
            status=404,
            title="Работа не найдена",
            message="Работа не найдена или недоступна для вашей учётной записи.",
            back_url=default_url,
            back_label=default_label,
        )
    if not request.user.can_decide_work(work):
        return _error_page(
            request,
            status=403,
            title="Доступ запрещён",
            message=(
                "Сохранять решение может только преподаватель группы работы "
                "или сотрудник. Студент не может изменить решение."
            ),
            work=work,
            back_url=f"/works/{work.pk}/report/",
            back_label="К отчёту",
        )

    decision_value = (request.POST.get("decision") or "").strip()
    comment = (request.POST.get("comment") or "").strip()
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
            comment,
            actor_is_staff=actor_is_staff,
        )
    except InvalidDecision as exc:
        # Validation error: re-render the report with HTTP 400, keeping the
        # submitted values so the teacher can correct the form.
        try:
            return _render_report(
                request,
                work,
                status=400,
                form_error=exc.message,
                form_decision=decision_value,
                form_comment=comment,
            )
        except ReportNotAvailable as unavailable:
            return _error_page(
                request,
                status=unavailable.status,
                title="Решение пока недоступно",
                message=unavailable.message,
                work=work,
                back_url=f"/works/{work.pk}/",
                back_label="К работе",
            )
    except DecisionError as exc:
        title = "Решение пока недоступно" if exc.status == 409 else "Доступ запрещён"
        if exc.status not in (403, 409):
            title = "Не удалось сохранить решение"
        return _error_page(
            request,
            status=exc.status,
            title=title,
            message=exc.message,
            work=work,
            back_url=(
                f"/works/{work.pk}/"
                if exc.status == 409
                else f"/works/{work.pk}/report/"
            ),
            back_label="К работе" if exc.status == 409 else "К отчёту",
        )

    delivery = getattr(saved, "_delivery", None) or latest_delivery(work, saved)
    revision = int(saved.revision or 1)
    if delivery is not None:
        if delivery.state == Delivery.State.DELIVERED:
            note = "Результат передан в ИС."
        elif delivery.state == Delivery.State.FAILED:
            note = "Ошибка отправки в ИС; решение сохранено."
        else:
            note = "Результат ожидает отправки в ИС."
        messages.success(
            request, f"Решение сохранено (ревизия {revision}). {note}"
        )
    else:
        messages.success(request, f"Решение сохранено (ревизия {revision}).")
    return redirect("report_view", work_id=str(work.pk))


# ---------------------------------------------------------------------------
# GET /sources/<code>/ — gated source excerpt (no direct access to source DB)
# ---------------------------------------------------------------------------
@require_GET
def source_view(request, code):
    """Show a source's matched excerpts only if the user can view a checked
    work that contains this source."""
    if not request.user.is_authenticated:
        return _login_redirect(request)
    source = Source.objects.filter(code=code).first()
    if source is None:
        return _error_page(
            request,
            status=404,
            title="Источник не найден",
            message="Источник с указанным кодом не найден.",
        )
    visible_works_qs = (
        request.user.visible_works()
        .filter(
            status=Work.Status.CHECKED,
            check__matches__source_version__source=source,
        )
        .select_related("author", "group")
        .distinct()
    )
    works = list(visible_works_qs[:50])
    if not works:
        default_url, default_label = _default_back(request.user)
        return _error_page(
            request,
            status=404,
            title="Источник недоступен",
            message=(
                "Источник не найден среди проверенных работ, доступных вашей "
                "учётной записи."
            ),
            back_url=default_url,
            back_label=default_label,
        )
    matches = (
        Match.objects.filter(
            check__work__in=works,
            source_version__source=source,
            included=True,
        )
        .select_related("check__work", "source_version__source")
        .order_by("check__work__created_at", "work_start", "source_start", "id")[:200]
    )
    excerpts = []
    for match in matches:
        work = match.check.work
        excerpts.append(
            {
                "work_id": str(work.pk),
                "work_title": work.title,
                "student_name": (work.author.get_full_name() or "").strip()
                or work.author.username,
                "work_quote": match.work_quote or "",
                "source_quote": match.source_quote or "",
                "kind": match.kind,
                "kind_display": match.get_kind_display(),
                "work_span": [int(match.work_start), int(match.work_end)],
                "source_span": [int(match.source_start), int(match.source_end)],
            }
        )
    default_url, default_label = _default_back(request.user)
    context = {
        "source": source,
        "excerpts": excerpts,
        "works": works,
        "back_url": default_url,
        "back_label": default_label,
    }
    return render(request, SOURCE_TEMPLATE, context)
