"""Shared work-listing/filter logic for the web cabinet and the JSON API.

Both surfaces must expose exactly the same records and the same filters
(MINI_CONTRACT: "Интерфейс и API используют одни сервисы и одни ограничения
выборки").  Access scoping itself lives in ``accounts.User.visible_works`` /
``can_view_work`` / ``can_decide_work``.
"""
from __future__ import annotations

import math

from django.db.models import Q

from accounts.models import StudyGroup
from works.models import Work

VALID_STATUSES = {code for code, _label in Work.STATUS_CHOICES}


def parse_filters(params) -> dict:
    """Read ``surname`` / ``status`` / ``group`` query params into a dict."""
    return {
        "surname": (params.get("surname") or "").strip(),
        "status": (params.get("status") or "").strip(),
        "group": (params.get("group") or "").strip(),
    }


def author_display_name(author) -> str:
    """Full name when present, otherwise username."""
    full = (author.get_full_name() or "").strip()
    return full or (author.username or "").strip()


def author_matches_surname(author, surname: str) -> bool:
    """Case-insensitive substring match over the author's name parts.

    Done in Python on purpose: SQLite's ``LIKE``/``icontains`` is only
    case-insensitive for ASCII, so Cyrillic «тестов» would not find «Тестов».
    The permitted record set is already narrowed by SQL (role/group/status/
    group filters); only the surname predicate runs here.
    """
    needle = (surname or "").strip().casefold()
    if not needle:
        return True
    first = (author.first_name or "").strip()
    last = (author.last_name or "").strip()
    full = " ".join(part for part in (last, first) if part)
    full_rev = " ".join(part for part in (first, last) if part)
    candidates = [
        first,
        last,
        full,
        full_rev,
        (author.get_full_name() or "").strip(),
        (author.username or "").strip(),
    ]
    return any(needle in value.casefold() for value in candidates if value)


def _resolve_group_for_user(user, group_value: str):
    """Return a StudyGroup the user may filter by, or None when not allowed.

    Accepts the group ``code`` (e.g. ``"6233"``) or a numeric id; groups not
    taught by a teacher are not resolvable for that teacher (foreign filter
    -> empty list, never leaks other groups' works).
    """
    value = (group_value or "").strip()
    if not value:
        return None
    if user.is_staff_role:
        candidates = StudyGroup.objects.all()
    elif getattr(user, "is_teacher", False):
        candidates = user.teaches.all()
    else:
        # Student: only groups present in their own visible works (or their
        # own study group), so filtering by a foreign group yields empty.
        own_group_ids = set(
            user.visible_works()
            .exclude(group__isnull=True)
            .values_list("group_id", flat=True)
        )
        study_group_id = getattr(user, "study_group_id", None)
        if study_group_id:
            own_group_ids.add(study_group_id)
        candidates = StudyGroup.objects.filter(pk__in=own_group_ids)
    match = candidates.filter(code=value).first()
    if match is None and value.isdigit():
        match = candidates.filter(pk=int(value)).first()
    return match


def filter_works(user, filters: dict | None = None) -> list:
    """Return permitted works matching the filters, newest first.

    ``filters`` keys: ``surname``, ``status``, ``group``.  Role scoping comes
    from ``user.visible_works()``.  Unknown status/group values yield an empty
    list rather than an error; surname matching is case-insensitive (Cyrillic
    safe) over first/last/full name and username.
    """
    filters = filters or {}
    queryset = (
        user.visible_works()
        .select_related("author", "group", "check", "decision")
        .order_by("-created_at", "-id")
    )

    status = (filters.get("status") or "").strip()
    if status:
        if status in VALID_STATUSES:
            queryset = queryset.filter(status=status)
        else:
            queryset = queryset.none()

    group_value = (filters.get("group") or "").strip()
    if group_value:
        group = _resolve_group_for_user(user, group_value)
        if group is None:
            queryset = queryset.none()
        else:
            queryset = queryset.filter(group=group)

    works = list(queryset)

    surname = (filters.get("surname") or "").strip()
    if surname:
        works = [w for w in works if author_matches_surname(w.author, surname)]
    return works


def paginate_items(items: list, page: int, page_size: int) -> tuple[list, dict]:
    """Slice ``items`` for a 1-based page; returns ``(page_items, meta)``."""
    total = len(items)
    pages = math.ceil(total / page_size) if total else 0
    start = (page - 1) * page_size
    end = start + page_size
    page_items = items[start:end] if start < total else []
    return page_items, {
        "count": total,
        "page": page,
        "page_size": page_size,
        "pages": pages,
        "has_next": bool(pages) and page < pages,
        "has_previous": page > 1 and page <= max(pages, 1),
    }


__all__ = [
    "VALID_STATUSES",
    "parse_filters",
    "author_display_name",
    "author_matches_surname",
    "filter_works",
    "paginate_items",
]
