"""Report builder, decision workflow and delivery snapshot helpers.

Single source of truth for the report object consumed by the HTML screen, the
JSON API and the PDF renderer (see docs/MINI_CONTRACT.md and the lead's
deliverable notes).

Report dict keys
----------------
Required by the mini-contract:
    work_id, title, student_name, group_code, checked_at, checked_at_iso,
    uniqueness_bp, borrowed_bp, uniqueness, borrowed, uniqueness_display,
    borrowed_display, search_area, sources, matches, included_matches,
    excluded_matches, highlight_segments, algorithm_version, source_snapshot

Units / conventions (documented so every consumer agrees):
    * ``uniqueness_bp`` / ``borrowed_bp`` / ``source.share_bp`` are basis
      points: 1 bp = 0.01 %, the whole work is 10000 bp.
    * ``uniqueness`` / ``borrowed`` / ``source.share_percent`` are numeric
      percentages: ``bp / 100.0`` (e.g. 7800 -> 78.0).
    * ``*_display`` are human strings in the Russian UI style produced by
      ``works.models.format_basis_points`` (7800 -> "78%", 7833 -> "78.33%").
    * ``checked_at`` is the local Samara wall-clock string
      "DD.MM.YYYY HH:MM"; ``checked_at_iso`` is the same instant as ISO-8601
      with the Samara offset (e.g. "2026-12-19T01:20:00+04:00").
    * Invariant: sum(source.share_bp for sources) + uniqueness_bp == 10000.
      Sources are aggregated from included matches only; if the stored
      ``source_share_bp`` values do not add up to ``borrowed_bp`` (e.g. a
      source-index edge case), the builder deterministically re-allocates
      ``borrowed_bp`` proportionally to covered work tokens so the invariant
      always holds.
    * ``matches`` lists *all* matches (included and excluded) ordered by
      work_start so the JSON API shows the full picture; templates/PDF that
      only present accounted matches iterate ``included_matches``. Each match
      carries ``included`` and a 1-based ``citation_number`` for included
      ones (``None`` for excluded).
    * ``highlight_segments`` split the FULL original ``work.extracted_text``
      at the character ranges of included matches (token offsets come from
      ``matching.tokens.tokenize``). Each segment is
      ``{text, kind, match_id, source_code, citation_number}`` where ``kind``
      is ``"exact"`` / ``"paraphrase"`` for highlighted text and ``""`` for
      plain text; ``match_id`` is the DB id of the owning Match (anchor target
      ``#match-<id>``) or ``None`` for plain text. Templates must output
      ``seg.text`` through normal Django autoescaping (never ``|safe``).

Decision / delivery conventions:
    * ``save_decision`` returns a ``Decision`` instance with the freshly
      fetched Delivery attached as ``decision._delivery`` (not a model field).
    * Delivery snapshot (exactly six keys, no work text):
        {work_id (str), uniqueness, borrowed, checked_at (ISO Samara),
         decision, revision}
      where uniqueness/borrowed are numeric percentages matching the report.
"""
from __future__ import annotations

import logging
import re
from collections import namedtuple
from fractions import Fraction
from urllib.parse import quote
from zoneinfo import ZoneInfo

from django.conf import settings
from django.core.exceptions import ObjectDoesNotExist
from django.db import transaction
from django.urls import NoReverseMatch, reverse
from django.utils import timezone as dj_timezone

from works.models import (
    Decision,
    Delivery,
    Work,
    format_basis_points,
)

logger = logging.getLogger(__name__)

SEARCH_AREA = "Локальная база источников"
DEFAULT_TIME_ZONE = "Europe/Samara"
DECISION_VALUES = tuple(value for value, _label in Decision.DECISION_CHOICES)

# Report availability/decision error protocol shared with the views.
# ``code`` is the machine-readable code for JSON ``{code, message}`` and
# ``status`` is the HTTP status to answer with.
class ReportError(Exception):
    """Base error for report/decision operations with an HTTP mapping."""

    def __init__(self, message: str, *, code: str = "report_error", status: int = 400):
        super().__init__(message)
        self.message = message
        self.code = code
        self.status = status


class ReportNotAvailable(ReportError):
    """Report/PDF requested before the work reached status ``checked``."""

    def __init__(
        self,
        message: str = "Отчёт доступен только после завершения проверки работы.",
        *,
        code: str = "not_checked",
        status: int = 409,
    ):
        super().__init__(message, code=code, status=status)


class DecisionError(ReportError):
    """Base error for saving a teacher's decision."""


class DecisionForbidden(DecisionError):
    def __init__(
        self,
        message: str = "Сохранять решение может только преподаватель группы или сотрудник.",
    ):
        super().__init__(message, code="forbidden", status=403)


class DecisionNotAvailable(DecisionError):
    def __init__(
        self,
        message: str = "Решение можно сохранить только после завершения проверки работы.",
    ):
        super().__init__(message, code="not_checked", status=409)


class InvalidDecision(DecisionError):
    def __init__(
        self,
        message: str = (
            "Недопустимое значение решения. Допустимо: «Допущена к защите» "
            "(admitted) или «На доработку» (revision_required)."
        ),
    ):
        super().__init__(message, code="invalid_decision", status=400)


# ---------------------------------------------------------------------------
# Small shared helpers
# ---------------------------------------------------------------------------
def _local_tz():
    """Europe/Samara timezone from settings (explicit, not the active tz)."""
    name = getattr(settings, "TIME_ZONE", None) or DEFAULT_TIME_ZONE
    try:
        return ZoneInfo(name)
    except Exception:  # pragma: no cover - invalid tz in a broken deployment
        return ZoneInfo(DEFAULT_TIME_ZONE)


def _to_local(dt):
    if dt is None:
        return None
    if dj_timezone.is_naive(dt):
        dt = dj_timezone.make_aware(dt, ZoneInfo("UTC"))
    return dt.astimezone(_local_tz())


def format_local_datetime(dt) -> str:
    """Format an aware/naive datetime in Samara local time: DD.MM.YYYY HH:MM."""
    local = _to_local(dt)
    if local is None:
        return ""
    return local.strftime("%d.%m.%Y %H:%M")


def local_iso(dt) -> str:
    """ISO-8601 of an instant in Samara time, e.g. 2026-12-19T01:20:00+04:00."""
    local = _to_local(dt)
    if local is None:
        return ""
    return local.isoformat(timespec="seconds")


def _related(work, attr):
    """Return a reverse OneToOne related object or None if it does not exist."""
    if work is None:
        return None
    try:
        return getattr(work, attr)
    except ObjectDoesNotExist:
        return None


def checked_at_datetime(work, check=None):
    """Instant the check was completed (fallback: status change / creation)."""
    if check is None and work is not None:
        check = _related(work, "check")
    dt = getattr(check, "finished_at", None) if check is not None else None
    if dt is None and work is not None:
        dt = getattr(work, "status_changed_at", None) or getattr(work, "created_at", None)
    return dt


def checked_at_iso(work, check=None):
    return local_iso(checked_at_datetime(work, check))


def _unavailable_message(work) -> str:
    if work is not None and work.status == Work.Status.FAILED:
        detail = (work.error_message or "").strip()
        message = "Отчёт недоступен: проверка работы завершилась ошибкой."
        if detail:
            message += f" {detail}"
        return message
    return "Отчёт доступен только после завершения проверки работы."


def _student_display_name(user) -> str:
    """Russian ФИО order: «Фамилия Имя» (fallback to full name / username)."""
    if user is None:
        return ""
    last = (user.last_name or "").strip()
    first = (user.first_name or "").strip()
    if last and first:
        return f"{last} {first}"
    full = (user.get_full_name() or "").strip()
    if full:
        return full
    return (getattr(user, "display_name", "") or user.username or "").strip()


# ---------------------------------------------------------------------------
# Tokenization for highlight ranges
# ---------------------------------------------------------------------------
_FALLBACK_TOKEN_RE = re.compile(r"[^\W_]+(?:-[^\W_]+)*")
_FallbackToken = namedtuple("_FallbackToken", "start end raw norm")


def tokenize_work_text(text: str):
    """Tokenize the original work text using ``matching.tokens.tokenize``.

    ``matching.tokens`` is the shared implementation from the contract. A
    minimal contract-compatible fallback (Unicode letters/digits with
    internal hyphens, offsets in the original text) keeps the report usable
    if the matching module is temporarily unavailable; when the shared module
    is importable it is always preferred.
    """
    text = text or ""
    try:
        from matching.tokens import tokenize as shared_tokenize
    except Exception:  # pragma: no cover - only before matching lands
        shared_tokenize = None
    if shared_tokenize is not None:
        try:
            return list(shared_tokenize(text))
        except Exception:  # pragma: no cover - defensive
            logger.exception("matching.tokens.tokenize упал; используется резервный токенизатор")
    tokens = []
    for match in _FALLBACK_TOKEN_RE.finditer(text):
        raw = match.group(0)
        tokens.append(
            _FallbackToken(
                start=match.start(),
                end=match.end(),
                raw=raw,
                norm=raw.lower(),
            )
        )
    return tokens


# ---------------------------------------------------------------------------
# Source share aggregation
# ---------------------------------------------------------------------------
def allocate_basis_points(total_bp: int, weights: dict) -> dict:
    """Deterministically split ``total_bp`` basis points by ``weights``.

    Largest-remainder method (Hamilton): integer floors first, then leftover
    units go to the largest fractional remainders, ties broken by source code
    ascending. Exactly ``total_bp`` units are always distributed when there is
    at least one code. Used for the report fallback and testable on its own.
    """
    codes = sorted(weights.keys())
    if not codes:
        return {}
    total_bp = max(0, int(total_bp))
    clean_weights = {code: max(0, int(weights.get(code, 0) or 0)) for code in codes}
    denom = sum(clean_weights.values())
    if denom <= 0:
        clean_weights = {code: 1 for code in codes}
        denom = len(codes)
    floors = {}
    remainders = {}
    for code in codes:
        exact = Fraction(total_bp * clean_weights[code], denom)
        base = exact.numerator // exact.denominator
        floors[code] = base
        remainders[code] = exact - base
    leftover = total_bp - sum(floors.values())
    order = sorted(codes, key=lambda code: (-remainders[code], code))
    for code in order[:leftover]:
        floors[code] += 1
    return floors


def _aggregate_sources(included_matches, borrowed_bp):
    """Aggregate per-source shares (basis points) from included matches.

    Returns (shares_by_code, covered_tokens_by_code, source_by_code).
    Stored ``source_share_bp`` values are summed per source code; if their
    total does not equal ``borrowed_bp`` the builder re-allocates
    ``borrowed_bp`` proportionally to covered work tokens so that
    sum(shares) + uniqueness_bp == 10000 always holds.
    """
    share_by_code = {}
    covered_by_code = {}
    source_by_code = {}
    for match in included_matches:
        source = match.source_version.source
        code = source.code
        source_by_code[code] = source
        share_by_code[code] = share_by_code.get(code, 0) + max(
            0, int(match.source_share_bp or 0)
        )
        covered_by_code[code] = covered_by_code.get(code, 0) + max(
            0, int(match.work_end) - int(match.work_start)
        )
    if not share_by_code:
        return {}, {}, {}
    stored_total = sum(share_by_code.values())
    if stored_total == borrowed_bp:
        shares = share_by_code
    else:
        # Reconcile to keep the 100 % invariant regardless of index edge cases.
        shares = allocate_basis_points(borrowed_bp, covered_by_code)
    return shares, covered_by_code, source_by_code


def _is_local_url(url: str) -> bool:
    value = (url or "").strip()
    if not value:
        return True
    lower = value.lower()
    return lower.startswith("local://") or not (
        lower.startswith("http://") or lower.startswith("https://")
    )


def _source_link_url(code: str, url: str) -> str:
    """URL for the source title link: gated local route or external http(s)."""
    value = (url or "").strip()
    lower = value.lower()
    if lower.startswith("http://") or lower.startswith("https://"):
        return value
    try:
        return reverse("source_view", args=[code])
    except NoReverseMatch:  # pragma: no cover - URLconf not loaded
        return f"/sources/{quote(code, safe='')}/"


# ---------------------------------------------------------------------------
# Highlight segments
# ---------------------------------------------------------------------------
def _match_char_range(match, tokens, text_len: int):
    """Character interval [start, end) of a match in the original work text."""
    start_token = int(match.work_start or 0)
    end_token = int(match.work_end or 0)
    count = len(tokens)
    if count == 0 or start_token < 0 or end_token <= start_token or start_token >= count:
        return None
    end_token = min(end_token, count)
    start = max(0, min(int(tokens[start_token].start), text_len))
    end = max(start, min(int(tokens[end_token - 1].end), text_len))
    if end <= start:
        return None
    return start, end


def build_highlight_segments(text, included_matches, tokens, citation_numbers=None):
    """Split the full original text at the character ranges of included matches.

    Returns a list of ``{text, kind, match_id, source_code, citation_number}``
    dicts whose concatenated ``text`` equals the original text exactly.
    Included matches are disjoint by contract; if a malformed input overlaps,
    later ranges are clipped at the previous cursor so segments never overlap
    and never lose characters. Plain (unmatched) text has ``kind == ""`` and
    ``match_id is None``.
    """
    text = text or ""
    if not text:
        return []
    citation_numbers = citation_numbers or {}
    spans = []
    for match in included_matches:
        char_range = _match_char_range(match, tokens, len(text))
        if char_range is None:
            continue
        spans.append((char_range[0], char_range[1], match))
    spans.sort(key=lambda item: (item[0], item[1]))

    segments = []
    cursor = 0
    for start, end, match in spans:
        if start < cursor:
            start = cursor
        if end <= start:
            continue
        if start > cursor:
            segments.append(
                {
                    "text": text[cursor:start],
                    "kind": "",
                    "match_id": None,
                    "source_code": "",
                    "citation_number": None,
                }
            )
        segments.append(
            {
                "text": text[start:end],
                "kind": match.kind,
                "match_id": match.id,
                "source_code": match.source_version.source.code,
                "citation_number": citation_numbers.get(match.id),
            }
        )
        cursor = end
    if cursor < len(text):
        segments.append(
            {
                "text": text[cursor:],
                "kind": "",
                "match_id": None,
                "source_code": "",
                "citation_number": None,
            }
        )
    return segments


def _similarity_percent(value):
    """Numeric similarity percentage from a 0..1 Dice score (or 0..100 input)."""
    if value is None:
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if number <= 1.0:
        number *= 100.0
    return round(number, 1)


def _similarity_display(value) -> str:
    """Human similarity string (e.g. "85%") or "" when not available."""
    percent = _similarity_percent(value)
    if percent is None:
        return ""
    return format_basis_points(int(round(percent * 100)))


# ---------------------------------------------------------------------------
# Report object
# ---------------------------------------------------------------------------
def build_report(work) -> dict:
    """Build the shared report dict for a checked work.

    Access control is intentionally NOT performed here (it belongs to the
    views). Raises ``ReportNotAvailable`` (HTTP 409) if the work has not been
    checked or has no Check row.
    """
    if work is None:
        raise ReportNotAvailable("Работа не найдена.", code="not_found", status=404)
    check = _related(work, "check")
    if work.status != Work.Status.CHECKED or check is None:
        raise ReportNotAvailable(_unavailable_message(work))

    all_matches = list(
        check.matches.select_related("source_version__source").order_by(
            "work_start", "source_start", "id"
        )
    )
    included_models = [match for match in all_matches if match.included]

    citation_numbers = {
        match.id: number for number, match in enumerate(included_models, start=1)
    }

    borrowed_bp = max(0, min(10000, int(check.borrowed_bp or 0)))
    if not included_models:
        # No accounted matches -> nothing can be attributed to sources, so the
        # report is normalised to 0 borrowed / 100 % unique even if a stale
        # Check row (e.g. a source version was deleted, cascading its matches)
        # still carries a nonzero borrowed_bp. This keeps the invariant
        # sum(source shares) + uniqueness_bp == 10000 true in every case.
        borrowed_bp = 0
    uniqueness_bp = 10000 - borrowed_bp

    shares, _covered, source_by_code = _aggregate_sources(
        included_models, borrowed_bp
    )
    # Guard: aggregation always yields exactly borrowed_bp when sources exist.
    if shares and sum(shares.values()) != borrowed_bp:
        shares = allocate_basis_points(
            borrowed_bp,
            {
                code: sum(
                    max(0, int(m.work_end) - int(m.work_start))
                    for m in included_models
                    if m.source_version.source.code == code
                )
                for code in shares
            },
        )

    source_counts = {}
    for match in included_models:
        code = match.source_version.source.code
        source_counts[code] = source_counts.get(code, 0) + 1

    sources = []
    for code in sorted(shares.keys(), key=lambda c: (-shares[c], c)):
        source = source_by_code.get(code)
        title = source.title if source is not None else code
        url = source.url if source is not None else ""
        share_bp = int(shares[code])
        sources.append(
            {
                "code": code,
                "title": title,
                "url": url,
                "share_bp": share_bp,
                "share_percent": share_bp / 100.0,
                "share_display": format_basis_points(share_bp),
                "is_local": _is_local_url(url),
                "link_url": _source_link_url(code, url),
                "match_count": source_counts.get(code, 0),
            }
        )

    matches = []
    for match in all_matches:
        source = match.source_version.source
        similarity = match.similarity
        matches.append(
            {
                "id": match.id,
                "kind": match.kind,
                "kind_display": match.get_kind_display(),
                "source_code": source.code,
                "source_title": source.title,
                "source_url": source.url,
                "work_span": [int(match.work_start), int(match.work_end)],
                "source_span": [int(match.source_start), int(match.source_end)],
                "work_quote": match.work_quote or "",
                "source_quote": match.source_quote or "",
                "included": bool(match.included),
                "similarity": float(similarity) if similarity is not None else None,
                "similarity_percent": _similarity_percent(similarity),
                "similarity_display": _similarity_display(similarity),
                "source_share_bp": int(match.source_share_bp or 0),
                "citation_number": citation_numbers.get(match.id),
            }
        )
    included_matches = [item for item in matches if item["included"]]
    excluded_matches = [item for item in matches if not item["included"]]

    text = work.extracted_text or ""
    tokens = tokenize_work_text(text)
    highlight_segments = build_highlight_segments(
        text, included_models, tokens, citation_numbers
    )

    author = work.author
    group = work.group
    student_name = _student_display_name(author)
    group_code = group.code if group is not None else ""
    checked_dt = checked_at_datetime(work, check)
    checked_at = format_local_datetime(checked_dt)
    checked_at_iso_value = local_iso(checked_dt)

    work_created_at = local_iso(getattr(work, "created_at", None))
    work_payload = {
        "id": str(work.pk),
        "title": work.title,
        "kind": work.kind,
        "kind_display": work.kind_display,
        "discipline": work.discipline or "",
        "file_name": work.file_name,
        "file_format": work.file_format,
        "status": work.status,
        "status_display": work.status_display,
        "created_at": work_created_at,
        "created_at_display": format_local_datetime(getattr(work, "created_at", None)),
        "checked_at": checked_at,
        "checked_at_iso": checked_at_iso_value,
        "char_count": work.char_count,
        "page_count": work.page_count,
        "page_count_estimated": bool(work.page_count_estimated),
    }
    student_payload = {
        "name": student_name,
        "full_name": (author.get_full_name() or "").strip() if author is not None else "",
        "username": author.username if author is not None else "",
        "group_code": group_code,
    }

    report = {
        "work_id": str(work.pk),
        "title": work.title,
        "file_name": work.file_name,
        "kind": work.kind,
        "kind_display": work.kind_display,
        "discipline": work.discipline or "",
        "student_name": student_name,
        "student_username": author.username if author is not None else "",
        "group_code": group_code,
        "checked_at": checked_at,
        "checked_at_iso": checked_at_iso_value,
        "uniqueness_bp": uniqueness_bp,
        "borrowed_bp": borrowed_bp,
        "uniqueness": uniqueness_bp / 100.0,
        "borrowed": borrowed_bp / 100.0,
        "uniqueness_display": format_basis_points(uniqueness_bp),
        "borrowed_display": format_basis_points(borrowed_bp),
        "search_area": SEARCH_AREA,
        "sources": sources,
        "matches": matches,
        "included_matches": included_matches,
        "excluded_matches": excluded_matches,
        "highlight_segments": highlight_segments,
        "algorithm_version": check.algorithm_version or "",
        "source_snapshot": check.source_snapshot or [],
        "tokens_n": int(check.tokens_n or 0),
        "covered_c": int(check.covered_c or 0),
        "student": student_payload,
        "work": work_payload,
    }
    return report


# ---------------------------------------------------------------------------
# Delivery snapshot (used by save_decision / integration)
# ---------------------------------------------------------------------------
def build_delivery_snapshot(work, decision) -> dict:
    """Snapshot sent to the mock IS: exactly six keys, no work text.

    ``{work_id (str), uniqueness, borrowed, checked_at (ISO Samara),
    decision, revision}``. ``uniqueness``/``borrowed`` are numeric percentages
    (bp / 100.0), identical to the report's ``uniqueness``/``borrowed``.
    """
    check = _related(work, "check")
    borrowed_bp = max(0, min(10000, int(getattr(check, "borrowed_bp", 0) or 0)))
    uniqueness_bp = 10000 - borrowed_bp
    return {
        "work_id": str(work.pk),
        "uniqueness": uniqueness_bp / 100.0,
        "borrowed": borrowed_bp / 100.0,
        "checked_at": checked_at_iso(work, check),
        "decision": decision.decision,
        "revision": int(decision.revision),
    }


# ---------------------------------------------------------------------------
# Decision workflow
# ---------------------------------------------------------------------------
def _actor_is_staff(teacher, actor_is_staff=False) -> bool:
    if actor_is_staff:
        return True
    return bool(
        getattr(teacher, "is_staff_role", False)
        or getattr(teacher, "is_staff", False)
        or getattr(teacher, "is_superuser", False)
    )


def can_decide(work, teacher, actor_is_staff=False) -> bool:
    """Permission rule used by ``save_decision`` (mirrors User.can_decide_work)."""
    if work is None or teacher is None:
        return False
    if _actor_is_staff(teacher, actor_is_staff):
        return True
    if not getattr(teacher, "is_authenticated", True):
        return False
    try:
        if teacher.is_teacher and work.group_id is not None:
            return teacher.teaches.filter(pk=work.group_id).exists()
    except Exception:  # pragma: no cover - defensive for odd user objects
        return False
    return False


def _clean_comment(comment) -> str:
    if comment is None:
        return ""
    return str(comment).strip()


def _attempt_delivery(delivery_id) -> None:
    """Best-effort delivery after commit; never raises into the decision flow."""
    try:
        delivery = Delivery.objects.get(pk=delivery_id)
    except Delivery.DoesNotExist:
        return
    try:
        from integration import services as integration_services

        integration_services.create_or_deliver(delivery)
    except Exception:
        logger.exception(
            "Не удалось отправить доставку %s в тестовую ИС; она остаётся в ожидании",
            delivery_id,
        )
        try:
            Delivery.objects.filter(pk=delivery_id).update(
                state=Delivery.State.PENDING
            )
        except Exception:  # pragma: no cover - DB unavailable
            logger.exception("Не удалось пометить доставку %s ожидающей", delivery_id)


def save_decision(
    work, teacher, decision, comment="", actor_is_staff=False
) -> Decision:
    """Save or update the teacher's decision for a checked work.

    Rules (MINI_CONTRACT + lead notes):
      * only a teacher of the work's group, or staff (``actor_is_staff=True``
        or a staff user object), may save -> ``DecisionForbidden`` (403);
      * only a ``checked`` work -> ``DecisionNotAvailable`` (409);
      * ``decision`` must be ``admitted`` or ``revision_required`` ->
        ``InvalidDecision`` (400);
      * identical repeat (same decision and same stripped comment) returns the
        existing Decision with the same revision and creates NO new Delivery;
      * a changed decision/comment increments ``revision``, updates teacher
        and creates the Delivery for the new revision with the six-key
        snapshot inside the SAME transaction;
      * after commit the Delivery is sent best-effort via
        ``integration.services.create_or_deliver``; a failure only leaves the
        Delivery ``pending`` and never fails the decision response.

    Returns the Decision instance; the current Delivery (freshly read from
    the DB after the send attempt) is attached as ``decision._delivery``.
    """
    if work is None or teacher is None:
        raise DecisionForbidden("Недостаточно прав для сохранения решения.")
    if not can_decide(work, teacher, actor_is_staff):
        raise DecisionForbidden(
            "Сохранять решение может только преподаватель группы работы или сотрудник."
        )
    decision_value = decision.strip() if isinstance(decision, str) else decision
    comment_value = _clean_comment(comment)
    if decision_value not in DECISION_VALUES:
        raise InvalidDecision()

    delivery_id = None
    decision_obj = None
    with transaction.atomic():
        # Lock only the Work row itself. `group` is nullable, so the
        # select_related() join is a LEFT OUTER JOIN; PostgreSQL rejects
        # `FOR UPDATE` on the nullable side of an outer join. `of=("self",)`
        # emits `FOR UPDATE OF works_work` on PostgreSQL and is a no-op on
        # SQLite (has_select_for_update=False), so host SQLite tests keep
        # working unchanged. author/group are read-only here and need no lock.
        locked_work = (
            Work.objects.select_for_update(of=("self",))
            .select_related("author", "group")
            .get(pk=work.pk)
        )
        if locked_work.status != Work.Status.CHECKED:
            raise DecisionNotAvailable()
        check = _related(locked_work, "check")
        if check is None:
            raise DecisionNotAvailable()

        existing = (
            Decision.objects.select_for_update()
            .select_related("teacher")
            .filter(work=locked_work)
            .first()
        )
        if (
            existing is not None
            and existing.decision == decision_value
            and (existing.comment or "") == comment_value
        ):
            # Idempotent repeat: same revision, no new Delivery, no resend.
            existing._delivery = Delivery.objects.filter(
                work=locked_work, revision=existing.revision
            ).first()
            return existing

        if existing is None:
            revision = 1
            decision_obj = Decision(
                work=locked_work,
                teacher=teacher,
                decision=decision_value,
                comment=comment_value,
                revision=revision,
            )
            decision_obj.save()
        else:
            revision = int(existing.revision or 1) + 1
            existing.teacher = teacher
            existing.decision = decision_value
            existing.comment = comment_value
            existing.revision = revision
            existing.save()
            decision_obj = existing

        snapshot = build_delivery_snapshot(locked_work, decision_obj)
        delivery, _created = Delivery.objects.get_or_create(
            work=locked_work,
            revision=revision,
            defaults={"snapshot": snapshot, "state": Delivery.State.PENDING},
        )
        if not delivery.snapshot:
            delivery.snapshot = snapshot
            delivery.save(update_fields=["snapshot", "updated_at"])
        delivery_id = delivery.pk

        def _send_after_commit():
            _attempt_delivery(delivery_id)

        transaction.on_commit(_send_after_commit)

    # on_commit has executed here unless an outer atomic block defers it; in
    # both cases the delivery row exists and the attached state is accurate.
    decision_obj._delivery = Delivery.objects.filter(pk=delivery_id).first()
    return decision_obj


# ---------------------------------------------------------------------------
# Serialization helpers for the JSON API / templates
# ---------------------------------------------------------------------------
def serialize_decision(decision) -> dict | None:
    if decision is None:
        return None
    teacher = getattr(decision, "teacher", None)
    return {
        "id": decision.pk,
        "work_id": str(decision.work_id),
        "decision": decision.decision,
        "decision_display": decision.get_decision_display(),
        "comment": decision.comment or "",
        "revision": int(decision.revision or 1),
        "teacher": {
            "id": teacher.pk if teacher is not None else None,
            "username": teacher.username if teacher is not None else "",
            "name": _student_display_name(teacher) if teacher is not None else "",
        },
        "created_at": local_iso(decision.created_at),
        "updated_at": local_iso(decision.updated_at),
        "updated_at_display": format_local_datetime(decision.updated_at),
    }


def serialize_delivery(delivery) -> dict | None:
    if delivery is None:
        return None
    return {
        "id": delivery.pk,
        "work_id": str(delivery.work_id),
        "revision": int(delivery.revision or 1),
        "state": delivery.state,
        "state_display": delivery.get_state_display(),
        "attempts": int(delivery.attempts or 0),
        "last_http": delivery.last_http,
        "next_attempt": local_iso(delivery.next_attempt),
        "created_at": local_iso(delivery.created_at),
        "updated_at": local_iso(delivery.updated_at),
        "updated_at_display": format_local_datetime(delivery.updated_at),
        "idempotency_key": delivery.idempotency_key,
        "snapshot": delivery.snapshot or {},
    }


def latest_delivery(work, decision=None):
    """Current Delivery for the work: the one matching the current revision."""
    if work is None:
        return None
    if decision is None:
        decision = _related(work, "decision")
    if decision is not None:
        return Delivery.objects.filter(
            work_id=work.pk, revision=decision.revision
        ).first()
    return (
        Delivery.objects.filter(work_id=work.pk)
        .order_by("-revision", "-created_at")
        .first()
    )


def decision_state_labels(decision) -> str:
    """Human label for the admission state: «Ожидает решения» / etc."""
    if decision is None:
        return "Ожидает решения"
    return decision.get_decision_display()


# Export a couple of names for convenience in views.
__all__ = [
    "SEARCH_AREA",
    "DECISION_VALUES",
    "ReportError",
    "ReportNotAvailable",
    "DecisionError",
    "DecisionForbidden",
    "DecisionNotAvailable",
    "InvalidDecision",
    "build_report",
    "build_delivery_snapshot",
    "build_highlight_segments",
    "save_decision",
    "latest_delivery",
    "can_decide",
    "serialize_decision",
    "serialize_delivery",
    "allocate_basis_points",
    "format_local_datetime",
    "local_iso",
    "checked_at_iso",
    "tokenize_work_text",
]
