#!/usr/bin/env python
"""Standalone mock of the university IS (``university-mock``).

Standard library only: ``http.server.ThreadingHTTPServer`` + ``sqlite3``.
No Django imports, so it can be started from any working directory:

    .\\.venv\\Scripts\\python.exe integration\\mock_server.py

Environment variables:
    MOCK_IS_HOST      bind host (default ``127.0.0.1``; only loopback
                      addresses are accepted unless
                      ``MOCK_IS_ALLOW_NON_LOOPBACK=1`` is set explicitly,
                      e.g. ``MOCK_IS_HOST=0.0.0.0`` inside a Docker network)
    MOCK_IS_ALLOW_NON_LOOPBACK
                      opt-in flag (``1``/``true``/``yes``/``on``, default
                      off) allowing a non-loopback MOCK_IS_HOST. Never set
                      it for a host-run mock; Docker Compose sets it for the
                      `mock` container only, whose port is published on
                      127.0.0.1.
    MOCK_IS_PORT      port (default ``8090``)
    MOCK_IS_JOURNAL   SQLite journal path (default ``mock_is/journal.sqlite3``
                      under the project root; relative values are resolved
                      against the project root)

Routes:
    POST /api/results   JSON snapshot {work_id, uniqueness, borrowed,
                        checked_at, decision, revision}; header
                        ``Idempotency-Key`` (optional; falls back to
                        ``<work_id>:<revision>``). 200 after the row is stored;
                        a repeated key returns 200 WITHOUT a new row (the
                        existing row's duplicate counter is bumped).
                        Required fields are validated -> 400 JSON.
    GET  /journal       JSON list of stored results (chronological).
                        Optional ``?work_id=<uuid>`` filter.
    GET  /health        {"status": "ok"}

Every POST is logged to stdout as:
    [mock-is] <UTC time> POST /api/results -> 200 work_id=... revision=...
              key=... duplicate=false

Ctrl+C (or SIGTERM) stops the server gracefully.
"""
from __future__ import annotations

import json
import os
import signal
import sqlite3
import sys
import threading
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

BASE_DIR = Path(__file__).resolve().parent.parent
DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8090
DEFAULT_JOURNAL = "mock_is/journal.sqlite3"
LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1"}
TRUTHY_VALUES = {"1", "true", "yes", "on", "да"}

REQUIRED_FIELDS = (
    "work_id",
    "uniqueness",
    "borrowed",
    "checked_at",
    "decision",
    "revision",
)
ALLOWED_DECISIONS = {"admitted", "revision_required"}
MAX_BODY_BYTES = 1_000_000

_DB_LOCK = threading.Lock()
_LOG_LOCK = threading.Lock()


# ---------------------------------------------------------------------------
# Configuration / database
# ---------------------------------------------------------------------------
def allow_non_loopback() -> bool:
    """Explicit opt-in for binding the mock outside loopback (container use)."""
    raw = (os.environ.get("MOCK_IS_ALLOW_NON_LOOPBACK") or "").strip().lower()
    return raw in TRUTHY_VALUES


def get_host() -> str:
    host = (os.environ.get("MOCK_IS_HOST") or DEFAULT_HOST).strip()
    if host in LOOPBACK_HOSTS:
        return "127.0.0.1" if host == "localhost" else host
    if allow_non_loopback() and host:
        # Container network only (docker-compose.yml sets 0.0.0.0 together
        # with MOCK_IS_ALLOW_NON_LOOPBACK=1 and publishes the port on
        # 127.0.0.1). On the host the default remains loopback-only.
        return host
    raise SystemExit(
        f"mock-is: MOCK_IS_HOST={host!r} запрещён: сервер слушает только "
        f"loopback ({', '.join(sorted(LOOPBACK_HOSTS))}). Для явного "
        f"разрешения не-loopback привязки (например, в Docker) установите "
        f"MOCK_IS_ALLOW_NON_LOOPBACK=1."
    )


def get_port() -> int:
    raw = (os.environ.get("MOCK_IS_PORT") or str(DEFAULT_PORT)).strip()
    try:
        port = int(raw)
    except ValueError as exc:
        raise SystemExit(f"mock-is: некорректный MOCK_IS_PORT={raw!r}") from exc
    if not (1 <= port <= 65535):
        raise SystemExit(f"mock-is: MOCK_IS_PORT={port} вне диапазона 1..65535")
    return port


def get_journal_path() -> Path:
    raw = (os.environ.get("MOCK_IS_JOURNAL") or "").strip()
    if not raw:
        return (BASE_DIR / DEFAULT_JOURNAL).resolve()
    path = Path(raw).expanduser()
    if not path.is_absolute():
        path = BASE_DIR / path
    return path.resolve()


def now_utc_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def connect(db_path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(str(db_path), timeout=15.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout = 15000")
    return conn


def _table_columns(conn: sqlite3.Connection) -> set:
    rows = conn.execute("PRAGMA table_info(results)").fetchall()
    return {row["name"] for row in rows}


def _ensure_schema(db_path: Path) -> None:
    """Create the journal table/unique index; tolerate old journal files."""
    with _DB_LOCK:
        conn = connect(db_path)
        try:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS results (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    idempotency_key TEXT NOT NULL,
                    work_id TEXT NOT NULL,
                    revision INTEGER NOT NULL,
                    decision TEXT NOT NULL,
                    uniqueness REAL,
                    borrowed REAL,
                    checked_at TEXT,
                    payload TEXT NOT NULL,
                    received_at TEXT NOT NULL,
                    response_code INTEGER NOT NULL DEFAULT 200,
                    duplicates INTEGER NOT NULL DEFAULT 0,
                    last_duplicate_at TEXT
                )
                """
            )
            columns = _table_columns(conn)
            if "duplicates" not in columns:
                conn.execute(
                    "ALTER TABLE results ADD COLUMN duplicates INTEGER NOT NULL DEFAULT 0"
                )
            if "last_duplicate_at" not in columns:
                conn.execute("ALTER TABLE results ADD COLUMN last_duplicate_at TEXT")
            conn.execute(
                "CREATE UNIQUE INDEX IF NOT EXISTS idx_results_idempotency_key "
                "ON results (idempotency_key)"
            )
            conn.commit()
        finally:
            conn.close()


# ---------------------------------------------------------------------------
# Payload validation
# ---------------------------------------------------------------------------
def _is_number(value) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def validate_payload(payload):
    """Validate the six required snapshot fields.

    Returns ``(errors, missing)`` where ``errors`` is a list of Russian
    human-readable messages and ``missing`` lists absent required keys.
    """
    errors = []
    missing = []
    if not isinstance(payload, dict):
        return ["Тело запроса должно быть JSON-объектом."], []
    for field in REQUIRED_FIELDS:
        if field not in payload or payload[field] is None:
            missing.append(field)
    if missing:
        return [f"Отсутствуют обязательные поля: {', '.join(missing)}."], missing

    work_id = payload.get("work_id")
    if not isinstance(work_id, str) or not work_id.strip():
        errors.append("work_id должен быть непустой строкой.")

    for field in ("uniqueness", "borrowed"):
        value = payload.get(field)
        if not _is_number(value):
            errors.append(f"{field} должен быть числом.")
        elif not (0 <= float(value) <= 100):
            errors.append(f"{field} должен быть в диапазоне 0..100.")

    checked_at = payload.get("checked_at")
    if not isinstance(checked_at, str) or not checked_at.strip():
        errors.append("checked_at должен быть непустой строкой.")

    decision = payload.get("decision")
    if decision not in ALLOWED_DECISIONS:
        errors.append(
            "decision должен быть одним из: admitted, revision_required."
        )

    revision = payload.get("revision")
    if isinstance(revision, bool) or not isinstance(revision, int):
        errors.append("revision должен быть целым числом.")
    elif revision < 1:
        errors.append("revision должен быть >= 1.")

    return errors, []


# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------
def log_line(message: str) -> None:
    stamp = now_utc_iso()
    with _LOG_LOCK:
        try:
            print(f"[mock-is] {stamp} {message}", flush=True)
        except Exception:  # pragma: no cover - console encoding issues
            pass


# ---------------------------------------------------------------------------
# HTTP handler
# ---------------------------------------------------------------------------
class MockISHandler(BaseHTTPRequestHandler):
    server_version = "MockIS/1.0"
    protocol_version = "HTTP/1.1"

    # -- low-level helpers -------------------------------------------------
    def log_message(self, format, *args):  # noqa: A002 - stdlib signature
        # Access logging is done explicitly in the handlers (concise, with
        # work_id/key/result); silence the default noisy stderr logger.
        return

    def _send_json(self, status: int, payload, *, extra_headers=None) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        if extra_headers:
            for key, value in extra_headers.items():
                self.send_header(key, value)
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):  # pragma: no cover
            pass

    def _read_json_body(self):
        """Read and parse the request body -> (payload, error_response)."""
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            return None, (400, {"error": "bad_request", "message": "Некорректный Content-Length."})
        if length < 0:
            return None, (400, {"error": "bad_request", "message": "Некорректный Content-Length."})
        if length > MAX_BODY_BYTES:
            return None, (
                413,
                {
                    "error": "payload_too_large",
                    "message": f"Тело запроса больше {MAX_BODY_BYTES} байт.",
                },
            )
        raw = self.rfile.read(length) if length else b""
        if not raw:
            return None, (
                400,
                {"error": "empty_body", "message": "Пустое тело запроса: ожидается JSON."},
            )
        try:
            # ``utf-8-sig`` accepts an optional UTF-8 BOM (e.g. payloads written
            # by Windows PowerShell) as well as plain UTF-8.
            text = raw.decode("utf-8-sig")
        except UnicodeDecodeError:
            return None, (
                400,
                {"error": "invalid_encoding", "message": "Тело запроса не является UTF-8."},
            )
        try:
            return json.loads(text), None
        except json.JSONDecodeError as exc:
            return None, (
                400,
                {
                    "error": "invalid_json",
                    "message": f"Некорректный JSON: {exc.msg} (позиция {exc.pos}).",
                },
            )

    # -- routes ------------------------------------------------------------
    def do_GET(self):  # noqa: N802 - stdlib naming
        parsed = urlsplit(self.path)
        path = parsed.path.rstrip("/") or "/"
        if path == "/health":
            self._send_json(200, {"status": "ok"})
            return
        if path == "/journal":
            self._handle_journal(parsed.query)
            return
        if path in ("/api/results", "/api/results/"):
            self._send_json(
                405,
                {"error": "method_not_allowed", "message": "Используйте POST /api/results."},
                extra_headers={"Allow": "POST"},
            )
            return
        self._send_json(404, {"error": "not_found", "message": "Маршрут не найден."})

    def do_POST(self):  # noqa: N802 - stdlib naming
        parsed = urlsplit(self.path)
        path = parsed.path.rstrip("/") or "/"
        if path == "/api/results":
            self._handle_post_result()
            return
        if path in ("/health", "/journal"):
            self._send_json(
                405,
                {"error": "method_not_allowed", "message": "Метод не поддерживается."},
                extra_headers={"Allow": "GET"},
            )
            return
        self._send_json(404, {"error": "not_found", "message": "Маршрут не найден."})

    def do_PUT(self):  # noqa: N802
        self._send_json(
            405,
            {"error": "method_not_allowed", "message": "Метод не поддерживается."},
            extra_headers={"Allow": "GET, POST"},
        )

    def do_DELETE(self):  # noqa: N802
        self._send_json(
            405,
            {"error": "method_not_allowed", "message": "Метод не поддерживается."},
            extra_headers={"Allow": "GET, POST"},
        )

    def do_PATCH(self):  # noqa: N802
        self._send_json(
            405,
            {"error": "method_not_allowed", "message": "Метод не поддерживается."},
            extra_headers={"Allow": "GET, POST"},
        )

    # -- POST /api/results -------------------------------------------------
    def _handle_post_result(self) -> None:
        payload, error = self._read_json_body()
        if error is not None:
            status, body = error
            log_line(f"POST /api/results -> {status} error={body.get('error')}")
            self._send_json(status, body)
            return

        errors, missing = validate_payload(payload)
        if errors:
            body = {
                "error": "validation_error",
                "message": errors[0],
                "errors": errors,
            }
            if missing:
                body["missing"] = missing
            log_line(f"POST /api/results -> 400 validation_error ({errors[0]})")
            self._send_json(400, body)
            return

        header_key = (self.headers.get("Idempotency-Key") or "").strip()
        work_id = str(payload["work_id"]).strip()
        revision = int(payload["revision"])
        key = header_key or f"{work_id}:{revision}"
        received_at = now_utc_iso()
        raw_payload = json.dumps(payload, ensure_ascii=False)

        db_path = self.server.db_path
        with _DB_LOCK:
            conn = connect(db_path)
            try:
                cursor = conn.execute(
                    """
                    INSERT INTO results (
                        idempotency_key, work_id, revision, decision,
                        uniqueness, borrowed, checked_at, payload,
                        received_at, response_code
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 200)
                    """,
                    (
                        key,
                        work_id,
                        revision,
                        payload["decision"],
                        float(payload["uniqueness"]),
                        float(payload["borrowed"]),
                        str(payload["checked_at"]),
                        raw_payload,
                        received_at,
                    ),
                )
                conn.commit()
                row_id = cursor.lastrowid
                duplicate = False
            except sqlite3.IntegrityError:
                conn.rollback()
                duplicate = True
                row = conn.execute(
                    "SELECT id, payload FROM results WHERE idempotency_key = ?", (key,)
                ).fetchone()
                conn.execute(
                    "UPDATE results SET duplicates = duplicates + 1, "
                    "last_duplicate_at = ? WHERE idempotency_key = ?",
                    (received_at, key),
                )
                conn.commit()
                row_id = row["id"] if row is not None else None
                payload_matches = False
                if row is not None:
                    try:
                        payload_matches = json.loads(row["payload"]) == payload
                    except Exception:  # pragma: no cover
                        payload_matches = False
            finally:
                conn.close()

        if duplicate:
            response = {
                "status": "duplicate",
                "stored": False,
                "duplicate": True,
                "id": row_id,
                "idempotency_key": key,
                "work_id": work_id,
                "revision": revision,
                "payload_matches": payload_matches,
                "response_code": 200,
                "received_at": received_at,
            }
            log_line(
                f"POST /api/results -> 200 work_id={work_id} revision={revision} "
                f"key={key} duplicate=true (строка не создана)"
            )
            self._send_json(200, response)
            return

        response = {
            "status": "accepted",
            "stored": True,
            "duplicate": False,
            "id": row_id,
            "idempotency_key": key,
            "work_id": work_id,
            "revision": revision,
            "response_code": 200,
            "received_at": received_at,
        }
        log_line(
            f"POST /api/results -> 200 work_id={work_id} revision={revision} "
            f"key={key} duplicate=false id={row_id}"
        )
        self._send_json(200, response)

    # -- GET /journal ------------------------------------------------------
    def _handle_journal(self, query: str) -> None:
        params = parse_qs(query or "")
        work_filter = (params.get("work_id") or [""])[0].strip()
        limit_raw = (params.get("limit") or [""])[0].strip()
        limit = None
        if limit_raw:
            try:
                limit = max(1, min(1000, int(limit_raw)))
            except ValueError:
                limit = None

        db_path = self.server.db_path
        with _DB_LOCK:
            conn = connect(db_path)
            try:
                sql = (
                    "SELECT id, idempotency_key, work_id, revision, decision, "
                    "uniqueness, borrowed, checked_at, payload, received_at, "
                    "response_code, duplicates, last_duplicate_at "
                    "FROM results"
                )
                args = []
                if work_filter:
                    sql += " WHERE work_id = ?"
                    args.append(work_filter)
                sql += " ORDER BY id ASC"
                if limit is not None:
                    sql += " LIMIT ?"
                    args.append(limit)
                rows = conn.execute(sql, args).fetchall()
            finally:
                conn.close()

        journal = []
        for row in rows:
            try:
                parsed_payload = json.loads(row["payload"])
            except Exception:  # pragma: no cover - stored payload is always JSON
                parsed_payload = None
            journal.append(
                {
                    "id": row["id"],
                    "idempotency_key": row["idempotency_key"],
                    "work_id": row["work_id"],
                    "revision": row["revision"],
                    "decision": row["decision"],
                    "uniqueness": row["uniqueness"],
                    "borrowed": row["borrowed"],
                    "checked_at": row["checked_at"],
                    "payload": parsed_payload,
                    "received_at": row["received_at"],
                    "response_code": row["response_code"],
                    "http_status": row["response_code"],
                    "duplicates": row["duplicates"],
                    "last_duplicate_at": row["last_duplicate_at"],
                }
            )
        self._send_json(200, journal)


class MockISServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, server_address, handler_cls, db_path: Path):
        self.db_path = db_path
        super().__init__(server_address, handler_cls)


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------
def run_server(*, host: str | None = None, port: int | None = None, journal: str | None = None):
    """Create and serve the mock IS; returns after shutdown (blocking)."""
    if host is not None:
        os.environ["MOCK_IS_HOST"] = host
    if port is not None:
        os.environ["MOCK_IS_PORT"] = str(port)
    if journal is not None:
        os.environ["MOCK_IS_JOURNAL"] = str(journal)

    bind_host = get_host()
    bind_port = get_port()
    db_path = get_journal_path()
    db_path.parent.mkdir(parents=True, exist_ok=True)
    _ensure_schema(db_path)

    server = MockISServer((bind_host, bind_port), MockISHandler, db_path)

    def _request_shutdown(signum=None, frame=None):  # pragma: no cover - signals
        threading.Thread(target=server.shutdown, daemon=True).start()

    try:
        signal.signal(signal.SIGTERM, _request_shutdown)
    except Exception:  # pragma: no cover - platform without SIGTERM
        pass
    try:
        signal.signal(signal.SIGINT, _request_shutdown)
    except Exception:  # pragma: no cover
        pass

    log_line(
        f"listening on http://{bind_host}:{bind_port} "
        f"(POST /api/results, GET /journal, GET /health); journal={db_path}"
    )
    try:
        server.serve_forever(poll_interval=0.25)
    except KeyboardInterrupt:  # pragma: no cover - handled via SIGINT too
        pass
    finally:
        try:
            server.server_close()
        finally:
            log_line("остановлен")
    return server


def main(argv=None) -> int:
    # Optional CLI overrides: --host, --port, --journal (env still works).
    args = list(sys.argv[1:] if argv is None else argv)
    host = port = journal = None
    index = 0
    while index < len(args):
        arg = args[index]
        if arg in ("--host", "--port", "--journal") and index + 1 < len(args):
            value = args[index + 1]
            if arg == "--host":
                host = value
            elif arg == "--port":
                port = value
            else:
                journal = value
            index += 2
            continue
        if arg in ("-h", "--help"):
            print(
                "Использование: python integration/mock_server.py "
                "[--host 127.0.0.1] [--port 8090] [--journal mock_is/journal.sqlite3]\n"
                "Переменные окружения: MOCK_IS_HOST, MOCK_IS_ALLOW_NON_LOOPBACK, "
                "MOCK_IS_PORT, MOCK_IS_JOURNAL."
            )
            return 0
        print(f"mock-is: неизвестный аргумент {arg!r}", file=sys.stderr)
        return 2
    try:
        run_server(host=host, port=port, journal=journal)
    except KeyboardInterrupt:  # pragma: no cover
        pass
    except OSError as exc:
        print(f"mock-is: не удалось запуститься: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
