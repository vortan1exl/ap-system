"""End-to-end DEMO.md walk-through on a fresh, isolated stand.

Creates ONLY QA-owned demo artefacts under ``.tmp/``:
    .tmp/demo_run.sqlite3        fresh demo database
    .tmp/demo_run_media/         media root for uploaded demo files
    .tmp/demo_run_mock.sqlite3   mock-IS journal for this run
    .tmp/demo_run_mock.log       mock-IS stdout/stderr
    .tmp/demo_run_report.pdf     the downloaded ref_05 PDF report

The default ``db.sqlite3`` and ``media/`` are never touched or deleted.

What it does:
  1. resets the files above, runs ``migrate`` and ``DEMO=1 seed_demo --no-admin``;
  2. starts the real mock-IS subprocess (``integration/mock_server.py``) on
     127.0.0.1:18090 (override with ``DEMO_MOCK_PORT`` / ``QA_MOCK_PORT``);
  3. walks through docs/DEMO.md steps 1-7 with the Django test client (the
     same web forms/URLs a browser would use) and checks each expected result;
  4. prints expected vs actual for every check and exits non-zero if any
     check fails.

Run from the workspace root::

    $env:PYTHONUTF8='1'
    .\\.venv\\Scripts\\python.exe scripts\\run_demo.py

After the run the demo database/media/mock journal remain under ``.tmp/`` for
inspection; the mock subprocess is stopped.
"""
from __future__ import annotations

import io
import json
import os
import re
import shutil
import subprocess
import sys
import time
import traceback
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TMP = (ROOT / ".tmp").resolve()
DEMO_DB = TMP / "demo_run.sqlite3"
DEMO_MEDIA = TMP / "demo_run_media"
MOCK_JOURNAL = TMP / "demo_run_mock.sqlite3"
MOCK_LOG = TMP / "demo_run_mock.log"
REPORT_PDF_OUT = TMP / "demo_run_report.pdf"

MOCK_HOST = "127.0.0.1"
MOCK_PORT = int(os.environ.get("DEMO_MOCK_PORT") or os.environ.get("QA_MOCK_PORT") or "18090")
MOCK_BASE = f"http://{MOCK_HOST}:{MOCK_PORT}"
MOCK_URL = f"{MOCK_BASE}/api/results"

COMMENT = "Заимствования оформлены корректно"
REPLACEMENT = "Сегодня наша группа завершила сборку деревянного стеллажа"
SOURCE_TITLE = "Наблюдения за влажностью в теплице"
SEARCH_AREA = "Локальная база источников"
FORMAT_MESSAGE = "Допустимые форматы: DOCX, PDF"

if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
TMP.mkdir(parents=True, exist_ok=True)


# ---------------------------------------------------------------------------
# Safe cleanup (only .tmp QA/demo artefacts; never db.sqlite3 or media/)
# ---------------------------------------------------------------------------
def _safe(path: Path) -> Path:
    resolved = Path(path).resolve()
    try:
        resolved.relative_to(TMP)
    except ValueError as exc:
        raise RuntimeError(f"refusing to touch a path outside .tmp: {resolved}") from exc
    if resolved in {(ROOT / "db.sqlite3").resolve(), (ROOT / "media").resolve()}:
        raise RuntimeError(f"refusing to touch the default path: {resolved}")
    return resolved


def _remove(path: Path) -> None:
    resolved = _safe(path)
    if resolved.is_dir():
        shutil.rmtree(resolved)
    else:
        resolved.unlink(missing_ok=True)


def reset_demo_files() -> None:
    for suffix in ("", "-wal", "-shm", "-journal"):
        _remove(Path(str(DEMO_DB) + suffix))
        _remove(Path(str(MOCK_JOURNAL) + suffix))
    _remove(DEMO_MEDIA)
    _remove(MOCK_LOG)
    _remove(REPORT_PDF_OUT)
    DEMO_MEDIA.mkdir(parents=True, exist_ok=True)


# ---------------------------------------------------------------------------
# Mock IS subprocess
# ---------------------------------------------------------------------------
def mock_is_up() -> bool:
    try:
        with urllib.request.urlopen(f"{MOCK_BASE}/health", timeout=0.6) as resp:
            return resp.status == 200
    except Exception:
        return False


def mock_log_tail(max_chars: int = 2000) -> str:
    try:
        return MOCK_LOG.read_text(encoding="utf-8", errors="replace")[-max_chars:]
    except OSError:
        return "(нет лога mock)"


def start_mock() -> subprocess.Popen:
    if mock_is_up():
        raise RuntimeError(
            f"порт {MOCK_PORT} уже занят другим процессом; остановите его или задайте DEMO_MOCK_PORT"
        )
    mock_path = ROOT / "integration" / "mock_server.py"
    if not mock_path.exists():
        raise RuntimeError(f"не найден {mock_path}")
    env = os.environ.copy()
    env.update(
        {
            "MOCK_IS_HOST": MOCK_HOST,
            "MOCK_IS_PORT": str(MOCK_PORT),
            "MOCK_IS_JOURNAL": str(MOCK_JOURNAL),
            "PYTHONUTF8": "1",
        }
    )
    log_handle = open(MOCK_LOG, "ab")
    proc = subprocess.Popen(
        [sys.executable, str(mock_path)],
        cwd=str(ROOT),
        env=env,
        stdout=log_handle,
        stderr=subprocess.STDOUT,
    )
    deadline = time.time() + 20
    while time.time() < deadline:
        rc = proc.poll()
        if rc is not None:
            raise RuntimeError(f"mock_server завершился с кодом {rc}:\n{mock_log_tail()}")
        if mock_is_up():
            return proc
        time.sleep(0.15)
    proc.terminate()
    raise RuntimeError(f"mock_server не ответил /health за 20 с:\n{mock_log_tail()}")


def stop_mock(proc: subprocess.Popen | None) -> None:
    if proc is None:
        return
    if proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
    deadline = time.time() + 5
    while time.time() < deadline and mock_is_up():
        time.sleep(0.1)


def mock_journal_rows(work_id: str | None = None, revision: int | None = None) -> list:
    with urllib.request.urlopen(f"{MOCK_BASE}/journal", timeout=5) as resp:
        payload = json.loads(resp.read().decode("utf-8"))
    rows = payload if isinstance(payload, list) else payload.get("journal") or payload.get("items") or []
    result = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        if work_id is not None and str(row.get("work_id")) != str(work_id):
            continue
        if revision is not None and int(row.get("revision", -1)) != int(revision):
            continue
        result.append(row)
    return result


# ---------------------------------------------------------------------------
# Small reporting helper
# ---------------------------------------------------------------------------
class Report:
    def __init__(self) -> None:
        self.rows: list[dict] = []

    def check(self, step: str, name: str, expected, actual, ok: bool, note: str = "") -> bool:
        ok = bool(ok)
        self.rows.append(
            {
                "step": step,
                "name": name,
                "expected": str(expected),
                "actual": str(actual),
                "ok": ok,
                "note": note,
            }
        )
        mark = "OK  " if ok else "FAIL"
        line = f"[{mark}] шаг {step} | {name}: ожидалось {expected}; получено {actual}"
        if note:
            line += f"  ({note})"
        print(line, flush=True)
        return ok

    def section(self, title: str) -> None:
        print(f"\n=== {title} ===", flush=True)

    def finish(self) -> int:
        passed = sum(1 for r in self.rows if r["ok"])
        failed = [r for r in self.rows if not r["ok"]]
        print("\n" + "=" * 78)
        print(f"ИТОГ ДЕМО-ПРОГОНА: {passed}/{len(self.rows)} проверок пройдено, {len(failed)} провалено")
        if failed:
            print("\nПРОВАЛЕННЫЕ ПРОВЕРКИ:")
            for row in failed:
                print(f"  - шаг {row['step']} | {row['name']}: ожидалось {row['expected']}, получено {row['actual']}")
        else:
            print("ДЕМО-ПРОГОН: OK — все ожидания docs/DEMO.md подтверждены.")
        return 1 if failed else 0


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------
def main() -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

    print("=== Подготовка изолированного демо-стенда ===")
    print(f"workspace : {ROOT}")
    print(f"БД        : {DEMO_DB}")
    print(f"media     : {DEMO_MEDIA}")
    print(f"mock IS   : {MOCK_URL}  (журнал: {MOCK_JOURNAL})")

    # 1. Fresh isolated DB/media; env is set before Django is imported/setup.
    reset_demo_files()
    os.environ.update(
        {
            "QA_DB_PATH": str(DEMO_DB),
            "QA_MEDIA_ROOT": str(DEMO_MEDIA),
            "SQLITE_DB_PATH": str(DEMO_DB),
            "DJANGO_SETTINGS_MODULE": "tests.qa_settings",
            "MOCK_IS_URL": MOCK_URL,
            "MOCK_IS_PORT": str(MOCK_PORT),
            "MOCK_IS_HOST": MOCK_HOST,
            "MOCK_IS_JOURNAL": str(MOCK_JOURNAL),
            "DEMO": "1",
            "PYTHONUTF8": "1",
        }
    )

    import django

    django.setup()

    # 4xx responses (e.g. the intentional 403/415 checks) are expected in this
    # walk-through; keep Django's request log from cluttering the demo output.
    import logging

    logging.getLogger("django.request").setLevel(logging.ERROR)
    logging.getLogger("django.server").setLevel(logging.ERROR)

    from django.core.management import call_command
    from django.core.files.uploadedfile import SimpleUploadedFile
    from django.test import Client

    from tests.helpers import (
        DEMO_INPUT,
        make_docx_bytes,
        pdf_text,
        ref_05_copy_replaced_first_quote_bytes,
        squash,
    )

    out = io.StringIO()
    call_command("migrate", verbosity=0, interactive=False)
    call_command("seed_demo", "--no-admin", verbosity=0, stdout=out, stderr=out)
    seed_output = out.getvalue()
    seed_last = [line for line in seed_output.splitlines() if line.startswith("ИТОГО")]
    print(f"migrate: OK; seed_demo: OK ({seed_last[0] if seed_last else 'выполнен'})")

    report = Report()
    mock_proc: subprocess.Popen | None = None

    # --- HTTP helpers ------------------------------------------------------
    def login(username: str, password: str, expected_redirect: str) -> Client:
        client = Client()
        resp = client.post("/login/", {"username": username, "password": password})
        ok = resp.status_code == 302 and resp.get("Location") == expected_redirect
        report.check(
            "вход",
            f"вход {username}",
            f"302 {expected_redirect}",
            f"{resp.status_code} {resp.get('Location')}",
            ok,
        )
        return client

    def get_page(client: Client, path: str):
        resp = client.get(path)
        return resp.status_code, resp.content.decode("utf-8", errors="replace"), resp

    def upload_via_form(
        client: Client,
        filename: str,
        content: bytes | None = None,
        *,
        kind: str = "referat",
        discipline: str = "ОКПО",
        title: str = "",
    ):
        if content is None:
            content = (DEMO_INPUT / filename).read_bytes()
        mime = (
            "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
            if filename.lower().endswith(".docx")
            else "application/pdf" if filename.lower().endswith(".pdf") else "text/plain"
        )
        data = {
            "file": SimpleUploadedFile(filename, content, content_type=mime),
            "kind": kind,
            "discipline": discipline,
            "title": title,
        }
        resp = client.post("/works/new/", data)
        work_id = None
        if resp.status_code in (301, 302):
            match = re.search(r"/works/([0-9a-fA-F-]{36})/", resp.get("Location", ""))
            if match:
                work_id = match.group(1)
        return resp, work_id

    def get_report(client: Client, work_id: str) -> dict:
        resp = client.get(f"/api/v1/works/{work_id}/report")
        if resp.status_code != 200:
            raise RuntimeError(
                f"GET /api/v1/works/{work_id}/report -> {resp.status_code}: {resp.content[:300]!r}"
            )
        return resp.json()

    def included_matches(rep: dict) -> list:
        return [m for m in rep.get("matches", []) if m.get("included")]

    def spans(rep: dict) -> list:
        return [
            (m["kind"], m["source_code"], tuple(m["work_span"]), tuple(m["source_span"]))
            for m in included_matches(rep)
        ]

    try:
        mock_proc = start_mock()
        print(f"mock IS запущен: {MOCK_URL} (pid {mock_proc.pid})")

        # ==================================================================
        # Шаг 1. Студент входит, загружает ref_05.docx (Реферат, ОКПО)
        # ==================================================================
        report.section("Шаг 1. Вход студента и загрузка ref_05.docx")
        student = login("student_test01", "Test#2026", "/works/")
        status, html, _ = get_page(student, "/works/new/")
        report.check(
            "1",
            "страница загрузки /works/new/",
            "200, форма с file/kind/discipline",
            f"{status}, file={'name=\"file\"' in html}, kind={'name=\"kind\"' in html}, discipline={'name=\"discipline\"' in html}",
            status == 200 and 'name="file"' in html and 'name="kind"' in html and 'name="discipline"' in html,
        )
        ref05_docx = (DEMO_INPUT / "ref_05.docx").read_bytes()
        resp, ref05_id = upload_via_form(student, "ref_05.docx", ref05_docx)
        report.check(
            "1",
            "загрузка ref_05.docx через форму",
            "302 -> /works/<id>/",
            f"{resp.status_code} -> {resp.get('Location')}",
            resp.status_code in (302, 303) and ref05_id is not None,
        )
        if ref05_id is None:
            raise RuntimeError(f"не удалось получить id работы из ответа: {resp.status_code} {resp.get('Location')}")
        status, card, _ = get_page(student, f"/works/{ref05_id}/")
        report.check(
            "1",
            "карточка работы: текст извлечён, статус «Проверено»",
            "200, текст и «Проверено»",
            f"{status}, текст={'Датчики измеряют влажность почвы' in card}, статус={'Проверено' in card}",
            status == 200
            and "Датчики измеряют влажность почвы" in card
            and "Проверено" in card
            and "ref_05" in card,
        )

        # ==================================================================
        # Шаг 2. Расчёт на экране: 78% / 22%, три цитаты, источник
        # ==================================================================
        report.section("Шаг 2. Отчёт по ref_05.docx: 78% / 22%, три цитаты, источник")
        rep05 = get_report(student, ref05_id)
        report.check(
            "2",
            "ref_05.docx: число слов (N)",
            "100",
            rep05["tokens_n"],
            rep05["tokens_n"] == 100,
        )
        report.check(
            "2",
            "ref_05.docx: 3 прямых совпадения [20,27)->[0,7), [43,51)->[7,15), [68,75)->[15,22)",
            "3 exact",
            spans(rep05),
            spans(rep05)
            == [
                ("exact", "src_112", (20, 27), (0, 7)),
                ("exact", "src_112", (43, 51), (7, 15)),
                ("exact", "src_112", (68, 75), (15, 22)),
            ],
        )
        u05, b05 = rep05["uniqueness_bp"], rep05["borrowed_bp"]
        report.check(
            "2",
            "ref_05.docx: уникальность (допуск 76–80, ожидается 78)",
            "76–80% (ожидается 78%)",
            f"{u05 / 100:.2f}%",
            7600 <= u05 <= 8000,
            note="" if u05 == 7800 else f"фактическое значение {u05 / 100:.2f}% в допуске, но отличается от 78%",
        )
        report.check(
            "2",
            "ref_05.docx: заимствования (7+8+7=22 слова)",
            "22%",
            f"{b05 / 100:.2f}%",
            b05 == 2200,
        )
        report.check(
            "2",
            "ref_05.docx: доли источников + уникальность == 100%",
            "10000 б.п.",
            f"{sum(s['share_bp'] for s in rep05['sources'])}+{u05}",
            sum(s["share_bp"] for s in rep05["sources"]) + u05 == 10000,
        )
        report.check(
            "2",
            "ref_05.docx: источник src_112 в отчёте (название, доля 22%)",
            f"src_112 «{SOURCE_TITLE}», 22%",
            f"{[ (s['code'], s['title'], s['share_bp']) for s in rep05['sources'] ]}",
            [s["code"] for s in rep05["sources"]] == ["src_112"]
            and rep05["sources"][0]["title"] == SOURCE_TITLE
            and rep05["sources"][0]["share_bp"] == 2200,
        )
        quotes05 = [m["work_quote"].strip() for m in included_matches(rep05)]
        report.check(
            "2",
            "ref_05.docx: цитаты из работы",
            "3 цитаты по 7/8/7 слов",
            quotes05,
            quotes05
            == [
                "Датчики измеряют влажность почвы каждые десять минут",
                "Контроллер сохраняет результаты измерений во внутренней памяти устройства",
                "Насос отключается при достижении заданного уровня влажности",
            ],
        )
        status, screen, _ = get_page(student, f"/works/{ref05_id}/report/")
        screen_ok = (
            status == 200
            and "78%" in screen
            and "22%" in screen
            and SOURCE_TITLE in screen
            and SEARCH_AREA in screen
            and "Датчики измеряют влажность почвы каждые десять минут" in squash(screen)
            and "Прямое совпадение" in screen
        )
        report.check(
            "2",
            "экран отчёта: 78%, 22%, источник, цитата, область поиска",
            "200, все элементы",
            f"{status}, 78%={'78%' in screen}, 22%={'22%' in screen}, источник={SOURCE_TITLE in screen}, цитата={'Датчики измеряют влажность почвы' in squash(screen)}",
            screen_ok,
        )
        status, src_page, _ = get_page(student, "/sources/src_112/")
        report.check(
            "2",
            "переход к источнику /sources/src_112/ (только совпавшие фрагменты)",
            "200, текст источника",
            f"{status}, «{SOURCE_TITLE}»={SOURCE_TITLE in src_page or 'src_112' in src_page}, цитата={'Датчики измеряют влажность почвы' in src_page}",
            status == 200 and ("Датчики измеряют влажность почвы" in src_page) and (SOURCE_TITLE in src_page or "src_112" in src_page),
        )

        # ==================================================================
        # Шаг 3. ref_17.docx (71%) и original_01.docx (100%)
        # ==================================================================
        report.section("Шаг 3. ref_17.docx (перефразирование, 71%) и original_01.docx (100%)")
        resp, ref17_id = upload_via_form(student, "ref_17.docx")
        report.check(
            "3",
            "загрузка ref_17.docx через форму",
            "302 -> /works/<id>/",
            f"{resp.status_code} -> {resp.get('Location')}",
            resp.status_code in (302, 303) and ref17_id is not None,
        )
        if ref17_id is None:
            raise RuntimeError("не удалось получить id ref_17")
        rep17 = get_report(student, ref17_id)
        inc17 = included_matches(rep17)
        one_para = (
            len(inc17) == 1
            and inc17[0]["kind"] == "paraphrase"
            and tuple(inc17[0]["work_span"]) == (71, 100)
            and tuple(inc17[0]["source_span"]) == (22, 51)
        )
        report.check(
            "3",
            "ref_17.docx: один paraphrase, работа [71,100) -> источник [22,51)",
            "1 paraphrase [71,100)->[22,51)",
            spans(rep17),
            one_para,
        )
        u17, b17 = rep17["uniqueness_bp"], rep17["borrowed_bp"]
        report.check(
            "3",
            "ref_17.docx: уникальность (допуск 69–73, ожидается 71)",
            "69–73% (ожидается 71%)",
            f"{u17 / 100:.2f}%",
            6900 <= u17 <= 7300,
            note="" if u17 == 7100 else f"фактическое значение {u17 / 100:.2f}% в допуске, но отличается от 71%",
        )
        report.check(
            "3",
            "ref_17.docx: заимствования (29 слов абзаца)",
            "29%",
            f"{b17 / 100:.2f}%",
            b17 == 2900,
        )
        status, screen17, _ = get_page(student, f"/works/{ref17_id}/report/")
        report.check(
            "3",
            "экран отчёта ref_17: 71%, «Предполагаемое перефразирование», цитаты",
            "200, 71%, метка paraphrase, обе цитаты",
            f"{status}, 71%={'71%' in screen17}, метка={'Предполагаемое перефразирование' in screen17}, цитата работы={'Вечером сотрудник станции' in squash(screen17)}, цитата источника={'Вечером оператор станции' in squash(screen17)}",
            status == 200
            and "71%" in screen17
            and "Предполагаемое перефразирование" in screen17
            and "Вечером сотрудник станции" in squash(screen17)
            and "Вечером оператор станции" in squash(screen17),
        )

        resp, original_id = upload_via_form(student, "original_01.docx")
        report.check(
            "3",
            "загрузка original_01.docx через форму",
            "302 -> /works/<id>/",
            f"{resp.status_code} -> {resp.get('Location')}",
            resp.status_code in (302, 303) and original_id is not None,
        )
        if original_id is None:
            raise RuntimeError("не удалось получить id original_01")
        rep_orig = get_report(student, original_id)
        inc_orig = included_matches(rep_orig)
        u_orig = rep_orig["uniqueness_bp"]
        report.check(
            "3",
            "original_01.docx: совпадений нет, уникальность 100% (>=98)",
            "0 совпадений, 100%",
            f"{len(inc_orig)} совпадений, {u_orig / 100:.2f}%",
            len(inc_orig) == 0 and 9800 <= u_orig <= 10000,
        )
        report.check(
            "3",
            "original_01.docx: 100% ровно",
            "100%",
            f"{u_orig / 100:.2f}%",
            u_orig == 10000,
        )
        status, screen_orig, _ = get_page(student, f"/works/{original_id}/report/")
        report.check(
            "3",
            "экран отчёта original_01: 100%, «Совпадений не найдено»",
            "200, 100%, сообщение об отсутствии совпадений",
            f"{status}, 100%={'100%' in screen_orig}, сообщение={'Совпадений не найдено' in screen_orig}",
            status == 200 and "100%" in screen_orig and "Совпадений не найдено" in screen_orig,
        )

        # ==================================================================
        # Шаг 4. Преподаватель: поиск Тестова, отчёт, PDF, решение
        # ==================================================================
        report.section("Шаг 4. Преподаватель: поиск Тестова, отчёт, PDF, решение")
        teacher = login("teacher_test01", "Teach#2026", "/teacher/works/")
        status, tlist, _ = get_page(teacher, "/teacher/works/?surname=%D0%A2%D0%B5%D1%81%D1%82%D0%BE%D0%B2")
        report.check(
            "4",
            "поиск «Тестов» в группе 6233 (teacher_test01)",
            "200, работа ref_05 Тестова найдена",
            f"{status}, id работы в списке={ref05_id in tlist}, «Тестов»={'Тестов' in tlist}",
            status == 200 and ref05_id in tlist and "Тестов" in tlist,
        )
        status, tlist_lower, _ = get_page(teacher, "/teacher/works/?surname=%D1%82%D0%B5%D1%81%D1%82%D0%BE%D0%B2")
        report.check(
            "4",
            "поиск «тестов» (нижний регистр) находит Тестова",
            "200, работа найдена",
            f"{status}, id работы в списке={ref05_id in tlist_lower}",
            status == 200 and ref05_id in tlist_lower,
        )
        status, t_report, _ = get_page(teacher, f"/works/{ref05_id}/report/")
        report.check(
            "4",
            "отчёт преподавателя: 78%, 22%, источник, форма решения",
            "200, данные и форма «Сохранить решение»",
            f"{status}, 78%={'78%' in t_report}, 22%={'22%' in t_report}, источник={SOURCE_TITLE in t_report}, форма={'name=\"decision\"' in t_report and 'Сохранить решение' in t_report}",
            status == 200
            and "78%" in t_report
            and "22%" in t_report
            and SOURCE_TITLE in t_report
            and 'name="decision"' in t_report
            and "Сохранить решение" in t_report,
        )

        # PDF download.
        pdf_resp = teacher.get(f"/works/{ref05_id}/report.pdf")
        pdf_ctype = pdf_resp.get("Content-Type", "")
        pdf_disp = pdf_resp.get("Content-Disposition", "")
        pdf_ok = pdf_resp.status_code == 200 and pdf_ctype.lower().startswith("application/pdf")
        pdf_text_str = ""
        if pdf_ok:
            try:
                pdf_text_str = squash(pdf_text(pdf_resp.content))
            except Exception as exc:  # pragma: no cover - diagnostic
                pdf_text_str = f"<ошибка чтения PDF: {exc}>"
            REPORT_PDF_OUT.write_bytes(pdf_resp.content)
        report.check(
            "4",
            "PDF: Content-Type application/pdf, вложение report_<id>.pdf",
            f"application/pdf; attachment; filename=\"report_{ref05_id}.pdf\"",
            f"{pdf_resp.status_code} {pdf_ctype}; {pdf_disp}",
            pdf_resp.status_code == 200
            and pdf_ctype.lower().startswith("application/pdf")
            and "attachment" in pdf_disp.lower()
            and f"report_{ref05_id}.pdf" in pdf_disp,
        )
        pdf_checks = {
            "Тестов": "Тестов" in pdf_text_str,
            "6233": "6233" in pdf_text_str,
            "78%": "78%" in pdf_text_str,
            "22%": "22%" in pdf_text_str,
            "область поиска": SEARCH_AREA in pdf_text_str,
            "источник": SOURCE_TITLE in pdf_text_str,
            "цитата": "Датчики измеряют влажность почвы каждые десять минут" in pdf_text_str,
            "вид совпадения": "Прямое совпадение" in pdf_text_str,
        }
        report.check(
            "4",
            "PDF: текст (pymupdf) содержит студента, группу, 78%/22%, источник, цитату",
            "все ключевые данные",
            ", ".join(f"{k}={v}" for k, v in pdf_checks.items()),
            all(pdf_checks.values()),
            note=f"сохранён: {REPORT_PDF_OUT}",
        )

        # Decision via the real form.
        dec_resp = teacher.post(
            f"/works/{ref05_id}/decision/",
            {"decision": "admitted", "comment": COMMENT},
        )
        report.check(
            "4",
            "решение «Допущена к защите» + комментарий (форма)",
            "302 -> /works/<id>/report/",
            f"{dec_resp.status_code} -> {dec_resp.get('Location')}",
            dec_resp.status_code in (302, 303) and ref05_id in dec_resp.get("Location", ""),
        )
        status, after_dec, _ = get_page(teacher, f"/works/{ref05_id}/report/")
        report.check(
            "4",
            "отчёт после решения: «Допущена к защите», комментарий, «Передано»",
            "200, решение + комментарий + доставлено",
            f"{status}, решение={'Допущена к защите' in after_dec}, комментарий={COMMENT in after_dec}, доставлено={'Передано' in after_dec}",
            status == 200 and "Допущена к защите" in after_dec and COMMENT in after_dec and "Передано" in after_dec,
        )

        # Mock journal: UUID + HTTP 200.
        rows = mock_journal_rows(ref05_id, 1)
        row_ok = (
            len(rows) == 1
            and str(rows[0].get("work_id")) == ref05_id
            and int(rows[0].get("response_code", 0)) == 200
            and rows[0].get("idempotency_key") == f"{ref05_id}:1"
            and rows[0].get("payload", {}).get("decision") == "admitted"
            and rows[0].get("payload", {}).get("revision") == 1
        )
        report.check(
            "4",
            "журнал mock ИС: UUID работы, ревизия 1, ответ 200",
            f"одна запись work_id={ref05_id}, revision=1, HTTP 200",
            (
                f"записей={len(rows)}, "
                + (f"work_id={rows[0].get('work_id')}, rev={rows[0].get('revision')}, HTTP={rows[0].get('response_code')}, key={rows[0].get('idempotency_key')}" if rows else "нет записей")
            ),
            row_ok,
            note=f"журнал: {MOCK_JOURNAL}",
        )
        report.check(
            "4",
            "журнал mock ИС сохранён на диск (SQLite)",
            "файл журнала существует",
            f"{MOCK_JOURNAL.exists()} ({MOCK_JOURNAL})",
            MOCK_JOURNAL.exists(),
        )

        # ==================================================================
        # Шаг 5. Студент видит решение только для чтения
        # ==================================================================
        report.section("Шаг 5. Кабинет студента: решение только для чтения")
        status, s_after, _ = get_page(student, f"/works/{ref05_id}/report/")
        s_ok = (
            status == 200
            and "Допущена к защите" in s_after
            and COMMENT in s_after
            and 'name="decision"' not in s_after
            and 'name="comment"' not in s_after
            and f'action="/works/{ref05_id}/decision/"' not in s_after
        )
        report.check(
            "5",
            "студент видит «Допущена к защите» и комментарий, формы решения нет",
            "решение и комментарий видны, форма отсутствует",
            f"{status}, решение={'Допущена к защите' in s_after}, комментарий={COMMENT in s_after}, форма={'name=\"decision\"' in s_after}",
            s_ok,
        )
        status, s_card, _ = get_page(student, f"/works/{ref05_id}/")
        report.check(
            "5",
            "карточка работы у студента показывает решение и комментарий",
            "200, решение и комментарий",
            f"{status}, решение={'Допущена к защите' in s_card}, комментарий={COMMENT in s_card}",
            status == 200 and "Допущена к защите" in s_card and COMMENT in s_card,
        )
        forbid = student.post(f"/works/{ref05_id}/decision/", {"decision": "revision_required", "comment": "попытка"})
        report.check(
            "5",
            "студент не может изменить решение (POST -> 403)",
            "403",
            forbid.status_code,
            forbid.status_code == 403,
        )
        status, s_after2, _ = get_page(student, f"/works/{ref05_id}/report/")
        report.check(
            "5",
            "после попытки студента решение не изменилось",
            "«Допущена к защите»",
            "«Допущена к защите»" if "Допущена к защите" in s_after2 else "изменено/отсутствует",
            "Допущена к защите" in s_after2 and COMMENT in s_after2,
        )

        # ==================================================================
        # Шаг 6. Копия ref_05 с заменённой цитатой (~85%) и ref_05.pdf (78%)
        # ==================================================================
        report.section("Шаг 6. Копия ref_05 с заменённой первой цитатой (~85%) и ref_05.pdf (78%)")
        copy_bytes = ref_05_copy_replaced_first_quote_bytes()
        resp, copy_id = upload_via_form(student, "ref_05_copy.docx", copy_bytes)
        report.check(
            "6",
            "загрузка копии ref_05 с заменённой первой цитатой",
            "302 -> /works/<id>/",
            f"{resp.status_code} -> {resp.get('Location')}",
            resp.status_code in (302, 303) and copy_id is not None,
        )
        if copy_id is None:
            raise RuntimeError("не удалось получить id копии ref_05")
        rep_copy = get_report(student, copy_id)
        u_copy, b_copy = rep_copy["uniqueness_bp"], rep_copy["borrowed_bp"]
        report.check(
            "6",
            "копия ref_05: уникальность ~85% (ожидается 85%, допуск 82–88)",
            "82–88% (ожидается 85%)",
            f"{u_copy / 100:.2f}%, заимствования {b_copy / 100:.2f}%",
            8200 <= u_copy <= 8800,
            note="" if u_copy == 8500 else f"фактическое значение {u_copy / 100:.2f}% в допуске, но отличается от 85%",
        )
        copy_spans = spans(rep_copy)
        report.check(
            "6",
            "копия ref_05: первая цитата исчезла, остались 2 прямых совпадения [43,51), [68,75)",
            "2 exact: [43,51)->[7,15), [68,75)->[15,22)",
            copy_spans,
            copy_spans
            == [
                ("exact", "src_112", (43, 51), (7, 15)),
                ("exact", "src_112", (68, 75), (15, 22)),
            ],
        )
        copy_detail = student.get(f"/api/v1/works/{copy_id}").json()
        copy_text = copy_detail.get("extracted_text", "")
        report.check(
            "6",
            "копия ref_05: новая фраза в тексте работы, первая цитата заменена",
            f"«{REPLACEMENT}» в тексте, старой цитаты нет",
            f"новая фраза={REPLACEMENT in copy_text}, старая цитата={'Датчики измеряют влажность почвы' in copy_text}",
            REPLACEMENT in copy_text and "Датчики измеряют влажность почвы" not in copy_text,
        )

        resp, pdf_id = upload_via_form(student, "ref_05.pdf")
        report.check(
            "6",
            "загрузка ref_05.pdf через форму",
            "302 -> /works/<id>/",
            f"{resp.status_code} -> {resp.get('Location')}",
            resp.status_code in (302, 303) and pdf_id is not None,
        )
        if pdf_id is None:
            raise RuntimeError("не удалось получить id ref_05.pdf")
        rep_pdf = get_report(student, pdf_id)
        u_pdf = rep_pdf["uniqueness_bp"]
        pdf_same = (
            spans(rep_pdf) == spans(rep05)
            and u_pdf == u05
            and rep_pdf["tokens_n"] == rep05["tokens_n"] == 100
        )
        report.check(
            "6",
            "ref_05.pdf: те же 78% и те же 3 совпадения, что у ref_05.docx",
            f"{u05 / 100:.2f}% и spans {spans(rep05)}",
            f"{u_pdf / 100:.2f}% и spans {spans(rep_pdf)}",
            pdf_same and 7600 <= u_pdf <= 8000,
        )
        report.check(
            "6",
            "ref_05.pdf: распознан как PDF, 1 страница",
            "pdf, page_count=1",
            f"формат={rep_pdf.get('work', {}).get('file_format', 'pdf')}, страниц={rep_pdf.get('work', {}).get('page_count')}",
            rep_pdf.get("work", {}).get("file_format") == "pdf"
            and rep_pdf.get("work", {}).get("page_count") == 1,
        )

        # ==================================================================
        # Шаг 7. src_112.txt через студенческую форму -> сообщение о формате
        # ==================================================================
        report.section("Шаг 7. Загрузка src_112.txt через студенческую форму")
        before_rep = student.get("/api/v1/works?page_size=100")
        before_count = before_rep.json().get("count") if before_rep.status_code == 200 else None
        txt_bytes = (DEMO_INPUT.parent / "sources" / "src_112.txt").read_bytes()
        resp, txt_id = upload_via_form(student, "src_112.txt", txt_bytes, discipline="ОКПО")
        body = resp.content.decode("utf-8", errors="replace")
        report.check(
            "7",
            "src_112.txt отклонён с сообщением «Допустимые форматы: DOCX, PDF»",
            f"ошибка формата (415), сообщение «{FORMAT_MESSAGE}»",
            f"{resp.status_code}, сообщение={FORMAT_MESSAGE in body}, редирект={txt_id is not None}",
            resp.status_code in (400, 415, 422) and FORMAT_MESSAGE in body and txt_id is None,
        )
        after_rep = student.get("/api/v1/works?page_size=100")
        after_count = after_rep.json().get("count") if after_rep.status_code == 200 else None
        report.check(
            "7",
            "после отклонённого txt новая работа не создана",
            f"число работ осталось {before_count}",
            f"было {before_count}, стало {after_count}",
            before_count is not None and after_count == before_count,
        )

        # ==================================================================
        # Итог
        # ==================================================================
        print("\n=== Ресурсы после прогона ===")
        print(f"БД демо       : {DEMO_DB}")
        print(f"media демо    : {DEMO_MEDIA}")
        print(f"журнал mock   : {MOCK_JOURNAL}")
        print(f"PDF отчёта    : {REPORT_PDF_OUT}")
        return report.finish()
    except Exception:
        print("\n!!! ДЕМО-ПРОГОН ПРЕРВАН ИСКЛЮЧЕНИЕМ !!!")
        traceback.print_exc()
        if report.rows:
            report.finish()
        return 2
    finally:
        stop_mock(mock_proc)


if __name__ == "__main__":
    raise SystemExit(main())
