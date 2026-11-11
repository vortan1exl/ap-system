"""Source indexing, exact + paraphrase search and scoring for the prototype.

Pipeline (see docs/MINI_CONTRACT.md and docs/plans/03-search.md,
05-paraphrase.md):

* :func:`index_source_version` tokenizes a source version, (re)creates its
  paragraph :class:`~works.models.Fragment` rows and its 5-word sliding
  :class:`~works.models.Shingle` index. Idempotent.
* :func:`run_check` runs the two channels over the active sources' latest
  versions, resolves overlaps, computes the coverage/uniqueness basis points
  and per-source shares, and persists ``Check`` + ``Match`` rows + work status
  in one transaction. Repeated calls replace this work's matches without
  duplicates.
* Small pure helpers (:class:`Candidate`, :func:`resolve_overlaps`,
  :func:`score_coverage`, :func:`allocate_source_shares`,
  :func:`covered_union_length`, :func:`round_half_up_ratio`) are exposed for
  tests and for the report builder.

Contract of :func:`run_check` for the upload flow
--------------------------------------------------
* On success it returns the :class:`~works.models.Check` instance and sets
  ``work.status = "checked"`` (clearing ``error_code`` / ``error_message``)
  atomically with the Check and Match rows.
* On a known domain failure it **persists** ``work.status = "failed"`` with
  ``error_code`` / Russian ``error_message`` and returns ``None`` (it does not
  raise):
    - ``NO_SOURCES``    -- no active source has a version to search;
    - ``NO_TEXT``       -- the work text contains no tokens;
    - ``TEXT_TOO_SHORT``-- fewer than 5 tokens (no exact quote is possible).
  Any previously stored Check/Match rows of the work are left untouched on
  failure; reports are gated by ``status == "checked"``.
* Unexpected programming errors are allowed to propagate so the caller can
  log them and mark the work failed generically.
"""
from __future__ import annotations

import hashlib
import logging
import re
from bisect import bisect_left
from collections import Counter, defaultdict
from dataclasses import dataclass, replace
from typing import Iterable, Mapping, Sequence

from django.db import transaction
from django.utils import timezone

from matching.tokens import (
    Token,
    lemmatize,
    normalize_text,
    split_paragraphs,
    split_sentences,
    tokenize,
)
from works.models import Check, Fragment, Match, Shingle, Source, SourceVersion, Work

logger = logging.getLogger(__name__)

__all__ = [
    "ALGORITHM_VERSION",
    "SHINGLE_SIZE",
    "MIN_EXACT_TOKENS",
    "MIN_PARAPHRASE_TOKENS",
    "MIN_PARAPHRASE_LENGTH_RATIO",
    "MIN_COMMON_CONTENT_LEMMAS",
    "MIN_PARAPHRASE_DICE",
    "ERROR_NO_SOURCES",
    "ERROR_NO_TEXT",
    "ERROR_TEXT_TOO_SHORT",
    "MESSAGE_NO_SOURCES",
    "MESSAGE_NO_TEXT",
    "MESSAGE_TEXT_TOO_SHORT",
    "Candidate",
    "round_half_up_ratio",
    "covered_union_length",
    "allocate_source_shares",
    "score_coverage",
    "candidate_priority",
    "resolve_overlaps",
    "shingle_hash",
    "shingle_hashes",
    "token_span_text",
    "index_source_version",
    "run_check",
]

# ---------------------------------------------------------------------------
# Constants (generic thresholds from the plan; no per-file exceptions)
# ---------------------------------------------------------------------------
ALGORITHM_VERSION = "proto-1"

SHINGLE_SIZE = 5
MIN_EXACT_TOKENS = SHINGLE_SIZE
MIN_PARAPHRASE_TOKENS = 12
#: min(len_a, len_b) / max(len_a, len_b) >= 0.75
MIN_PARAPHRASE_LENGTH_RATIO = 0.75
#: at least 5 distinct common content (non-stopword) lemmas
MIN_COMMON_CONTENT_LEMMAS = 5
#: Dice = 2 * sum(min counts) / (len_a + len_b) >= 0.80 over ALL lemmas
MIN_PARAPHRASE_DICE = 0.80

#: Number of SHA-256 hashes per ``Shingle.hash IN (...)`` query.
HASH_BATCH_SIZE = 400
#: Unambiguous token serialization for the shingle hash.
SHINGLE_SEPARATOR = "\x1f"

ERROR_NO_SOURCES = "NO_SOURCES"
ERROR_NO_TEXT = "NO_TEXT"
ERROR_TEXT_TOO_SHORT = "TEXT_TOO_SHORT"

MESSAGE_NO_SOURCES = (
    "Нет активных источников для проверки. Добавьте источник в базу и повторите проверку."
)
MESSAGE_NO_TEXT = "В работе нет текста для проверки."
MESSAGE_TEXT_TOO_SHORT = (
    "Текст работы слишком короткий для проверки: требуется не менее 5 слов."
)

#: Function words excluded when counting *common content lemmas* for
#: paraphrase candidate selection. The list is given as surface forms and
#: lemmatized once, so it stays correct with pymorphy3's normal forms.
_STOPWORD_SURFACE_FORMS = """
и а но да или либо ни не же ли бы то как так что чтобы чем кто где куда откуда
когда пока хотя если потому поэтому также тоже только даже ведь вот вон уж уже
ещё еще именно лишь почти совсем очень более менее наиболее вполне довольно
весьма в во на с со к ко у о об обо от ото до по за под над из изо без безо при
про для через сквозь между перед пред около возле вокруг после прежде среди
ради благодаря согласно вопреки навстречу насчёт насчет вместо кроме мимо вдоль
поперёк вследствие ввиду я ты он она оно они мы вы себя свой своя своё свое свои
мой моя моё мое мои твой твоя твоё твое твои наш наша наше наши ваш ваша ваше
ваши этот эта это эти тот та те такой такая такое такие который которая которое
которые чей вся всё все каждый самый сам сама само сами любой иной его её ее их
мне меня тебе тебя ему ей нам вас нас им ими них быть был была было были будет
будут буду будешь будем будете есть мочь могу может можем можете могут можно
нужно надо должен должна должно должны здесь тут там тогда теперь потом затем
всегда никогда иногда обычно снова опять сначала
""".split()


def _build_stopword_lemmas() -> frozenset[str]:
    return frozenset(lemmatize(word) for word in _STOPWORD_SURFACE_FORMS)


# Built lazily on first paraphrase use through ``_content_lemmas``.
_stopword_lemmas_cache: frozenset[str] | None = None


def _stopword_lemmas() -> frozenset[str]:
    global _stopword_lemmas_cache
    if _stopword_lemmas_cache is None:
        _stopword_lemmas_cache = _build_stopword_lemmas()
    return _stopword_lemmas_cache


def _is_content_lemma(lemma: str) -> bool:
    """True for a lemma that counts as a content lemma for candidate filter."""
    if not lemma or lemma in _stopword_lemmas():
        return False
    return any(ch.isalpha() for ch in lemma)


# ---------------------------------------------------------------------------
# Candidate match (pure data, no DB objects)
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class Candidate:
    """A match candidate before/after overlap resolution.

    Intervals are half-open token indices: ``[work_start, work_end)`` in the
    work token stream and ``[source_start, source_end)`` in the source token
    stream. ``included`` is set by :func:`resolve_overlaps`; secondary/absorbed
    candidates stay available with ``included=False`` and are not counted.
    """

    kind: str  # Match.Kind.EXACT or Match.Kind.PARAPHRASE
    source_code: str
    source_version_id: int
    work_start: int
    work_end: int
    source_start: int
    source_end: int
    similarity: float | None = None  # None for exact, Dice for paraphrase
    included: bool = True

    @property
    def length(self) -> int:
        return self.work_end - self.work_start

    @property
    def source_length(self) -> int:
        return self.source_end - self.source_start


# ---------------------------------------------------------------------------
# Pure scoring / overlap helpers (usable without the database)
# ---------------------------------------------------------------------------
def round_half_up_ratio(numerator: int, denominator: int) -> int:
    """Return ``ROUND_HALF_UP(numerator / denominator)`` for non-negative ints.

    Exact integer arithmetic: ``floor(num/den + 0.5) = (2*num + den) // (2*den)``.
    Used for ``borrowed_bp = round_half_up(10000 * C / N)``.
    """
    if denominator <= 0:
        raise ValueError("denominator must be positive")
    if numerator <= 0:
        return 0
    return (2 * numerator + denominator) // (2 * denominator)


def covered_union_length(intervals: Iterable[tuple[int, int]]) -> int:
    """Total length of the union of half-open token intervals."""
    cleaned = sorted((int(start), int(end)) for start, end in intervals if end > start)
    if not cleaned:
        return 0
    total = 0
    current_start, current_end = cleaned[0]
    for start, end in cleaned[1:]:
        if start <= current_end:
            current_end = max(current_end, end)
        else:
            total += current_end - current_start
            current_start, current_end = start, end
    total += current_end - current_start
    return total


def allocate_source_shares(
    covered_by_source: Mapping[str, int], tokens_n: int
) -> tuple[int, dict[str, int]]:
    """Allocate borrowed basis points to sources by largest remainder.

    ``covered_by_source`` maps source code -> number of owned work tokens
    (``C_i``); the ``C_i`` values are assumed to come from disjoint ownership
    (they add up to the covered count ``C``). Returns ``(borrowed_bp, shares)``
    where:

    * ``borrowed_bp = ROUND_HALF_UP(10000 * C / N)``;
    * each source gets ``floor(10000 * C_i / N)``;
    * the remaining ``borrowed_bp - sum(floors)`` units go to the largest
      fractional remainders ``(10000 * C_i) % N``, ties broken by lower source
      code (lexicographic);
    * ``sum(shares.values()) == borrowed_bp``.

    If ``borrowed_bp`` were negative or above 10000 (bad input) a ValueError is
    raised; normal pipeline data cannot produce that.
    """
    if tokens_n <= 0:
        raise ValueError("tokens_n must be positive")
    covered = {
        code: int(count)
        for code, count in covered_by_source.items()
        if int(count) > 0
    }
    if not covered:
        return 0, {}
    total_covered = sum(covered.values())
    if total_covered > tokens_n:
        raise ValueError("covered tokens exceed tokens_n")
    borrowed_bp = round_half_up_ratio(10000 * total_covered, tokens_n)
    if borrowed_bp > 10000:
        raise ValueError("borrowed_bp exceeds 10000")
    floors: dict[str, int] = {}
    remainders: dict[str, int] = {}
    for code, count in covered.items():
        numerator = 10000 * count
        floors[code] = numerator // tokens_n
        remainders[code] = numerator % tokens_n
    shares = dict(floors)
    leftover = borrowed_bp - sum(floors.values())
    if leftover < 0:  # pragma: no cover - impossible for valid disjoint input
        raise ValueError("invalid coverage input: floors exceed borrowed_bp")
    if leftover:
        order = sorted(covered, key=lambda code: (-remainders[code], code))
        for index in range(leftover):
            shares[order[index % len(order)]] += 1
    return borrowed_bp, shares


def candidate_priority(candidate: Candidate) -> tuple:
    """Deterministic overlap priority key (lower sorts first).

    Priority from the plan: exact match first, then higher similarity, then
    longer work fragment, then lower source code. Remaining tie-breakers
    (source version, source start, work start) only make the result stable.
    """
    kind_rank = 0 if candidate.kind == Match.Kind.EXACT else 1
    similarity = float(candidate.similarity) if candidate.similarity is not None else 0.0
    return (
        kind_rank,
        -similarity,
        -candidate.length,
        candidate.source_code,
        candidate.source_version_id,
        candidate.source_start,
        candidate.work_start,
        candidate.work_end,
    )


def resolve_overlaps(
    candidates: Iterable[Candidate], tokens_n: int
) -> list[Candidate]:
    """Give every work token at most one included owner.

    Candidates are processed in :func:`candidate_priority` order. A candidate
    whose whole work interval is still unowned is ``included=True`` and claims
    those tokens; a candidate touching any already-owned token becomes
    ``included=False`` (a secondary/absorbed link kept for viewing only). As a
    result, included work intervals are pairwise disjoint and the covered
    count equals the sum of their lengths.

    The returned list keeps the priority order; the caller may sort it for
    storage. Input spans must lie inside ``[0, tokens_n)``.
    """
    if tokens_n <= 0:
        raise ValueError("tokens_n must be positive")
    items = list(candidates)
    for candidate in items:
        if not (
            0 <= candidate.work_start < candidate.work_end <= tokens_n
        ):
            raise ValueError(
                f"candidate work span [{candidate.work_start}, {candidate.work_end}) "
                f"is outside [0, {tokens_n})"
            )
        if not (0 <= candidate.source_start < candidate.source_end):
            raise ValueError(
                f"candidate source span [{candidate.source_start}, {candidate.source_end}) "
                "is invalid"
            )
    ordered = sorted(items, key=candidate_priority)
    owned = [False] * tokens_n
    resolved: list[Candidate] = []
    for candidate in ordered:
        conflict = any(owned[i] for i in range(candidate.work_start, candidate.work_end))
        if conflict:
            resolved.append(replace(candidate, included=False))
        else:
            for i in range(candidate.work_start, candidate.work_end):
                owned[i] = True
            resolved.append(replace(candidate, included=True))
    return resolved


def score_coverage(
    included_candidates: Iterable[Candidate], tokens_n: int
) -> dict:
    """Compute coverage, borrowed/uniqueness basis points and source shares.

    ``included_candidates`` are normally the ``included=True`` members returned
    by :func:`resolve_overlaps` (they are disjoint). For robustness, if the
    given candidates overlap, each token is assigned to the highest-priority
    candidate (same rules as :func:`resolve_overlaps`) so that per-source
    coverage still adds up to the union length:

    * ``N = tokens_n``;
    * ``C = covered_c`` = length of the union of the included work intervals;
    * ``borrowed_bp = ROUND_HALF_UP(10000 * C / N)``;
    * ``uniqueness_bp = 10000 - borrowed_bp``;
    * ``source_covered[code] = C_i`` = tokens owned by that source;
    * ``source_shares[code]`` = source share in basis points, allocated by
      floor + largest remainder (ties by lower source code); the shares add up
      to ``borrowed_bp``.

    Returns a dict with keys ``tokens_n``, ``covered_c``, ``borrowed_bp``,
    ``uniqueness_bp``, ``source_covered``, ``source_shares``.
    """
    if tokens_n <= 0:
        raise ValueError("tokens_n must be positive")
    included = [c for c in included_candidates if c.included]
    if not included:
        return {
            "tokens_n": tokens_n,
            "covered_c": 0,
            "borrowed_bp": 0,
            "uniqueness_bp": 10000,
            "source_covered": {},
            "source_shares": {},
        }
    for candidate in included:
        if not (0 <= candidate.work_start < candidate.work_end <= tokens_n):
            raise ValueError(
                f"included candidate work span [{candidate.work_start}, "
                f"{candidate.work_end}) is outside [0, {tokens_n})"
            )
    covered_c = covered_union_length(
        (c.work_start, c.work_end) for c in included
    )
    # Per-token ownership among included candidates (candidates are disjoint in
    # the normal pipeline, so every included token maps to its own candidate).
    owner: list[str | None] = [None] * tokens_n
    for candidate in sorted(included, key=candidate_priority):
        for i in range(candidate.work_start, candidate.work_end):
            if owner[i] is None:
                owner[i] = candidate.source_code
    source_covered: dict[str, int] = {}
    for code in owner:
        if code is not None:
            source_covered[code] = source_covered.get(code, 0) + 1
    borrowed_from_union = round_half_up_ratio(10000 * covered_c, tokens_n)
    borrowed_bp, source_shares = allocate_source_shares(source_covered, tokens_n)
    # With one owner per token, sum(C_i) == C, so both computations agree.
    if borrowed_bp != borrowed_from_union:  # pragma: no cover - invariant
        borrowed_bp = borrowed_from_union
    return {
        "tokens_n": tokens_n,
        "covered_c": covered_c,
        "borrowed_bp": borrowed_bp,
        "uniqueness_bp": 10000 - borrowed_bp,
        "source_covered": source_covered,
        "source_shares": source_shares,
    }


# ---------------------------------------------------------------------------
# Shingle hashes and indexing
# ---------------------------------------------------------------------------
def shingle_hash(norm_tokens: Sequence[str]) -> str:
    """SHA-256 of the unambiguous serialization of a window's norm tokens.

    Tokens cannot contain ``\\x1f`` (Unit Separator), so joining with it is
    unambiguous: ``"a b" + "c"`` and ``"a" + "b c"`` serialize differently.
    """
    payload = SHINGLE_SEPARATOR.join(norm_tokens)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def shingle_hashes(norms: Sequence[str], size: int = SHINGLE_SIZE) -> list[str]:
    """Hashes of all sliding windows of ``size`` tokens (step 1)."""
    if size <= 0:
        raise ValueError("size must be positive")
    if len(norms) < size:
        return []
    return [
        shingle_hash(norms[start : start + size])
        for start in range(len(norms) - size + 1)
    ]


def index_source_version(source_version: SourceVersion) -> int:
    """Build the paragraph fragments and the 5-word shingle index of a source.

    Idempotent: existing source Fragments and Shingles of this version are
    deleted and recreated inside one transaction, so repeated calls (including
    ``seed_demo``, which clears fragments before calling) never duplicate rows.
    Only source tokens are indexed. The SourceVersion row itself is immutable
    and is never saved here.

    Returns the number of Shingles created (``len(tokens) - 4`` when the source
    has at least 5 tokens, otherwise 0).
    """
    text = source_version.text or ""
    tokens = tokenize(text)
    norms = [token.norm for token in tokens]

    fragment_rows: list[Fragment] = []
    for ordinal, (raw, start, end) in enumerate(split_paragraphs(text)):
        fragment_rows.append(
            Fragment(
                source_version=source_version,
                ordinal=ordinal,
                raw=raw,
                normalized=normalize_text(raw),
                start_offset=start,
                end_offset=end,
            )
        )

    shingle_rows: list[Shingle] = []
    if len(norms) >= SHINGLE_SIZE:
        for position, digest in enumerate(shingle_hashes(norms)):
            shingle_rows.append(
                Shingle(
                    source_version=source_version,
                    position=position,
                    hash=digest,
                )
            )

    with transaction.atomic():
        source_version.fragments.all().delete()
        Shingle.objects.filter(source_version=source_version).delete()
        if fragment_rows:
            Fragment.objects.bulk_create(fragment_rows)
        if shingle_rows:
            Shingle.objects.bulk_create(shingle_rows)

    logger.debug(
        "index_source_version: %s -> %d shingles, %d fragments",
        source_version,
        len(shingle_rows),
        len(fragment_rows),
    )
    return len(shingle_rows)


# ---------------------------------------------------------------------------
# Quotes
# ---------------------------------------------------------------------------
def token_span_text(
    text: str, tokens: Sequence[Token], start: int, end: int
) -> str:
    """Original text covered by token interval ``[start, end)``.

    Uses the character offsets of the first and last token in the ORIGINAL
    text: ``text[tokens[start].start : tokens[end - 1].end]``.
    """
    if start < 0 or end > len(tokens) or start >= end:
        return ""
    return text[tokens[start].start : tokens[end - 1].end]


# ---------------------------------------------------------------------------
# Character span -> token index helpers
# ---------------------------------------------------------------------------
def _tokens_by_start(tokens: Sequence[Token], start: int, end: int) -> list[int]:
    """Indices of tokens whose ``start`` lies in the char span ``[start, end)``.

    Assigning tokens by their start offset keeps ranges contiguous when a
    hyphen+line-break token spans two line-level fragments (e.g. a PDF block
    with a hyphenated word across lines): the token belongs to the fragment
    where it starts.
    """
    if not tokens or end <= start:
        return []
    lo, hi = 0, len(tokens)
    while lo < hi:
        mid = (lo + hi) // 2
        if tokens[mid].start < start:
            lo = mid + 1
        else:
            hi = mid
    result: list[int] = []
    i = lo
    while i < len(tokens) and tokens[i].start < end:
        result.append(i)
        i += 1
    return result


def _ranges_via_offsets(
    text: str, tokens: Sequence[Token], fragments: Sequence[Fragment]
) -> list[tuple[int, int, str]] | None:
    """Map fragments to token ranges using their stored character offsets.

    Returns ``None`` if the fragment offsets do not describe ``text`` (then the
    caller uses the text/raw fallback). Otherwise returns ordered, non-
    overlapping ``(start_token, end_token, raw)`` tuples.
    """
    ranges: list[tuple[int, int, str]] = []
    prev_end = 0
    for fragment in fragments:
        raw = fragment.raw or ""
        start = int(fragment.start_offset or 0)
        end = int(fragment.end_offset or 0)
        if not (0 <= start <= end <= len(text)):
            return None
        if text[start:end].strip() != raw.strip():
            return None
        if not raw.strip():
            continue
        indices = _tokens_by_start(tokens, start, end)
        if not indices:
            continue
        first, last = indices[0], indices[-1] + 1
        if first < prev_end:
            return None
        ranges.append((first, last, raw.strip()))
        prev_end = last
    return ranges


def _map_fragments_to_ranges(
    text: str, tokens: Sequence[Token], fragments: Sequence[Fragment] | None
) -> list[tuple[int, int, str]]:
    """Map fragment rows to global token ranges, with safe fallbacks.

    1. Prefer stored ``start_offset``/``end_offset`` (validated against the
       original text).
    2. If offsets are absent/stale (e.g. work text derived from fragments),
       locate each ``raw`` in the full text sequentially and map its tokens.
    Returns ``[]`` when nothing can be mapped (caller then splits the text).
    """
    fragments = list(fragments or [])
    if not fragments or not tokens:
        return []
    ranges = _ranges_via_offsets(text, tokens, fragments)
    if ranges is not None:
        return ranges
    fallback: list[tuple[int, int, str]] = []
    cursor = 0
    token_cursor = 0
    for fragment in fragments:
        raw = (fragment.raw or "").strip()
        if not raw:
            continue
        position = text.find(raw, cursor)
        if position == -1:
            position = text.find(raw)
        if position == -1:
            continue
        indices = [
            i
            for i in _tokens_by_start(tokens, position, position + len(raw))
            if i >= token_cursor
        ]
        if not indices:
            continue
        fallback.append((indices[0], indices[-1] + 1, raw))
        cursor = position + len(raw)
        token_cursor = indices[-1] + 1
    return fallback


def _paragraph_ranges_from_text(
    text: str, tokens: Sequence[Token]
) -> list[tuple[int, int, str]]:
    """Split ``text`` into paragraphs and map each to a global token range."""
    ranges: list[tuple[int, int, str]] = []
    for raw, start, end in split_paragraphs(text):
        indices = _tokens_by_start(tokens, start, end)
        if indices:
            ranges.append((indices[0], indices[-1] + 1, raw))
    return ranges


# ---------------------------------------------------------------------------
# Work-side paragraph / sentence ranges
# ---------------------------------------------------------------------------
_SENTENCE_FINAL_PUNCT_RE = re.compile(r"[.!?…][»\"'\)\]]*$")


def _looks_wrapped(previous_raw: str, next_raw: str) -> bool:
    """Heuristic for "the next PDF fragment continues the previous line"."""
    previous = previous_raw.rstrip()
    following = next_raw.lstrip()
    if not previous or not following:
        return False
    if _SENTENCE_FINAL_PUNCT_RE.search(previous):
        return False
    if previous.endswith(("-", "‐", "‑")):
        return True
    return following[0].islower()


def _merge_wrapped_ranges(
    ranges: Sequence[tuple[int, int, str]]
) -> list[tuple[int, int, str]]:
    """Merge adjacent PDF fragments that are soft line wraps of one paragraph."""
    merged: list[tuple[int, int, str]] = []
    for start, end, raw in ranges:
        if merged:
            prev_start, prev_end, prev_raw = merged[-1]
            if prev_end == start and _looks_wrapped(prev_raw, raw):
                merged[-1] = (prev_start, end, (prev_raw + " " + raw).strip())
                continue
        merged.append((start, end, raw))
    return merged


def _is_pdf_work(work: Work) -> bool:
    file_format = (work.file_format or "").strip().lower()
    if file_format:
        return file_format == "pdf"
    return (work.file_name or "").strip().lower().endswith(".pdf")


def _sentence_windows(
    text: str, tokens: Sequence[Token]
) -> set[tuple[int, int]]:
    """Token windows of 1-3 neighbouring sentences (for PDF paraphrase search)."""
    spans: list[tuple[int, int]] = []
    for _raw, start, end in split_sentences(text):
        indices = _tokens_by_start(tokens, start, end)
        if indices:
            spans.append((indices[0], indices[-1] + 1))
    windows: set[tuple[int, int]] = set()
    count = len(spans)
    for i in range(count):
        for j in range(i, min(i + 3, count)):
            start = spans[i][0]
            end = spans[j][1]
            if end - start >= MIN_PARAPHRASE_TOKENS:
                windows.add((start, end))
    return windows


def _work_paraphrase_windows(
    work: Work, text: str, tokens: Sequence[Token]
) -> set[tuple[int, int]]:
    """Collect the work token intervals scanned by the paraphrase channel.

    * Paragraph intervals from work Fragments (validated offsets, with a
      text/raw fallback); if no fragments map, ``text`` is split into
      paragraphs. For PDF fragments that look like soft line wraps, adjacent
      fragments are merged into one paragraph first.
    * For PDF only: additionally windows of 1-3 neighbouring sentences, so a
      paraphrased fragment inside a larger paragraph is still found even when
      PDF paragraph rows are unreliable.
    """
    is_pdf = _is_pdf_work(work)
    fragments = list(work.fragments.order_by("ordinal", "id"))
    ranges = _map_fragments_to_ranges(text, tokens, fragments)
    if not ranges:
        ranges = _paragraph_ranges_from_text(text, tokens)
    if is_pdf and ranges:
        ranges = _merge_wrapped_ranges(ranges)

    windows: set[tuple[int, int]] = set()
    for start, end, _raw in ranges:
        if end - start >= MIN_PARAPHRASE_TOKENS:
            windows.add((start, end))
    if is_pdf:
        windows |= _sentence_windows(text, tokens)
    return windows


# ---------------------------------------------------------------------------
# Source loading & indexing
# ---------------------------------------------------------------------------
def _load_source_infos(
    source_versions: Sequence[tuple[Source, SourceVersion]],
) -> list[dict]:
    """Tokenize each source version and make sure its index is built.

    If the shingle count does not match ``max(0, len(tokens) - 4)`` or the
    source has tokens but no paragraph Fragments (e.g. a version created
    directly in admin/tests), :func:`index_source_version` rebuilds them
    idempotently. SourceVersion rows are never saved.
    """
    infos: list[dict] = []
    for source, version in source_versions:
        text = version.text or ""
        tokens = tokenize(text)
        expected_shingles = max(0, len(tokens) - SHINGLE_SIZE + 1)
        shingle_count = Shingle.objects.filter(source_version=version).count()
        has_fragments = version.fragments.exists()
        if shingle_count != expected_shingles or (tokens and not has_fragments):
            index_source_version(version)
        infos.append(
            {
                "source": source,
                "version": version,
                "code": source.code,
                "text": text,
                "tokens": tokens,
            }
        )
    return infos


# ---------------------------------------------------------------------------
# Exact channel
# ---------------------------------------------------------------------------
def _find_exact_candidates(
    work_tokens: Sequence[Token], source_infos: Sequence[dict]
) -> list[Candidate]:
    """Find direct verbatim matches of >=5 tokens via the shingle index.

    Work windows are hashed; matching Shingle hashes are queried in batches,
    the actual words are verified (hash collision safety), and adjacent
    verified windows with the same source shift (``source_pos - work_pos``) are
    merged into one segment. Every merged segment is at least 5 tokens long.
    """
    work_n = len(work_tokens)
    if work_n < SHINGLE_SIZE:
        return []
    work_norms = [token.norm for token in work_tokens]
    work_windows: list[tuple[int, str]] = [
        (position, shingle_hash(work_norms[position : position + SHINGLE_SIZE]))
        for position in range(work_n - SHINGLE_SIZE + 1)
    ]
    unique_hashes = sorted({digest for _position, digest in work_windows})
    source_version_ids = [info["version"].pk for info in source_infos]

    rows_by_hash: dict[str, list[tuple[int, int]]] = defaultdict(list)
    for offset in range(0, len(unique_hashes), HASH_BATCH_SIZE):
        batch = unique_hashes[offset : offset + HASH_BATCH_SIZE]
        rows = Shingle.objects.filter(
            source_version_id__in=source_version_ids, hash__in=batch
        ).values_list("hash", "source_version_id", "position")
        for digest, source_version_id, position in rows:
            rows_by_hash[digest].append((source_version_id, position))

    info_by_sv = {info["version"].pk: info for info in source_infos}
    # (source_version_id, shift) -> list of work window start positions
    verified: dict[tuple[int, int], list[int]] = defaultdict(list)
    for work_pos, digest in work_windows:
        candidates = rows_by_hash.get(digest)
        if not candidates:
            continue
        work_slice = work_norms[work_pos : work_pos + SHINGLE_SIZE]
        for source_version_id, source_pos in candidates:
            info = info_by_sv.get(source_version_id)
            if info is None:
                continue
            source_tokens = info["tokens"]
            if source_pos + SHINGLE_SIZE > len(source_tokens):
                continue
            source_slice = [
                token.norm
                for token in source_tokens[source_pos : source_pos + SHINGLE_SIZE]
            ]
            if source_slice != work_slice:
                continue  # hash collision or stale index row: verify the words
            verified[(source_version_id, source_pos - work_pos)].append(work_pos)

    candidates: list[Candidate] = []
    seen: set[tuple[int, int, int, int, int]] = set()
    for (source_version_id, shift), positions in verified.items():
        info = info_by_sv[source_version_id]
        source_length = len(info["tokens"])
        ordered_positions = sorted(set(positions))
        run_start = previous = ordered_positions[0]
        for position in ordered_positions[1:] + [None]:
            if position is not None and position == previous + 1:
                previous = position
                continue
            work_start = run_start
            work_end = previous + SHINGLE_SIZE
            source_start = work_start + shift
            source_end = work_end + shift
            if 0 <= source_start and source_end <= source_length:
                key = (
                    source_version_id,
                    work_start,
                    work_end,
                    source_start,
                    source_end,
                )
                if key not in seen:
                    seen.add(key)
                    candidates.append(
                        Candidate(
                            kind=Match.Kind.EXACT,
                            source_code=info["code"],
                            source_version_id=source_version_id,
                            work_start=work_start,
                            work_end=work_end,
                            source_start=source_start,
                            source_end=source_end,
                            similarity=None,
                        )
                    )
            if position is not None:
                run_start = previous = position
    return candidates


# ---------------------------------------------------------------------------
# Paraphrase channel
# ---------------------------------------------------------------------------
@dataclass
class _SourceParagraph:
    source_code: str
    source_version_id: int
    start: int
    end: int
    lemma_counts: Counter
    content_lemmas: frozenset[str]

    @property
    def length(self) -> int:
        return self.end - self.start


def _source_paragraphs(info: dict) -> list[_SourceParagraph]:
    """Build lemmatized source paragraph units for a source version."""
    text = info["text"]
    tokens = info["tokens"]
    version = info["version"]
    fragments = list(version.fragments.order_by("ordinal", "id"))
    ranges = _map_fragments_to_ranges(text, tokens, fragments)
    if not ranges:
        ranges = _paragraph_ranges_from_text(text, tokens)
    units: list[_SourceParagraph] = []
    for start, end, _raw in ranges:
        if end <= start:
            continue
        lemma_counts = Counter(lemmatize(token.norm) for token in tokens[start:end])
        content = frozenset(
            lemma for lemma in lemma_counts if _is_content_lemma(lemma)
        )
        units.append(
            _SourceParagraph(
                source_code=info["code"],
                source_version_id=info["version"].pk,
                start=start,
                end=end,
                lemma_counts=lemma_counts,
                content_lemmas=content,
            )
        )
    return units


def _find_paraphrase_candidates(
    work_tokens: Sequence[Token],
    windows: Iterable[tuple[int, int]],
    source_paragraphs: Sequence[_SourceParagraph],
) -> list[Candidate]:
    """Paraphrase candidates: lemmatized multiset comparison of work windows.

    For every work window (a paragraph, or a 1-3 sentence window for PDF) with
    at least 12 tokens and every source paragraph:

    * length ratio ``min(len_w, len_s) / max(len_w, len_s) >= 0.75``;
    * candidate filter: at least 5 distinct common *content* lemmas
      (non-stopword lemmas), found through an inverted lemma index;
    * Dice over ALL lemmas: ``2 * sum(min counts) / (len_w + len_s) >= 0.80``.

    A qualifying window becomes one ``paraphrase`` candidate spanning the whole
    work window and the whole source paragraph; ``similarity`` is the Dice
    value. Exact matches inside/outside are handled by :func:`run_check`.
    """
    if not source_paragraphs:
        return []
    sorted_windows = sorted(set(windows))
    if not sorted_windows:
        return []

    content_index: dict[str, set[int]] = defaultdict(set)
    for index, unit in enumerate(source_paragraphs):
        if unit.length < MIN_PARAPHRASE_TOKENS:
            continue
        for lemma in unit.content_lemmas:
            content_index[lemma].add(index)

    candidates: list[Candidate] = []
    seen: set[tuple[int, int, int, int, int]] = set()
    for work_start, work_end in sorted_windows:
        work_length = work_end - work_start
        if work_length < MIN_PARAPHRASE_TOKENS:
            continue
        work_counts = Counter(
            lemmatize(work_tokens[i].norm) for i in range(work_start, work_end)
        )
        work_content = [
            lemma for lemma in work_counts if _is_content_lemma(lemma)
        ]
        if not work_content:
            continue

        # Candidate source paragraphs by common content lemmas (inverted index).
        common_content_counts: Counter = Counter()
        for lemma in work_content:
            for index in content_index.get(lemma, ()):
                common_content_counts[index] += 1
        for index in sorted(common_content_counts):
            if common_content_counts[index] < MIN_COMMON_CONTENT_LEMMAS:
                continue
            unit = source_paragraphs[index]
            source_length = unit.length
            if source_length < MIN_PARAPHRASE_TOKENS:
                continue
            shorter = min(work_length, source_length)
            longer = max(work_length, source_length)
            # min/max >= 0.75  <=>  4*min >= 3*max (exact integer check).
            if 4 * shorter < 3 * longer:
                continue
            common_all = sum((work_counts & unit.lemma_counts).values())
            # Dice >= 0.80  <=>  5*common >= 2*(len_w + len_s) (exact check).
            if 5 * common_all < 2 * (work_length + source_length):
                continue
            dice = 2.0 * common_all / (work_length + source_length)
            key = (
                unit.source_version_id,
                work_start,
                work_end,
                unit.start,
                unit.end,
            )
            if key in seen:
                continue
            seen.add(key)
            candidates.append(
                Candidate(
                    kind=Match.Kind.PARAPHRASE,
                    source_code=unit.source_code,
                    source_version_id=unit.source_version_id,
                    work_start=work_start,
                    work_end=work_end,
                    source_start=unit.start,
                    source_end=unit.end,
                    similarity=dice,
                )
            )
    return candidates


# ---------------------------------------------------------------------------
# run_check
# ---------------------------------------------------------------------------
def _work_text_for_check(work: Work) -> str:
    """The original work text used for tokens, paragraph mapping and quotes.

    ``work.extracted_text`` is the primary source of truth (ingestion sets it).
    If it is empty but work Fragments exist (e.g. a manually created work), the
    fragment raws are joined with blank lines as a defensive fallback.
    """
    text = work.extracted_text or ""
    if text.strip():
        return text
    fragments = list(work.fragments.order_by("ordinal", "id"))
    if fragments:
        return "\n\n".join((fragment.raw or "") for fragment in fragments)
    return ""


def _fail_work(work: Work, code: str, message: str) -> None:
    """Persist a clear failed state for the work and return None."""
    logger.warning("run_check: work %s failed with %s: %s", work.pk, code, message)
    work.status = Work.Status.FAILED
    work.error_code = code
    work.error_message = message
    work.save(update_fields=["status", "error_code", "error_message"])
    return None


def _active_source_versions() -> list[tuple[Source, SourceVersion]]:
    """Latest version of every active source, ordered by source code."""
    result: list[tuple[Source, SourceVersion]] = []
    for source in Source.objects.filter(is_active=True).order_by("code"):
        version = source.versions.order_by("-version", "-id").first()
        if version is not None:
            result.append((source, version))
    return result


def run_check(work: Work) -> Check | None:
    """Run exact + paraphrase channels and persist the check for ``work``.

    See the module docstring for the return/failure contract. On success the
    returned Check has its Match rows in the database and ``work.status`` is
    ``checked``. Repeated calls update the same Check and replace the work's
    Match rows, never duplicating them.
    """
    started_at = timezone.now()

    # 1. Active sources: latest version of each active source, by code.
    source_versions = _active_source_versions()
    if not source_versions:
        return _fail_work(work, ERROR_NO_SOURCES, MESSAGE_NO_SOURCES)

    # 2. Work text and token stream (global token indices for the whole work).
    work_text = _work_text_for_check(work)
    work_tokens = tokenize(work_text)
    if not work_tokens:
        return _fail_work(work, ERROR_NO_TEXT, MESSAGE_NO_TEXT)
    work_n = len(work_tokens)
    if work_n < MIN_EXACT_TOKENS:
        return _fail_work(work, ERROR_TEXT_TOO_SHORT, MESSAGE_TEXT_TOO_SHORT)

    # 3. Source texts/tokens; ensure each source version is indexed.
    source_infos = _load_source_infos(source_versions)
    info_by_sv = {info["version"].pk: info for info in source_infos}
    source_snapshot = [
        {
            "code": source.code,
            "version": version.version,
            "sha256": version.sha256,
        }
        for source, version in source_versions
    ]

    # 4. Exact channel.
    exact_candidates = _find_exact_candidates(work_tokens, source_infos)

    # 5. Paraphrase channel.
    windows = _work_paraphrase_windows(work, work_text, work_tokens)
    source_paragraphs: list[_SourceParagraph] = []
    for info in source_infos:
        source_paragraphs.extend(_source_paragraphs(info))
    paraphrase_candidates = _find_paraphrase_candidates(
        work_tokens, windows, source_paragraphs
    )

    # 6. Verbatim intervals stay exact: a paraphrase window whose every token is
    #    already covered by exact candidates is dropped (exact remains).
    exact_covered = [False] * work_n
    for candidate in exact_candidates:
        for i in range(candidate.work_start, candidate.work_end):
            exact_covered[i] = True
    kept_paraphrases: list[Candidate] = []
    for candidate in paraphrase_candidates:
        if all(
            exact_covered[i]
            for i in range(candidate.work_start, candidate.work_end)
        ):
            continue
        kept_paraphrases.append(candidate)

    # 7. A qualifying paraphrase window absorbs exact matches fully inside it:
    #    the whole interval is reported once as paraphrase.
    kept_exact: list[Candidate] = []
    for candidate in exact_candidates:
        absorbed = any(
            paraphrase.work_start <= candidate.work_start
            and candidate.work_end <= paraphrase.work_end
            for paraphrase in kept_paraphrases
        )
        if not absorbed:
            kept_exact.append(candidate)

    # 8. Overlap resolution: one included owner per work token.
    resolved = resolve_overlaps(kept_exact + kept_paraphrases, work_n)
    included = [candidate for candidate in resolved if candidate.included]

    # 9. Scoring: C = union of included work intervals, N = all work tokens,
    #    borrowed/uniqueness basis points and per-source shares.
    scores = score_coverage(included, work_n)
    covered_c = scores["covered_c"]
    borrowed_bp = scores["borrowed_bp"]
    uniqueness_bp = scores["uniqueness_bp"]
    source_shares = scores["source_shares"]

    # 10. Deterministic storage order: by work_start, then source/kind.
    resolved_sorted = sorted(
        resolved,
        key=lambda c: (
            c.work_start,
            c.work_end,
            c.source_code,
            c.source_start,
            c.source_end,
            0 if c.kind == Match.Kind.EXACT else 1,
        ),
    )

    # Per-source share convention: the source's full share is stored on its
    # FIRST included match (lowest work_start); other included matches of the
    # same source and all secondary matches carry 0. Summing source_share_bp
    # over included matches of a source therefore yields the source share, and
    # the shares of all included matches add up to borrowed_bp.
    share_assigned_sources: set[str] = set()
    row_specs: list[dict] = []
    for candidate in resolved_sorted:
        source_share_bp = 0
        if candidate.included and candidate.source_code not in share_assigned_sources:
            share_assigned_sources.add(candidate.source_code)
            source_share_bp = int(source_shares.get(candidate.source_code, 0))
        info = info_by_sv[candidate.source_version_id]
        work_quote = token_span_text(
            work_text, work_tokens, candidate.work_start, candidate.work_end
        )
        source_quote = token_span_text(
            info["text"],
            info["tokens"],
            candidate.source_start,
            candidate.source_end,
        )
        row_specs.append(
            {
                "source_version_id": candidate.source_version_id,
                "work_start": candidate.work_start,
                "work_end": candidate.work_end,
                "source_start": candidate.source_start,
                "source_end": candidate.source_end,
                "kind": candidate.kind,
                "similarity": candidate.similarity,
                "included": candidate.included,
                "source_share_bp": source_share_bp,
                "work_quote": work_quote,
                "source_quote": source_quote,
            }
        )

    finished_at = timezone.now()

    # 11. Persist Check + Match rows + checked status atomically.
    with transaction.atomic():
        check, _created = Check.objects.update_or_create(
            work=work,
            defaults={
                "algorithm_version": ALGORITHM_VERSION,
                "source_snapshot": source_snapshot,
                "started_at": started_at,
                "finished_at": finished_at,
                "tokens_n": work_n,
                "covered_c": covered_c,
                "borrowed_bp": borrowed_bp,
                "uniqueness_bp": uniqueness_bp,
            },
        )
        Match.objects.filter(check=check).delete()
        if row_specs:
            Match.objects.bulk_create(
                [Match(check=check, **spec) for spec in row_specs]
            )
        work.status = Work.Status.CHECKED
        work.error_code = ""
        work.error_message = ""
        work.save(update_fields=["status", "error_code", "error_message"])

    logger.info(
        "run_check: work %s checked: N=%d C=%d borrowed=%d uniqueness=%d matches=%d",
        work.pk,
        work_n,
        covered_c,
        borrowed_bp,
        uniqueness_bp,
        len(row_specs),
    )
    return check
