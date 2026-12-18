#!/usr/bin/env python
"""End-to-end HTTP smoke test for the Docker Compose stack (variant 2).

Standard library only: no Django, no pytest, no third-party packages. It talks
to the running stack over HTTP through Nginx, exactly like a browser/API
client would, so it can be run from the host while `docker compose up -d` is
active:

    $env:PYTHONUTF8='1'
    .\\.venv\\Scripts\\python.exe scripts\\docker_smoke.py
    # or with any Python 3.9+ on PATH:
    python scripts\\docker_smoke.py

What it checks against http://127.0.0.1:8080 (Nginx -> web:8000) and
http://127.0.0.1:8090 (mock IS; JSON journal):
  1. readiness: /health/ and mock /health; /login/ and /static/css/app.css 200
     through Nginx (the Server header is nginx);
  2. Nginx upload limits: an anonymous 10.8 MiB raw body (above the 10 MiB app
     limit, below the 11m proxy limit) is forwarded to Django -> JSON 401;
     a 12 MiB raw body is rejected by Nginx itself -> 413 JSON with
     «Размер файла превышает 10 МБ» and Content-Type application/json;
  3. student_test01 logs in through the real /login/ form (CSRF + cookies +
     same-origin Origin, proving Host $http_host is preserved through Nginx);
     a 10 485 761-byte DOCX upload through Nginx reaches Django and gets the
     app-level 413 JSON «Размер файла превышает 10 МБ», no Work is created;
  4. uploads docs/demo/input/ref_05.docx -> 201, checked, 78% / 22%,
     3 exact matches to src_112 in report API; report screen and PDF download;
     ref_05.pdf -> 78% (proves PDF text extraction in the image);
     ref_17.docx -> 71% / 29%, one paraphrase match [71,100) -> [22,51);
     original_01.docx -> 100%, no matches;
  5. teacher_test01 logs in, filters the student list by surname «Тестов»,
     opens the report screen + PDF, saves decision admitted + comment via
     POST /api/v1/works/<id>/decision;
  6. delivery reached the mock IS: API says delivered/HTTP 200; the mock
     journal (http://127.0.0.1:8090/journal?work_id=...) has exactly one row
     for the work with HTTP 200 and no work text in the six-key snapshot;
     identical repeat decision keeps revision 1 and adds no journal row;
     admin sees the same entry on the staff page /integration/journal/;
  7. student read-only: sees the decision, gets 403 JSON on POST decision,
     and the report screen has no decision form.

Addresses can be overridden with --base-url/--mock-url or the environment
variables DOCKER_BASE_URL (default http://127.0.0.1:8080) and DOCKER_MOCK_URL
(default http://127.0.0.1:8090).

Exits 0 when every check passes, 1 otherwise. Nothing is written to the host
and no demo data is hardcoded in application code; this is a test script.
"""
from __future__ import annotations

import argparse
import http.cookiejar
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DEMO_INPUT = ROOT / "docs" / "demo" / "input"

DEFAULT_BASE_URL = os.environ.get("DOCKER_BASE_URL", "http://127.0.0.1:8080")
DEFAULT_MOCK_URL = os.environ.get("DOCKER_MOCK_URL", "http://127.0.0.1:8090")

STUDENT = ("student_test01", "Test#2026")
TEACHER = ("teacher_test01", "Teach#2026")
ADMIN = ("admin", "Admin#2026")

DOCX_MIME = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
PDF_MIME = "application/pdf"

# Limits: MAX_FILE_SIZE mirrors works.services.extraction.MAX_FILE_SIZE (10
# MiB, inclusive); NGINX_BODY_LIMIT mirrors client_max_body_size 11m in
# nginx.conf. A valid upload (<= 10 MiB + multipart overhead) stays below the
# proxy limit; anything above 11m is rejected by Nginx before Django sees it.
MAX_FILE_SIZE = 10_485_760
NGINX_BODY_LIMIT = 11 * 1024 * 1024
OVERSIZE_MESSAGE = "Размер файла превышает 10 МБ"

COMMENT = "Заимствования оформлены корректно"
SEARCH_AREA = "Локальная база источников"
SOURCE_CODE = "src_112"
SNAPSHOT_KEYS = {"work_id", "uniqueness", "borrowed", "checked_at", "decision", "revision"}


# ---------------------------------------------------------------------------
# Tiny test harness
# ---------------------------------------------------------------------------
class Abort(Exception):
    """A precondition failed; remaining dependent checks cannot run."""


class Harness:
    def __init__(self) -> None:
        self.results: list[tuple[bool, str, str]] = []

    def check(self, name: str, ok: bool, detail: str = "") -> bool:
        ok = bool(ok)
        self.results.append((ok, name, detail))
        mark = "PASS" if ok else "FAIL"
        line = f"[{mark}] {name}"
        if detail:
            line += f" — {detail}"
        print(line, flush=True)
        return ok

    def require(self, name: str, ok: bool, detail: str = "") -> None:
        if not self.check(name, ok, detail):
            raise Abort(name)

    @property
    def failures(self) -> int:
        return sum(1 for ok, _, _ in self.results if not ok)


# ---------------------------------------------------------------------------
# HTTP helpers (stdlib only)
# ---------------------------------------------------------------------------
class Session:
    """Cookie-aware HTTP session with a CSRF token helper."""

    def __init__(self, base_url: str, timeout: float = 120.0) -> None:
        self.base = base_url.rstrip("/")
        self.timeout = timeout
        self.cookies = http.cookiejar.CookieJar()
        self.opener = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(self.cookies)
        )

    def csrf(self) -> str | None:
        for cookie in self.cookies:
            if cookie.name == "csrftoken":
                return cookie.value
        return None

    def request(
        self,
        method: str,
        path: str,
        *,
        data: bytes | None = None,
        headers: dict | None = None,
    ) -> tuple[int, object, bytes, str]:
        url = path if path.startswith("http://") or path.startswith("https://") else self.base + path
        request = urllib.request.Request(url, data=data, method=method, headers=headers or {})
        try:
            with self.opener.open(request, timeout=self.timeout) as response:
                return response.status, response.headers, response.read(), response.geturl()
        except urllib.error.HTTPError as exc:
            return exc.code, exc.headers, exc.read(), url


def parse_json(body: bytes):
    try:
        return json.loads(body.decode("utf-8"))
    except Exception:
        return None


def decode(body: bytes) -> str:
    return body.decode("utf-8", "replace")


def extract_csrf(html: str) -> str | None:
    for pattern in (
        r'name="csrfmiddlewaretoken"\s+value="([^"]+)"',
        r'value="([^"]+)"\s+name="csrfmiddlewaretoken"',
    ):
        match = re.search(pattern, html)
        if match:
            return match.group(1)
    return None


def probe(url: str, timeout: float = 2.0) -> bool:
    try:
        with urllib.request.urlopen(url, timeout=timeout) as response:
            return response.status == 200
    except Exception:
        return False


def login(session: Session, username: str, password: str, expected_path: str):
    """Log in through the real HTML form; returns (ok, detail)."""
    status, _headers, body, _final = session.request("GET", "/login/")
    if status != 200:
        return False, f"GET /login/ -> {status}"
    token = extract_csrf(decode(body)) or session.csrf()
    if not token:
        return False, "no CSRF token on /login/"
    form = urllib.parse.urlencode(
        {"username": username, "password": password, "csrfmiddlewaretoken": token}
    ).encode("utf-8")
    status, _headers, body, final_url = session.request(
        "POST",
        "/login/",
        data=form,
        headers={
            "Content-Type": "application/x-www-form-urlencoded",
            "Origin": session.base,
            "Referer": session.base + "/login/",
        },
    )
    final_path = urllib.parse.urlsplit(final_url).path.rstrip("/")
    ok = status == 200 and final_path == expected_path.rstrip("/")
    detail = f"user={username} status={status} final={urllib.parse.urlsplit(final_url).path}"
    return ok, detail


def get_json(session: Session, path: str):
    status, _headers, body, _final = session.request(
        "GET", path, headers={"Accept": "application/json"}
    )
    return status, parse_json(body)


def get_page(session: Session, path: str):
    status, _headers, body, final = session.request("GET", path)
    return status, decode(body), final


def get_pdf(session: Session, path: str):
    status, headers, body, _final = session.request("GET", path)
    return status, headers, body


def post_json(session: Session, path: str, payload: dict):
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    token = session.csrf() or ""
    status, _headers, body, _final = session.request(
        "POST",
        path,
        data=data,
        headers={
            "Content-Type": "application/json; charset=utf-8",
            "Accept": "application/json",
            "Origin": session.base,
            "X-CSRFToken": token,
            "Referer": session.base + "/",
        },
    )
    return status, parse_json(body), body


def multipart_body(fields: dict, file_name: str, content: bytes, content_type: str):
    boundary = "----dockerSmoke" + uuid.uuid4().hex
    chunks: list[bytes] = []
    for key, value in fields.items():
        chunks.append(
            (
                f"--{boundary}\r\n"
                f'Content-Disposition: form-data; name="{key}"\r\n\r\n'
                f"{value}\r\n"
            ).encode("utf-8")
        )
    chunks.append(
        (
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="file"; filename="{file_name}"\r\n'
            f"Content-Type: {content_type}\r\n\r\n"
        ).encode("utf-8")
    )
    chunks.append(content)
    chunks.append(f"\r\n--{boundary}--\r\n".encode("utf-8"))
    return b"".join(chunks), f"multipart/form-data; boundary={boundary}"


def upload_work(
    session: Session,
    demo_file: str,
    *,
    title: str,
    kind: str = "referat",
    discipline: str = "ОКПО",
):
    path = DEMO_INPUT / demo_file
    if not path.is_file():
        return 0, {"_error": f"demo file missing: {path}"}
    content = path.read_bytes()
    content_type = PDF_MIME if demo_file.lower().endswith(".pdf") else DOCX_MIME
    body, multipart_type = multipart_body(
        {"title": title, "kind": kind, "discipline": discipline},
        demo_file,
        content,
        content_type,
    )
    status, _headers, response_body, _final = session.request(
        "POST",
        "/api/v1/works",
        data=body,
        headers={
            "Content-Type": multipart_type,
            "Accept": "application/json",
            "Origin": session.base,
            "X-CSRFToken": session.csrf() or "",
            "Referer": session.base + "/works/new/",
        },
    )
    return status, parse_json(response_body) or {"_raw": decode(response_body)[:300]}


def mock_get_json(mock_base: str, path: str, timeout: float = 10.0):
    url = mock_base.rstrip("/") + path
    request = urllib.request.Request(url, headers={"Accept": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.status, parse_json(response.read())
    except urllib.error.HTTPError as exc:
        return exc.code, parse_json(exc.read())
    except Exception as exc:  # connection refused, timeout, etc.
        return 0, {"_error": str(exc)}


# ---------------------------------------------------------------------------
# Scenario
# ---------------------------------------------------------------------------
def run(args, harness: Harness) -> None:
    base = args.base_url.rstrip("/")
    mock_base = args.mock_url.rstrip("/")

    # --- 0. Readiness -------------------------------------------------------
    print(f"Target: web={base} mock={mock_base}", flush=True)
    deadline = time.time() + args.wait
    web_up = mock_up = False
    while time.time() < deadline:
        web_up = probe(base + "/health/", timeout=2.0)
        mock_up = probe(mock_base + "/health", timeout=2.0)
        if web_up and mock_up:
            break
        time.sleep(2)
    harness.require("web /health/ reachable", web_up, f"{base}/health/")
    harness.require("mock /health reachable", mock_up, f"{mock_base}/health")

    anon = Session(base, timeout=args.timeout)

    # --- 0b. Nginx upload ceilings ------------------------------------------
    # The public origin is Nginx (11m body limit); Django enforces the real
    # per-file limit of 10 MiB. These two anonymous raw-body probes separate
    # the two layers without needing to know anything about the app image:
    #   * 10.8 MiB (10 MiB < size < 11 MiB): Nginx forwards it, Django's guest
    #     middleware answers JSON 401 -> the proxy limit is not 10 MiB;
    #   * 12 MiB (> 11m): Nginx rejects it itself -> JSON 413, never the stock
    #     HTML error page.
    print("\n== Nginx upload limits (413 JSON) ==", flush=True)
    forwarded_probe = b"x" * int(10.8 * 1024 * 1024)
    status, _h, body, _f = anon.request(
        "POST",
        "/api/v1/works",
        data=forwarded_probe,
        headers={"Content-Type": "application/octet-stream", "Accept": "application/json"},
    )
    payload = parse_json(body)
    harness.check(
        "anonymous 10.8 MiB body (over 10 MiB, under Nginx 11m) forwarded to Django -> JSON 401",
        status == 401 and isinstance(payload, dict) and payload.get("code") == "UNAUTHORIZED",
        f"status={status} body={decode(body)[:120]}",
    )
    nginx_oversize = b"x" * (12 * 1024 * 1024)
    status, headers, body, _f = anon.request(
        "POST",
        "/api/v1/works",
        data=nginx_oversize,
        headers={"Content-Type": "application/octet-stream", "Accept": "application/json"},
    )
    payload = parse_json(body)
    content_type = str(headers.get("Content-Type", ""))
    server = str(headers.get("Server", ""))
    harness.check(
        "anonymous 12 MiB body -> Nginx-level 413 JSON «Размер файла превышает 10 МБ»",
        status == 413
        and "application/json" in content_type
        and "charset=utf-8" in content_type.lower()
        and isinstance(payload, dict)
        and payload.get("code") == "FILE_TOO_LARGE"
        and payload.get("message") == OVERSIZE_MESSAGE
        and "nginx" in server.lower()
        and "<html" not in decode(body).lower(),
        f"status={status} type={content_type} server={server} body={decode(body)[:140]}",
    )

    # --- 1. Public pages ----------------------------------------------------
    status, headers, body, _f = anon.request("GET", "/health/")
    payload = parse_json(body)
    server = str(headers.get("Server", ""))
    harness.check(
        "GET /health/ -> 200 JSON via Nginx",
        status == 200
        and isinstance(payload, dict)
        and payload.get("status") == "ok"
        and "nginx" in server.lower(),
        f"status={status} server={server} body={decode(body)[:80]}",
    )
    status, html, _final = get_page(anon, "/login/")
    harness.check(
        "GET /login/ -> 200 Russian login form",
        status == 200 and "csrfmiddlewaretoken" in html and "password" in html,
        f"status={status} bytes={len(html.encode('utf-8'))}",
    )
    status, headers, body, _f = anon.request("GET", "/static/css/app.css")
    harness.check(
        "GET /static/css/app.css -> 200 local CSS",
        status == 200 and len(body) > 500 and "css" in str(headers.get("Content-Type", "")),
        f"status={status} bytes={len(body)} type={headers.get('Content-Type', '')}",
    )

    # --- 2. Student login + uploads ----------------------------------------
    print("\n== Student: login, uploads, report/PDF ==", flush=True)
    student = Session(base, timeout=args.timeout)
    ok, detail = login(student, *STUDENT, expected_path="/works/")
    harness.require("student_test01 login via /login/ form", ok, detail)
    status, html, _final = get_page(student, "/works/")
    harness.check(
        "student «Мои работы» page -> 200",
        status == 200 and "Мои работы" in html,
        f"status={status}",
    )

    run_id = time.strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:6]

    # 2.0 App-level oversize: a 10 485 761-byte (10 MiB + 1) .docx multipart
    # body is ~10.49 MB, i.e. below Nginx's 11m limit, so it reaches Django,
    # whose per-file limit answers 413 JSON. No Work may be created.
    oversize_title = f"Docker smoke {run_id} oversize"
    oversize_body, oversize_type = multipart_body(
        {"title": oversize_title, "kind": "referat", "discipline": "ОКПО"},
        "oversize_check.docx",
        b"x" * (MAX_FILE_SIZE + 1),
        DOCX_MIME,
    )
    status, headers, response_body, _f = student.request(
        "POST",
        "/api/v1/works",
        data=oversize_body,
        headers={
            "Content-Type": oversize_type,
            "Accept": "application/json",
            "Origin": base,
            "X-CSRFToken": student.csrf() or "",
            "Referer": base + "/works/new/",
        },
    )
    payload = parse_json(response_body)
    content_type = str(headers.get("Content-Type", ""))
    harness.check(
        "10 485 761-byte .docx via Nginx -> app-level 413 JSON «Размер файла превышает 10 МБ»",
        status == 413
        and "application/json" in content_type
        and isinstance(payload, dict)
        and payload.get("code") == "FILE_TOO_LARGE"
        and payload.get("message") == OVERSIZE_MESSAGE,
        f"status={status} type={content_type} body={decode(response_body)[:160]}",
    )

    # 2a. ref_05.docx -> 78% (22% borrowed), 3 exact matches
    ref05_title = f"Docker smoke {run_id} ref_05"
    status, data = upload_work(student, "ref_05.docx", title=ref05_title)
    body_data = data if isinstance(data, dict) else {}
    ref05_id = body_data.get("id")
    harness.require(
        "upload ref_05.docx -> 201",
        status == 201 and bool(ref05_id),
        f"status={status} id={ref05_id} error={body_data.get('error') or body_data.get('message') or body_data.get('_raw', '')}",
    )
    harness.check(
        "ref_05.docx upload response: checked / 78% / 22%",
        body_data.get("status") == "checked"
        and body_data.get("uniqueness_bp") == 7800
        and body_data.get("borrowed_bp") == 2200,
        f"status={body_data.get('status')} uniqueness_bp={body_data.get('uniqueness_bp')} borrowed_bp={body_data.get('borrowed_bp')}",
    )

    status, detail_json = get_json(student, f"/api/v1/works/{ref05_id}")
    harness.check(
        "GET /api/v1/works/<ref05> -> checked 78% (7800 bp)",
        status == 200
        and isinstance(detail_json, dict)
        and detail_json.get("status") == "checked"
        and detail_json.get("uniqueness_bp") == 7800
        and detail_json.get("borrowed_bp") == 2200
        and detail_json.get("file_name") == "ref_05.docx",
        f"status={status} work_status={detail_json.get('status') if isinstance(detail_json, dict) else '?'} "
        f"uniqueness_bp={detail_json.get('uniqueness_bp') if isinstance(detail_json, dict) else '?'} "
        f"borrowed_bp={detail_json.get('borrowed_bp') if isinstance(detail_json, dict) else '?'}",
    )

    status, ref05_report = get_json(student, f"/api/v1/works/{ref05_id}/report")
    included = [m for m in (ref05_report or {}).get("matches", []) if m.get("included")]
    sources = (ref05_report or {}).get("sources", [])
    share_sum = sum(int(s.get("share_bp", 0)) for s in sources)
    harness.check(
        "ref_05 report API: 3 exact matches to src_112, 22% source share",
        status == 200
        and len(included) == 3
        and all(m.get("kind") == "exact" for m in included)
        and all(m.get("source_code") == SOURCE_CODE for m in included)
        and ([s.get("code") for s in sources] == [SOURCE_CODE])
        and sources[0].get("share_bp") == 2200
        and share_sum + (ref05_report or {}).get("uniqueness_bp", 0) == 10000
        and (ref05_report or {}).get("search_area") == SEARCH_AREA,
        f"status={status} matches={len(included)} kinds={[m.get('kind') for m in included]} "
        f"sources={[(s.get('code'), s.get('share_bp')) for s in sources]} "
        f"sum_check={share_sum}+{(ref05_report or {}).get('uniqueness_bp')}",
    )

    status, html, _final = get_page(student, f"/works/{ref05_id}/report/")
    harness.check(
        "student report screen -> 200 with 78%, source src_112, title",
        status == 200
        and "78%" in html
        and SOURCE_CODE in html
        and ref05_title in html
        and "Тестов" in html,
        f"status={status} bytes={len(html.encode('utf-8'))}",
    )

    status, headers, pdf_bytes = get_pdf(student, f"/works/{ref05_id}/report.pdf")
    disposition = str(headers.get("Content-Disposition", ""))
    harness.check(
        "student report PDF -> 200 application/pdf attachment report_<id>.pdf",
        status == 200
        and "application/pdf" in str(headers.get("Content-Type", ""))
        and "attachment" in disposition
        and f"report_{ref05_id}.pdf" in disposition
        and pdf_bytes.startswith(b"%PDF-")
        and len(pdf_bytes) > 1000,
        f"status={status} bytes={len(pdf_bytes)} disposition={disposition}",
    )

    # 2b. ref_05.pdf -> same 78% (proves PyMuPDF extraction in the container)
    ref05_pdf_title = f"Docker smoke {run_id} ref_05 pdf"
    status, data = upload_work(student, "ref_05.pdf", title=ref05_pdf_title)
    body_data = data if isinstance(data, dict) else {}
    ref05_pdf_id = body_data.get("id")
    harness.check(
        "upload ref_05.pdf -> 201, checked / 78% (PyMuPDF in image)",
        status == 201
        and bool(ref05_pdf_id)
        and body_data.get("status") == "checked"
        and body_data.get("uniqueness_bp") == 7800
        and body_data.get("file_name") == "ref_05.pdf",
        f"status={status} id={ref05_pdf_id} work_status={body_data.get('status')} "
        f"uniqueness_bp={body_data.get('uniqueness_bp')}",
    )
    if ref05_pdf_id:
        status, pdf_report = get_json(student, f"/api/v1/works/{ref05_pdf_id}/report")
        inc = [m for m in (pdf_report or {}).get("matches", []) if m.get("included")]
        harness.check(
            "ref_05.pdf report: 3 exact matches (same as DOCX)",
            status == 200 and len(inc) == 3 and all(m.get("kind") == "exact" for m in inc),
            f"status={status} included={len(inc)}",
        )

    # 2c. ref_17.docx -> 71% (29% paraphrase), one paraphrase match
    ref17_title = f"Docker smoke {run_id} ref_17"
    status, data = upload_work(student, "ref_17.docx", title=ref17_title)
    body_data = data if isinstance(data, dict) else {}
    ref17_id = body_data.get("id")
    harness.require(
        "upload ref_17.docx -> 201",
        status == 201 and bool(ref17_id),
        f"status={status} id={ref17_id} error={body_data.get('error') or body_data.get('message') or ''}",
    )
    status, ref17_report = get_json(student, f"/api/v1/works/{ref17_id}/report")
    inc = [m for m in (ref17_report or {}).get("matches", []) if m.get("included")]
    match0 = inc[0] if len(inc) == 1 else {}
    harness.check(
        "ref_17.docx: 71% / 29%, one paraphrase [71,100)->[22,51)",
        status == 200
        and (ref17_report or {}).get("uniqueness_bp") == 7100
        and (ref17_report or {}).get("borrowed_bp") == 2900
        and len(inc) == 1
        and match0.get("kind") == "paraphrase"
        and match0.get("work_span") == [71, 100]
        and match0.get("source_span") == [22, 51]
        and match0.get("source_code") == SOURCE_CODE,
        f"status={status} uniqueness_bp={(ref17_report or {}).get('uniqueness_bp')} "
        f"borrowed_bp={(ref17_report or {}).get('borrowed_bp')} matches={len(inc)} "
        f"kind={match0.get('kind')} work_span={match0.get('work_span')} source_span={match0.get('source_span')}",
    )

    # 2d. original_01.docx -> 100%, no matches
    original_title = f"Docker smoke {run_id} original_01"
    status, data = upload_work(student, "original_01.docx", title=original_title)
    body_data = data if isinstance(data, dict) else {}
    original_id = body_data.get("id")
    harness.require(
        "upload original_01.docx -> 201",
        status == 201 and bool(original_id),
        f"status={status} id={original_id} error={body_data.get('error') or body_data.get('message') or ''}",
    )
    status, original_report = get_json(student, f"/api/v1/works/{original_id}/report")
    inc = [m for m in (original_report or {}).get("matches", []) if m.get("included")]
    harness.check(
        "original_01.docx: 100% / 0%, no matches, no sources",
        status == 200
        and (original_report or {}).get("uniqueness_bp") == 10000
        and (original_report or {}).get("borrowed_bp") == 0
        and len(inc) == 0
        and (original_report or {}).get("sources") == [],
        f"status={status} uniqueness_bp={(original_report or {}).get('uniqueness_bp')} "
        f"borrowed_bp={(original_report or {}).get('borrowed_bp')} matches={len(inc)}",
    )

    status, html, _final = get_page(student, "/works/")
    harness.check(
        "student list shows all uploaded works; rejected oversize work is absent",
        status == 200
        and ref05_title in html
        and ref17_title in html
        and original_title in html
        and oversize_title not in html,
        f"status={status}",
    )

    # --- 3. Teacher: list filter, report, PDF, decision ---------------------
    print("\n== Teacher: filter, report/PDF, decision ==", flush=True)
    teacher = Session(base, timeout=args.timeout)
    ok, detail = login(teacher, *TEACHER, expected_path="/teacher/works/")
    harness.require("teacher_test01 login via /login/ form", ok, detail)
    status, html, _final = get_page(
        teacher, "/teacher/works/?" + urllib.parse.urlencode({"surname": "Тестов"})
    )
    harness.check(
        "teacher list filter surname=Тестов (case-insensitive) finds work",
        status == 200 and ref05_title in html and ref17_title in html,
        f"status={status}",
    )
    status, html, _final = get_page(teacher, f"/works/{ref05_id}/report/")
    harness.check(
        "teacher report screen -> 200 with student, 78%, source, decision form",
        status == 200
        and "Тестов" in html
        and "78%" in html
        and SOURCE_CODE in html
        and f'/works/{ref05_id}/decision/' in html,
        f"status={status} bytes={len(html.encode('utf-8'))}",
    )
    status, headers, pdf_bytes = get_pdf(teacher, f"/works/{ref05_id}/report.pdf")
    harness.check(
        "teacher report PDF -> 200 %PDF-",
        status == 200
        and "application/pdf" in str(headers.get("Content-Type", ""))
        and pdf_bytes.startswith(b"%PDF-")
        and len(pdf_bytes) > 1000,
        f"status={status} bytes={len(pdf_bytes)}",
    )

    decision_path = f"/api/v1/works/{ref05_id}/decision"
    status, decision_json, raw = post_json(
        teacher, decision_path, {"decision": "admitted", "comment": COMMENT}
    )
    decision_json = decision_json if isinstance(decision_json, dict) else {}
    delivery = decision_json.get("delivery") if isinstance(decision_json.get("delivery"), dict) else {}
    snapshot = delivery.get("snapshot") if isinstance(delivery.get("snapshot"), dict) else {}
    harness.check(
        "teacher decision POST -> 200 admitted, revision 1, delivered HTTP 200",
        status == 200
        and decision_json.get("decision") == "admitted"
        and decision_json.get("comment") == COMMENT
        and decision_json.get("revision") == 1
        and decision_json.get("delivery_state") == "delivered"
        and delivery.get("state") == "delivered"
        and delivery.get("last_http") == 200
        and delivery.get("idempotency_key") == f"{ref05_id}:1",
        f"status={status} decision={decision_json.get('decision')} revision={decision_json.get('revision')} "
        f"delivery_state={decision_json.get('delivery_state')} last_http={delivery.get('last_http')} "
        f"raw={decode(raw)[:160] if not decision_json else ''}",
    )
    harness.check(
        "delivery snapshot has exactly the six keys (no work text)",
        set(snapshot.keys()) == SNAPSHOT_KEYS
        and snapshot.get("work_id") == ref05_id
        and snapshot.get("revision") == 1
        and snapshot.get("decision") == "admitted"
        and float(snapshot.get("uniqueness", -1)) == 78.0
        and float(snapshot.get("borrowed", -1)) == 22.0,
        f"keys={sorted(snapshot.keys())} uniqueness={snapshot.get('uniqueness')} borrowed={snapshot.get('borrowed')}",
    )

    # Identical repeat: same revision, no new delivery / journal row.
    status2, dup_json, _raw = post_json(
        teacher, decision_path, {"decision": "admitted", "comment": COMMENT}
    )
    dup_json = dup_json if isinstance(dup_json, dict) else {}
    harness.check(
        "duplicate identical decision -> revision 1, delivered, no resend",
        status2 == 200
        and dup_json.get("revision") == 1
        and dup_json.get("delivery_state") == "delivered",
        f"status={status2} revision={dup_json.get('revision')} delivery_state={dup_json.get('delivery_state')}",
    )

    # --- 4. Mock IS journal + staff page -----------------------------------
    print("\n== Mock IS journal and staff page ==", flush=True)
    status, journal = mock_get_json(mock_base, f"/journal?work_id={ref05_id}")
    entries = journal if isinstance(journal, list) else []
    entry = entries[0] if len(entries) == 1 else {}
    harness.check(
        "GET mock /journal?work_id=<ref05> -> exactly one row, HTTP 200, admitted",
        status == 200
        and len(entries) == 1
        and entry.get("work_id") == ref05_id
        and entry.get("idempotency_key") == f"{ref05_id}:1"
        and entry.get("decision") == "admitted"
        and entry.get("revision") == 1
        and float(entry.get("uniqueness", -1)) == 78.0
        and float(entry.get("borrowed", -1)) == 22.0
        and entry.get("response_code") == 200
        and entry.get("http_status") == 200
        and entry.get("duplicates") == 0,
        f"status={status} rows={len(entries)} key={entry.get('idempotency_key')} "
        f"decision={entry.get('decision')} uniqueness={entry.get('uniqueness')} "
        f"borrowed={entry.get('borrowed')} http={entry.get('http_status')} duplicates={entry.get('duplicates')}",
    )

    admin = Session(base, timeout=args.timeout)
    ok, detail = login(admin, *ADMIN, expected_path="/teacher/works/")
    harness.require("admin login via /login/ form", ok, detail)
    status, html, _final = get_page(admin, "/integration/journal/")
    harness.check(
        "staff page /integration/journal/ -> 200 shows the work, HTTP 200 and shared journal path",
        status == 200
        and ref05_id in html
        and "Допущена к защите" in html
        and "/data/journal/journal.sqlite3" in html,
        f"status={status} has_work={ref05_id in html} journal_path={'/data/journal/journal.sqlite3' in html}",
    )

    # --- 5. Student read-only after decision -------------------------------
    print("\n== Student read-only after decision ==", flush=True)
    status, detail_json = get_json(student, f"/api/v1/works/{ref05_id}")
    decision_payload = detail_json.get("decision") if isinstance(detail_json, dict) else None
    harness.check(
        "student API detail shows decision admitted + comment",
        status == 200
        and isinstance(decision_payload, dict)
        and decision_payload.get("decision") == "admitted"
        and decision_payload.get("comment") == COMMENT,
        f"status={status} decision={(decision_payload or {}).get('decision')} "
        f"comment={(decision_payload or {}).get('comment')}",
    )
    status, html, _final = get_page(student, f"/works/{ref05_id}/report/")
    harness.check(
        "student report screen read-only: decision/comment shown, no decision form",
        status == 200
        and "Допущена к защите" in html
        and COMMENT in html
        and f"/works/{ref05_id}/decision/" not in html,
        f"status={status} has_decision={'Допущена к защите' in html} "
        f"has_form={f'/works/{ref05_id}/decision/' in html}",
    )
    status, denied, raw = post_json(
        student, decision_path, {"decision": "revision_required", "comment": "student attempt"}
    )
    denied = denied if isinstance(denied, dict) else {}
    harness.check(
        "student POST /api/v1/works/<id>/decision -> 403 JSON forbidden, decision unchanged",
        status == 403 and denied.get("code") == "forbidden",
        f"status={status} code={denied.get('code')} raw={decode(raw)[:120]}",
    )
    status, journal_after = mock_get_json(mock_base, f"/journal?work_id={ref05_id}")
    harness.check(
        "journal unchanged after student attempt (still one row, admitted)",
        status == 200
        and isinstance(journal_after, list)
        and len(journal_after) == 1
        and journal_after[0].get("decision") == "admitted",
        f"rows={len(journal_after) if isinstance(journal_after, list) else '?'}",
    )


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------
def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        description=(
            "HTTP end-to-end smoke test for the Docker Compose stack "
            "(variant 2: Nginx -> web, mock IS, PostgreSQL)."
        )
    )
    parser.add_argument(
        "--base-url",
        default=DEFAULT_BASE_URL,
        help="public web base URL through Nginx (env DOCKER_BASE_URL; default http://127.0.0.1:8080)",
    )
    parser.add_argument(
        "--mock-url",
        default=DEFAULT_MOCK_URL,
        help="mock IS base URL (env DOCKER_MOCK_URL; default http://127.0.0.1:8090)",
    )
    parser.add_argument("--timeout", type=float, default=120.0, help="HTTP timeout, seconds")
    parser.add_argument(
        "--wait", type=float, default=60.0, help="seconds to wait for both /health endpoints"
    )
    args = parser.parse_args(argv)

    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

    harness = Harness()
    aborted = ""
    try:
        run(args, harness)
    except Abort as exc:
        aborted = str(exc)
        print(f"\nABORTED: precondition failed: {aborted}", flush=True)
    except KeyboardInterrupt:
        print("\nInterrupted.", flush=True)
        return 130

    total = len(harness.results)
    failed = harness.failures
    passed = total - failed
    print("\n" + "=" * 64, flush=True)
    if failed == 0 and not aborted:
        print(f"SMOKE OK: {passed}/{total} checks passed.", flush=True)
        return 0
    print(f"SMOKE FAILED: {passed}/{total} checks passed, {failed} failed.", flush=True)
    for ok, name, detail in harness.results:
        if not ok:
            print(f"  FAIL: {name}" + (f" — {detail}" if detail else ""), flush=True)
    return 1


if __name__ == "__main__":
    sys.exit(main())
