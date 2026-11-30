"""QA package for the end-to-end prototype checks.

Run the suite from the workspace root with::

    $env:PYTHONUTF8='1'
    .\\.venv\\Scripts\\python.exe -m pytest tests -q

The suite never touches the default ``db.sqlite3`` or ``media/``: see
``tests/qa_settings.py`` and ``tests/conftest.py``.
"""
