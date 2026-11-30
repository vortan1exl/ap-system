"""Isolated Django settings for the QA test suite and the demo runner.

Imports the real ``config.settings`` and overrides only the storage locations
and the mock-IS address so QA never touches the default ``db.sqlite3`` or
``media/`` directory:

- ``QA_DB_PATH``      -> ``DATABASES['default']['NAME']`` (default ``.tmp/qa_test.sqlite3``)
- ``QA_MEDIA_ROOT``   -> ``MEDIA_ROOT``                   (default ``.tmp/qa_test_media``)
- ``MOCK_IS_URL``     -> ``settings.MOCK_IS_URL``         (default ``http://127.0.0.1:18090/api/results``)

The safety guard refuses a database/media path outside the workspace ``.tmp``
directory (unless ``QA_ALLOW_NON_TMP=1`` is set explicitly), so a typo can
never point the test run at the default database or at ``media/``.
"""
from __future__ import annotations

import os
from pathlib import Path

from config.settings import *  # noqa: F401,F403  (re-export the real settings)

_WORKSPACE = Path(__file__).resolve().parent.parent
_TMP = (_WORKSPACE / ".tmp").resolve()


def _resolve_isolated(env_name: str, default_name: str) -> Path:
    raw = os.environ.get(env_name)
    path = Path(raw).expanduser() if raw else _TMP / default_name
    path = path.resolve()
    allow_non_tmp = os.environ.get("QA_ALLOW_NON_TMP") == "1"
    if not allow_non_tmp:
        forbidden = {(_WORKSPACE / "db.sqlite3").resolve(), (_WORKSPACE / "media").resolve()}
        try:
            path.relative_to(_TMP)
            inside_tmp = True
        except ValueError:
            inside_tmp = False
        if path in forbidden or not inside_tmp:
            raise RuntimeError(
                f"{env_name}={path} is outside the workspace .tmp directory. "
                "QA runs must never touch the default db.sqlite3 or media/. "
                "Set QA_ALLOW_NON_TMP=1 only if you really know what you are doing."
            )
    return path


QA_DB_PATH = _resolve_isolated("QA_DB_PATH", "qa_test.sqlite3")
QA_MEDIA_ROOT = _resolve_isolated("QA_MEDIA_ROOT", "qa_test_media")

DATABASES = {
    "default": {
        "ENGINE": "django.db.backends.sqlite3",
        "NAME": str(QA_DB_PATH),
        "OPTIONS": {"timeout": 20},
    }
}

MEDIA_ROOT = str(QA_MEDIA_ROOT)

MOCK_IS_URL = os.environ.get(
    "MOCK_IS_URL",
    f"http://127.0.0.1:{os.environ.get('QA_MOCK_PORT', '18090')}/api/results",
)
