"""Adversarial static checks for the prototype (read-only, no app edits).

Scans application code, templates and static files for:
  * reads of ``docs/demo/expected.json`` (or any path under docs/demo/input);
  * hardcoded demo input file names (ref_05 / ref_17 / original_01) or expected
    demo scores (7800 / 7100 basis points) in executable code;
  * external http(s) references in templates/static (no CDN / remote fonts);
  * non-loopback network URLs or third-party HTTP clients in app code;
  * reports the legitimate demo-related references (seed of src_112 from
    docs/demo/sources is part of the contract; docstring examples are not
    executable code).

Run from the workspace root::

    $env:PYTHONUTF8='1'
    .\\.venv\\Scripts\\python.exe scripts\\adversarial_scan.py

Exit code 0 = no violations, 1 = at least one violation.  ``scan_all()`` is
imported by ``tests/test_static_checks.py`` so the suite enforces the same
rules.
"""
from __future__ import annotations

import ast
import io
import json
import re
import sys
import tokenize
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
APP_PY_DIRS = ["config", "accounts", "works", "matching", "reports", "integration"]
APP_TEMPLATE_DIRS = ["templates", "static"]
SKIP_DIR_NAMES = {"__pycache__", "fonts", ".pytest_cache", "tests"}
SKIP_SUFFIXES = {".pyc", ".pyo", ".ttf", ".otf", ".woff", ".woff2", ".png", ".jpg", ".gif", ".ico"}


def _skip_py(path: Path) -> bool:
    """Application code only: agent-owned test modules are not app code."""
    if any(part in SKIP_DIR_NAMES for part in path.parts):
        return True
    name = path.name.lower()
    return name.startswith("test_") or name.endswith("_tests.py") or name == "tests.py"

# Patterns that must never appear in application code / templates.
EXPECTED_JSON_RE = re.compile(r"expected\.json|docs[/\\]demo[/\\]expected|demo[/\\]expected")
DEMO_INPUT_RE = re.compile(r"docs[/\\]demo[/\\]input|(?<![A-Za-z0-9_])(?:ref_05|ref_17|original_01)(?![A-Za-z0-9_])")
DEMO_SCORE_RE = re.compile(r"(?<![0-9])(?:7800|7100)(?![0-9])")
SOURCE_PATH_RE = re.compile(r"docs[/\\]demo[/\\]sources[/\\]src_112\.txt")
HTTP_RE = re.compile(r"https?://[^\s\"'<>)\]]+")
NETWORK_LIB_RE = re.compile(r"^\s*(?:import|from)\s+(requests|httpx|aiohttp|urllib3)\b")
ALLOWED_URL_PREFIXES = (
    "http://127.0.0.1",
    "http://localhost",
    "http://[::1]",
    "https://127.0.0.1",
    "http://schemas.openxmlformats.org",  # OOXML namespace URI (not fetched)
)
# Legitimate contract references: seed_demo imports the demo source text from
# docs/demo/sources/src_112.txt (source DB bootstrap, not a demo result).
ALLOWED_SOURCE_READERS = {"works/management/commands/seed_demo.py"}


def _rel(path: Path) -> str:
    return str(path.relative_to(ROOT)).replace("\\", "/")


def iter_app_files(kind: str):
    """Yield app files: 'py' for application Python, 'web' for templates/static."""
    if kind == "py":
        for dirname in APP_PY_DIRS:
            base = ROOT / dirname
            if not base.exists():
                continue
            for path in sorted(base.rglob("*.py")):
                if any(part in SKIP_DIR_NAMES for part in path.parts) or _skip_py(path):
                    continue
                yield path
        manage = ROOT / "manage.py"
        if manage.exists():
            yield manage
    else:
        for dirname in APP_TEMPLATE_DIRS:
            base = ROOT / dirname
            if not base.exists():
                continue
            for path in sorted(base.rglob("*")):
                if not path.is_file() or path.suffix.lower() in SKIP_SUFFIXES:
                    continue
                if any(part in SKIP_DIR_NAMES for part in path.parts):
                    continue
                yield path


# --- Python masking: strip docstrings + comments ---------------------------
def _mask_range(mask: list[list[str]], lines: list[str], sl: int, sc: int, el: int, ec: int) -> None:
    for line_no in range(sl, el + 1):
        row = mask[line_no - 1]
        start = sc if line_no == sl else 0
        end = ec if line_no == el else len(row)
        for idx in range(max(0, start), min(len(row), end)):
            row[idx] = " "


def mask_python(source: str) -> str:
    """Return ``source`` with docstrings and ``#`` comments blanked out.

    Line numbers and columns are preserved so hits in the masked text are hits
    in executable code (string literals in code remain, so a literal
    ``"ref_05.docx"`` in a view would still be detected).
    """
    lines = source.splitlines(keepends=True)
    if not lines:
        return ""
    mask = [list(line) for line in lines]
    try:
        tree = ast.parse(source)
    except SyntaxError:
        tree = None
    if tree is not None:
        for node in ast.walk(tree):
            if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
                body = getattr(node, "body", None) or []
                if (
                    body
                    and isinstance(body[0], ast.Expr)
                    and isinstance(body[0].value, ast.Constant)
                    and isinstance(body[0].value.value, str)
                ):
                    expr = body[0]
                    _mask_range(
                        mask,
                        lines,
                        expr.lineno,
                        expr.col_offset,
                        expr.end_lineno or expr.lineno,
                        expr.end_col_offset or 0,
                    )
    try:
        for tok in tokenize.generate_tokens(io.StringIO(source).readline):
            if tok.type == tokenize.COMMENT:
                _mask_range(mask, lines, tok.start[0], tok.start[1], tok.end[0], tok.end[1])
    except (tokenize.TokenError, IndentationError):
        pass
    return "".join("".join(row) for row in mask)


def _line_of(text: str, offset: int) -> int:
    return text.count("\n", 0, offset) + 1


def scan_all() -> dict:
    """Run every check; return a JSON-serialisable report."""
    violations: list[dict] = []
    warnings: list[dict] = []
    allowed: list[dict] = []

    def add(bucket: list, check: str, path: str, line: int, detail: str):
        bucket.append({"check": check, "file": path, "line": line, "detail": detail})

    # 1. Python application code.
    for path in iter_app_files("py"):
        rel = _rel(path)
        try:
            source = path.read_text(encoding="utf-8-sig")
        except (OSError, UnicodeDecodeError) as exc:
            add(warnings, "unreadable", rel, 0, str(exc))
            continue
        masked = mask_python(source)
        for match in EXPECTED_JSON_RE.finditer(source):
            add(violations, "expected_json_reference", rel, _line_of(source, match.start()), match.group(0))
        for match in DEMO_INPUT_RE.finditer(source):
            line = _line_of(source, match.start())
            in_code = match.group(0) in masked.splitlines()[line - 1] if line - 1 < len(masked.splitlines()) else False
            if in_code:
                add(violations, "demo_input_reference_in_code", rel, line, match.group(0))
            else:
                add(allowed, "demo_name_in_docstring_or_comment", rel, line, match.group(0))
        for match in DEMO_SCORE_RE.finditer(masked):
            add(violations, "hardcoded_demo_score", rel, _line_of(masked, match.start()), match.group(0))
        for match in SOURCE_PATH_RE.finditer(source):
            line = _line_of(source, match.start())
            if rel in ALLOWED_SOURCE_READERS:
                add(allowed, "contract_source_bootstrap", rel, line, match.group(0))
            else:
                add(violations, "unexpected_demo_source_path", rel, line, match.group(0))
        for match in NETWORK_LIB_RE.finditer(source):
            add(violations, "third_party_http_client", rel, _line_of(source, match.start()), match.group(0).strip())
        for match in HTTP_RE.finditer(source):
            url = match.group(0).rstrip(".,;:`")
            line = _line_of(source, match.start())
            if not url.startswith(ALLOWED_URL_PREFIXES) and not url.startswith(
                ("http://{bind_host}", "http://{host}", "http://{self.host}")
            ):
                add(violations, "external_url_in_app_code", rel, line, url)
            else:
                add(allowed, "loopback_or_namespace_url", rel, line, url)

    # 2. Templates and static assets: no external/network references at all.
    for path in iter_app_files("web"):
        rel = _rel(path)
        try:
            text = path.read_text(encoding="utf-8-sig")
        except (OSError, UnicodeDecodeError):
            continue
        for match in HTTP_RE.finditer(text):
            add(violations, "external_url_in_template_or_static", rel, _line_of(text, match.start()), match.group(0))
        for pattern, label in (
            (r"//cdn\.", "cdn_reference"),
            (r"@import\s+(?:url\()?\s*['\"]?https?:", "remote_css_import"),
            (r"url\(\s*['\"]?https?:", "remote_css_url"),
            (r"<script[^>]+src\s*=\s*['\"]?//", "protocol_relative_script"),
            (r"<link[^>]+href\s*=\s*['\"]?//", "protocol_relative_link"),
            (r"fonts\.googleapis|fonts\.gstatic|cdnjs|jsdelivr|unpkg\.com|bootstrapcdn", "known_cdn"),
        ):
            for match in re.finditer(pattern, text, re.IGNORECASE):
                add(violations, label, rel, _line_of(text, match.start()), match.group(0))

    return {
        "violations": violations,
        "warnings": warnings,
        "allowed": allowed,
        "summary": {
            "violations": len(violations),
            "warnings": len(warnings),
            "allowed_references": len(allowed),
            "app_files_scanned": sum(1 for _ in iter_app_files("py")),
            "web_files_scanned": sum(1 for _ in iter_app_files("web")),
        },
    }


def main() -> int:
    report = scan_all()
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    print("=== Adversarial static scan ===")
    print(json.dumps(report["summary"], ensure_ascii=False, indent=2))
    if report["allowed"]:
        print("\n-- Allowed / informational references --")
        for item in report["allowed"]:
            print(f"  [{item['check']}] {item['file']}:{item['line']}  {item['detail']}")
    if report["warnings"]:
        print("\n-- Warnings --")
        for item in report["warnings"]:
            print(f"  [{item['check']}] {item['file']}:{item['line']}  {item['detail']}")
    if report["violations"]:
        print("\n-- VIOLATIONS --")
        for item in report["violations"]:
            print(f"  [{item['check']}] {item['file']}:{item['line']}  {item['detail']}")
        return 1
    print("\nOK: no violations found.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
