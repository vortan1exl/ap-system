"""Pytest bootstrap and fixtures for the QA end-to-end suite.

The suite runs against a real SQLite file in ``.tmp/qa_test.sqlite3`` with
media in ``.tmp/qa_test_media`` and the mock-IS subprocess on
``127.0.0.1:18090`` (journal ``.tmp/qa_mock.sqlite3``).  The default
``db.sqlite3`` and ``media/`` are never touched.

The database is created, migrated and seeded once per pytest session; the
mock server is a real subprocess (``integration/mock_server.py``) so that the
"mock down -> pending, mock up + retry -> delivered" scenario is exercised for
real.
"""
from __future__ import annotations

import io
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

TMP = ROOT / ".tmp"
TMP.mkdir(parents=True, exist_ok=True)

QA_DB = (TMP / "qa_test.sqlite3").resolve()
QA_MEDIA = (TMP / "qa_test_media").resolve()
QA_MOCK_JOURNAL = (TMP / "qa_mock.sqlite3").resolve()
QA_MOCK_LOG = (TMP / "qa_mock.log").resolve()
QA_MOCK_PORT = int(os.environ.get("QA_MOCK_PORT", "18090"))
QA_MOCK_HOST = "127.0.0.1"
QA_MOCK_BASE = f"http://{QA_MOCK_HOST}:{QA_MOCK_PORT}"
QA_MOCK_URL = os.environ.get("MOCK_IS_URL", f"{QA_MOCK_BASE}/api/results")

# Environment for Django + integration services.  SQLITE_DB_PATH is also used
# by fresh subprocesses that run with the regular ``config.settings`` (the
# persistence test).
os.environ["QA_DB_PATH"] = str(QA_DB)
os.environ["SQLITE_DB_PATH"] = str(QA_DB)
os.environ["QA_MEDIA_ROOT"] = str(QA_MEDIA)
os.environ["DJANGO_SETTINGS_MODULE"] = "tests.qa_settings"
os.environ["MOCK_IS_URL"] = QA_MOCK_URL
os.environ["MOCK_IS_PORT"] = str(QA_MOCK_PORT)
os.environ["MOCK_IS_HOST"] = QA_MOCK_HOST
os.environ["MOCK_IS_JOURNAL"] = str(QA_MOCK_JOURNAL)
os.environ["MOCK_IS_DB"] = str(QA_MOCK_JOURNAL)
os.environ["MOCK_IS_DB_PATH"] = str(QA_MOCK_JOURNAL)
os.environ.setdefault("PYTHONUTF8", "1")

import django  # noqa: E402

django.setup()

from django.core.management import call_command  # noqa: E402
from django.db import connections  # noqa: E402
from django.test import Client  # noqa: E402

from tests.helpers import (  # noqa: E402
    anon_client,
    login_client,
    upload_ok,
)


# --- safe cleanup ---------------------------------------------------------
def _assert_in_tmp(path: Path) -> Path:
    resolved = Path(path).resolve()
    try:
        resolved.relative_to(TMP)
    except ValueError as exc:  # pragma: no cover - safety net
        raise RuntimeError(f"refusing to clean path outside .tmp: {resolved}") from exc
    if resolved in {(ROOT / "db.sqlite3").resolve(), (ROOT / "media").resolve()}:
        raise RuntimeError(f"refusing to clean default path: {resolved}")  # pragma: no cover
    return resolved


def _safe_unlink(path: Path) -> None:
    resolved = _assert_in_tmp(path)
    resolved.unlink(missing_ok=True)


def _reset_isolated_state() -> None:
    """Drop only QA-owned files: QA DB, QA media dir, QA mock journal/log."""
    connections.close_all()
    for suffix in ("", "-wal", "-shm", "-journal"):
        _safe_unlink(Path(str(QA_DB) + suffix))
    media = _assert_in_tmp(QA_MEDIA)
    if media.exists():
        shutil.rmtree(media)
    media.mkdir(parents=True, exist_ok=True)
    for suffix in ("", "-wal", "-shm", "-journal"):
        _safe_unlink(Path(str(QA_MOCK_JOURNAL) + suffix))
    _safe_unlink(QA_MOCK_LOG)


# --- mock IS controller ---------------------------------------------------
class MockController:
    """Start/stop the real ``integration/mock_server.py`` subprocess on 18090."""

    def __init__(self, port: int = QA_MOCK_PORT, journal_path: Path = QA_MOCK_JOURNAL):
        self.port = port
        self.host = QA_MOCK_HOST
        self.base = f"http://{self.host}:{self.port}"
        self.url = f"{self.base}/api/results"
        self.journal_path = Path(journal_path)
        self.log_path = QA_MOCK_LOG
        self.proc: subprocess.Popen | None = None
        self._log_handle = None

    # -- HTTP helpers ------------------------------------------------------
    def is_up(self) -> bool:
        try:
            with urllib.request.urlopen(f"{self.base}/health", timeout=0.6) as resp:
                return resp.status == 200
        except Exception:
            return False

    def http_get_json(self, path: str, timeout: float = 5.0):
        url = path if path.startswith("http") else f"{self.base}{path}"
        with urllib.request.urlopen(url, timeout=timeout) as resp:
            body = resp.read().decode("utf-8", errors="replace")
        try:
            return json.loads(body)
        except Exception:
            return body

    def journal(self) -> list:
        """GET /journal and normalise the payload to a list of row dicts."""
        payload = self.http_get_json("/journal")
        return _journal_rows_from_payload(payload)

    def journal_rows_for_work(self, work_id, revision: int | None = None) -> list:
        """Rows of the mock journal that belong to ``work_id`` (optionally rev)."""
        work_id = str(work_id)
        rows = []
        for row in self.journal():
            if not isinstance(row, dict):
                blob = str(row)
                if work_id not in blob:
                    continue
                if revision is not None and f"{work_id}:{revision}" not in blob:
                    continue
                rows.append(row)
                continue
            row_work_id = str(row.get("work_id") or row.get("workId") or "")
            blob = json.dumps(row, ensure_ascii=False)
            if row_work_id != work_id and work_id not in blob:
                continue
            if revision is not None:
                candidates = []
                if row.get("revision") is not None:
                    candidates.append(str(row["revision"]))
                key = row.get("idempotency_key") or row.get("idempotency-key") or row.get("key")
                if key is not None:
                    candidates.append(str(key))
                for nested_key in ("payload", "parsed", "snapshot", "body", "request"):
                    nested = row.get(nested_key)
                    if isinstance(nested, dict) and nested.get("revision") is not None:
                        candidates.append(str(nested["revision"]))
                if not any(
                    candidate == str(revision) or candidate.endswith(f":{revision}")
                    for candidate in candidates
                ):
                    continue
            rows.append(row)
        return rows

    def journal_sqlite_rows(self, work_id) -> list:
        """Rows stored in the mock SQLite journal that mention ``work_id``."""
        work_id = str(work_id)
        path = self.journal_path
        if not path.exists():
            return []
        con = sqlite3.connect(str(path), timeout=5)
        try:
            tables = [
                row[0]
                for row in con.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
                )
            ]
            found = []
            for table in tables:
                try:
                    cur = con.execute(f'SELECT * FROM "{table}"')
                except sqlite3.Error:
                    continue
                cols = [desc[0] for desc in cur.description or []]
                for values in cur.fetchall():
                    record = dict(zip(cols, values))
                    blob = json.dumps(record, ensure_ascii=False, default=str)
                    if work_id in blob:
                        found.append(record)
            return found
        finally:
            con.close()

    def _log_tail(self, max_chars: int = 3000) -> str:
        try:
            text = self.log_path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return "(no mock log)"
        return text[-max_chars:]

    # -- lifecycle ---------------------------------------------------------
    def start(self, timeout: float = 20.0) -> "MockController":
        if self.proc is not None and self.proc.poll() is None:
            deadline = time.time() + timeout
            while time.time() < deadline and not self.is_up():
                time.sleep(0.1)
            if self.is_up():
                return self
            self.stop()
        if self.is_up():
            raise RuntimeError(
                f"port {self.port} is already in use by another process (not the QA mock). "
                "Stop it or run QA with a different QA_MOCK_PORT."
            )
        mock_path = ROOT / "integration" / "mock_server.py"
        assert mock_path.exists(), f"missing {mock_path} (integration agent not done?)"
        env = os.environ.copy()
        env.update(
            {
                "MOCK_IS_HOST": self.host,
                "MOCK_IS_PORT": str(self.port),
                "MOCK_IS_JOURNAL": str(self.journal_path),
                "MOCK_IS_DB": str(self.journal_path),
                "MOCK_IS_DB_PATH": str(self.journal_path),
                "MOCK_IS_URL": self.url,
                "PYTHONUTF8": "1",
            }
        )
        self.log_path.parent.mkdir(parents=True, exist_ok=True)
        self._log_handle = open(self.log_path, "ab")
        self._log_handle.write(f"\n--- QA starting mock on port {self.port} journal {self.journal_path} ---\n".encode())
        self._log_handle.flush()
        self.proc = subprocess.Popen(
            [sys.executable, str(mock_path)],
            cwd=str(ROOT),
            env=env,
            stdout=self._log_handle,
            stderr=subprocess.STDOUT,
        )
        deadline = time.time() + timeout
        while time.time() < deadline:
            rc = self.proc.poll()
            if rc is not None:
                tail = self._log_tail()
                self.proc = None
                if self.is_up():
                    raise RuntimeError(
                        f"mock_server exited (rc={rc}) but port {self.port} answers /health from "
                        f"another process; stop it or set another QA_MOCK_PORT. Tail:\n{tail}"
                    )
                raise RuntimeError(
                    f"mock_server failed to start on port {self.port} (exit {rc}). Tail:\n{tail}"
                )
            if self.is_up():
                return self
            time.sleep(0.15)
        tail = self._log_tail()
        self.stop()
        raise RuntimeError(
            f"mock_server did not become healthy at {self.base}/health within {timeout}s. Tail:\n{tail}"
        )

    def ensure_running(self) -> "MockController":
        if self.is_up() and self.proc is not None and self.proc.poll() is None:
            return self
        return self.start()

    def stop(self) -> None:
        proc, self.proc = self.proc, None
        if proc is not None:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    try:
                        proc.wait(timeout=5)
                    except subprocess.TimeoutExpired:  # pragma: no cover
                        pass
            try:
                if proc.stdout:
                    proc.stdout.close()
            except Exception:  # pragma: no cover
                pass
        if self._log_handle is not None:
            try:
                self._log_handle.close()
            except Exception:  # pragma: no cover
                pass
            self._log_handle = None
        deadline = time.time() + 5
        while time.time() < deadline and self.is_up():
            time.sleep(0.1)


def _journal_rows_from_payload(payload) -> list:
    if isinstance(payload, list):
        return payload
    if isinstance(payload, dict):
        for key in ("journal", "items", "records", "rows", "results", "entries", "data"):
            value = payload.get(key)
            if isinstance(value, list):
                return value
            if isinstance(value, dict):
                nested = _journal_rows_from_payload(value)
                if nested:
                    return nested
    raise AssertionError(f"unexpected /journal payload shape: {payload!r}")


# --- pytest hooks / fixtures ---------------------------------------------
def pytest_configure(config):
    config.addinivalue_line("markers", "mock: test uses the mock-IS subprocess on port 18090")


@pytest.fixture(scope="session", autouse=True)
def qa_session():
    """Fresh isolated DB + media + seed once per session."""
    _reset_isolated_state()
    call_command("migrate", verbosity=0, interactive=False)
    out = io.StringIO()
    with mock.patch.dict(os.environ, {"DEMO": "1"}):
        call_command("seed_demo", "--no-admin", verbosity=0, stdout=out, stderr=out)
    yield {"seed_output": out.getvalue()}
    connections.close_all()


@pytest.fixture(scope="session")
def anon(qa_session):
    return anon_client()


@pytest.fixture(scope="session")
def student1(qa_session):
    return login_client("student_test01")


@pytest.fixture(scope="session")
def student2(qa_session):
    return login_client("student_test02")


@pytest.fixture(scope="session")
def student3(qa_session):
    return login_client("student_test03")


@pytest.fixture(scope="session")
def teacher1(qa_session):
    return login_client("teacher_test01")


@pytest.fixture(scope="session")
def teacher2(qa_session):
    return login_client("teacher_test02")


@pytest.fixture(scope="session")
def mock_server(qa_session):
    """Started mock-IS subprocess; tests may stop()/ensure_running() it."""
    controller = MockController()
    controller.start()
    yield controller
    controller.stop()


@pytest.fixture(scope="session")
def demo_works(qa_session, student1):
    """Upload the four demo inputs once as student_test01 (default titles)."""
    works = {}
    for file_name in ("ref_05.docx", "ref_05.pdf", "ref_17.docx", "original_01.docx"):
        data, _response = upload_ok(student1, file_name)
        works[file_name] = data
    return works
