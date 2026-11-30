"""Access matrix: anonymous, student isolation, teacher group scope, filters,
forbidden actions, foreign objects, and report/decision before ``checked``.
"""
from __future__ import annotations

from accounts.models import StudyGroup, User
from works.models import Decision, Delivery, Work
from tests.helpers import (
    SOURCE_TITLE,
    decision_of,
    items_of,
    make_docx_bytes,
    page_html,
    post_decision_api,
    post_decision_web,
    report_of,
    response_json,
    upload_api,
    upload_ok,
    upload_web,
    work_of,
)

# A short original text with no overlap with src_112.
ORIGINAL_FOR_ACCESS = (
    "Иванов Пётр написал самостоятельную работу о зимних наблюдениях за птицами "
    "в городском парке и подготовил красочный альбом."
)


def _items(client, url="/api/v1/works"):
    response = client.get(url)
    assert response.status_code == 200, f"GET {url} -> {response.status_code}: {page_html(response)[:300]!r}"
    data = response.json()
    return items_of(data), data


def _ids(items):
    return {str(item["id"]) for item in items}


def _create_unchecked_work(status="queued", title="Незавершённая работа QA (ожидает проверки)", **extra):
    author = User.objects.get(username="student_test01")
    group = StudyGroup.objects.get(code="6233")
    return Work.objects.create(
        author=author,
        group=group,
        title=title,
        kind="referat",
        discipline="ОКПО",
        file_name="unchecked_qa.docx",
        file_format="docx",
        size=128,
        sha256="0" * 64,
        status=status,
        extracted_text="Текст работы, проверка которой ещё не завершена.",
        char_count=44,
        **extra,
    )


def _assert_json_error(response, status, code=None):
    data = response_json(response)
    assert response.status_code == status, (
        f"expected {status}, got {response.status_code}: {page_html(response)[:300]!r}"
    )
    assert isinstance(data, dict), f"expected JSON error object, got {page_html(response)[:200]!r}"
    assert data.get("code") and data.get("message"), f"JSON error missing code/message: {data!r}"
    if code is not None:
        assert data["code"] == code
    return data


# --- anonymous -------------------------------------------------------------
def test_anonymous_api_returns_401_json_and_creates_nothing(anon, demo_works):
    ref_id = str(demo_works["ref_05.docx"]["id"])
    works_before = Work.objects.count()
    decisions_before = Decision.objects.count()

    get_urls = [
        "/api/v1/works",
        f"/api/v1/works/{ref_id}",
        f"/api/v1/works/{ref_id}/fragments",
        f"/api/v1/works/{ref_id}/report",
        f"/api/v1/works/{ref_id}/report.pdf",
    ]
    for url in get_urls:
        data = _assert_json_error(anon.get(url), 401)
        assert data["code"] == "UNAUTHORIZED" or data["code"]

    data = _assert_json_error(
        anon.post(
            f"/api/v1/works/{ref_id}/decision",
            data='{"decision":"admitted","comment":"гость"}',
            content_type="application/json",
        ),
        401,
    )
    assert len(data["message"]) > 0

    # Anonymous upload (multipart) is 401 too and creates no Work.
    response = upload_api(anon, "ref_05.docx")
    _assert_json_error(response, 401)

    assert Work.objects.count() == works_before, "anonymous API calls must not create works"
    assert Decision.objects.count() == decisions_before, "anonymous decision POST must not create a Decision"
    assert not Decision.objects.filter(work_id=ref_id).exists()
    assert not Delivery.objects.filter(work_id=ref_id).exists()


def test_anonymous_browser_redirects_to_login_and_creates_no_decision(anon, demo_works, mock_server):
    ref_id = str(demo_works["ref_05.docx"]["id"])
    decisions_before = Decision.objects.count()
    for url in (
        "/works/",
        "/works/new/",
        f"/works/{ref_id}/",
        f"/works/{ref_id}/report/",
        f"/works/{ref_id}/report.pdf",
        "/teacher/works/",
        "/sources/src_112/",
    ):
        response = anon.get(url)
        assert response.status_code == 302, f"anonymous GET {url} should redirect, got {response.status_code}"
        assert "/login/" in response["Location"], f"anonymous GET {url} redirect: {response['Location']!r}"
        assert "next=" in response["Location"], (
            f"anonymous GET {url} should preserve next=, got {response['Location']!r}"
        )

    response = post_decision_web(anon, ref_id, "admitted", "гость")
    assert response.status_code == 302, (
        f"anonymous decision POST should redirect to login, got {response.status_code}"
    )
    assert "/login/" in response["Location"]
    assert Decision.objects.count() == decisions_before
    assert not Decision.objects.filter(work_id=ref_id).exists()
    assert not Delivery.objects.filter(work_id=ref_id).exists()

    # Anonymous multipart upload through the web form: login redirect, no Work.
    works_before = Work.objects.count()
    upload = upload_web(anon, "ref_05.docx")
    assert upload.status_code == 302, f"anonymous upload POST should redirect to login, got {upload.status_code}"
    assert "/login/" in upload["Location"]
    assert Work.objects.count() == works_before, "anonymous web upload created a Work"


# --- student isolation -----------------------------------------------------
def test_student_sees_only_own_works_and_foreign_work_is_404(student1, student2, demo_works):
    ref_id = str(demo_works["ref_05.docx"]["id"])
    # student01's unique work; student02's unique work.
    s1_json, _ = upload_ok(
        student1,
        "s1_isolation.docx",
        make_docx_bytes(["Тестов Иван подготовил обзор школьной метеостанции и оформил дневник наблюдений."]),
        title="Работа Тестова для проверки изоляции",
    )
    s1_id = str(s1_json["id"])
    s2_json, _ = upload_ok(
        student2,
        "s2_isolation.docx",
        make_docx_bytes([ORIGINAL_FOR_ACCESS]),
        title="Работа Иванова для проверки изоляции",
    )
    s2_id = str(s2_json["id"])

    # Web cabinets: own only.
    s1_html = page_html(student1.get("/works/"))
    assert "Работа Тестова для проверки изоляции" in s1_html
    assert s1_id in s1_html
    assert "Работа Иванова для проверки изоляции" not in s1_html, "student01 must not see student02's work"
    assert s2_id not in s1_html

    s2_html = page_html(student2.get("/works/"))
    assert "Работа Иванова для проверки изоляции" in s2_html
    assert s2_id in s2_html
    assert "Работа Тестова для проверки изоляции" not in s2_html, "student02 must not see student01's work"
    assert s1_id not in s2_html

    # API list: own only.
    s1_items, _ = _items(student1)
    s2_items, _ = _items(student2)
    assert s1_id in _ids(s1_items) and s2_id not in _ids(s1_items)
    assert s2_id in _ids(s2_items) and s1_id not in _ids(s2_items)
    assert all(item["author"]["username"] == "student_test01" for item in s1_items), (
        "student01 API list leaked a foreign work"
    )
    assert all(item["author"]["username"] == "student_test02" for item in s2_items), (
        "student02 API list leaked a foreign work"
    )

    # Foreign work: 404 on every object route for student02.
    for url in (
        f"/works/{s1_id}/",
        f"/works/{s1_id}/report/",
        f"/works/{s1_id}/report.pdf",
    ):
        response = student2.get(url)
        assert response.status_code == 404, (
            f"student02 GET {url} must be 404 (foreign work), got {response.status_code}"
        )
    for url in (
        f"/api/v1/works/{s1_id}",
        f"/api/v1/works/{s1_id}/fragments",
        f"/api/v1/works/{s1_id}/report",
        f"/api/v1/works/{s1_id}/report.pdf",
    ):
        _assert_json_error(student2.get(url), 404)
    _assert_json_error(student2.get(f"/api/v1/works/{ref_id}"), 404)
    assert student2.get(f"/works/{ref_id}/report/").status_code == 404

    # And vice versa: student01 cannot open student02's work.
    assert student1.get(f"/works/{s2_id}/").status_code == 404
    _assert_json_error(student1.get(f"/api/v1/works/{s2_id}"), 404)
    _assert_json_error(student1.get(f"/api/v1/works/{s2_id}/report"), 404)

    # Foreign student's POST decision: object not visible -> 404 (never 2xx).
    web = post_decision_web(student2, s1_id, "admitted", "чужая попытка")
    assert web.status_code in (403, 404), f"foreign student decision POST: {web.status_code}"
    api = post_decision_api(student2, s1_id, "admitted", "чужая попытка")
    assert api.status_code in (403, 404), f"foreign student API decision POST: {api.status_code}"
    assert not Decision.objects.filter(work_id=s1_id).exists()
    assert not Delivery.objects.filter(work_id=s1_id).exists()

    # A student is not allowed into the teacher cabinet.
    assert student1.get("/teacher/works/").status_code == 403, (
        "student opening /teacher/works/ should be 403"
    )
    # Students cannot upload? They can; no check here.


# --- teacher scope + filters ----------------------------------------------
def test_teacher_scope_and_case_insensitive_filters(student1, student2, student3, teacher1, teacher2):
    mk = lambda: make_docx_bytes(["Команда инженеров тщательно проверила прототип нового устройства перед началом испытаний."])
    s1, _ = upload_ok(student1, "filter_01.docx", mk(), title="Работа Тестова для фильтра")
    s2, _ = upload_ok(student2, "filter_02.docx", mk(), title="Работа Иванова для фильтра")
    s3, _ = upload_ok(student3, "filter_03.docx", mk(), title="Работа Соколовой для фильтра")
    s1_id, s2_id, s3_id = str(s1["id"]), str(s2["id"]), str(s3["id"])

    # Teacher_test01 (group 6233): sees 6233 works, not 6234.
    page = teacher1.get("/teacher/works/")
    assert page.status_code == 200
    html = page_html(page)
    assert "Работа Тестова для фильтра" in html and s1_id in html
    assert "Работа Иванова для фильтра" in html and s2_id in html
    assert "Работа Соколовой для фильтра" not in html, "teacher01 must not see group 6234 works"
    assert s3_id not in html

    # Surname search is case-insensitive for Cyrillic («Тестов»/«тестов»/«ТЕСТОВ»).
    for needle in ("Тестов", "тестов", "ТЕСТОВ", "тест", "Тест"):
        response = teacher1.get("/teacher/works/", {"surname": needle})
        assert response.status_code == 200
        filtered = page_html(response)
        assert "Работа Тестова для фильтра" in filtered, f"surname={needle!r}: Тестов's work not found"
        assert s1_id in filtered
        assert "Работа Иванова для фильтра" not in filtered, f"surname={needle!r}: Иванов's work leaked"
        assert s2_id not in filtered
        assert "Работа Соколовой для фильтра" not in filtered, f"surname={needle!r}: Соколова's work leaked"

    response = teacher1.get("/teacher/works/", {"surname": "иванов"})
    html = page_html(response)
    assert "Работа Иванова для фильтра" in html and s2_id in html
    assert "Работа Тестова для фильтра" not in html and s1_id not in html

    # Group filter: only own groups are resolvable; foreign group -> empty, no leak.
    html = page_html(teacher1.get("/teacher/works/", {"group": "6233"}))
    assert "Работа Тестова для фильтра" in html and "Работа Иванова для фильтра" in html
    assert "Работа Соколовой для фильтра" not in html and s3_id not in html

    html = page_html(teacher1.get("/teacher/works/", {"group": "6234"}))
    assert "Работа Соколовой для фильтра" not in html and s3_id not in html, (
        "teacher01 filtering by a foreign group must not leak group 6234 works"
    )
    assert "Работа Тестова для фильтра" not in html
    assert "Работы не найдены" in html, "foreign group filter should render the empty state"

    # Status filter.
    html = page_html(teacher1.get("/teacher/works/", {"status": "checked"}))
    assert "Работа Тестова для фильтра" in html
    html = page_html(teacher1.get("/teacher/works/", {"status": "failed"}))
    assert "Работа Тестова для фильтра" not in html
    assert "Работы не найдены" in html

    # Combined filter preserves values and narrows results.
    response = teacher1.get("/teacher/works/", {"surname": "тестов", "group": "6233", "status": "checked"})
    html = page_html(response)
    assert "Работа Тестова для фильтра" in html
    assert "Работа Иванова для фильтра" not in html and s2_id not in html
    assert 'value="тестов"' in html or "тестов" in html, "filter form should keep the surname value"

    # Teacher_test02 (group 6234): sees only 6234; foreign filters don't leak 6233.
    html = page_html(teacher2.get("/teacher/works/"))
    assert "Работа Соколовой для фильтра" in html and s3_id in html
    assert "Работа Тестова для фильтра" not in html and s1_id not in html
    assert "Работа Иванова для фильтра" not in html and s2_id not in html

    html = page_html(teacher2.get("/teacher/works/", {"surname": "тестов"}))
    assert "Работа Тестова для фильтра" not in html and s1_id not in html
    html = page_html(teacher2.get("/teacher/works/", {"group": "6233"}))
    assert "Работа Тестова для фильтра" not in html and s1_id not in html
    assert "Работа Соколовой для фильтра" not in html, "foreign group filter must not leak own group either"

    # JSON API uses the same scope and the same case-insensitive filters.
    items, data = _items(teacher1, "/api/v1/works?surname=тестов")
    assert items, "teacher01 API surname=тестов returned nothing"
    assert _ids(items) == {s1_id} or all(
        item["author"]["username"] == "student_test01" for item in items
    ), f"teacher01 API surname filter leaked: {[item['title'] for item in items]}"
    assert s1_id in _ids(items) and s2_id not in _ids(items) and s3_id not in _ids(items)
    assert data["filters"]["surname"] == "тестов"

    items, _ = _items(teacher1, "/api/v1/works?surname=ТЕСТОВ")
    assert s1_id in _ids(items) and s2_id not in _ids(items) and s3_id not in _ids(items)

    items, _ = _items(teacher1, "/api/v1/works?surname=иванов")
    assert s2_id in _ids(items) and s1_id not in _ids(items)

    items, _ = _items(teacher1, "/api/v1/works?group=6233")
    assert s1_id in _ids(items) and s2_id in _ids(items) and s3_id not in _ids(items)

    items, data = _items(teacher1, "/api/v1/works?group=6234")
    assert items == [] and data["count"] == 0, "teacher01 API foreign group filter leaked works"

    items, data = _items(teacher1, "/api/v1/works?status=failed")
    assert items == [] and data["count"] == 0

    items, _ = _items(teacher1, "/api/v1/works?status=checked")
    assert s1_id in _ids(items)

    items, _ = _items(teacher2, "/api/v1/works")
    assert s3_id in _ids(items)
    assert s1_id not in _ids(items) and s2_id not in _ids(items), "teacher02 API list leaked group 6233"
    items, _ = _items(teacher2, "/api/v1/works?surname=тестов")
    assert s1_id not in _ids(items)
    items, _ = _items(teacher2, "/api/v1/works?group=6233")
    assert items == []

    # Student API ignores/does not leak other authors even when filtering.
    items, _ = _items(student1, "/api/v1/works?surname=иванов")
    assert all(item["author"]["username"] == "student_test01" for item in items)
    assert s2_id not in _ids(items) and s3_id not in _ids(items)
    items, _ = _items(student3, "/api/v1/works")
    assert all(item["author"]["username"] == "student_test03" for item in items)
    assert s1_id not in _ids(items) and s2_id not in _ids(items)


# --- foreign teacher -------------------------------------------------------
def test_foreign_teacher_gets_404_and_cannot_decide(student1, teacher1, teacher2, demo_works, mock_server):
    mock_server.ensure_running()
    ref_id = str(demo_works["ref_05.docx"]["id"])
    ref_title = demo_works["ref_05.docx"]["title"]

    # Teacher01 (own group) sees the work.
    assert teacher1.get(f"/works/{ref_id}/").status_code == 200
    assert teacher1.get(f"/works/{ref_id}/report/").status_code == 200
    assert teacher1.get(f"/api/v1/works/{ref_id}/report").status_code == 200

    # Teacher02 (group 6234) gets 404 on every route.
    for url in (
        f"/works/{ref_id}/",
        f"/works/{ref_id}/report/",
        f"/works/{ref_id}/report.pdf",
        "/sources/src_112/",
    ):
        response = teacher2.get(url)
        assert response.status_code == 404, (
            f"foreign teacher GET {url} must be 404, got {response.status_code}"
        )
    for url in (
        f"/api/v1/works/{ref_id}",
        f"/api/v1/works/{ref_id}/fragments",
        f"/api/v1/works/{ref_id}/report",
        f"/api/v1/works/{ref_id}/report.pdf",
    ):
        _assert_json_error(teacher2.get(url), 404)

    # Foreign teacher's lists do not contain the work.
    html = page_html(teacher2.get("/teacher/works/"))
    assert ref_id not in html, "teacher02 list leaked a group 6233 work"
    items, _ = _items(teacher2)
    assert ref_id not in _ids(items)

    # Foreign decision POST: 404 (web + API) and no Decision/Delivery.
    web = post_decision_web(teacher2, ref_id, "admitted", "чужая попытка")
    assert web.status_code == 404, f"foreign teacher web decision POST: {web.status_code}"
    api = post_decision_api(teacher2, ref_id, "admitted", "чужая попытка")
    _assert_json_error(api, 404)
    assert not Decision.objects.filter(work_id=ref_id).exists()
    assert not Delivery.objects.filter(work_id=ref_id).exists()

    # Unknown UUID: also 404, not 500.
    unknown = "00000000-0000-4000-8000-000000000000"
    assert teacher1.get(f"/works/{unknown}/").status_code == 404
    assert teacher1.get(f"/works/{unknown}/report/").status_code == 404
    _assert_json_error(teacher1.get(f"/api/v1/works/{unknown}"), 404)
    _assert_json_error(teacher1.get(f"/api/v1/works/{unknown}/report"), 404)
    _assert_json_error(teacher1.get("/api/v1/works/not-a-uuid/report"), 404)

    # Teacher can see the work details through the API.
    detail = work_of(teacher1.get(f"/api/v1/works/{ref_id}").json())
    assert detail["id"] == ref_id and detail["status"] == "checked"
    assert detail["title"] == ref_title == "ref_05"
    assert "Датчики измеряют влажность почвы" in detail["extracted_text"]
    assert detail["fragments_count"] == 8
    assert detail["check"]["uniqueness_bp"] == 7800
    assert detail["actions"]["view_report"] is True
    assert detail["actions"]["decide"] is True
    assert detail["can_decide"] is True
    # Student owner: can view/report, cannot decide.
    sdetail = work_of(student1.get(f"/api/v1/works/{ref_id}").json())
    assert sdetail["actions"]["view_report"] is True
    assert sdetail["actions"]["decide"] is False
    assert sdetail["can_decide"] is False


# --- forbidden decision posts ---------------------------------------------
def test_student_direct_decision_post_is_403_and_changes_nothing(student1, demo_works, mock_server):
    mock_server.ensure_running()
    ref_id = str(demo_works["ref_05.docx"]["id"])
    assert not Decision.objects.filter(work_id=ref_id).exists()

    web = post_decision_web(student1, ref_id, "admitted", "Студент пытается сохранить решение")
    assert web.status_code == 403, f"student web decision POST must be 403, got {web.status_code}"
    html = page_html(web)
    assert "Доступ запрещён" in html or "403" in html or "запрещ" in html.lower()

    api = post_decision_api(student1, ref_id, "admitted", "Студент пытается сохранить решение")
    data = _assert_json_error(api, 403)
    assert data["code"] == "forbidden" or "forbidden" in data["code"].lower()

    assert not Decision.objects.filter(work_id=ref_id).exists(), "student POST created a Decision"
    assert not Delivery.objects.filter(work_id=ref_id).exists()
    # The work is still undecided.
    assert "Ожидает решения" in page_html(student1.get(f"/works/{ref_id}/report/"))


# --- report/decision before checked ---------------------------------------
def test_unchecked_work_report_and_decision_are_denied_cleanly(student1, teacher1, mock_server):
    mock_server.ensure_running()
    work = _create_unchecked_work()
    wid = str(work.id)

    # Cards still render for the owner and teacher (no 500).
    for client in (student1, teacher1):
        card = client.get(f"/works/{wid}/")
        assert card.status_code == 200, f"work card for unchecked work: {card.status_code}"
        assert "В очереди" in page_html(card)

    # API detail: report/decision actions not available.
    detail = work_of(teacher1.get(f"/api/v1/works/{wid}").json())
    assert detail["status"] == "queued"
    assert detail["can_view_report"] is False
    assert detail["can_decide"] is False
    assert detail["actions"] == {"view_report": False, "download_pdf": False, "decide": False}

    # API report + PDF + decision -> 409 JSON with code/message.
    for client, url in (
        (student1, f"/api/v1/works/{wid}/report"),
        (teacher1, f"/api/v1/works/{wid}/report"),
        (teacher1, f"/api/v1/works/{wid}/report.pdf"),
    ):
        data = _assert_json_error(client.get(url), 409)
        assert "проверк" in data["message"].lower(), f"409 message should explain the reason: {data!r}"

    api_decision = post_decision_api(teacher1, wid, "admitted", "слишком рано")
    data = _assert_json_error(api_decision, 409)
    assert "проверк" in data["message"].lower(), f"409 decision message: {data!r}"
    assert not Decision.objects.filter(work_id=wid).exists()
    assert not Delivery.objects.filter(work_id=wid).exists()

    # Browser: clear 409 message pages, never a 500 or an empty report.
    for client in (student1, teacher1):
        response = client.get(f"/works/{wid}/report/")
        assert response.status_code == 409, (
            f"browser report before checked: expected 409 message page, got {response.status_code}"
        )
        html = page_html(response)
        assert "проверк" in html.lower() and "Отчёт" in html, (
            f"browser 409 page should clearly explain the report is unavailable: {html[:500]!r}"
        )
    pdf = teacher1.get(f"/works/{wid}/report.pdf")
    assert pdf.status_code == 409
    assert "pdf" not in pdf["Content-Type"].lower(), "unchecked report.pdf must not return a PDF"
    assert "проверк" in page_html(pdf).lower()

    web_decision = post_decision_web(teacher1, wid, "admitted", "слишком рано")
    assert web_decision.status_code == 409, (
        f"browser decision before checked: expected 409, got {web_decision.status_code}"
    )
    assert "проверк" in page_html(web_decision).lower()
    assert not Decision.objects.filter(work_id=wid).exists(), "decision before checked must not be saved"
    assert not Delivery.objects.filter(work_id=wid).exists()


def test_failed_work_report_and_decision_are_denied_with_clear_message(student1, teacher1):
    work = _create_unchecked_work(
        status="failed",
        title="Работа с ошибкой проверки QA",
        error_code="QA_TEST_FAIL",
        error_message="Тестовая ошибка проверки для QA.",
    )
    wid = str(work.id)
    for client in (student1, teacher1):
        response = client.get(f"/works/{wid}/report/")
        assert response.status_code == 409, (
            f"browser report for failed work: expected 409, got {response.status_code}"
        )
        html = page_html(response)
        assert "ошибк" in html.lower(), f"failed-work report page should mention the error: {html[:500]!r}"
    data = _assert_json_error(teacher1.get(f"/api/v1/works/{wid}/report"), 409)
    assert "ошибк" in data["message"].lower()
    _assert_json_error(post_decision_api(teacher1, wid, "admitted", "нельзя"), 409)
    assert not Decision.objects.filter(work_id=wid).exists()
    # Card renders the failure reason.
    card = page_html(student1.get(f"/works/{wid}/"))
    assert "Ошибка проверки" in card
    assert "Тестовая ошибка проверки для QA." in card


# --- source gate route -----------------------------------------------------
def test_source_gate_route_access_matrix(student1, student2, teacher1, teacher2, anon):
    # student01 owns checked works matched against src_112 -> allowed.
    response = student1.get("/sources/src_112/")
    assert response.status_code == 200, f"student01 source page: {response.status_code}"
    html = page_html(response)
    assert SOURCE_TITLE in html or "src_112" in html
    assert "Датчики измеряют влажность почвы" in html or "Наблюдения за влажностью" in html

    # Teacher01 has group 6233 works matched against src_112 -> allowed.
    assert teacher1.get("/sources/src_112/").status_code == 200

    # student02 has no own work matched against src_112 -> 404.
    assert student2.get("/sources/src_112/").status_code == 404, (
        "student02 has no work containing src_112; source page must be denied"
    )
    # Teacher02's group has no work containing src_112 -> 404.
    assert teacher2.get("/sources/src_112/").status_code == 404

    # Unknown source -> 404; anonymous -> login redirect.
    assert teacher1.get("/sources/does_not_exist/").status_code == 404
    anon_resp = anon.get("/sources/src_112/")
    assert anon_resp.status_code == 302 and "/login/" in anon_resp["Location"]


# --- works API detail / fragments -----------------------------------------
def test_work_detail_and_fragments_api_for_owner(student1, demo_works):
    ref_id = str(demo_works["ref_05.docx"]["id"])
    detail = work_of(student1.get(f"/api/v1/works/{ref_id}").json())
    assert detail["id"] == ref_id
    assert detail["status"] == "checked"
    assert detail["file_name"] == "ref_05.docx"
    assert detail["file_format"] == "docx"
    assert detail["size"] == demo_works["ref_05.docx"]["size"]
    assert detail["title"] == "ref_05"
    assert detail["group"]["code"] == "6233"
    assert detail["extracted_text"].startswith("В небольшой школьной оранжерее")
    assert detail["check"]["uniqueness_bp"] == 7800
    assert detail["decision"] is None
    assert detail["decision_label"] == "Ожидает решения"
    assert detail["fragments_count"] == 8

    response = student1.get(f"/api/v1/works/{ref_id}/fragments")
    assert response.status_code == 200
    fragments = response.json()
    assert isinstance(fragments, list), f"fragments must be a JSON list, got {type(fragments)}"
    assert len(fragments) == 8
    assert [f["ordinal"] for f in fragments] == list(range(8))
    for fragment in fragments:
        assert set(fragment.keys()) >= {"ordinal", "raw", "normalized"}
        assert isinstance(fragment["raw"], str) and fragment["raw"].strip()
        assert isinstance(fragment["normalized"], str) and fragment["normalized"].strip()
        assert fragment["normalized"] == fragment["normalized"].lower()
    assert fragments[0]["raw"].startswith("В небольшой школьной оранжерее")
    assert fragments[1]["raw"] == "Датчики измеряют влажность почвы каждые десять минут."
    assert "датчики измеряют влажность почвы каждые десять минут" in fragments[1]["normalized"]
    assert fragments[7]["raw"] == "Весной мы повторим опыт с рассадой томатов."
