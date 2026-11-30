"""Computation, not hardcoding: arbitrary documents with known expected math.

Every document here is authored inside the test (or is a copy of ref_05 with
one quote replaced); none of these files is a demo input.  The expected
uniqueness/borrowed values follow directly from the matching contract
(borrowed_bp = ROUND_HALF_UP(10000 * C / N)).
"""
from __future__ import annotations

from tests.helpers import (
    QUOTE_7,
    QUOTE_8,
    count_words,
    make_docx_bytes,
    ref_05_copy_replaced_first_quote_bytes,
    report_of,
    upload_ok,
)
from tests.test_uploads_demo import (
    assert_matching_invariants,
    included_matches,
    load_matching,
    normalized_spans,
)

# 13 ordinary words with no source overlap; used as filler.
ORIGINAL_13 = (
    "Студенты лаборатории успешно собрали модель орбитального аппарата "
    "и подготовили подробную презентацию нового проекта."
)
# 10 ordinary words with no source overlap.
ORIGINAL_10 = (
    "Команда инженеров тщательно проверила прототип нового устройства "
    "перед началом испытаний."
)
# 23 ordinary words with no source overlap and no shared 5-gram.
ORIGINAL_23 = ORIGINAL_10 + " " + ORIGINAL_13


def test_ref_05_copy_with_first_quote_replaced_gives_about_85(demo_works, student1):
    """DEMO step 6: replace the first quote (7 words) by 7 new words -> ~85%."""
    content = ref_05_copy_replaced_first_quote_bytes()
    work_json, _ = upload_ok(
        student1,
        "ref_05_copy_replaced.docx",
        content,
        title="Копия ref_05 с заменённой цитатой",
    )
    work_id = str(work_json["id"])
    assert work_json["status"] == "checked"

    work, check, matches = assert_matching_invariants(work_id, expect_tokens=100)
    included = included_matches(matches)

    # The first quote (work tokens [20,27)) is gone; the other two exact
    # quotes remain.  The replacement is the same token length (7), so the
    # remaining spans keep their positions.
    assert normalized_spans(included) == [
        ("exact", "src_112", (43, 51), (7, 15)),
        ("exact", "src_112", (68, 75), (15, 22)),
    ], f"unexpected matches after replacing first quote: {normalized_spans(included)}"
    assert not any(s[2] == (20, 27) for s in normalized_spans(included)), (
        "the replaced first quote must no longer match"
    )
    assert check.covered_c == 15, f"expected C=15 (8+7), got {check.covered_c}"

    # 15/100 borrowed -> 85% unique; tolerance for the "~85" demo step.
    assert 8200 <= check.uniqueness_bp <= 8800, (
        f"copy uniqueness {check.uniqueness_bp / 100:.2f}% not ~85%"
    )
    assert check.uniqueness_bp == 8500, (
        f"copy expected uniqueness 85%, got {check.uniqueness_bp / 100:.2f}%"
    )
    assert check.borrowed_bp == 1500

    # The replaced quote really is the new 7-word phrase in the work quote.
    from tests.helpers import squash

    assert "Сегодня наша группа завершила сборку деревянного стеллажа" in squash(work.extracted_text)
    assert "Датчики измеряют влажность почвы" not in work.extracted_text

    # Compared to the original ref_05 upload, uniqueness must have gone up.
    _, ref_check, _ = load_matching(str(demo_works["ref_05.docx"]["id"]))
    assert check.uniqueness_bp > ref_check.uniqueness_bp, (
        f"replacing a quote should increase uniqueness ({ref_check.uniqueness_bp} -> {check.uniqueness_bp})"
    )


def test_arbitrary_original_docx_has_no_matches_and_100_uniqueness(student1):
    """A brand-new document with no source overlap: N=23, C=0 -> 100%."""
    content = make_docx_bytes([ORIGINAL_10, ORIGINAL_13])
    expected_tokens = count_words(ORIGINAL_23)
    assert expected_tokens == 23, f"test fixture word count wrong: {expected_tokens}"

    work_json, _ = upload_ok(
        student1,
        "ARBITRARY_ORIGINAL.DOCX",  # uppercase extension must be accepted
        content,
        title="Произвольный оригинальный документ",
        kind="coursework",
        discipline="Астрономия",
    )
    work_id = str(work_json["id"])
    assert work_json["status"] == "checked"
    assert work_json["file_name"] == "ARBITRARY_ORIGINAL.DOCX"
    assert work_json["size"] == len(content)

    work, check, matches = assert_matching_invariants(work_id, expect_tokens=expected_tokens)
    assert work.title == "Произвольный оригинальный документ"
    assert work.file_format == "docx"  # uppercase extension normalised
    assert work.kind == "coursework"
    assert work.discipline == "Астрономия"
    assert included_matches(matches) == [], f"unexpected matches: {normalized_spans(matches)}"
    assert check.covered_c == 0
    assert check.borrowed_bp == 0
    assert check.uniqueness_bp == 10000, f"got uniqueness {check.uniqueness_bp / 100:.2f}%"

    # Report agrees with the computed result.
    report = report_of(student1.get(f"/api/v1/works/{work_id}/report").json())
    assert report["uniqueness_bp"] == 10000
    assert report["borrowed_bp"] == 0
    assert report["sources"] == []
    assert report["included_matches"] == []
    assert report["tokens_n"] == expected_tokens


def test_arbitrary_doc_with_one_fabricated_quote_gives_35_percent_borrowed(student1):
    """Filler 13 words + a 7-word quote from src_112: N=20, C=7 -> 65% unique."""
    content = make_docx_bytes([ORIGINAL_13, QUOTE_7])
    assert count_words(ORIGINAL_13) == 13 and count_words(QUOTE_7) == 7

    work_json, _ = upload_ok(
        student1,
        "arbitrary_one_quote.docx",
        content,
        title="Произвольный документ с одной цитатой",
    )
    work_id = str(work_json["id"])
    assert work_json["status"] == "checked"

    work, check, matches = assert_matching_invariants(work_id, expect_tokens=20)
    included = included_matches(matches)
    assert normalized_spans(included) == [("exact", "src_112", (13, 20), (0, 7))], (
        f"unexpected matches: {normalized_spans(included)}"
    )
    assert check.covered_c == 7
    # 10000 * 7 / 20 = 3500 borrowed -> 6500 unique.
    assert check.borrowed_bp == 3500, f"borrowed_bp={check.borrowed_bp}, expected 3500"
    assert check.uniqueness_bp == 6500, f"uniqueness_bp={check.uniqueness_bp}, expected 6500"
    assert included[0].work_quote.strip() == QUOTE_7.rstrip(".")
    assert included[0].source_quote.strip() == QUOTE_7.rstrip(".")

    # Report: source share 35% + uniqueness 65% == 100%.
    report = report_of(student1.get(f"/api/v1/works/{work_id}/report").json())
    assert report["uniqueness_bp"] == 6500 and report["borrowed_bp"] == 3500
    assert len(report["sources"]) == 1
    source = report["sources"][0]
    assert source["code"] == "src_112"
    assert source["share_bp"] == 3500
    assert sum(s["share_bp"] for s in report["sources"]) + report["uniqueness_bp"] == 10000

    # The same filler WITHOUT the quote scored 100% in the previous test; the
    # score changed only because the text changed -> computed, not hardcoded.
    assert check.uniqueness_bp != 10000


def test_arbitrary_doc_with_two_fabricated_quotes_gives_60_percent_borrowed(student1):
    """Filler 10 + source sentences 1 and 2 back to back: N=25, C=15 -> 40% unique.

    The two fabricated quotes are source sentences 1 (7 tokens) and 2
    (8 tokens) adjacent in the source, so the exact channel correctly merges
    them into ONE contiguous match work [10,25) -> source [0,15) (same shift
    of 10 tokens), and 10000 * 15 / 25 = 6000 borrowed -> 4000 unique.
    """
    content = make_docx_bytes([ORIGINAL_10, QUOTE_7, QUOTE_8])
    assert count_words(ORIGINAL_10) == 10

    work_json, _ = upload_ok(
        student1,
        "arbitrary_two_quotes.docx",
        content,
        title="Произвольный документ с двумя цитатами",
    )
    work_id = str(work_json["id"])
    assert work_json["status"] == "checked"

    work, check, matches = assert_matching_invariants(work_id, expect_tokens=25)
    included = included_matches(matches)
    assert normalized_spans(included) == [
        ("exact", "src_112", (10, 25), (0, 15)),
    ], f"unexpected matches: {normalized_spans(included)}"
    assert check.covered_c == 15
    # 10000 * 15 / 25 = 6000 borrowed -> 4000 unique.
    assert check.borrowed_bp == 6000, f"borrowed_bp={check.borrowed_bp}, expected 6000"
    assert check.uniqueness_bp == 4000, f"uniqueness_bp={check.uniqueness_bp}, expected 4000"

    # The merged quote spans both fabricated source sentences (the punctuation
    # between tokens is preserved; the trailing full stop is outside the span).
    from tests.helpers import QUOTE_29, squash  # noqa: F401  (QUOTE_29 documents source text)

    expected_work = (QUOTE_7 + " " + QUOTE_8).rstrip(".")
    assert squash(included[0].work_quote) == squash(expected_work), (
        f"merged work_quote mismatch: {included[0].work_quote!r} != {expected_work!r}"
    )
    assert squash(included[0].source_quote) == squash(expected_work), (
        f"merged source_quote mismatch: {included[0].source_quote!r} != {expected_work!r}"
    )

    report = report_of(student1.get(f"/api/v1/works/{work_id}/report").json())
    assert report["uniqueness_bp"] == 4000 and report["borrowed_bp"] == 6000
    assert len(report["sources"]) == 1
    assert report["sources"][0]["share_bp"] == 6000
    assert sum(s["share_bp"] for s in report["sources"]) + report["uniqueness_bp"] == 10000
    assert {m["kind"] for m in report["included_matches"]} == {"exact"}
