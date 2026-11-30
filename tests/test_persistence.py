"""Persistence: data survives closed connections and a fresh process on the same DB.

The test writes a work, a check, a decision and a delivered Delivery, closes
all Django DB connections, then:
  * uses brand-new test clients (fresh login) to read the data back;
  * runs a separate Python process with the regular ``config.settings`` +
    ``SQLITE_DB_PATH`` pointing at the QA SQLite file and reads the rows
    directly from disk.
This proves data is in the isolated SQLite file, not in process memory.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

from django.conf import settings
from django.db import connections
from django.test import Client

from tests.helpers import (
    QUOTE_7,
    make_docx_bytes,
    page_html,
    post_decision_api,
    report_of,
    response_json,
    upload_ok,
)

ROOT = Path(__file__).resolve().parent.parent
COMMENT = "Сохранность данных подтверждена"
TITLE = "Работа для проверки сохранности данных"


def _fresh_login(username: str, password: str) -> Client:
    client = Client()
    response = client.post("/login/", {"username": username, "password": password})
    assert response.status_code == 302, f"fresh login {username} failed: {response.status_code}"
    return client


def _read_in_fresh_process(work_id: str, db_path: Path) -> dict:
    code = (
        "import json\n"
        "from works.models import Work, Check, Decision, Delivery\n"
        f"w = Work.objects.get(pk='{work_id}')\n"
        "c = Check.objects.get(work=w)\n"
        "d = Decision.objects.get(work=w)\n"
        "dl = Delivery.objects.get(work=w, revision=d.revision)\n"
        "data = {\n"
        "    'work_id': str(w.pk),\n"
        "    'status': w.status,\n"
        "    'title': w.title,\n"
        "    'author': w.author.username,\n"
        "    'group': w.group.code if w.group else None,\n"
        "    'file_name': w.file_name,\n"
        "    'file_storage_name': w.file.name,\n"
        "    'uniqueness_bp': c.uniqueness_bp,\n"
        "    'borrowed_bp': c.borrowed_bp,\n"
        "    'tokens_n': c.tokens_n,\n"
        "    'covered_c': c.covered_c,\n"
        "    'decision': d.decision,\n"
        "    'comment': d.comment,\n"
        "    'revision': d.revision,\n"
        "    'delivery_state': dl.state,\n"
        "    'delivery_revision': dl.revision,\n"
        "    'delivery_last_http': dl.last_http,\n"
        "    'delivery_attempts': dl.attempts,\n"
        "}\n"
        "print('QA_JSON:' + json.dumps(data, ensure_ascii=False))\n"
    )
    env = os.environ.copy()
    env.update(
        {
            "SQLITE_DB_PATH": str(db_path),
            "DJANGO_SETTINGS_MODULE": "config.settings",  # the real settings, not tests.qa_settings
            "PYTHONUTF8": "1",
        }
    )
    # QA_DB_PATH is irrelevant for config.settings; drop it so nothing can fall back.
    env.pop("QA_DB_PATH", None)
    env.pop("QA_MEDIA_ROOT", None)
    proc = subprocess.run(
        [sys.executable, str(ROOT / "manage.py"), "shell", "-c", code],
        cwd=str(ROOT),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=120,
    )
    assert proc.returncode == 0, (
        f"fresh-process DB read failed (rc={proc.returncode}):\nSTDOUT:\n{proc.stdout[-1500:]}\nSTDERR:\n{proc.stderr[-1500:]}"
    )
    for line in proc.stdout.splitlines():
        if line.startswith("QA_JSON:"):
            return json.loads(line[len("QA_JSON:"):])
    raise AssertionError(f"fresh process produced no QA_JSON line:\n{proc.stdout[-1500:]}\n{proc.stderr[-1500:]}")


def test_data_persists_after_connections_close_and_fresh_process(mock_server, student1, teacher1):
    mock_server.ensure_running()
    db_path = Path(settings.DATABASES["default"]["NAME"]).resolve()
    assert db_path.name == "qa_test.sqlite3", f"unexpected QA database path: {db_path}"
    assert db_path.exists()

    # 1. Create fresh state: a non-demo 17-token work (7/17 -> 4118 bp borrowed).
    content = make_docx_bytes(
        [
            "Команда инженеров тщательно проверила прототип нового устройства перед началом испытаний.",
            QUOTE_7,
        ]
    )
    work_json, _ = upload_ok(student1, "persistence_17.docx", content, title=TITLE)
    work_id = str(work_json["id"])
    assert work_json["status"] == "checked"

    report_before = report_of(student1.get(f"/api/v1/works/{work_id}/report").json())
    assert report_before["uniqueness_bp"] == 5882 and report_before["borrowed_bp"] == 4118

    # 2. Teacher decision with mock up -> delivered.
    response = post_decision_api(teacher1, work_id, "admitted", COMMENT)
    assert response.status_code == 200, f"decision API failed: {response.status_code} {page_html(response)[:300]!r}"
    payload = response_json(response)
    delivery = payload.get("delivery") or {}
    assert delivery.get("state") == "delivered", f"delivery not delivered before restart: {delivery!r}"
    assert delivery.get("last_http") == 200

    # 3. Close every Django DB connection: no state may stay in process memory.
    connections.close_all()

    # 4. Fresh clients (new login through /login/) read the same data.
    fresh_student = _fresh_login("student_test01", "Test#2026")
    fresh_teacher = _fresh_login("teacher_test01", "Teach#2026")

    report_after = report_of(fresh_student.get(f"/api/v1/works/{work_id}/report").json())
    assert report_after["work_id"] == work_id
    assert report_after["title"] == TITLE
    assert report_after["student_name"] == "Тестов Иван"
    assert report_after["group_code"] == "6233"
    assert report_after["uniqueness_bp"] == 5882
    assert report_after["borrowed_bp"] == 4118
    assert report_after["uniqueness"] == 58.82 and report_after["borrowed"] == 41.18
    assert len(report_after["included_matches"]) == 1

    page = fresh_student.get(f"/works/{work_id}/report/")
    assert page.status_code == 200
    html = page_html(page)
    assert TITLE in html and "58.82%" in html and "41.18%" in html
    assert "Допущена к защите" in html or "Допущена" in html
    assert COMMENT in html, "student's fresh view must show the saved decision comment"

    tpage = fresh_teacher.get(f"/works/{work_id}/report/")
    assert tpage.status_code == 200
    thtml = page_html(tpage)
    assert COMMENT in thtml and "Допущена к защите" in thtml
    assert 'name="decision"' in thtml, "teacher should still be able to edit the decision"

    fresh_detail = fresh_student.get(f"/api/v1/works/{work_id}").json()
    assert fresh_detail["status"] == "checked"
    assert fresh_detail["decision"]["decision"] == "admitted"
    assert fresh_detail["decision"]["comment"] == COMMENT
    assert fresh_detail["decision"]["revision"] == 1
    assert fresh_detail["check"]["uniqueness_bp"] == 5882
    assert fresh_detail["size"] == len(content)

    # 5. A brand-new Python process using the real config.settings reads the
    #    SQLite file directly from disk: work, check, decision and delivery.
    db_data = _read_in_fresh_process(work_id, db_path)
    assert db_data["work_id"] == work_id
    assert db_data["status"] == "checked"
    assert db_data["title"] == TITLE
    assert db_data["author"] == "student_test01"
    assert db_data["group"] == "6233"
    assert db_data["file_name"] == "persistence_17.docx"
    assert db_data["uniqueness_bp"] == 5882
    assert db_data["borrowed_bp"] == 4118
    assert db_data["tokens_n"] == 17 and db_data["covered_c"] == 7
    assert db_data["decision"] == "admitted"
    assert db_data["comment"] == COMMENT
    assert db_data["revision"] == 1
    assert db_data["delivery_state"] == "delivered"
    assert db_data["delivery_revision"] == 1
    assert db_data["delivery_last_http"] == 200
    assert db_data["delivery_attempts"] == 1

    # The uploaded original file is still on disk at its stored media path.
    stored = db_data["file_storage_name"]
    assert stored, "work.file storage name is empty after restart"
    media_path = Path(settings.MEDIA_ROOT) / stored
    assert media_path.exists(), f"stored upload missing after restart: {media_path}"
    assert media_path.read_bytes() == content, "stored upload content changed after restart"

    # 6. Mock journal on disk also persisted the delivered result across the
    #    subprocess/connection churn.
    rows = mock_server.journal_rows_for_work(work_id, revision=1)
    assert len(rows) == 1 and rows[0]["response_code"] == 200
    sqlite_rows = mock_server.journal_sqlite_rows(work_id)
    assert any(str(r.get("work_id")) == work_id and int(r.get("response_code", 0)) == 200 for r in sqlite_rows)
