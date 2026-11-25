"""Delivery of decisions to the mock university IS (``university-mock``).

The external system is represented by ``integration/mock_server.py``; this
module talks to it with the Python standard library only (``urllib``), so no
third-party HTTP client is required.

Behaviour (see docs/MINI_CONTRACT.md + lead notes):
  * ``deliver(delivery)`` POSTs the six-key Delivery snapshot as JSON to
    ``settings.MOCK_IS_URL`` (env ``MOCK_IS_URL``, default
    ``http://127.0.0.1:8090/api/results``) with header
    ``Idempotency-Key: <work_id>:<revision>`` and
    ``settings.MOCK_IS_TIMEOUT`` (env ``MOCK_IS_TIMEOUT``, default 3 s).
  * 2xx -> ``state = delivered``, ``last_http = status``, attempts + 1.
  * any error (connection refused, timeout, 4xx/5xx, bad response) ->
    ``state = pending`` (never ``failed`` by default; a hook is available for
    callers that want to mark permanent failures), ``last_http`` = HTTP status
    or ``None``, attempts + 1, ``next_attempt`` scheduled with a small backoff.
  * Delivery updates never touch the Decision.
  * ``create_or_deliver`` persists a missing Delivery, sends it and never
    raises; ``send_pending_deliveries`` retries every pending Delivery (the
    management command ``send_pending`` wraps it).
  * ``create_delivery_for_decision(decision)`` is the contract-named helper:
    get_or_create the Delivery for (work, revision), then send immediately.
"""
from __future__ import annotations

import json
import logging
import os
import socket
import urllib.error
import urllib.request
from datetime import timedelta

from django.conf import settings
from django.utils import timezone

from works.models import Decision, Delivery

logger = logging.getLogger(__name__)

DEFAULT_MOCK_IS_URL = "http://127.0.0.1:8090/api/results"
DEFAULT_MOCK_IS_TIMEOUT = 3.0
# Retry backoff: 15 s, 30 s, 60 s, ... capped at 5 minutes.
BACKOFF_BASE_SECONDS = 15
BACKOFF_MAX_SECONDS = 300

STATE_PENDING = Delivery.State.PENDING
STATE_DELIVERED = Delivery.State.DELIVERED
STATE_FAILED = Delivery.State.FAILED

STATE_LABELS = {
    STATE_PENDING: "Ожидает отправки",
    STATE_DELIVERED: "Передано",
    STATE_FAILED: "Ошибка отправки",
}


def state_label(state) -> str:
    """Russian label for a delivery state."""
    return STATE_LABELS.get(state, state or "")


def get_mock_is_url() -> str:
    """Target URL: runtime env ``MOCK_IS_URL`` first, then Django settings."""
    env_value = (os.environ.get("MOCK_IS_URL") or "").strip()
    if env_value:
        return env_value
    return (getattr(settings, "MOCK_IS_URL", "") or DEFAULT_MOCK_IS_URL).strip()


def get_mock_is_timeout() -> float:
    """Timeout in seconds: runtime env ``MOCK_IS_TIMEOUT`` first, then settings."""
    raw = (os.environ.get("MOCK_IS_TIMEOUT") or "").strip()
    if not raw:
        raw = getattr(settings, "MOCK_IS_TIMEOUT", DEFAULT_MOCK_IS_TIMEOUT)
    try:
        value = float(raw)
    except (TypeError, ValueError):
        value = DEFAULT_MOCK_IS_TIMEOUT
    return value if value > 0 else DEFAULT_MOCK_IS_TIMEOUT


def next_attempt_for(attempts: int):
    """Schedule the next retry after ``attempts`` failed tries (or now)."""
    attempts = max(1, int(attempts or 1))
    delay = min(BACKOFF_BASE_SECONDS * (2 ** (attempts - 1)), BACKOFF_MAX_SECONDS)
    return timezone.now() + timedelta(seconds=delay)


def _now():
    return timezone.now()


def deliver(delivery) -> Delivery:
    """POST the Delivery snapshot to the mock IS and persist the outcome.

    Never raises for network/HTTP failures: the Delivery is left ``pending``
    with updated ``attempts``/``last_http``/``next_attempt``. The Decision is
    never read or modified here.
    """
    if delivery is None:
        raise ValueError("deliver() requires a Delivery instance")
    if delivery.pk is None:
        delivery.save()

    url = get_mock_is_url()
    timeout = get_mock_is_timeout()
    key = delivery.idempotency_key  # "<work_id>:<revision>"
    payload = json.dumps(delivery.snapshot or {}, ensure_ascii=False).encode("utf-8")

    request = urllib.request.Request(
        url,
        data=payload,
        method="POST",
        headers={
            "Content-Type": "application/json; charset=utf-8",
            "Accept": "application/json",
            "Idempotency-Key": key,
            "User-Agent": "uniq-check-prototype/1.0",
        },
    )

    http_status = None
    ok = False
    error_text = ""
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            http_status = int(getattr(response, "status", None) or response.getcode() or 0)
            body = response.read()
            ok = 200 <= http_status < 300
            if not ok:
                error_text = body.decode("utf-8", "replace")[:500]
    except urllib.error.HTTPError as exc:  # 4xx/5xx from the server
        http_status = int(exc.code or 0) or None
        try:
            body = exc.read()
            error_text = body.decode("utf-8", "replace")[:500]
        except Exception:  # pragma: no cover - broken error body
            error_text = str(exc)
        ok = False
    except (urllib.error.URLError, socket.timeout, TimeoutError, OSError) as exc:
        # Connection refused / DNS / timeout: no HTTP status at all.
        http_status = None
        error_text = str(getattr(exc, "reason", exc))[:500]
        ok = False
    except Exception as exc:  # pragma: no cover - unexpected client error
        http_status = None
        error_text = f"{exc.__class__.__name__}: {exc}"[:500]
        ok = False

    now = _now()
    delivery.attempts = int(delivery.attempts or 0) + 1
    delivery.last_http = http_status if http_status else None
    if ok:
        delivery.state = STATE_DELIVERED
        delivery.next_attempt = None
    else:
        # Default policy: a failed attempt stays pending so ``send_pending``
        # can retry and the UI shows «Ожидает отправки».
        delivery.state = STATE_PENDING
        delivery.next_attempt = next_attempt_for(delivery.attempts)
        logger.warning(
            "Доставка %s не отправлена (HTTP %s, попытка %s): %s",
            key,
            delivery.last_http,
            delivery.attempts,
            error_text or "нет ответа",
        )
    delivery.save(
        update_fields=["state", "last_http", "attempts", "next_attempt", "updated_at"]
    )
    return delivery


def _snapshot_for(work, revision):
    """Build the six-key snapshot lazily when a caller passes an unsaved row."""
    from reports.services import build_delivery_snapshot

    decision = None
    if work is not None:
        try:
            decision = work.decision
        except Exception:
            decision = None
    if decision is None:
        decision = Decision(
            work=work,
            decision="",
            revision=revision,
        )
    elif int(decision.revision or 1) != int(revision or 1):
        # Snapshot for a specific older/newer revision: keep revision as asked.
        decision = Decision(
            work=work,
            decision=decision.decision,
            revision=revision,
        )
    return build_delivery_snapshot(work, decision)


def _ensure_delivery(delivery) -> Delivery:
    """Persist ``delivery`` if needed and return the current DB row."""
    if not isinstance(delivery, Delivery):
        raise TypeError("Ожидается объект Delivery")
    if delivery.pk is not None and Delivery.objects.filter(pk=delivery.pk).exists():
        return Delivery.objects.get(pk=delivery.pk)
    existing = Delivery.objects.filter(
        work_id=delivery.work_id, revision=delivery.revision
    ).first()
    if existing is not None:
        return existing
    if not delivery.snapshot:
        delivery.snapshot = _snapshot_for(delivery.work, delivery.revision)
    if not delivery.state:
        delivery.state = STATE_PENDING
    delivery.save()
    return Delivery.objects.get(pk=delivery.pk)


def create_or_deliver(delivery) -> Delivery:
    """Create the Delivery if needed, then POST it; never raises.

    Returns the Delivery in its latest known state. Network/HTTP failures are
    handled inside ``deliver``; any unexpected error is logged and the row is
    left/forced ``pending`` so a retry can pick it up later.
    """
    try:
        current = _ensure_delivery(delivery)
        return deliver(current)
    except Exception:
        logger.exception("create_or_deliver: не удалось отправить доставку")
        try:
            if delivery is not None and delivery.pk is not None:
                Delivery.objects.filter(pk=delivery.pk).update(state=STATE_PENDING)
                return Delivery.objects.get(pk=delivery.pk)
        except Exception:  # pragma: no cover - DB failure
            pass
        return delivery


def create_delivery_for_decision(decision) -> Delivery:
    """Contract helper: Delivery for (work, decision.revision), then send.

    ``get_or_create`` keeps one row per (work, revision); an existing row is
    reused (and its stored snapshot kept) so re-running never duplicates.
    """
    from reports.services import build_delivery_snapshot

    work = decision.work
    snapshot = build_delivery_snapshot(work, decision)
    delivery, _created = Delivery.objects.get_or_create(
        work=work,
        revision=int(decision.revision or 1),
        defaults={"snapshot": snapshot, "state": STATE_PENDING},
    )
    return create_or_deliver(delivery)


def retry_delivery(delivery) -> Delivery:
    """Explicitly retry one Delivery (UI/command helper); never raises."""
    return create_or_deliver(delivery)


def send_pending_deliveries(*, due_only: bool = False, work_id=None) -> dict:
    """Retry pending Deliveries and return a summary.

    By default every ``pending`` Delivery is attempted regardless of
    ``next_attempt`` so the ``send_pending`` command works immediately after
    the mock comes back. ``due_only=True`` respects ``next_attempt``.
    ``work_id`` optionally limits the run to one work (UUID or str).

    Returns ``{"checked", "delivered", "pending", "failed", "details"}`` where
    ``details`` is a list of ``{delivery_id, work_id, revision, state,
    last_http, attempts}``.
    """
    queryset = Delivery.objects.filter(state=STATE_PENDING).select_related("work")
    if work_id:
        queryset = queryset.filter(work_id=work_id)
    queryset = queryset.order_by("created_at", "id")
    summary = {"checked": 0, "delivered": 0, "pending": 0, "failed": 0, "details": []}
    now = _now()
    for delivery in queryset:
        if due_only and delivery.next_attempt is not None and delivery.next_attempt > now:
            continue
        summary["checked"] += 1
        try:
            result = deliver(delivery)
        except Exception:  # pragma: no cover - deliver itself should not raise
            logger.exception("send_pending_deliveries: ошибка доставки %s", delivery.pk)
            Delivery.objects.filter(pk=delivery.pk).update(state=STATE_PENDING)
            result = Delivery.objects.get(pk=delivery.pk)
        if result.state == STATE_DELIVERED:
            summary["delivered"] += 1
        elif result.state == STATE_FAILED:
            summary["failed"] += 1
        else:
            summary["pending"] += 1
        summary["details"].append(
            {
                "delivery_id": result.pk,
                "work_id": str(result.work_id),
                "revision": result.revision,
                "state": result.state,
                "state_display": state_label(result.state),
                "last_http": result.last_http,
                "attempts": result.attempts,
            }
        )
    return summary


__all__ = [
    "STATE_PENDING",
    "STATE_DELIVERED",
    "STATE_FAILED",
    "STATE_LABELS",
    "state_label",
    "get_mock_is_url",
    "get_mock_is_timeout",
    "deliver",
    "create_or_deliver",
    "create_delivery_for_decision",
    "retry_delivery",
    "send_pending_deliveries",
]
