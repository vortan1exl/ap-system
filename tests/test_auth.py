"""Authentication flow: login page, role redirects, logout POST, public health."""
from __future__ import annotations

import re

import pytest
from django.test import Client

from tests.helpers import anon_client, login_client, page_html, response_json


def test_health_is_public_json_ok(anon):
    response = anon.get("/health/")
    assert response.status_code == 200
    data = response_json(response)
    assert data == {"status": "ok"}, f"unexpected /health/ payload: {data!r}"


def test_login_page_renders_form(anon):
    response = anon.get("/login/")
    assert response.status_code == 200
    html = page_html(response)
    assert 'name="username"' in html, "login form must have a username field"
    assert 'name="password"' in html, "login form must have a password field"
    assert 'method="post"' in html
    assert "Вход" in html, "login page should be in Russian"
    assert "csrfmiddlewaretoken" in html, "login form must include a CSRF token"


def test_wrong_password_shows_error_and_does_not_log_in():
    client = Client()
    response = client.post("/login/", {"username": "student_test01", "password": "wrong-password"})
    assert response.status_code == 200, (
        f"wrong credentials should re-render the form (200), got {response.status_code}"
    )
    html = page_html(response)
    assert "alert-error" in html or "field-error" in html, "login error block missing from response"
    assert re.search(r"правильн|неверн|ошибк", html, re.IGNORECASE), (
        f"no clear wrong-credentials message in login response: {html[:500]!r}"
    )
    # Still anonymous: /works/ redirects to login, API returns 401.
    works = client.get("/works/")
    assert works.status_code == 302 and "/login/" in works["Location"]
    api = client.get("/api/v1/works")
    assert api.status_code == 401


def test_student_login_redirects_to_works():
    client = Client()
    response = client.post("/login/", {"username": "student_test01", "password": "Test#2026"})
    assert response.status_code == 302, f"student login expected 302, got {response.status_code}"
    assert response["Location"] == "/works/", f"student redirect target: {response['Location']!r}"
    page = client.get("/works/")
    assert page.status_code == 200
    assert "Мои работы" in page_html(page)


def test_teacher_login_redirects_to_teacher_works():
    client = Client()
    response = client.post("/login/", {"username": "teacher_test01", "password": "Teach#2026"})
    assert response.status_code == 302, f"teacher login expected 302, got {response.status_code}"
    assert response["Location"] == "/teacher/works/", (
        f"teacher redirect target: {response['Location']!r}"
    )
    page = client.get("/teacher/works/")
    assert page.status_code == 200
    assert "Работы студентов" in page_html(page)


def test_home_redirects_by_role(anon):
    response = anon.get("/")
    assert response.status_code == 302 and "/login/" in response["Location"], (
        f"anonymous / should redirect to /login/, got {response.status_code} {response.get('Location')!r}"
    )

    student = login_client("student_test01")
    response = student.get("/")
    assert response.status_code == 302 and response["Location"] == "/works/"

    teacher = login_client("teacher_test01")
    response = teacher.get("/")
    assert response.status_code == 302 and response["Location"] == "/teacher/works/"


def test_login_next_parameter_is_honoured():
    client = Client()
    response = client.post(
        "/login/?next=/works/", {"username": "student_test01", "password": "Test#2026"}
    )
    assert response.status_code == 302
    assert response["Location"] == "/works/", f"next redirect target: {response['Location']!r}"


def test_logout_is_post_only_and_ends_session():
    client = login_client("student_test01")
    assert client.get("/works/").status_code == 200

    get_logout = client.get("/logout/")
    assert get_logout.status_code == 405, (
        f"GET /logout/ must not log out (POST only per contract), got {get_logout.status_code}"
    )
    assert client.get("/works/").status_code == 200, "GET /logout/ must keep the session"

    post_logout = client.post("/logout/")
    assert post_logout.status_code in (302, 303), (
        f"POST /logout/ expected redirect, got {post_logout.status_code}"
    )
    assert "/login/" in post_logout["Location"]
    after = client.get("/works/")
    assert after.status_code == 302 and "/login/" in after["Location"], "session not ended by logout"
    api = client.get("/api/v1/works")
    assert api.status_code == 401, f"API after logout should be 401, got {api.status_code}"


def test_anonymous_browser_pages_redirect_to_login(anon):
    for path in ("/works/", "/works/new/", "/teacher/works/"):
        response = anon.get(path)
        assert response.status_code == 302, f"{path} should redirect anonymous users, got {response.status_code}"
        assert "/login/" in response["Location"], f"{path} redirect target: {response['Location']!r}"
