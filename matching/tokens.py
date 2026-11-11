"""Text normalization, tokenization and lemmatization for the matching pipeline.

One pipeline is applied to both sides (work text and source text):

* :func:`normalize_text` builds the comparison form: NFC, lowercase, a
  hyphen + line break between letters is glued (``"уникаль-\\nности"`` ->
  ``"уникальности"``), normal internal hyphens (``веб-интерфейс``, ``из-за``)
  are kept, whitespace is collapsed. Original text is never modified.
* :func:`tokenize` returns tokens with raw and normalized forms and
  ``start``/``end`` character offsets in the ORIGINAL text, so the report can
  quote and highlight the untouched document. Token = letters/digits with an
  optional internal hyphen; punctuation and list markers are skipped.
* :func:`lemmatize` returns the pymorphy3 normal form of a normalized token
  (cached with ``lru_cache``); a small prefix stem is used if the lemmatizer
  is unavailable or fails.
"""
from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from functools import lru_cache

__all__ = [
    "Token",
    "normalize_text",
    "tokenize",
    "lemmatize",
    "split_paragraphs",
    "split_sentences",
    "tokens_in_char_span",
]


# ---------------------------------------------------------------------------
# Token
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class Token:
    """One word token.

    ``raw``   -- original substring ``text[start:end]`` (for quotes/display);
    ``norm``  -- comparison form (lowercase, hyphen-linebreak glued, kept
                 internal hyphens);
    ``start`` / ``end`` -- half-open character offsets in the original text;
    ``order`` -- zero-based position in the token stream.
    """

    raw: str
    norm: str
    start: int
    end: int
    order: int


# ---------------------------------------------------------------------------
# normalize_text
# ---------------------------------------------------------------------------
# A hyphen followed (possibly after spaces) by a line break and then a letter,
# with a letter before the hyphen: "уникаль-\nности" -> "уникальности".
# "веб-интерфейс" and "из-за" have no line break and are kept intact.
_HYPHEN_LINEBREAK_RE = re.compile(r"(?<=[^\W\d_])-[ \t]*\n\s*(?=[^\W\d_])")
_WS_RE = re.compile(r"\s+")
_ZERO_WIDTH_RE = re.compile(r"[\u200b\u200c\u200d\ufeff]")


def normalize_text(text: str) -> str:
    """Return the normalized comparison form of ``text``.

    NFC, lowercase, hyphen+line break between letters removed, soft hyphens and
    zero-width joiners dropped, whitespace collapsed and stripped. Normal
    internal hyphens (``веб-интерфейс``, ``из-за``) stay as they are.
    """
    if not text:
        return ""
    value = unicodedata.normalize("NFC", text)
    value = value.replace("\r\n", "\n").replace("\r", "\n")
    value = value.replace("\u00ad", "")
    value = _ZERO_WIDTH_RE.sub("", value)
    value = value.lower()
    value = _HYPHEN_LINEBREAK_RE.sub("", value)
    value = _WS_RE.sub(" ", value)
    return value.strip()


# ---------------------------------------------------------------------------
# tokenize
# ---------------------------------------------------------------------------
def _is_letter(ch: str) -> bool:
    """True for a Unicode letter (not a digit)."""
    return ch.isalpha()


def _is_word_char(ch: str) -> bool:
    """True for a letter or digit starting/continuing a token."""
    return ch.isalnum()


def _skip_linebreak_after_hyphen(text: str, hyphen_index: int) -> int | None:
    """If ``text[hyphen_index] == '-'`` starts a hyphen+line-break between
    letters, return the index of the first letter of the continuation.

    Matches the same situation as :func:`normalize_text`: a hyphen, optional
    spaces/tabs, a line break, optional whitespace and then a letter. Returns
    ``None`` when the hyphen is an ordinary punctuation hyphen or a normal
    internal hyphen.
    """
    n = len(text)
    j = hyphen_index + 1
    while j < n and text[j] in " \t":
        j += 1
    if j >= n or text[j] != "\n":
        return None
    j += 1
    while j < n and text[j].isspace():
        j += 1
    if j < n and _is_letter(text[j]):
        return j
    return None


def tokenize(text: str) -> list[Token]:
    """Tokenize ``text``, keeping character offsets into the ORIGINAL text.

    A token is a sequence of letters/digits. A hyphen is part of the token
    when it is either directly between letters/digits (``веб-интерфейс``,
    ``10-15``) or a line-break hyphen between letters (``уникаль-\\nности``,
    where the hyphen and line break are dropped from ``norm``). Everything
    else -- punctuation, list markers, standalone hyphens/dashes -- is skipped
    and never appears in any token's offsets.
    """
    if not text:
        return []
    tokens: list[Token] = []
    n = len(text)
    i = 0
    order = 0
    while i < n:
        ch = text[i]
        if not _is_word_char(ch):
            i += 1
            continue
        start = i
        i += 1
        while i < n:
            ch = text[i]
            if _is_word_char(ch):
                i += 1
                continue
            # Combining marks (e.g. a decomposed accent) stay inside the token
            # and are composed by NFC in normalize_text(raw).
            if unicodedata.combining(ch):
                i += 1
                continue
            if ch == "-":
                nxt = text[i + 1] if i + 1 < n else ""
                if nxt and _is_word_char(nxt):
                    # Normal internal hyphen: kept in raw and in norm.
                    i += 2
                    continue
                cont = _skip_linebreak_after_hyphen(text, i)
                if cont is not None:
                    # Hyphen+line-break between letters: consume the hyphen and
                    # the line break; the token continues at the next letter.
                    i = cont
                    continue
                break
            break
        raw = text[start:i]
        norm = normalize_text(raw)
        if norm:
            tokens.append(Token(raw=raw, norm=norm, start=start, end=i, order=order))
            order += 1
        # If norm ended up empty (defensive; should not happen since the token
        # started with alnum), just move on.
    return tokens


# ---------------------------------------------------------------------------
# Paragraph / sentence helpers (character spans in the original text)
# ---------------------------------------------------------------------------
def _line_spans(text: str) -> list[tuple[int, int]]:
    """Yield ``(content_start, content_end)`` per line, excluding CR/LF."""
    spans: list[tuple[int, int]] = []
    n = len(text)
    pos = 0
    while pos < n:
        idx = text.find("\n", pos)
        if idx == -1:
            content_end = n
            next_pos = n
        else:
            content_end = idx
            next_pos = idx + 1
            if content_end > pos and text[content_end - 1] == "\r":
                content_end -= 1
        spans.append((pos, content_end))
        pos = next_pos
    return spans


def _trimmed_span(text: str, start: int, end: int) -> tuple[int, int]:
    """Trim whitespace inside ``text[start:end]``, keeping original offsets."""
    while start < end and text[start].isspace():
        start += 1
    while end > start and text[end - 1].isspace():
        end -= 1
    return start, end


def split_paragraphs(text: str) -> list[tuple[str, int, int]]:
    """Split ``text`` into paragraphs as ``[(raw, start, end), ...]``.

    Offsets point into the ORIGINAL ``text`` and ``raw == text[start:end]``
    (stripped of surrounding whitespace).

    The rule is intentionally simple and stable for both source texts and
    extracted documents:

    * if the text contains a blank line *between* non-empty lines (e.g. the
      ``"\\n\\n"`` separator used by ingestion for extracted documents),
      paragraphs are blocks of consecutive non-empty lines (internal line
      breaks are kept in ``raw`` -- e.g. PDF blocks with soft line wraps);
      trailing blank lines alone do not switch to block mode;
    * otherwise every non-empty line is a paragraph.

    This matches the fallback paragraphing used by ``seed_demo`` for
    ``src_112.txt`` (one paragraph per line -> 4 paragraphs).
    """
    if not text or not text.strip():
        return []
    lines = _line_spans(text)
    nonempty_flags = [bool(text[cstart:cend].strip()) for cstart, cend in lines]
    if not any(nonempty_flags):
        return []
    last_nonempty = max(i for i, flag in enumerate(nonempty_flags) if flag)
    has_blank_separator = any(
        not nonempty_flags[i] for i in range(last_nonempty)
    )

    paragraphs: list[tuple[str, int, int]] = []
    if has_blank_separator:
        group: list[tuple[int, int]] = []
        for cstart, cend in lines:
            if not text[cstart:cend].strip():
                if group:
                    s, _ = _trimmed_span(text, group[0][0], group[0][1])
                    _, e = _trimmed_span(text, group[-1][0], group[-1][1])
                    paragraphs.append((text[s:e], s, e))
                    group = []
                continue
            group.append((cstart, cend))
        if group:
            s, _ = _trimmed_span(text, group[0][0], group[0][1])
            _, e = _trimmed_span(text, group[-1][0], group[-1][1])
            paragraphs.append((text[s:e], s, e))
    else:
        for cstart, cend in lines:
            if not text[cstart:cend].strip():
                continue
            s, e = _trimmed_span(text, cstart, cend)
            if s < e:
                paragraphs.append((text[s:e], s, e))
    return paragraphs


# Sentence terminator: . ! ? … optionally followed by closing quotes/brackets.
_SENTENCE_END_RE = re.compile(r"[.!?…]+(?:[»\"'\)\]]+)?(?=\s|$)")


def split_sentences(text: str) -> list[tuple[str, int, int]]:
    """Split ``text`` into sentences as ``[(raw, start, end), ...]``.

    Offsets point into the original ``text``. A sentence ends at a run of
    ``.``/``!``/``?``/``…`` (with optional closing quote/bracket) followed by
    whitespace or the end of the text. Used for PDF paraphrase windows of 1-3
    neighbouring sentences.
    """
    if not text or not text.strip():
        return []
    sentences: list[tuple[str, int, int]] = []
    cursor = 0
    n = len(text)
    for match in _SENTENCE_END_RE.finditer(text):
        seg_end = match.end()
        s, e = _trimmed_span(text, cursor, seg_end)
        if s < e:
            sentences.append((text[s:e], s, e))
        cursor = seg_end
    if cursor < n:
        s, e = _trimmed_span(text, cursor, n)
        if s < e:
            sentences.append((text[s:e], s, e))
    return sentences


# ---------------------------------------------------------------------------
# Character span -> token indices
# ---------------------------------------------------------------------------
def tokens_in_char_span(
    tokens: list[Token], start: int, end: int
) -> list[int]:
    """Return indices of tokens fully inside the character span ``[start, end)``.

    Token order is monotonic in offsets, so a binary search on token starts
    makes this cheap even on large documents.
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
    while i < len(tokens) and tokens[i].end <= end:
        if tokens[i].start >= start:
            result.append(i)
        i += 1
    return result


# ---------------------------------------------------------------------------
# lemmatize
# ---------------------------------------------------------------------------
_morph = None
_morph_failed = False

_FALLBACK_ENDINGS_RE = re.compile(
    r"(?:иями|ями|ами|ией|иях|иям|ием|иях|ах|ях|ов|ев|ий|ый|ой|ая|яя|ое|ее|ые|ие|"
    r"ому|ему|ым|им|ом|ем|ую|юю|ать|ять|ить|еть|уть|ут|ют|ат|ят|ит|ет|ла|ло|ли|"
    r"ть|а|я|о|е|ы|и|у|ю|ь)$"
)


def _fallback_stem(token: str) -> str:
    """Very small fallback stem used only when pymorphy3 is unavailable."""
    stem = _FALLBACK_ENDINGS_RE.sub("", token)
    if len(stem) >= 4:
        return stem
    return token


def _get_morph():
    """Lazily create the pymorphy3 MorphAnalyzer (or record unavailability)."""
    global _morph, _morph_failed
    if _morph is None and not _morph_failed:
        try:
            import pymorphy3

            _morph = pymorphy3.MorphAnalyzer()
        except Exception:  # pragma: no cover - only if dependency is missing
            _morph_failed = True
    return _morph


@lru_cache(maxsize=65536)
def lemmatize(token_norm: str) -> str:
    """Return the lemma of a normalized token.

    Uses pymorphy3 and caches results (``lru_cache``). If the analyzer is
    unavailable or raises, falls back to a simple prefix stem so the paraphrase
    channel never crashes on an odd token. Digits/hyphenated tokens are passed
    to pymorphy3 as-is; unknown tokens fall back to themselves/stem.
    """
    token = (token_norm or "").strip()
    if not token:
        return ""
    morph = _get_morph()
    if morph is not None:
        try:
            parsed = morph.parse(token)
            if parsed:
                normal_form = getattr(parsed[0], "normal_form", "") or ""
                if normal_form:
                    return normal_form
        except Exception:
            pass
    if len(token) <= 4:
        return token
    return _fallback_stem(token)
