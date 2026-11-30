"""Adversarial static checks: no demo-result hardcoding, no external assets.

The same checks can be run standalone via ``scripts/adversarial_scan.py``.
"""
from __future__ import annotations

import re
from pathlib import Path

from scripts.adversarial_scan import (
    DEMO_INPUT_RE,
    DEMO_SCORE_RE,
    EXPECTED_JSON_RE,
    HTTP_RE,
    ROOT,
    mask_python,
    scan_all,
)

APP_DIRS = ["config", "accounts", "works", "matching", "reports", "integration", "templates", "static"]
SKIP = {"__pycache__", "fonts"}


def _app_files(suffixes):
    files = []
    for dirname in APP_DIRS:
        base = ROOT / dirname
        if not base.exists():
            continue
        for path in sorted(base.rglob("*")):
            if not path.is_file() or path.suffix.lower() not in suffixes:
                continue
            if any(part in SKIP for part in path.parts):
                continue
            if path.suffix == ".py":
                name = path.name.lower()
                if name.startswith("test_") or name.endswith("_tests.py") or name == "tests.py":
                    continue
            files.append(path)
    return files


def test_static_scan_reports_no_violations():
    report = scan_all()
    violations = report["violations"]
    assert not violations, "adversarial scan violations:\n" + "\n".join(
        f"  [{v['check']}] {v['file']}:{v['line']} {v['detail']}" for v in violations
    )


def test_no_expected_json_reads_in_application_code():
    """Application code never references docs/demo/expected.json."""
    hits = []
    for path in _app_files({".py", ".html", ".js", ".css"}):
        text = path.read_text(encoding="utf-8-sig", errors="replace")
        for match in EXPECTED_JSON_RE.finditer(text):
            hits.append(f"{path.relative_to(ROOT)}: {match.group(0)}")
    assert not hits, "application code references expected.json: " + "; ".join(hits)
    # The oracle file lives only in docs/ and is not copied anywhere in the app.
    for path in _app_files({".py", ".html", ".js", ".css"}):
        assert not (path.name == "expected.json"), f"expected.json copy inside app: {path}"


def test_no_demo_input_filenames_in_executable_code():
    """ref_05 / ref_17 / original_01 / docs/demo/input appear in no executable code.

    Docstrings/comments may mention them as examples; string literals in code
    (which is what reading a demo file would require) are still scanned.
    """
    hits = []
    for path in _app_files({".py"}):
        source = path.read_text(encoding="utf-8-sig")
        masked = mask_python(source)
        for match in DEMO_INPUT_RE.finditer(source):
            line = source.count("\n", 0, match.start()) + 1
            masked_line = masked.splitlines()[line - 1] if line - 1 < len(masked.splitlines()) else ""
            if match.group(0) in masked_line:
                hits.append(f"{path.relative_to(ROOT)}:{line}: {match.group(0)}")
        for match in EXPECTED_JSON_RE.finditer(source):
            line = source.count("\n", 0, match.start()) + 1
            hits.append(f"{path.relative_to(ROOT)}:{line}: {match.group(0)}")
    assert not hits, "demo input/expected references in executable code: " + "; ".join(hits)


def test_no_hardcoded_demo_scores_in_executable_code():
    """7800 / 7100 basis points (78% / 71%) are not hardcoded in executable code."""
    hits = []
    for path in _app_files({".py"}):
        source = path.read_text(encoding="utf-8-sig")
        masked = mask_python(source)
        for match in DEMO_SCORE_RE.finditer(masked):
            line = masked.count("\n", 0, match.start()) + 1
            hits.append(f"{path.relative_to(ROOT)}:{line}: {match.group(0)}")
    assert not hits, "hardcoded demo scores in executable code: " + "; ".join(hits)


def test_templates_and_static_have_no_external_urls():
    """No CDN, remote fonts, or http(s) links in templates/ and static/."""
    hits = []
    for path in _app_files({".html", ".css", ".js", ".svg", ".json"}):
        text = path.read_text(encoding="utf-8-sig", errors="replace")
        for match in HTTP_RE.finditer(text):
            line = text.count("\n", 0, match.start()) + 1
            hits.append(f"{path.relative_to(ROOT)}:{line}: {match.group(0)}")
        for pattern in (
            r"//cdn\.",
            r"fonts\.googleapis|fonts\.gstatic|cdnjs|jsdelivr|unpkg\.com|bootstrapcdn",
            r"@import\s+(?:url\()?\s*['\"]?https?:",
            r"url\(\s*['\"]?https?:",
        ):
            for match in re.finditer(pattern, text, re.IGNORECASE):
                line = text.count("\n", 0, match.start()) + 1
                hits.append(f"{path.relative_to(ROOT)}:{line}: {match.group(0)}")
    assert not hits, "external asset references in templates/static: " + "; ".join(hits)
    # Sanity: there are local templates/static assets and no http(s) at all.
    assert _app_files({".html"}), "no templates found?"


def test_external_network_calls_are_limited_to_the_mock_is():
    """Only integration code talks to the network, and only to loopback."""
    import ast

    for path in _app_files({".py"}):
        rel = str(path.relative_to(ROOT)).replace("\\", "/")
        source = path.read_text(encoding="utf-8-sig")
        masked = mask_python(source)
        for match in re.finditer(r"https?://[^\s\"'<>`]+", masked):
            url = match.group(0).rstrip(".,;:")
            assert url.startswith(
                ("http://127.0.0.1", "http://localhost", "http://[::1]", "http://schemas.openxmlformats.org", "http://{bind_host}", "http://{host}")
            ), f"{rel}: non-loopback URL in executable code: {url}"
        tree = ast.parse(source)
        for node in ast.walk(tree):
            if isinstance(node, (ast.Import, ast.ImportFrom)):
                names = [a.name for a in node.names] if isinstance(node, ast.Import) else [node.module or ""]
                for name in names:
                    root = name.split(".")[0]
                    assert root not in {"requests", "httpx", "aiohttp", "urllib3", "socketio", "websockets"}, (
                        f"{rel}: third-party network client imported: {name}"
                    )
                    if root == "urllib":
                        # Only integration delivers over the network; urllib.parse
                        # (URL quoting/link building) is fine anywhere.
                        network_use = name in {"urllib.request", "urllib.error"} or name.startswith(
                            ("urllib.request.", "urllib.error.")
                        ) or name == "urllib"
                        if network_use:
                            assert rel.startswith("integration/"), (
                                f"{rel}: urllib network access outside integration: {name}"
                            )
