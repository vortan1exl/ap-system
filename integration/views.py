"""Optional staff-only views for the integration app.

``/integration/journal/`` shows the SQLite journal written by the standalone
mock university IS (``integration/mock_server.py``) to staff users only.

Security notes:
  * only authenticated staff/superusers may open the page; a student or a
    non-staff teacher gets 403, an anonymous visitor is redirected to login
    (contract: «Не выдавай студенту журнал ИС»);
  * the journal is opened read-only (SQLite URI ``mode=ro``) and contains only
    the six-key delivery snapshots (no work text);
  * the journal path is resolved the same way the mock resolves
    ``MOCK_IS_JOURNAL`` (env or default ``mock_is/journal.sqlite3`` under the
    project root); if the stand has not run yet the page shows an empty state.
"""
from __future__ import annotations

import logging
import os
import sqlite3
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from django.conf import settings
from django.contrib.auth.views import redirect_to_login
from django.shortcuts import render

from works.models import format_basis_points

from .services import state_label

logger = logging.getLogger(__name__)

JOURNAL_TEMPLATE = "reports/journal.html"
DEFAULT_JOURNAL_RELATIVE = Path("mock_is") / "journal.sqlite3"


def _journal_path() -> Path:
    raw = (os.environ.get("MOCK_IS_JOURNAL") or "").strip()
    base = Path(getattr(settings, "BASE_DIR", Path(__file__).resolve().parent.parent))
    if not raw:
        return (base / DEFAULT_JOURNAL_RELATIVE).resolve()
    path = Path(raw).expanduser()
    if not path.is_absolute():
        path = base / path
    return path.resolve()


def _samara_display(value) -> str:
    """Format an ISO timestamp (UTC or offset-aware) in Samara local time."""
    if not value:
        return ""
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        tz_name = getattr(settings, "TIME_ZONE", None) or "Europe/Samara"
        return dt.astimezone(ZoneInfo(tz_name)).strftime("%d.%m.%Y %H:%M:%S")
    except Exception:
        return str(value)


def _uniqueness_display(value):
    if value is None:
        return ""
    try:
        return format_basis_points(int(round(float(value) * 100)))
    except (TypeError, ValueError):
        return ""


def _read_journal(path: Path):
    """Read committed rows from the mock journal; [] if missing/unreadable."""
    if not path.exists():
        return []
    try:
        uri = f"file:{path.as_posix()}?mode=ro"
        conn = sqlite3.connect(uri, uri=True, timeout=5.0)
        conn.row_factory = sqlite3.Row
        try:
            rows = conn.execute(
                "SELECT id, idempotency_key, work_id, revision, decision, "
                "uniqueness, borrowed, checked_at, received_at, response_code, "
                "duplicates, last_duplicate_at FROM results ORDER BY id ASC"
            ).fetchall()
        finally:
            conn.close()
    except sqlite3.Error:
        logger.exception("Не удалось прочитать журнал тестовой ИС %s", path)
        return []
    journal = []
    for row in rows:
        journal.append(
            {
                "id": row["id"],
                "idempotency_key": row["idempotency_key"],
                "work_id": row["work_id"],
                "revision": row["revision"],
                "decision": row["decision"],
                "decision_display": (
                    "Допущена к защите"
                    if row["decision"] == "admitted"
                    else "На доработку"
                    if row["decision"] == "revision_required"
                    else row["decision"]
                ),
                "uniqueness": row["uniqueness"],
                "uniqueness_display": _uniqueness_display(row["uniqueness"]),
                "borrowed": row["borrowed"],
                "borrowed_display": _uniqueness_display(row["borrowed"]),
                "checked_at": row["checked_at"],
                "checked_at_display": _samara_display(row["checked_at"]),
                "received_at": row["received_at"],
                "received_at_display": _samara_display(row["received_at"]),
                "response_code": row["response_code"],
                "duplicates": row["duplicates"],
                "last_duplicate_at": row["last_duplicate_at"],
                "last_duplicate_display": _samara_display(row["last_duplicate_at"]),
            }
        )
    return journal


def _is_staff(user) -> bool:
    return bool(
        getattr(user, "is_authenticated", False)
        and (
            getattr(user, "is_staff_role", False)
            or getattr(user, "is_staff", False)
            or getattr(user, "is_superuser", False)
        )
    )


def journal_view(request):
    """Staff-only journal of the mock university IS."""
    if not request.user.is_authenticated:
        return redirect_to_login(request.get_full_path(), settings.LOGIN_URL)
    if not _is_staff(request.user):
        return render(
            request,
            "reports/error.html",
            {
                "error_title": "Доступ запрещён",
                "error_message": (
                    "Журнал тестовой информационной системы доступен только "
                    "сотрудникам (staff)."
                ),
                "error_status": 403,
                "back_url": "/works/",
                "back_label": "Мои работы",
                "work": None,
            },
            status=403,
        )
    path = _journal_path()
    rows = _read_journal(path)
    context = {
        "journal": rows,
        "journal_path": str(path),
        "journal_exists": path.exists(),
        "state_labels": {
            "delivered": state_label("delivered"),
            "pending": state_label("pending"),
            "failed": state_label("failed"),
        },
        "back_url": "/teacher/works/",
        "back_label": "К работам студентов",
    }
    return render(request, JOURNAL_TEMPLATE, context)
