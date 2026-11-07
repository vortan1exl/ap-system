"""Web views for the works app.

Routes (MINI_CONTRACT):
- ``GET /works/``                -- «Мои работы» (student: own; teacher/staff:
                                    permitted list);
- ``GET/POST /works/new/``       -- upload form (students and staff; teachers
                                    are redirected to their cabinet on GET and
                                    get 403 on POST);
- ``GET /works/<uuid>/``         -- work card (context keys per contract);
- ``GET /teacher/works/``        -- teacher/staff list with ``surname``,
                                    ``status``, ``group`` filters.

Access rules: anonymous browser -> login redirect; student sees only own
works; teacher sees works of groups in ``user.teaches``; staff sees all;
foreign/unknown work -> 404; forbidden role action -> 403.
"""
from __future__ import annotations

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import ObjectDoesNotExist, PermissionDenied
from django.http import Http404
from django.shortcuts import redirect, render
from django.views.decorators.http import require_GET, require_http_methods

from accounts.models import StudyGroup
from works.forms import UploadWorkForm
from works.models import Work
from works.services.extraction import ExtractError
from works.services.listing import filter_works, parse_filters
from works.services.uploads import normalize_kind, process_upload


def _is_teacher_like(user) -> bool:
    """Teacher or staff (matches the role_info context processor)."""
    return bool(getattr(user, "is_teacher", False) or getattr(user, "is_staff_role", False))


def _can_upload(user) -> bool:
    """Students submit works; staff may also upload; teachers may not."""
    return bool(getattr(user, "is_student", False) or getattr(user, "is_staff_role", False))


def _build_upload_form(request) -> UploadWorkForm:
    """Build a bound form suitable for re-rendering after a failed POST."""
    data = request.POST.copy()
    if not data.get("title"):
        data["title"] = ""
    if not data.get("discipline"):
        data["discipline"] = ""
    raw_kind = (data.get("kind") or "").strip()
    if not raw_kind:
        data["kind"] = Work.Kind.REFERAT
    else:
        try:
            data["kind"] = normalize_kind(raw_kind)
        except ExtractError:
            # Keep the submitted value; the user-facing error comes from `error`.
            pass
    return UploadWorkForm(data, request.FILES)


@login_required
@require_GET
def works_list(request):
    """«Мои работы»: student's own works; teacher/staff see permitted works."""
    user = request.user
    works = filter_works(user, {})
    context = {
        "works": works,
        "is_teacher": _is_teacher_like(user),
        "role": user.role,
        "is_staff_role": bool(user.is_staff_role),
    }
    return render(request, "works/list.html", context)


@login_required
@require_http_methods(["GET", "POST"])
def works_upload(request):
    """Upload page: GET shows the form, POST validates/extracts/check and 302s."""
    user = request.user
    if not _can_upload(user):
        if request.method == "GET":
            messages.info(request, "Загрузка работы доступна только студентам.")
            return redirect("teacher_works")
        raise PermissionDenied("Загрузка работы доступна только студентам.")

    if request.method == "POST":
        form = _build_upload_form(request)
        try:
            work = process_upload(
                request.FILES.get("file"),
                author=user,
                title=request.POST.get("title", ""),
                kind=request.POST.get("kind", ""),
                discipline=request.POST.get("discipline", ""),
            )
        except ExtractError as exc:
            context = {"form": form, "error": exc.message}
            return render(request, "works/upload.html", context, status=exc.http_status)

        messages.success(request, "Работа загружена")
        if work.status == Work.Status.FAILED:
            messages.warning(
                request,
                work.error_message or "Не удалось выполнить проверку работы.",
            )
        return redirect("work_detail", work_id=work.id)

    form = UploadWorkForm()
    return render(request, "works/upload.html", {"form": form, "error": ""})


@login_required
@require_GET
def work_detail(request, work_id):
    """Work card.  Foreign/unknown works are 404 for everyone but staff."""
    user = request.user
    try:
        work = Work.objects.select_related(
            "author", "group", "check", "decision"
        ).get(pk=work_id)
    except (Work.DoesNotExist, ValueError, TypeError):
        raise Http404("Работа не найдена")
    if not user.can_view_work(work):
        raise Http404("Работа не найдена")

    fragments = list(work.fragments.all().order_by("ordinal", "id"))

    try:
        decision = work.decision
    except ObjectDoesNotExist:
        decision = None
    decision_label = (
        decision.get_decision_display() if decision is not None else "Ожидает решения"
    )
    # Avoid repeated reverse-OneToOne queries from the template/property.
    work.decision_label = decision_label

    # Latest delivery for the current decision revision (UI shows its state
    # when present, silently omits otherwise).
    delivery = work.deliveries.order_by("-revision", "-created_at").first()
    # ``Delivery`` has related_name="deliveries", so ``Work`` has no ``delivery``
    # model attribute.  The detail template may resolve ``work.delivery`` in a
    # strict ``{% with %}``/filter-argument lookup (which raises on a missing
    # attribute); expose the latest delivery on the instance as a fallback.
    work.delivery = delivery

    is_teacher = _is_teacher_like(user)
    can_decide = bool(user.can_decide_work(work))
    context = {
        "work": work,
        "fragments": fragments,
        "is_teacher": is_teacher,
        "can_decide": can_decide,
        "extracted_text": work.extracted_text,
        "decision": decision,
        "decision_label": decision_label,
        "report_url": f"/works/{work.id}/report/",
        "pdf_url": f"/works/{work.id}/report.pdf",
        "delivery": delivery,
        "role": user.role,
        "is_staff_role": bool(user.is_staff_role),
    }
    return render(request, "works/detail.html", context)


@login_required
@require_GET
def teacher_works(request):
    """«Работы студентов»: works of the teacher's groups with GET filters."""
    user = request.user
    if not _is_teacher_like(user):
        raise PermissionDenied("Раздел доступен только преподавателям.")

    filters = parse_filters(request.GET)
    works = filter_works(user, filters)

    if user.is_staff_role:
        groups = StudyGroup.objects.all().order_by("code")
    else:
        groups = user.teaches.all().order_by("code")

    context = {
        "works": works,
        "filters": filters,
        "groups": groups,
        "status_choices": Work.STATUS_CHOICES,
        "is_teacher": True,
        "role": user.role,
        "is_staff_role": bool(user.is_staff_role),
    }
    return render(request, "works/teacher_list.html", context)
