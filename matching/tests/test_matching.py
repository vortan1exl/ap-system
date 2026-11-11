"""Unit tests for the matching app (tokenizer + pure services helpers).

Run from the workspace root::

    .\\.venv\\Scripts\\python.exe -m pytest matching/tests -q

These tests do not touch the database: Django is configured only so that
``matching.services`` can import the model classes (``works.models``). The
database-level pipeline (source indexing, exact/paraphrase search, persistence)
is exercised by the QA suite under ``tests/`` and by the isolated-DB
verification script; here we pin down the pure building blocks.

Django setup is deferred to a module fixture and never forced at import time:
when the QA suite runs ``pytest`` from the workspace root, ``tests/conftest.py``
configures the isolated QA settings during collection; this module must not
preempt that with ``config.settings``. Running ``pytest matching/tests`` alone
configures a harmless ``config.settings`` (nothing here opens the DB).
"""
from __future__ import annotations

import hashlib
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import pytest  # noqa: E402
from django.apps import apps as django_apps  # noqa: E402
from django.conf import settings  # noqa: E402

from matching.tokens import (  # noqa: E402
    lemmatize,
    normalize_text,
    split_paragraphs,
    split_sentences,
    tokenize,
    tokens_in_char_span,
)

_SERVICE_HELPERS = (
    "Candidate",
    "allocate_source_shares",
    "covered_union_length",
    "resolve_overlaps",
    "round_half_up_ratio",
    "score_coverage",
    "shingle_hash",
    "shingle_hashes",
    "token_span_text",
)


@pytest.fixture(scope="module", autouse=True)
def _django_and_service_helpers():
    """Configure Django if needed, then expose the pure service helpers.

    When the QA suite is collected, its ``conftest.py`` has already configured
    ``tests.qa_settings`` and called ``django.setup()``; here we only fill in
    the helpers. When this module runs alone, ``config.settings`` is used and
    no database connection is opened.
    """
    if not settings.configured:
        os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")
        os.environ.setdefault(
            "SQLITE_DB_PATH", str(ROOT / ".tmp" / "matching_unit.sqlite3")
        )
    if not django_apps.ready:
        import django

        django.setup()
    import matching.services as services

    for name in _SERVICE_HELPERS:
        globals()[name] = getattr(services, name)
    yield


# ---------------------------------------------------------------------------
# normalize_text
# ---------------------------------------------------------------------------
def test_normalize_text_nfc_lowercase_whitespace():
    assert normalize_text("  Привет,\t МИР!  ") == "привет, мир!"
    # NFD "й" (и + combining breve) is composed to NFC before comparison.
    nfd = "и\u0306"
    assert normalize_text(nfd) == "й"
    assert normalize_text("") == ""
    assert normalize_text(None) == ""  # type: ignore[arg-type]


def test_normalize_text_joins_hyphen_linebreak_between_letters():
    assert normalize_text("уникаль-\nности") == "уникальности"
    assert normalize_text("уникаль- \n ности") == "уникальности"
    assert normalize_text("слово-\r\nпродолжение") == "словопродолжение"
    # A digit after the line break is not a letter: hyphen is not glued.
    assert normalize_text("слово-\n2") == "слово- 2"


def test_normalize_text_keeps_normal_internal_hyphens():
    assert normalize_text("веб-интерфейс") == "веб-интерфейс"
    assert normalize_text("из-за") == "из-за"
    assert normalize_text("10-15 минут") == "10-15 минут"
    # Hyphen + newline between two separate words (no letter directly before
    # the hyphen) is not a transfer hyphen.
    assert normalize_text("из-за\nнего") == "из-за него"


# ---------------------------------------------------------------------------
# tokenize
# ---------------------------------------------------------------------------
def test_tokenize_offsets_raw_norm_and_order():
    text = "Датчики измеряют влажность почвы каждые десять минут."
    tokens = tokenize(text)
    assert [t.norm for t in tokens] == [
        "датчики",
        "измеряют",
        "влажность",
        "почвы",
        "каждые",
        "десять",
        "минут",
    ]
    assert [t.order for t in tokens] == list(range(7))
    # Offsets point into the ORIGINAL text; raw is the original substring.
    for token in tokens:
        assert text[token.start : token.end] == token.raw
    assert tokens[0].start == 0 and tokens[0].end == 7
    assert tokens[-1].raw == "минут"
    assert text[tokens[-1].start : tokens[-1].end] == "минут"
    # Punctuation is skipped: there is no token for the final period.
    assert text[tokens[-1].end :] == "."


def test_tokenize_skips_punctuation_and_list_markers():
    text = "1. Первый пункт; второй — с тире, и (скобками)!"
    tokens = tokenize(text)
    assert [t.norm for t in tokens] == [
        "1",
        "первый",
        "пункт",
        "второй",
        "с",
        "тире",
        "и",
        "скобками",
    ]
    # The dash is not a token; digits are.
    assert all(t.raw not in ("—", ",", ";", "(", ")") for t in tokens)


def test_tokenize_internal_hyphen_and_numbers():
    text = "Веб-интерфейс из-за 10-15 минут, слово- и -слово."
    tokens = tokenize(text)
    assert [t.norm for t in tokens] == [
        "веб-интерфейс",
        "из-за",
        "10-15",
        "минут",
        "слово",
        "и",
        "слово",
    ]
    # A standalone hyphen (before a space or at the start) is punctuation.
    assert tokens[0].raw == "Веб-интерфейс"
    assert tokens[2].raw == "10-15"
    assert tokens[4].raw == "слово"
    assert tokens[6].raw == "слово"
    for token in tokens:
        assert text[token.start : token.end] == token.raw


def test_tokenize_hyphen_linebreak_is_one_token_with_original_offsets():
    text = "Это уникаль-\nности текста."
    tokens = tokenize(text)
    assert [t.norm for t in tokens] == ["это", "уникальности", "текста"]
    joined = tokens[1]
    assert joined.raw == "уникаль-\nности"
    assert joined.norm == "уникальности"
    assert text[joined.start : joined.end] == "уникаль-\nности"
    # Offsets span the hyphen and line break; the following token starts after.
    assert joined.start == 4 and joined.end == 18
    assert tokens[2].start == 19


def test_tokenize_handles_combining_marks_and_empty_input():
    assert tokenize("") == []
    assert tokenize("   ... --- !!!") == []
    tokens = tokenize("и\u0306")  # NFD "й"
    assert len(tokens) == 1
    assert tokens[0].norm == "й"


# ---------------------------------------------------------------------------
# lemmatize
# ---------------------------------------------------------------------------
def test_lemmatize_basic_forms():
    assert lemmatize("влажности") == "влажность"
    assert lemmatize("показания") == "показание"
    assert lemmatize("сопоставляет") == "сопоставлять"
    assert lemmatize("дежурному") == "дежурный"
    # Hyphenated tokens and digits pass through safely.
    assert lemmatize("веб-интерфейс") == "веб-интерфейс"
    assert lemmatize("10-15") == "10-15"
    assert lemmatize("") == ""


def test_lemmatize_is_cached():
    lemmatize.cache_clear()
    first = lemmatize("теплицы")
    second = lemmatize("теплицы")
    assert first == second == "теплица"
    info = lemmatize.cache_info()
    assert info.misses == 1
    assert info.hits == 1


# ---------------------------------------------------------------------------
# paragraphs / sentences / char spans
# ---------------------------------------------------------------------------
def test_split_paragraphs_blank_lines_keep_internal_breaks():
    text = "Первый абзац.\n\nВторой абзац\nс переносом.\n\n\nТретий."
    paragraphs = split_paragraphs(text)
    assert [raw for raw, _s, _e in paragraphs] == [
        "Первый абзац.",
        "Второй абзац\nс переносом.",
        "Третий.",
    ]
    for raw, start, end in paragraphs:
        assert text[start:end] == raw


def test_split_paragraphs_one_per_line_when_no_blank_lines():
    text = "Строка один.\nСтрока два.\n\n"
    paragraphs = split_paragraphs(text)
    assert [raw for raw, _s, _e in paragraphs] == ["Строка один.", "Строка два."]
    for raw, start, end in paragraphs:
        assert text[start:end] == raw


def test_split_paragraphs_empty_and_whitespace():
    assert split_paragraphs("") == []
    assert split_paragraphs("  \n\n \t ") == []


def test_split_sentences_offsets():
    text = "Первое предложение. Второе! Третье? И четвёртое…"
    sentences = split_sentences(text)
    assert [raw for raw, _s, _e in sentences] == [
        "Первое предложение.",
        "Второе!",
        "Третье?",
        "И четвёртое…",
    ]
    for raw, start, end in sentences:
        assert text[start:end] == raw


def test_tokens_in_char_span():
    text = "Альфа, бета! Гамма."
    tokens = tokenize(text)
    assert tokens_in_char_span(tokens, 0, len(text)) == [0, 1, 2]
    # "бета" is chars 7..11.
    assert tokens_in_char_span(tokens, 7, 11) == [1]
    assert tokens_in_char_span(tokens, 0, 5) == [0]
    assert tokens_in_char_span(tokens, 100, 200) == []
    assert tokens_in_char_span(tokens, 5, 5) == []


def test_token_span_text():
    text = "Датчики измеряют влажность почвы каждые десять минут."
    tokens = tokenize(text)
    assert token_span_text(text, tokens, 0, 7) == "Датчики измеряют влажность почвы каждые десять минут"
    assert token_span_text(text, tokens, 2, 5) == "влажность почвы каждые"
    assert token_span_text(text, tokens, 0, 0) == ""
    assert token_span_text(text, tokens, 2, 99) == ""


# ---------------------------------------------------------------------------
# Shingle hashing
# ---------------------------------------------------------------------------
def test_shingle_hash_is_sha256_of_unambiguous_serialization():
    norms = ["датчики", "измеряют", "влажность", "почвы", "каждые"]
    expected = hashlib.sha256("\x1f".join(norms).encode("utf-8")).hexdigest()
    assert shingle_hash(norms) == expected
    # Unambiguous: a space inside a token can never collide with a separator.
    assert shingle_hash(["a b", "c", "d", "e", "f"]) != shingle_hash(["a", "b", "c", "d", "e", "f"])
    assert shingle_hash(["a b", "c"]) != shingle_hash(["a", "b c"])


def test_shingle_hashes_count_and_step():
    norms = [f"w{i}" for i in range(8)]
    hashes = shingle_hashes(norms)
    assert len(hashes) == 4  # 8 - 5 + 1 windows, step 1
    assert hashes[0] == shingle_hash(norms[0:5])
    assert hashes[1] == shingle_hash(norms[1:6])
    assert hashes[-1] == shingle_hash(norms[3:8])
    assert shingle_hashes(["a", "b", "c", "d"]) == []  # shorter than 5 tokens


# ---------------------------------------------------------------------------
# Pure scoring helpers
# ---------------------------------------------------------------------------
def test_round_half_up_ratio():
    assert round_half_up_ratio(220000, 100) == 2200
    assert round_half_up_ratio(10000 * 14, 22) == 6364  # 6363.636...
    assert round_half_up_ratio(10000 * 17, 33) == 5152  # 5151.515...
    assert round_half_up_ratio(3, 2) == 2  # exact half rounds up
    assert round_half_up_ratio(1, 2) == 1  # 0.5 -> 1
    assert round_half_up_ratio(1499, 1000) == 1  # 1.499 -> 1
    assert round_half_up_ratio(1500, 1000) == 2  # 1.5 -> 2
    assert round_half_up_ratio(0, 10) == 0
    with pytest.raises(ValueError):
        round_half_up_ratio(1, 0)


def test_covered_union_length_plan_example():
    # Plan 03: N=100, intervals [0,15) and [10,22) -> union length 22 -> 22%.
    assert covered_union_length([(0, 15), (10, 22)]) == 22
    assert covered_union_length([(0, 5), (5, 9), (20, 22)]) == 11
    assert covered_union_length([(0, 5), (3, 4), (10, 12), (11, 20)]) == 15
    assert covered_union_length([]) == 0
    assert covered_union_length([(5, 5), (7, 3)]) == 0


def test_allocate_source_shares_empty_and_single():
    assert allocate_source_shares({}, 10) == (0, {})
    assert allocate_source_shares({"src_112": 0}, 10) == (0, {})
    assert allocate_source_shares({"src_112": 22}, 100) == (2200, {"src_112": 2200})
    assert allocate_source_shares({"src_112": 51}, 51) == (10000, {"src_112": 10000})


def test_allocate_source_shares_three_sources_remainder_and_code_tiebreak():
    # N=7, C_i=2,1,1 -> C=4; B=round(40000/7)=5714.
    # floors: 2857 (rem 1), 1428 (rem 4), 1428 (rem 4) -> F=5713, leftover 1.
    # Largest remainder tie 4 between src_b and src_c -> lower code src_b +1.
    borrowed, shares = allocate_source_shares({"src_a": 2, "src_b": 1, "src_c": 1}, 7)
    assert borrowed == 5714
    assert shares == {"src_a": 2857, "src_b": 1429, "src_c": 1428}
    assert sum(shares.values()) == borrowed


def test_allocate_source_shares_three_sources_distinct_remainders():
    # N=33, C_i=7,5,5 -> C=17; B=round(170000/33)=5152.
    # floors: 2121 (rem 7), 1515 (rem 5), 1515 (rem 5) -> F=5151, leftover 1
    # -> largest remainder src_a (7) gets +1 -> 2122, 1515, 1515.
    borrowed, shares = allocate_source_shares({"src_a": 7, "src_b": 5, "src_c": 5}, 33)
    assert borrowed == 5152
    assert shares == {"src_a": 2122, "src_b": 1515, "src_c": 1515}
    assert sum(shares.values()) == borrowed


def test_allocate_source_shares_invariant_over_many_cases():
    for tokens_n in (1, 2, 3, 7, 8, 9, 13, 21, 33, 47, 99, 100, 101):
        for counts in (
            [1],
            [1, 1],
            [1, 1, 1],
            [2, 1, 1],
            [7, 5, 5],
            [1, 2, 3, 4],
            [5, 5, 5, 5],
        ):
            if sum(counts) > tokens_n:
                continue
            mapping = {f"src_{i}": count for i, count in enumerate(counts)}
            borrowed, shares = allocate_source_shares(mapping, tokens_n)
            expected = round_half_up_ratio(10000 * sum(counts), tokens_n)
            assert borrowed == expected
            assert sum(shares.values()) == borrowed
            assert all(shares[code] >= 0 for code in mapping)
            # Each source is within 1 bp of its exact share.
            for code, count in mapping.items():
                exact = 10000 * count / tokens_n
                assert abs(shares[code] - exact) < 1.0


# ---------------------------------------------------------------------------
# Overlap resolution
# ---------------------------------------------------------------------------
def _exact(source_code, w_start, w_end, s_start=None, s_end=None, sv=1):
    if s_start is None:
        s_start, s_end = 0, w_end - w_start
    return Candidate("exact", source_code, sv, w_start, w_end, s_start, s_end, None)


def _para(source_code, w_start, w_end, s_start, s_end, similarity, sv=1):
    return Candidate("paraphrase", source_code, sv, w_start, w_end, s_start, s_end, similarity)


def test_resolve_overlaps_exact_beats_paraphrase():
    exact = _exact("src_a", 0, 10)
    paraphrase = _para("src_b", 0, 10, 0, 10, 0.95)
    resolved = resolve_overlaps([paraphrase, exact], 10)
    by_kind = {c.kind: c for c in resolved}
    assert by_kind["exact"].included is True
    assert by_kind["paraphrase"].included is False


def test_resolve_overlaps_higher_similarity_wins():
    low = _para("src_a", 0, 10, 0, 10, 0.81)
    high = _para("src_b", 0, 10, 0, 10, 0.95)
    resolved = resolve_overlaps([low, high], 10)
    included = [c for c in resolved if c.included]
    assert len(included) == 1 and included[0].source_code == "src_b"


def test_resolve_overlaps_longer_wins_on_equal_similarity():
    short = _exact("src_a", 0, 8)
    long = _exact("src_b", 0, 12)
    resolved = resolve_overlaps([short, long], 12)
    included = [c for c in resolved if c.included]
    assert len(included) == 1 and included[0].length == 12


def test_resolve_overlaps_lower_source_code_wins_final_tie():
    first = _para("src_b", 0, 10, 0, 10, 0.9)
    second = _para("src_a", 0, 10, 0, 10, 0.9)
    resolved = resolve_overlaps([first, second], 10)
    included = [c for c in resolved if c.included]
    assert len(included) == 1 and included[0].source_code == "src_a"


def test_resolve_overlaps_longer_wins_and_secondary_kept_for_viewing():
    a = _exact("src_a", 0, 6)
    b = _exact("src_b", 4, 12)  # overlaps a on tokens 4..6 -> secondary
    c = _exact("src_c", 12, 20)  # disjoint from b's full interval? b ends at 12 -> free
    resolved = resolve_overlaps([a, b, c], 20)
    by_source = {c_.source_code: c_ for c_ in resolved}
    # a is shorter than b, but both exact with same similarity: longer b wins!
    # Priority: exact, similarity, longer, source code -> b (len 8) before a (len 6).
    assert by_source["src_b"].included is True
    assert by_source["src_a"].included is False
    assert by_source["src_c"].included is True
    # Included intervals are disjoint.
    intervals = sorted((c_.work_start, c_.work_end) for c_ in resolved if c_.included)
    for (_, prev_end), (next_start, _) in zip(intervals, intervals[1:]):
        assert next_start >= prev_end


def test_resolve_overlaps_validates_spans():
    with pytest.raises(ValueError):
        resolve_overlaps([_exact("src_a", 0, 11)], 10)
    with pytest.raises(ValueError):
        resolve_overlaps([_exact("src_a", 5, 5)], 10)
    with pytest.raises(ValueError):
        resolve_overlaps([_exact("src_a", 0, 5)], 0)


# ---------------------------------------------------------------------------
# Coverage scoring
# ---------------------------------------------------------------------------
def test_score_coverage_empty():
    result = score_coverage([], 10)
    assert result == {
        "tokens_n": 10,
        "covered_c": 0,
        "borrowed_bp": 0,
        "uniqueness_bp": 10000,
        "source_covered": {},
        "source_shares": {},
    }


def test_score_coverage_disjoint_and_sources():
    candidates = [
        _exact("src_a", 0, 7),
        _exact("src_b", 7, 12),
        _exact("src_c", 12, 17),
    ]
    result = score_coverage(candidates, 33)
    assert result["covered_c"] == 17
    assert result["borrowed_bp"] == 5152
    assert result["uniqueness_bp"] == 4848
    assert result["source_covered"] == {"src_a": 7, "src_b": 5, "src_c": 5}
    assert result["source_shares"] == {"src_a": 2122, "src_b": 1515, "src_c": 1515}
    assert sum(result["source_shares"].values()) == result["borrowed_bp"]
    assert sum(result["source_shares"].values()) + result["uniqueness_bp"] == 10000


def test_score_coverage_excludes_secondary_matches():
    included = _exact("src_a", 0, 10)
    secondary = Candidate("exact", "src_b", 2, 5, 15, 0, 10, None, included=False)
    result = score_coverage([included, secondary], 10)
    assert result["covered_c"] == 10
    assert result["source_covered"] == {"src_a": 10}
    assert result["source_shares"] == {"src_a": 10000}
    assert result["uniqueness_bp"] == 0


def test_score_coverage_plan_union_example():
    # Plan example: N=100, intervals [0,15) and [10,22) -> C=22 -> 22%/78%.
    both = [_exact("src_a", 0, 15), _exact("src_a", 10, 22, 5, 17)]
    result = score_coverage(both, 100)
    assert result["covered_c"] == 22
    assert result["borrowed_bp"] == 2200
    assert result["uniqueness_bp"] == 7800
    assert result["source_shares"] == {"src_a": 2200}
    assert sum(result["source_shares"].values()) == 2200


def test_score_coverage_overlapping_included_candidates_are_owned_by_priority():
    # If included candidates overlap (e.g. caller skipped resolve_overlaps),
    # each token is still owned once: exact wins, then the remaining tail.
    exact = _exact("src_a", 0, 12)
    para = _para("src_b", 8, 20, 0, 12, 0.9)
    result = score_coverage([exact, para], 20)
    assert result["covered_c"] == 20  # [0,12) union [8,20)
    assert result["source_covered"] == {"src_a": 12, "src_b": 8}
    assert sum(result["source_covered"].values()) == result["covered_c"]
    assert sum(result["source_shares"].values()) == result["borrowed_bp"] == 10000
    assert result["uniqueness_bp"] == 0


def test_score_coverage_rejects_bad_input():
    with pytest.raises(ValueError):
        score_coverage([_exact("src_a", 0, 5)], 0)
    with pytest.raises(ValueError):
        score_coverage([_exact("src_a", 0, 11)], 10)


def test_score_coverage_three_sources_remainder_case():
    # N=7, C_i=2,1,1 -> B=5714, shares 2857/1429/1428 (tie -> lower code).
    candidates = [
        _exact("src_a", 0, 2, 0, 2),
        _exact("src_b", 2, 3, 0, 1),
        _exact("src_c", 3, 4, 0, 1),
    ]
    result = score_coverage(candidates, 7)
    assert result["covered_c"] == 4
    assert result["borrowed_bp"] == 5714
    assert result["uniqueness_bp"] == 4286
    assert result["source_shares"] == {"src_a": 2857, "src_b": 1429, "src_c": 1428}
    assert sum(result["source_shares"].values()) + result["uniqueness_bp"] == 10000
