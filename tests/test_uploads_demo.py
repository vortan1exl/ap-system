"""Demo uploads through the real JSON API, checked against docs/DEMO.md.

Expectations are the documented demo results (docs/DEMO.md,
docs/demo/expected.json, docs/MINI_CONTRACT.md), used here as an independent
test oracle.  The expected numbers are NOT read by application code; see
tests/test_static_checks.py.

Tolerances from the task:
  ref_05.docx / ref_05.pdf -> uniqueness 76..80 (expect 78), borrowed 22
  ref_17.docx              -> uniqueness 69..73 (expect 71), paraphrase [71,100)
  original_01.docx         -> uniqueness >= 98 (expect 100), no matches
"""
from __future__ import annotations

import hashlib
from decimal import Decimal, ROUND_HALF_UP

from works.models import Check, Delivery, Match, Work
from tests.helpers import (
    DEMO_INPUT,
    QUOTE_29,
)


def _round_half_up_bp(covered: int, total: int) -> int:
    return int(
        (Decimal(10000 * covered) / Decimal(total)).quantize(
            Decimal("1"), rounding=ROUND_HALF_UP
        )
    )


def load_matching(work_id: str):
    work = Work.objects.select_related("check", "author", "group").get(pk=work_id)
    check = Check.objects.get(work=work)
    matches = list(
        Match.objects.filter(check=check)
        .select_related("source_version__source")
        .order_by("work_start", "source_start", "id")
    )
    return work, check, matches


def included_matches(matches):
    return [m for m in matches if m.included]


def assert_matching_invariants(work_id: str, expect_tokens: int | None = None):
    """Check the mathematical invariants from MINI_CONTRACT for a work."""
    work, check, matches = load_matching(work_id)
    assert work.status == Work.Status.CHECKED, f"work status is {work.status!r}"
    assert check.finished_at is not None
    assert check.algorithm_version == "proto-1"
    assert check.tokens_n > 0
    if expect_tokens is not None:
        assert check.tokens_n == expect_tokens, (
            f"expected N={expect_tokens} tokens, got {check.tokens_n}"
        )
    assert check.covered_c <= check.tokens_n

    # borrowed_bp == ROUND_HALF_UP(10000 * C / N) and uniqueness = 10000 - borrowed
    expected_borrowed = _round_half_up_bp(check.covered_c, check.tokens_n)
    assert check.borrowed_bp == expected_borrowed, (
        f"borrowed_bp={check.borrowed_bp} != round_half_up(10000*{check.covered_c}/{check.tokens_n})={expected_borrowed}"
    )
    assert check.uniqueness_bp == 10000 - check.borrowed_bp, (
        f"uniqueness_bp={check.uniqueness_bp} != 10000-borrowed_bp={10000 - check.borrowed_bp}"
    )
    assert 0 <= check.borrowed_bp <= 10000
    assert 0 <= check.uniqueness_bp <= 10000

    # C = union of covered token intervals of included matches
    covered_tokens: set[int] = set()
    for match in included_matches(matches):
        assert 0 <= match.work_start < match.work_end <= check.tokens_n, (
            f"match work span [{match.work_start},{match.work_end}) outside N={check.tokens_n}"
        )
        assert 0 <= match.source_start < match.source_end, (
            f"match source span [{match.source_start},{match.source_end}) invalid"
        )
        assert match.source_version.source.code == "src_112"
        covered_tokens.update(range(match.work_start, match.work_end))
    assert len(covered_tokens) == check.covered_c, (
        f"covered_c={check.covered_c} != union of included match spans={len(covered_tokens)}"
    )

    # Source snapshot references the seeded source version.
    snapshot = check.source_snapshot or []
    assert isinstance(snapshot, list) and snapshot, f"empty source_snapshot: {snapshot!r}"
    entry = next((e for e in snapshot if e.get("code") == "src_112"), None)
    assert entry is not None, f"src_112 missing from source_snapshot: {snapshot!r}"
    assert entry.get("version") == 1
    assert len(str(entry.get("sha256", ""))) == 64
    return work, check, matches


def normalized_spans(matches):
    return [
        (m.kind, m.source_version.source.code, (m.work_start, m.work_end), (m.source_start, m.source_end))
        for m in matches
    ]


# --- ref_05.docx -----------------------------------------------------------
def test_ref_05_docx_three_exact_matches_and_78_uniqueness(demo_works):
    work_json = demo_works["ref_05.docx"]
    work_id = str(work_json["id"])

    # 201 payload basics from CONTRACT.
    assert work_json["file_name"] == "ref_05.docx"
    assert work_json["size"] == len((DEMO_INPUT / "ref_05.docx").read_bytes())
    assert work_json["status"] in ("checked", "extracting", "checking", "extracted", "queued")
    work, check, matches = assert_matching_invariants(work_id, expect_tokens=100)

    # Synchronous check: checked by the time the response is returned/fetched.
    assert work_json["status"] == "checked", (
        f"upload should finish the check synchronously, status={work_json['status']!r}"
    )
    assert work.status == "checked"
    assert work.title == "ref_05", "title fallback must be the file stem"
    assert work.file_format == "docx"
    assert work.sha256 == hashlib.sha256((DEMO_INPUT / "ref_05.docx").read_bytes()).hexdigest()
    assert work.size == len((DEMO_INPUT / "ref_05.docx").read_bytes())
    assert work.author.username == "student_test01"
    assert work.group.code == "6233"
    assert work.page_count is None, "DOCX page_count should be null/unknown"

    # Three exact quotes: 7 + 8 + 7 = 22 borrowed tokens out of 100.
    included = included_matches(matches)
    assert len(included) == 3, f"expected 3 included matches, got {normalized_spans(included)}"
    assert normalized_spans(included) == [
        ("exact", "src_112", (20, 27), (0, 7)),
        ("exact", "src_112", (43, 51), (7, 15)),
        ("exact", "src_112", (68, 75), (15, 22)),
    ]
    assert check.covered_c == 22, f"expected C=22 borrowed tokens, got {check.covered_c}"

    # Demo tolerance 76..80, expected exactly 78 (and 22 borrowed).
    assert 7600 <= check.uniqueness_bp <= 8000, (
        f"ref_05.docx uniqueness {check.uniqueness_bp / 100:.2f}% outside 76..80 (expected 78%)"
    )
    assert check.uniqueness_bp == 7800, (
        f"ref_05.docx expected uniqueness 78%, got {check.uniqueness_bp / 100:.2f}%"
    )
    assert check.borrowed_bp == 2200, (
        f"ref_05.docx expected borrowed 22%, got {check.borrowed_bp / 100:.2f}%"
    )

    # Quotes are the original source sentence spans (no trailing punctuation).
    expected_quotes = [
        "Датчики измеряют влажность почвы каждые десять минут",
        "Контроллер сохраняет результаты измерений во внутренней памяти устройства",
        "Насос отключается при достижении заданного уровня влажности",
    ]
    for match, expected_quote in zip(included, expected_quotes):
        assert match.work_quote.strip() == expected_quote, (
            f"work_quote mismatch: {match.work_quote!r} != {expected_quote!r}"
        )
        assert match.source_quote.strip() == expected_quote, (
            f"source_quote mismatch: {match.source_quote!r} != {expected_quote!r}"
        )
        assert match.similarity is None or match.kind == "exact"


# --- ref_05.pdf ------------------------------------------------------------
def test_ref_05_pdf_gives_the_same_result_as_docx(demo_works):
    docx_id = str(demo_works["ref_05.docx"]["id"])
    pdf_json = demo_works["ref_05.pdf"]
    pdf_id = str(pdf_json["id"])
    assert pdf_id != docx_id
    assert pdf_json["file_name"] == "ref_05.pdf"
    assert pdf_json["status"] == "checked"
    assert pdf_json["size"] == len((DEMO_INPUT / "ref_05.pdf").read_bytes())

    work, check, matches = assert_matching_invariants(pdf_id, expect_tokens=100)
    assert work.file_format == "pdf"
    assert work.page_count == 1, f"ref_05.pdf is one page, page_count={work.page_count!r}"
    assert work.title == "ref_05"
    assert work.group.code == "6233"

    included = included_matches(matches)
    assert len(included) == 3, f"expected 3 included matches, got {normalized_spans(included)}"
    assert normalized_spans(included) == [
        ("exact", "src_112", (20, 27), (0, 7)),
        ("exact", "src_112", (43, 51), (7, 15)),
        ("exact", "src_112", (68, 75), (15, 22)),
    ]
    assert 7600 <= check.uniqueness_bp <= 8000, (
        f"ref_05.pdf uniqueness {check.uniqueness_bp / 100:.2f}% outside 76..80 (expected 78%)"
    )
    assert check.uniqueness_bp == 7800, (
        f"ref_05.pdf expected uniqueness 78%, got {check.uniqueness_bp / 100:.2f}%"
    )
    assert check.borrowed_bp == 2200
    assert check.covered_c == 22

    # PDF and DOCX must yield identical match spans/kinds.
    _, docx_check, docx_matches = load_matching(docx_id)
    assert normalized_spans(included_matches(docx_matches)) == normalized_spans(included)
    assert docx_check.uniqueness_bp == check.uniqueness_bp
    assert docx_check.tokens_n == check.tokens_n


# --- ref_17.docx -----------------------------------------------------------
def test_ref_17_paraphrase_whole_paragraph(demo_works):
    work_json = demo_works["ref_17.docx"]
    work_id = str(work_json["id"])
    assert work_json["status"] == "checked"
    work, check, matches = assert_matching_invariants(work_id, expect_tokens=100)

    included = included_matches(matches)
    assert len(included) == 1, f"expected exactly one paraphrase match, got {normalized_spans(included)}"
    match = included[0]
    assert match.kind == "paraphrase", f"expected paraphrase kind, got {match.kind!r}"
    assert match.source_version.source.code == "src_112"
    assert (match.work_start, match.work_end) == (71, 100), (
        f"ref_17 work span should be [71,100), got [{match.work_start},{match.work_end})"
    )
    assert (match.source_start, match.source_end) == (22, 51), (
        f"ref_17 source span should be [22,51), got [{match.source_start},{match.source_end})"
    )
    assert check.covered_c == 29, f"expected C=29 covered tokens, got {check.covered_c}"

    # Demo tolerance 69..73, expected 71.
    assert 6900 <= check.uniqueness_bp <= 7300, (
        f"ref_17.docx uniqueness {check.uniqueness_bp / 100:.2f}% outside 69..73 (expected 71%)"
    )
    assert check.uniqueness_bp == 7100, (
        f"ref_17.docx expected uniqueness 71%, got {check.uniqueness_bp / 100:.2f}%"
    )
    assert check.borrowed_bp == 2900

    # Paraphrase similarity (Dice) should reflect the >= 0.80 threshold; allow
    # either a 0..1 float or a percentage if the implementation stores percent.
    if match.similarity is not None:
        sim = float(match.similarity)
        if sim > 1.0:
            sim = sim / 100.0
        assert 0.79 <= sim <= 1.0, f"paraphrase similarity {match.similarity!r} out of [0.80, 1.0]"

    # Quotes cover the full ref_17 paragraph and the full source paragraph.
    # Token char spans stop at the last token, so trailing sentence punctuation
    # is not part of work_quote/source_quote.
    from tests.helpers import squash
    from docx import Document

    doc = Document(str(DEMO_INPUT / "ref_17.docx"))
    work_para = doc.paragraphs[4].text
    assert squash(match.work_quote).rstrip(".") == squash(work_para).rstrip("."), (
        f"ref_17 work_quote mismatch:\n{match.work_quote!r}\n!=\n{work_para!r}"
    )
    assert squash(match.source_quote).rstrip(".") == squash(QUOTE_29).rstrip("."), (
        f"ref_17 source_quote mismatch:\n{match.source_quote!r}\n!=\n{QUOTE_29!r}"
    )

    # Absorbed exact matches, if any, must be excluded (included=False).
    for other in matches:
        if other.pk == match.pk:
            continue
        assert other.included is False, (
            f"absorbed/exact secondary match should have included=False: {other}"
        )


# --- original_01.docx ------------------------------------------------------
def test_original_01_no_matches_100_uniqueness(demo_works):
    work_json = demo_works["original_01.docx"]
    work_id = str(work_json["id"])
    assert work_json["status"] == "checked"
    work, check, matches = assert_matching_invariants(work_id, expect_tokens=78)

    included = included_matches(matches)
    assert included == [], f"original_01 should have no matches, got {normalized_spans(included)}"
    assert check.covered_c == 0
    assert check.borrowed_bp == 0
    assert 9800 <= check.uniqueness_bp <= 10000, (
        f"original_01 uniqueness {check.uniqueness_bp / 100:.2f}% should be >= 98% (expected 100%)"
    )
    assert check.uniqueness_bp == 10000, (
        f"original_01 expected uniqueness 100%, got {check.uniqueness_bp / 100:.2f}%"
    )
