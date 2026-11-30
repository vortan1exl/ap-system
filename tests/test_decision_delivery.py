"""Decision workflow + delivery to the real mock-IS subprocess on port 18090.

Covers:
  * teacher_test01 saves admitted + «Заимствования оформлены корректно»;
    Decision revision 1, Delivery revision 1, mock journal has work_id + 200;
  * identical repeat -> same revision, no new Delivery, no duplicate journal row;
  * changed decision (and changed comment) -> revision increments and new
    Delivery/snapshot/journal row per revision;
  * student sees the decision read-only, no form, direct POST forbidden;
  * mock down -> decision saved, Delivery pending, HTTP response is not 500;
    mock up + `manage.py send_pending` -> delivered, Decision unchanged.
"""
from __future__ import annotations

import io
import json

import pytest
from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.test import Client

from works.models import Decision, Delivery, Work
from tests.helpers import (
    decision_fields,
    delivery_of,
    page_html,
    post_decision_api,
    post_decision_web,
    report_of,
    response_json,
    upload_ok,
)

COMMENT = "Заимствования оформлены корректно"
SNAPSHOT_KEYS = {"work_id", "uniqueness", "borrowed", "checked_at", "decision", "revision"}


def new_ref_05_work(student1, title: str) -> str:
    work_json, _ = upload_ok(student1, "ref_05.docx", title=title)
    assert work_json["status"] == "checked"
    return str(work_json["id"])


def assert_snapshot(snapshot: dict, work_id: str, *, decision: str, revision: int, uniqueness=78.0, borrowed=22.0):
    assert isinstance(snapshot, dict), f"snapshot is not a dict: {snapshot!r}"
    assert set(snapshot.keys()) == SNAPSHOT_KEYS, (
        f"snapshot must have exactly the six contract keys {sorted(SNAPSHOT_KEYS)}, got {sorted(snapshot)}"
    )
    assert snapshot["work_id"] == work_id
    assert snapshot["decision"] == decision
    assert snapshot["revision"] == revision
    assert float(snapshot["uniqueness"]) == pytest.approx(uniqueness, abs=0.011)
    assert float(snapshot["borrowed"]) == pytest.approx(borrowed, abs=0.011)
    checked_at = snapshot["checked_at"]
    assert isinstance(checked_at, str) and checked_at.strip(), "checked_at must be an ISO string"
    assert "+04:00" in checked_at or checked_at.endswith("+04:00"), (
        f"snapshot checked_at should be Samara ISO (+04:00), got {checked_at!r}"
    )
    assert "text" not in snapshot
    for forbidden in ("extracted_text", "work_quote", "source_quote", "matches", "comment"):
        assert forbidden not in snapshot, f"snapshot must not contain {forbidden!r}: {snapshot!r}"


def test_decision_admitted_is_saved_and_delivered_to_mock(mock_server, student1, teacher1):
    """DEMO step 4: teacher saves admitted + comment; mock journal gets UUID & 200."""
    mock_server.ensure_running()
    work_id = new_ref_05_work(student1, "Работа для демонстрации решения")

    report = report_of(student1.get(f"/api/v1/works/{work_id}/report").json())
    assert report["uniqueness_bp"] == 7800 and report["borrowed_bp"] == 2200

    # Before a decision: teacher sees the form, the student sees read-only text.
    teacher_html = page_html(teacher1.get(f"/works/{work_id}/report/"))
    assert 'name="decision"' in teacher_html, "teacher report page must contain the decision form"
    assert 'name="comment"' in teacher_html, "teacher report page must contain the comment field"
    student_html = page_html(student1.get(f"/works/{work_id}/report/"))
    assert 'name="decision"' not in student_html, "student must not get an editable decision form"
    assert 'name="comment"' not in student_html, "student must not get an editable comment field"
    assert "Ожидает решения" in student_html, "student report should show «Ожидает решения»"

    # Save the decision through the real browser form.
    response = post_decision_web(teacher1, work_id, "admitted", COMMENT)
    assert response.status_code in (302, 303), (
        f"teacher decision POST should redirect, got {response.status_code}: {page_html(response)[:400]!r}"
    )
    assert work_id in response["Location"], f"unexpected redirect target: {response['Location']!r}"
    after = teacher1.get(response["Location"])
    assert after.status_code == 200

    # Decision persisted: revision 1, right teacher/comment.
    decision = Decision.objects.get(work_id=work_id)
    assert decision.decision == "admitted"
    assert decision.comment == COMMENT
    assert decision.revision == 1
    assert decision.teacher.username == "teacher_test01"

    # Delivery created for revision 1 and delivered synchronously.
    deliveries = list(Delivery.objects.filter(work_id=work_id).order_by("revision"))
    assert len(deliveries) == 1, f"expected one Delivery for rev 1, got {len(deliveries)}"
    delivery = deliveries[0]
    assert delivery.revision == 1
    assert delivery.state == Delivery.State.DELIVERED, (
        f"Delivery should be delivered with mock up; state={delivery.state!r} last_http={delivery.last_http!r}"
    )
    assert delivery.last_http == 200
    assert delivery.attempts == 1
    assert delivery.next_attempt is None
    assert_snapshot(delivery.snapshot, work_id, decision="admitted", revision=1)
    assert delivery.snapshot["checked_at"] == report["checked_at_iso"], (
        "snapshot checked_at should match the report's checked_at"
    )

    # Mock journal (HTTP JSON): one row for this work/rev with UUID, response 200.
    rows = mock_server.journal_rows_for_work(work_id, revision=1)
    assert len(rows) == 1, f"expected exactly one mock journal row for {work_id}:1, got {rows!r}"
    row = rows[0]
    assert row["work_id"] == work_id
    assert row["revision"] == 1
    assert row["decision"] == "admitted"
    assert row["response_code"] == 200, f"mock recorded response_code={row['response_code']!r}"
    assert row.get("http_status", 200) == 200
    assert row["idempotency_key"] == f"{work_id}:1"
    assert row["payload"]["work_id"] == work_id
    assert row["payload"]["decision"] == "admitted"
    assert row["payload"]["revision"] == 1
    assert float(row["payload"]["uniqueness"]) == pytest.approx(78.0, abs=0.011)
    assert float(row["payload"]["borrowed"]) == pytest.approx(22.0, abs=0.011)

    # Journal SQLite file on disk contains the same UUID and HTTP 200 row.
    sqlite_rows = mock_server.journal_sqlite_rows(work_id)
    assert sqlite_rows, f"mock SQLite journal {mock_server.journal_path} has no row for {work_id}"
    assert any(
        str(r.get("work_id")) == work_id and int(r.get("response_code", 0)) == 200
        for r in sqlite_rows
    ), f"mock SQLite journal row lacks work_id/200: {sqlite_rows!r}"

    # Student now sees the decision read-only, no form.
    student_html = page_html(student1.get(f"/works/{work_id}/report/"))
    assert "Допущена к защите" in student_html, "student report should display the decision label"
    assert COMMENT in student_html, "student report should display the teacher comment"
    assert 'name="decision"' not in student_html, "student must not get the decision form after saving"
    assert 'name="comment"' not in student_html, "student must not get the comment input after saving"
    assert f'action="/works/{work_id}/decision/"' not in student_html, "student page must not expose decision POST"

    # The work card also shows the decision read-only.
    card_html = page_html(student1.get(f"/works/{work_id}/"))
    assert "Допущена к защите" in card_html
    assert COMMENT in card_html

    # API decision view agrees with the DB.
    report_api = report_of(student1.get(f"/api/v1/works/{work_id}/report").json())
    assert report_api.get("uniqueness_bp") == 7800

    # Student direct POST is forbidden and changes nothing.
    before = Decision.objects.get(work_id=work_id)
    for response in (
        post_decision_web(student1, work_id, "revision_required", "Попытка студента"),
        post_decision_api(student1, work_id, "revision_required", "Попытка студента"),
    ):
        assert response.status_code == 403, (
            f"student decision POST should be 403, got {response.status_code}: {page_html(response)[:300]!r}"
        )
    refreshed = Decision.objects.get(work_id=work_id)
    assert refreshed.decision == before.decision
    assert refreshed.comment == before.comment
    assert refreshed.revision == 1
    assert Delivery.objects.filter(work_id=work_id).count() == 1


def test_identical_decision_repeat_keeps_revision_and_does_not_create_delivery(
    mock_server, student1, teacher1
):
    mock_server.ensure_running()
    work_id = new_ref_05_work(student1, "Работа для проверки идемпотентности решения")

    first = post_decision_web(teacher1, work_id, "admitted", COMMENT)
    assert first.status_code in (302, 303)
    assert Decision.objects.get(work_id=work_id).revision == 1
    assert Delivery.objects.filter(work_id=work_id).count() == 1

    # Repeat the identical decision three ways: web again, API JSON, API JSON.
    repeat_web = post_decision_web(teacher1, work_id, "admitted", COMMENT)
    assert repeat_web.status_code in (302, 303, 200), (
        f"identical web repeat gave unexpected status {repeat_web.status_code}"
    )
    repeat_api_1 = post_decision_api(teacher1, work_id, "admitted", COMMENT)
    assert repeat_api_1.status_code == 200, (
        f"identical API repeat should return 200 existing decision, got {repeat_api_1.status_code}: "
        f"{page_html(repeat_api_1)[:400]!r}"
    )
    repeat_api_2 = post_decision_api(teacher1, work_id, "admitted", COMMENT)
    assert repeat_api_2.status_code == 200

    decision = Decision.objects.get(work_id=work_id)
    assert decision.revision == 1, f"identical repeat must keep revision 1, got {decision.revision}"
    assert decision.decision == "admitted" and decision.comment == COMMENT
    assert Decision.objects.filter(work_id=work_id).count() == 1

    deliveries = list(Delivery.objects.filter(work_id=work_id))
    assert len(deliveries) == 1, f"identical repeat must not create a new Delivery, got {len(deliveries)}"
    delivery = deliveries[0]
    assert delivery.revision == 1 and delivery.state == Delivery.State.DELIVERED
    assert delivery.attempts == 1, (
        f"identical repeat should not resend the delivery (attempts={delivery.attempts})"
    )
    assert_snapshot(delivery.snapshot, work_id, decision="admitted", revision=1)

    # Mock got exactly one stored row for the key; repeats were not new POSTs.
    rows = mock_server.journal_rows_for_work(work_id, revision=1)
    assert len(rows) == 1, f"identical repeat produced extra mock journal rows: {rows!r}"
    assert rows[0]["response_code"] == 200

    # API payload of an identical repeat carries the existing decision + delivery.
    data = response_json(repeat_api_2)
    fields = decision_fields(data)
    assert fields.get("decision") == "admitted", f"decision payload mismatch: {data!r}"
    assert fields.get("revision") == 1, f"decision payload revision mismatch: {data!r}"
    delivery_payload = delivery_of(data)
    if delivery_payload is not None:
        assert delivery_payload.get("state") == "delivered", f"delivery payload: {delivery_payload!r}"
        assert delivery_payload.get("revision") == 1


def test_changed_decision_increments_revision_and_delivers_new_snapshot(
    mock_server, student1, teacher1
):
    mock_server.ensure_running()
    work_id = new_ref_05_work(student1, "Работа для смены решения")

    # rev 1: admitted.
    r1 = post_decision_web(teacher1, work_id, "admitted", COMMENT)
    assert r1.status_code in (302, 303)

    # rev 2: changed decision -> revision_required + new comment.
    r2 = post_decision_api(teacher1, work_id, "revision_required", "Исправить оформление цитат")
    assert r2.status_code == 200, f"changed decision failed: {r2.status_code} {page_html(r2)[:400]!r}"
    decision = Decision.objects.get(work_id=work_id)
    assert decision.revision == 2, f"changed decision should bump revision to 2, got {decision.revision}"
    assert decision.decision == "revision_required"
    assert decision.comment == "Исправить оформление цитат"

    deliveries = list(Delivery.objects.filter(work_id=work_id).order_by("revision"))
    assert [d.revision for d in deliveries] == [1, 2], (
        f"expected deliveries for rev 1 and rev 2, got {[d.revision for d in deliveries]}"
    )
    assert all(d.state == Delivery.State.DELIVERED for d in deliveries), (
        f"both deliveries should be delivered: {[(d.revision, d.state, d.last_http) for d in deliveries]}"
    )
    assert all(d.last_http == 200 for d in deliveries)
    assert deliveries[0].snapshot["decision"] == "admitted"
    assert_snapshot(deliveries[1].snapshot, work_id, decision="revision_required", revision=2)
    assert deliveries[1].attempts == 1

    # rev 3: same decision but changed comment -> revision must increment too.
    r3 = post_decision_api(teacher1, work_id, "revision_required", "Другой комментарий преподавателя")
    assert r3.status_code == 200, f"comment-only change failed: {r3.status_code} {page_html(r3)[:400]!r}"
    decision.refresh_from_db()
    assert decision.revision == 3, (
        f"changed comment should increment revision to 3, got {decision.revision}"
    )
    assert decision.decision == "revision_required"
    assert decision.comment == "Другой комментарий преподавателя"
    deliveries = list(Delivery.objects.filter(work_id=work_id).order_by("revision"))
    assert [d.revision for d in deliveries] == [1, 2, 3]
    assert deliveries[2].state == Delivery.State.DELIVERED
    assert_snapshot(deliveries[2].snapshot, work_id, decision="revision_required", revision=3)

    # Mock journal has one stored row per revision with 200.
    for revision in (1, 2, 3):
        rows = mock_server.journal_rows_for_work(work_id, revision=revision)
        assert len(rows) == 1, f"expected one journal row for rev {revision}, got {rows!r}"
        assert rows[0]["response_code"] == 200
        assert rows[0]["idempotency_key"] == f"{work_id}:{revision}"
        assert rows[0]["payload"]["revision"] == revision
    assert len(mock_server.journal_rows_for_work(work_id)) == 3, "mock journal has duplicate rows for the same revision"

    # API response of the change reports the new revision + delivered state.
    data = response_json(r3)
    fields = decision_fields(data)
    assert fields.get("revision") == 3, f"API should report revision 3, got {data!r}"
    delivery_payload = delivery_of(data)
    if delivery_payload is not None:
        assert delivery_payload.get("revision") == 3
        assert delivery_payload.get("state") == "delivered"

    # Student sees the latest decision read-only («На доработку» + new comment).
    student_html = page_html(student1.get(f"/works/{work_id}/report/"))
    assert "На доработку" in student_html
    assert "Другой комментарий преподавателя" in student_html
    assert COMMENT not in student_html, "student page should show the latest comment, not the old one"
    assert 'name="decision"' not in student_html
    assert 'name="comment"' not in student_html


def test_mock_down_keeps_delivery_pending_and_retry_delivers_without_touching_decision(
    mock_server, student1, teacher1
):
    """Mock down -> decision saved, delivery pending, no 500; mock up + retry -> delivered."""
    mock_server.stop()
    assert not mock_server.is_up(), "mock server must be down for this scenario"

    work_id = new_ref_05_work(student1, "Работа для проверки недоступности ИС")
    comment = "Решение принято при недоступной тестовой ИС"

    # Web decision while mock is down: must redirect (no 500), decision saved.
    response = post_decision_web(teacher1, work_id, "admitted", comment)
    assert response.status_code in (302, 303), (
        f"decision with mock down must not 500; got {response.status_code}: {page_html(response)[:500]!r}"
    )
    follow = teacher1.get(response["Location"])
    assert follow.status_code == 200, "report page after a pending decision must render (not 500)"

    decision = Decision.objects.get(work_id=work_id)
    assert decision.decision == "admitted" and decision.comment == comment and decision.revision == 1
    original_state = {
        "decision": decision.decision,
        "comment": decision.comment,
        "revision": decision.revision,
        "teacher_id": decision.teacher_id,
        "decision_pk": decision.pk,
        "updated_at": decision.updated_at,
    }

    delivery = Delivery.objects.get(work_id=work_id, revision=1)
    assert delivery.state == Delivery.State.PENDING, (
        f"with mock down the delivery must stay pending, got {delivery.state!r} (last_http={delivery.last_http!r})"
    )
    assert delivery.last_http is None, f"no HTTP response expected, got last_http={delivery.last_http!r}"
    assert delivery.attempts == 1, f"expected one failed attempt, got {delivery.attempts}"
    assert delivery.next_attempt is not None, "a failed delivery should schedule next_attempt"
    assert_snapshot(delivery.snapshot, work_id, decision="admitted", revision=1)

    # Nothing reached the mock while it was down.
    assert mock_server.journal_sqlite_rows(work_id) == [], (
        "a pending delivery must not appear in the mock journal before it is sent"
    )

    # Bring the mock back and retry through the management command.
    mock_server.start()
    assert mock_server.is_up()
    out = io.StringIO()
    call_command("send_pending", "--work", work_id, verbosity=0, stdout=out, stderr=out)
    cmd_output = out.getvalue()
    assert "передано=1" in cmd_output, f"send_pending should report one delivered: {cmd_output!r}"

    delivery.refresh_from_db()
    assert delivery.state == Delivery.State.DELIVERED, (
        f"retry with mock up should deliver, state={delivery.state!r} last_http={delivery.last_http!r}"
    )
    assert delivery.last_http == 200
    assert delivery.attempts == 2, f"expected attempts=2 (failed + retry), got {delivery.attempts}"
    assert delivery.next_attempt is None
    assert_snapshot(delivery.snapshot, work_id, decision="admitted", revision=1)

    # The mock journal now has the UUID and 200.
    rows = mock_server.journal_rows_for_work(work_id, revision=1)
    assert len(rows) == 1, f"expected one journal row after retry, got {rows!r}"
    assert rows[0]["response_code"] == 200
    assert rows[0]["work_id"] == work_id
    assert rows[0]["decision"] == "admitted"
    sqlite_rows = mock_server.journal_sqlite_rows(work_id)
    assert any(
        str(r.get("work_id")) == work_id and int(r.get("response_code", 0)) == 200 for r in sqlite_rows
    ), f"SQLite journal missing delivered row: {sqlite_rows!r}"

    # Decision must be byte-for-byte unchanged by the failed send and the retry.
    decision.refresh_from_db()
    assert decision.decision == original_state["decision"]
    assert decision.comment == original_state["comment"]
    assert decision.revision == original_state["revision"]
    assert decision.teacher_id == original_state["teacher_id"]
    assert decision.pk == original_state["decision_pk"]
    assert decision.updated_at == original_state["updated_at"], (
        f"retry must not modify the Decision (updated_at {original_state['updated_at']} -> {decision.updated_at})"
    )
    assert Decision.objects.filter(work_id=work_id).count() == 1
    assert Delivery.objects.filter(work_id=work_id).count() == 1

    # Teacher report page shows the delivered state after retry.
    teacher_html = page_html(teacher1.get(f"/works/{work_id}/report/"))
    assert "Передано" in teacher_html, "teacher report should show the delivered delivery state"

    # A second send_pending run is a no-op for the already delivered delivery.
    out2 = io.StringIO()
    call_command("send_pending", "--work", work_id, verbosity=0, stdout=out2, stderr=out2)
    delivery.refresh_from_db()
    assert delivery.attempts == 2, "already delivered delivery must not be re-sent"
    assert Decision.objects.get(work_id=work_id).updated_at == original_state["updated_at"]


def test_invalid_decision_values_rejected_without_side_effects(mock_server, student1, teacher1):
    """Invalid or empty decision values -> 400, no Decision/Delivery, revision stays 1."""
    mock_server.ensure_running()
    work_id = new_ref_05_work(student1, "Работа для проверки валидации решения")

    api_bad = post_decision_api(teacher1, work_id, "maybe", "недопустимое значение")
    data = response_json(api_bad)
    assert api_bad.status_code == 400, (
        f"invalid decision via API should be 400, got {api_bad.status_code}: {data!r}"
    )
    assert isinstance(data, dict) and data.get("code") and data.get("message"), (
        f"invalid decision API error must be JSON code/message: {data!r}"
    )
    assert "недопустим" in data["message"].lower() or "решен" in data["message"].lower()
    assert not Decision.objects.filter(work_id=work_id).exists()
    assert not Delivery.objects.filter(work_id=work_id).exists()

    web_bad = post_decision_web(teacher1, work_id, "maybe", "недопустимое значение")
    assert web_bad.status_code == 400, (
        f"invalid decision via web form should re-render with 400, got {web_bad.status_code}"
    )
    html = page_html(web_bad)
    assert "Не удалось сохранить решение" in html or "недопустим" in html.lower(), (
        f"invalid web decision should show an error message: {html[:500]!r}"
    )
    assert not Decision.objects.filter(work_id=work_id).exists(), "invalid decision created a Decision"
    assert not Delivery.objects.filter(work_id=work_id).exists()

    api_empty = post_decision_api(teacher1, work_id, "", "")
    assert api_empty.status_code == 400, f"empty decision should be 400, got {api_empty.status_code}"
    assert not Decision.objects.filter(work_id=work_id).exists()

    # A valid decision after the rejected attempts still starts at revision 1.
    ok = post_decision_api(teacher1, work_id, "admitted", "корректное решение")
    assert ok.status_code == 200, f"valid decision after invalid attempts failed: {ok.status_code} {page_html(ok)[:300]!r}"
    decision = Decision.objects.get(work_id=work_id)
    assert decision.revision == 1 and decision.decision == "admitted"
    assert Delivery.objects.filter(work_id=work_id).count() == 1
    assert Delivery.objects.get(work_id=work_id).state == Delivery.State.DELIVERED


def test_csrf_is_enforced_for_decision_endpoints(mock_server, student1):
    """Decision changes require a CSRF token (session auth): 403 without it."""
    mock_server.ensure_running()
    work_id = new_ref_05_work(student1, "Работа для проверки CSRF")
    teacher = get_user_model().objects.get(username="teacher_test01")

    client = Client(enforce_csrf_checks=True)
    client.force_login(teacher)
    page = client.get(f"/works/{work_id}/report/")
    assert page.status_code == 200
    assert "csrftoken" in client.cookies, "report form should make the CSRF cookie available"
    token = client.cookies["csrftoken"].value
    assert token

    # Without a token: web form -> 403, API -> 403; nothing saved.
    for label, response in (
        (
            "web",
            client.post(f"/works/{work_id}/decision/", {"decision": "admitted", "comment": "без токена"}),
        ),
        (
            "api",
            client.post(
                f"/api/v1/works/{work_id}/decision",
                data=json.dumps({"decision": "admitted", "comment": "без токена"}, ensure_ascii=False),
                content_type="application/json",
            ),
        ),
    ):
        assert response.status_code == 403, (
            f"tokenless {label} decision POST must be rejected by CSRF with 403, got {response.status_code}"
        )
    assert not Decision.objects.filter(work_id=work_id).exists(), "tokenless POST created a Decision"
    assert not Delivery.objects.filter(work_id=work_id).exists()

    # With the CSRF token: web form saves revision 1...
    with_token = client.post(
        f"/works/{work_id}/decision/",
        {
            "decision": "admitted",
            "comment": "с CSRF-токеном",
            "csrfmiddlewaretoken": token,
        },
    )
    assert with_token.status_code in (302, 303), (
        f"decision web POST with CSRF token should succeed (302), got {with_token.status_code}: "
        f"{page_html(with_token)[:300]!r}"
    )
    decision = Decision.objects.get(work_id=work_id)
    assert decision.revision == 1 and decision.comment == "с CSRF-токеном"
    assert Delivery.objects.get(work_id=work_id).state == Delivery.State.DELIVERED

    # ...and the API accepts the token via X-CSRFToken header -> revision 2.
    api_ok = client.post(
        f"/api/v1/works/{work_id}/decision",
        data=json.dumps({"decision": "revision_required", "comment": "API с CSRF"}, ensure_ascii=False),
        content_type="application/json",
        HTTP_X_CSRFTOKEN=token,
    )
    assert api_ok.status_code == 200, (
        f"decision API POST with X-CSRFToken should succeed (200), got {api_ok.status_code}: "
        f"{page_html(api_ok)[:300]!r}"
    )
    decision.refresh_from_db()
    assert decision.revision == 2 and decision.decision == "revision_required"
    assert Delivery.objects.filter(work_id=work_id).count() == 2
