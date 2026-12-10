"""Deterministic multi-path query splitting (issue #214).

Single home for comparative / diagnostic decomposition (one rule per concept).
No LLM, no network, no model to vendor. Splitting never alters filters,
identifiers, or the returned query_kind on the operator's original query —
sub-queries feed the embed + prefetch legs only.

Firing rules (in order, first match wins):

- ``trap`` (screen) → single path, always. Expansion must never alter the
  text the screen and refusal path reason about.
- Comparative text-split → two paths. Blocked only by exact anchors
  (doc numbers / message ids): those queries stay on the exact-code path.
  Member-only queries split — a member mention (IEASYSxx) is filter
  context, not the compared entity (CSA vs ECSA vs SQA), and every leg
  keeps the original filter. Markers carry explicit
  comparison intent: ``versus`` / ``vs`` / ``difference(s) between`` (+
  paired ``and``) / ``compare``-family with two entity-shaped sides /
  narrow ``X or Y`` / narrow ``X and Y`` (both sides single entity-shaped
  tokens plus a compare word — bare ``or``/``and`` in diagnostics must not
  shred the query). Slash pairs (``A/B``) deliberately do NOT split: the
  slash is ambiguous (``DSALIMIT/EDSALIMIT: which values`` means joint
  "both", not "versus") and measured negative on holdout. First marker
  only: three-entity queries still cap at two retrievals. Sub-queries are
  built by *removal* (original minus the marker minus the other entity),
  so shared context is verbatim, never reconstructed.
- Diagnostic dual-path → two paths: symptom leg (original query,
  identifier weights + filter) + cause leg (identifiers stripped, NL
  weights, product/version-only filter). Identifier queries only, gated
  on diagnostic-signal words, excluding pure factoids
  (``what does X mean``). If the stripped leg is too short, single path.

``split_query`` returns ``(paths, mode)`` with ``mode`` in
``{"single", "comparative", "diagnostic"}`` for the bounded trace attrs.
"""

from __future__ import annotations

import re
import unicodedata
from itertools import pairwise
from typing import TYPE_CHECKING

from mainframe_rag.regexes import DOCNO_RE, MEMBER_RE, MSG_RE
from mainframe_rag.retrieve.filters import MEMBER_QUERY_RE, parse_query
from mainframe_rag.retrieve.hebrew import (
    COMPARE_WORDS,
    DIFFERENCE_WORDS,
    FACING_WORDS,
    PREFIX_JOINERS,
    VERSUS_WORDS,
    attached_re,
    has_hebrew,
)
from mainframe_rag.retrieve.screen import screen_query

if TYPE_CHECKING:
    from mainframe_rag.config import Settings

# Comparison words stripped from sub-queries (edges only — content words
# like "documented" stay: they are retrieval signal, not comparison glue).
_COMPARE_WORDS = frozenset({"compare", "compares", "compared", "comparing", "comparison", "versus", "vs", "difference", "differences", "between"})

# Markers, most-specific first. Case-insensitive; ``\\b`` tolerates markdown
# wrapping (``**versus**``, ````vs` ```, ``> versus``) without normalization.
_VERSUS_RE = re.compile(r"\bversus\b|\bvs\.?\b", re.IGNORECASE)
_DIFF_BETWEEN_RE = re.compile(r"\bdifferences?\s+between\b", re.IGNORECASE)
_COMPARE_RE = re.compile(r"\bcompar(?:e|es|ed|ing|ison)\b", re.IGNORECASE)
_BETWEEN_AND_RE = re.compile(r"\bbetween\b(.+?)\band\b", re.IGNORECASE | re.DOTALL)

# An entity-shaped token is decided by _is_entity_token (majority
# uppercase/digits); slash forms (SMP/E, TCP/IP) are single entities
# handled by rewrite.py — split.py never slash-splits (see docstring).
# "word number" entities (level 1, TYPE 2): adjacent pair, number bare.
_WORD_NUM_RE = re.compile(r"^([A-Za-z]+)\s+(\d+)$")

# Diagnostic signal stems (whole-word): failure/recovery vocabulary that
# marks an identifier query as diagnostic rather than factoid.
_DIAGNOSTIC_SIGNAL_RE = re.compile(
    r"\b(abend|capacity|cascad\w*|caus\w*|contention|diagnos\w*|drift\w*|dump\w*|"
    r"error\w*|exhaust\w*|fail\w*|loop\w*|outage\w*|overflow\w*|pend\w*|"
    r"recover\w*|shortage\w*|spill\w*|stuck)\b",
    re.IGNORECASE,
)
# Pure factoids stay single-path even with an accidental signal word.
_FACTOID_RE = re.compile(
    r"^\s*what\s+(does\b.*\bmeans?\b|is\b[^?]*|are\b[^?]*)\s*\??\s*$",
    re.IGNORECASE | re.DOTALL,
)

# Leg floors: a sub-query shorter than this is noise, not a path.
# Single letters (``A``/``B`` test shapes) never qualify; short entity
# codes (``MXT``) do — entity detection already rejected junk.
_MIN_PATH_CHARS = 3
_MIN_STRIPPED_CHARS = 20
_MIN_STRIPPED_WORDS = 3


def _strip_token(token: str) -> str:
    return token.strip("\"'`*~_#>()[]{}|\\.,:;?!")


def _is_entity_token(token: str) -> bool:
    """Entity-shaped: len>=2 with >= half uppercase/digits (JES2, MXT)."""
    core = _strip_token(token)
    if len(core) < 2:
        return False
    upper = sum(1 for c in core if c.isupper() or c.isdigit())
    return upper / len(core) >= 0.5


def _clean_edge(words: list[str], *, from_left: bool) -> list[str]:
    """Drop leading/trailing comparison glue words (compare/versus/...) and
    pure-formatting tokens (``>``, ``**``) — neither carries retrieval
    signal (BM25 needs [A-Za-z0-9]{2,}). Content words always stay."""
    out = list(words)
    while out:
        tok = out[0 if from_left else -1]
        core = _strip_token(tok)
        if not core or core.lower() in _COMPARE_WORDS:
            out.pop(0 if from_left else -1)
        else:
            break
    return out


_ARTICLES = frozenset({"the", "a", "an"})

# Question words are shared interrogative context, never an entity: a side
# whose only adjacent token is one of these (``versus what?``) has no real
# entity to separate, so the query stays single-path.
_QUESTION_WORDS = frozenset(
    {
        "what", "which", "when", "how", "why", "where", "who", "whom",
        "whose", "is", "are", "was", "were", "does", "do", "did", "each",
        "it", "this", "that", "these", "those",
    }
)


def _entity_span(words: list[str], *, side: str) -> tuple[int, int] | None:
    """Span (start, end) of the entity adjacent to the marker, or None when
    the side has no separable entity (pure punctuation, question words,
    lone comparison glue — the query stays single-path).

    ``word number`` pairs first (level 1); a lone entity-shaped token
    (JES2, MXT) stays single so shared context (RACF in ``RACF PERMIT``)
    is never stripped from the other leg; otherwise the adjacent word
    plus one neighbor (``service classes``, ``WLM goal-mode``) — removal
    then separates instead of duplicating. Articles at the marker edge
    (``versus the SET``) are glue and stay shared.
    """
    if not words:
        return None

    def _span_is_glue(span: tuple[int, int]) -> bool:
        return all(
            not _strip_token(w) or _strip_token(w).lower() in _COMPARE_WORDS
            for w in words[span[0]: span[1]]
        )

    def _finish(span: tuple[int, int]) -> tuple[int, int] | None:
        if _span_is_glue(span):
            return None
        if span[1] - span[0] == 1:
            core = _strip_token(words[span[0]]).lower()
            if core in _QUESTION_WORDS or core in _ARTICLES:
                return None
        return span

    if side == "left":
        idx = len(words) - 1
        if not _strip_token(words[idx]):
            return None
        if _strip_token(words[idx]).lower() in _ARTICLES and idx > 0:
            idx -= 1
        if idx >= 1 and _WORD_NUM_RE.match(
            _strip_token(words[idx - 1]) + " " + _strip_token(words[idx])
        ):
            return _finish((idx - 1, idx + 1))
        if _is_entity_token(words[idx]):
            return _finish((idx, idx + 1))
        if idx >= 1:
            return _finish((idx - 1, idx + 1))
        return _finish((idx, idx + 1))
    idx = 0
    if not _strip_token(words[idx]):
        return None
    if _strip_token(words[idx]).lower() in _ARTICLES and len(words) > 1:
        idx += 1
    if idx + 1 < len(words) and _WORD_NUM_RE.match(
        _strip_token(words[idx]) + " " + _strip_token(words[idx + 1])
    ):
        return _finish((idx, idx + 2))
    if _is_entity_token(words[idx]):
        return _finish((idx, idx + 1))
    if idx + 1 < len(words):
        return _finish((idx, idx + 2))
    return _finish((idx, idx + 1))


def _build_removal_subs(
    query: str, marker: tuple[int, int], left_ent: tuple[int, int] | None, right_ent: tuple[int, int] | None
) -> list[str] | None:
    """Removal-view construction: each sub keeps the full original minus
    the marker span minus the other entity span. Shared context verbatim."""
    left_part = query[: marker[0]]
    right_part = query[marker[1]:]
    left_words = left_part.split()
    right_words = right_part.split()
    if left_ent is None or right_ent is None:
        return None
    # Map word-index spans back to char spans for exact removal.
    l_off = 0
    l_spans: list[tuple[int, int]] = []
    for w in left_words:
        i = left_part.find(w, l_off)
        l_spans.append((i, i + len(w)))
        l_off = i + len(w)
    r_base = marker[1]
    r_off = 0
    r_spans: list[tuple[int, int]] = []
    for w in right_words:
        i = right_part.find(w, r_off)
        r_spans.append((r_base + i, r_base + i + len(w)))
        r_off = i + len(w)
    le = (l_spans[left_ent[0]][0], l_spans[left_ent[1] - 1][1])
    re_ = (r_spans[right_ent[0]][0], r_spans[right_ent[1] - 1][1])

    def _drop(spans: list[tuple[int, int]]) -> str:
        cuts = sorted([marker, *spans])
        out: list[str] = []
        pos = 0
        for s, e in cuts:
            out.append(query[pos:s])
            pos = e
        out.append(query[pos:])
        text = _clean_edge(" ".join(" ".join(out).split()).split(), from_left=True)
        text = _clean_edge(text, from_left=False)
        return " ".join(text)

    sub1 = _drop([re_])
    sub2 = _drop([le])
    if (
        not sub1
        or not sub2
        or len(sub1) < _MIN_PATH_CHARS
        or len(sub2) < _MIN_PATH_CHARS
        or sub1.lower() == sub2.lower()
    ):
        return None
    return [sub1, sub2]


def _split_top_placed(query: str, marker: tuple[int, int]) -> list[str] | None:
    """Leading marker (``Versus JES3, JES2 spool handling ...``): the left
    side is empty, so entities come from the right — head before the first
    comma/colon versus the head entity stripped from the shared tail."""
    right = query[marker[1]:]
    for sep in (",", ":"):
        if sep not in right:
            continue
        head, _, tail = right.partition(sep)
        head_words = head.split()
        tail_words = tail.split()
        if not head_words or not tail_words:
            continue
        ent1 = _entity_span(head_words, side="right")
        ent2 = _entity_span(tail_words, side="right")
        if ent1 is None or ent2 is None:
            continue
        # Char spans within the right part (offset by marker end).
        base = marker[1]
        h_off = 0
        h_spans: list[tuple[int, int]] = []
        for w in head_words:
            i = right.find(w, h_off)
            h_spans.append((base + i, base + i + len(w)))
            h_off = i + len(w)
        t_base = base + right.find(tail)
        t_off = 0
        t_spans: list[tuple[int, int]] = []
        for w in tail_words:
            i = tail.find(w, t_off)
            t_spans.append((t_base + i, t_base + i + len(w)))
            t_off = i + len(w)
        e1 = (h_spans[ent1[0]][0], h_spans[ent1[1] - 1][1])
        e2 = (t_spans[ent2[0]][0], t_spans[ent2[1] - 1][1])
        shared = (query[: e1[0]] + query[e1[1]: e2[0]] + query[e2[1]:]).strip()
        shared = " ".join(_clean_edge(_clean_edge(shared.split(), from_left=True), from_left=False))
        ent1_text = query[e1[0]: e1[1]]
        ent2_text = query[e2[0]: e2[1]]
        sub1 = " ".join(_clean_edge(f"{ent1_text} {shared}".split(), from_left=True))
        sub2 = " ".join(_clean_edge(f"{ent2_text} {shared}".split(), from_left=True))
        sub1 = " ".join(_clean_edge(sub1.split(), from_left=False))
        sub2 = " ".join(_clean_edge(sub2.split(), from_left=False))
        if (
            len(sub1) >= _MIN_PATH_CHARS
            and len(sub2) >= _MIN_PATH_CHARS
            and sub1.lower() != sub2.lower()
        ):
            return [sub1, sub2]
        return None
    return None


def _mirrored_context_spans(
    left_words: list[str],
    right_words: list[str],
    left_ent: tuple[int, int] | None,
    right_ent: tuple[int, int] | None,
) -> tuple[tuple[int, int], tuple[int, int]] | None:
    """Disjoint, qualifier-complete spans when the two sides mirror each other.

    ``RACF dataset profiles vs ACF2 dataset profiles``, ``z/OS RACF dataset
    profiles vs z/OS ACF2 dataset profiles`` and ``SMF type 30 vs SMF type 70
    records`` pair an entity with its own qualifiers on both sides. The
    adjacent-pair heuristic cuts these unevenly and leaves the other entity in
    a leg (issue #1025). Take the largest window of ``n`` words ending at the
    marker and the ``n`` words after it that share a prefix and/or a suffix
    yet differ somewhere: each window is one side's whole phrase, so removal
    yields one phrase plus the verbatim shared context. When no window
    mirrors but the sides are asymmetric (a 2-word left span against a lone
    right entity, ``RACF group profiles`` vs ``ACF2 rule sets``), the left
    phrase starts at the entity before its span and the right phrase takes the
    same number of words. Returns None when the shape does not apply, leaving
    the adjacent-pair spans (and the pinned WLM shared-prefix behavior) alone.
    """
    if left_ent is None or right_ent is None:
        return None
    left = [_strip_token(w).lower() for w in left_words]
    right = [_strip_token(w).lower() for w in right_words]
    for n in range(min(len(left), len(right)), 1, -1):
        a, b = left[-n:], right[:n]
        p = 0
        while p < n and a[p] == b[p]:
            p += 1
        s = 0
        while s < n - p and a[n - 1 - s] == b[n - 1 - s]:
            s += 1
        if 0 < p + s < n:
            return (len(left) - n, len(left)), (0, n)
    if (
        right_ent[1] - right_ent[0] == 1
        and left_ent[1] - left_ent[0] >= 2
        and left_ent[1] == len(left_words)
        and left_ent[0] >= 1
        and _is_entity_token(left_words[left_ent[0] - 1])
    ):
        n = len(left_words) - left_ent[0] + 1
        if right_ent[0] + n <= len(right_words):
            return (left_ent[0] - 1, len(left_words)), (right_ent[0], right_ent[0] + n)
    return None


def _split_on_marker(query: str, marker: tuple[int, int]) -> list[str] | None:
    # Raw word lists throughout: entity spans index these exact lists, and
    # _build_removal_subs strips comparison glue from the final strings.
    # Pre-cleaning here would misalign the spans.
    left_words = query[: marker[0]].split()
    right_words = query[marker[1]:].split()
    if not left_words or not right_words:
        return None
    left_ent = _entity_span(left_words, side="left")
    right_ent = _entity_span(right_words, side="right")
    mirrored = _mirrored_context_spans(left_words, right_words, left_ent, right_ent)
    if mirrored is not None:
        left_ent, right_ent = mirrored
    return _build_removal_subs(query, marker, left_ent, right_ent)


def _comparative_paths(query: str) -> list[str] | None:
    """Two retrieval paths for comparative markers, else None."""
    m = _VERSUS_RE.search(query)
    if m:
        if not query[: m.start()].split():
            # Top-placed marker ("Versus JES3, JES2 ..."): entities come
            # from the right side; no left entity exists to remove.
            return _split_top_placed(query, (m.start(), m.end()))
        return _split_on_marker(query, (m.start(), m.end()))
    m = _DIFF_BETWEEN_RE.search(query)
    if m:
        # Pair with the "and" after "difference(s) between ... and ...".
        tail = query[m.end():]
        am = re.search(r"\band\b", tail, re.IGNORECASE)
        if am:
            base = m.end()
            return _split_on_marker(query, (base + am.start(), base + am.end()))
        return None
    m = _BETWEEN_AND_RE.search(query)
    if m and _COMPARE_RE.search(query):
        # "trade-offs between A and B" with a compare word present.
        and_m = re.search(r"\band\b", m.group(1), re.IGNORECASE)
        if and_m:
            base = m.start(1)
            return _split_on_marker(query, (base + and_m.start(), base + and_m.end()))
        return None
    # Narrow "X and Y": single entity-shaped tokens both sides + compare word.
    if _COMPARE_RE.search(query):
        for am in re.finditer(r"\band\b", query, re.IGNORECASE):
            left = query[: am.start()].split()
            right = query[am.end():].split()
            if not left or not right:
                continue
            if _is_entity_token(left[-1]) and _is_entity_token(right[0]):
                subs = _split_on_marker(query, (am.start(), am.end()))
                if subs:
                    return subs
    # Narrow "X or Y": both sides single entity-shaped tokens + compare word.
    if _COMPARE_RE.search(query):
        for om in re.finditer(r"\bor\b", query, re.IGNORECASE):
            left = query[: om.start()].split()
            right = query[om.end():].split()
            if not left or not right:
                continue
            if _is_entity_token(left[-1]) and _is_entity_token(right[0]):
                subs = _split_on_marker(query, (om.start(), om.end()))
                if subs:
                    return subs
    return None


# Hebrew comparison words (QUERY_HEBREW_MARKERS_ENABLED; docs/retrieval.md section 3b), each
# read with the attached prefixes of the site's list (retrieve/hebrew.py, which also gives them to
# the complexity class). Kept apart from the English words, so with the key off nothing here is
# read. "מול" also means "against" (a check against DB2): it marks a comparison only between two
# entity-shaped words, as the narrow English and/or rules do.
_HE_BETWEEN = ("בין",)
_HE_OR = ("או",)
# The paired "and" of "בין X ל-Y": a word of its own, or ו / ל attached to the second side.
_HE_PAIR_WORDS = frozenset({"לבין", "ובין", "וגם", "ו"})
# The pair words that name "between" themselves, so they pair wherever they stand.
_HE_BETWEEN_PAIR_WORDS = frozenset({"לבין", "ובין"})
_HE_PAIR_LETTERS = ("ל", "ו")
_TOKEN_RE = re.compile(r"\S+")
_NEXT_TOKEN_RE = re.compile(r"\s*(\S+)")


def _pair_span(token: str, start: int, letters: tuple[str, ...]) -> tuple[int, int] | None:
    """The paired "and" in one word starting at `start`: a whole pair word (לבין, ו); or ל / ו,
    when listed, attached through a hyphen or maqaf (ל-ECSA) or glued to an entity-shaped word
    (לECSA). A letter glued to a Hebrew word (לגיבוי) is not read: ל and ו also begin ordinary
    words (לוג), so that form stays single-path."""
    if _strip_token(token) in _HE_PAIR_WORDS:
        return (start, start + len(token))
    if len(token) > 2 and token[0] in letters:
        if token[1] in PREFIX_JOINERS:
            return (start, start + 2)
        if token[1].isascii() and _is_entity_token(token[1:]):
            return (start, start + 1)
    return None


def _hebrew_pair_marker(query: str, start: int, prefixes: tuple[str, ...]) -> tuple[int, int] | None:
    """Span of the paired "and" of the "בין" phrase after `start`: right after the first side
    (its first word and the entity-shaped words that follow it: "גרסה 2.4"), or else the first
    later לבין / ובין. A later ל or ו belongs to a phrase of its own ("ה-CSA שהוקצה ל-JOB1"),
    so it is not read."""
    letters = tuple(p for p in _HE_PAIR_LETTERS if p in prefixes)
    tokens = [(m.start(), m.group()) for m in _TOKEN_RE.finditer(query, start)]
    i = 1
    while (
        i < len(tokens) and _is_entity_token(tokens[i][1])
        and _pair_span(tokens[i][1], tokens[i][0], letters) is None
    ):
        i += 1
    if i < len(tokens):
        span = _pair_span(tokens[i][1], tokens[i][0], letters)
        if span is not None:
            return span
    for s, token in tokens[i + 1:]:
        if _strip_token(token) in _HE_BETWEEN_PAIR_WORDS:
            return (s, s + len(token))
    return None


def _neighbours(query: str, span: tuple[int, int]) -> tuple[str | None, str | None]:
    """The words right before and right after `span` (None at either end), read outward from
    it, so each marker costs its neighbours' length, not the question's."""
    end = span[0]
    while end > 0 and query[end - 1].isspace():
        end -= 1
    begin = end
    while begin > 0 and not query[begin - 1].isspace():
        begin -= 1
    m = _NEXT_TOKEN_RE.match(query, span[1])
    return (query[begin:end] or None), (m.group(1) if m else None)


def _hebrew_narrow(query: str, marker_re: re.Pattern[str]) -> list[str] | None:
    """Split at the first marker word that stands between two entity-shaped words."""
    for m in marker_re.finditer(query):
        left, right = _neighbours(query, (m.start(), m.end()))
        if left and right and _is_entity_token(left) and _is_entity_token(right):
            subs = _split_on_marker(query, _with_marks(query, (m.start(), m.end())))
            if subs:
                return subs
    return None


def _hebrew_narrow_and(query: str, prefixes: tuple[str, ...]) -> list[str] | None:
    """Narrow "X ו-Y" / "X וY" / "X ו Y" / "X וגם Y": entity-shaped words on both sides."""
    letters = tuple(p for p in _HE_PAIR_LETTERS if p in prefixes)
    tokens = [(m.start(), m.group()) for m in _TOKEN_RE.finditer(query)]
    for (_, previous), (s, token) in pairwise(tokens):
        span = _pair_span(token, s, letters)
        if span is None:
            continue
        m = _NEXT_TOKEN_RE.match(query, span[1])
        if m and _is_entity_token(previous) and _is_entity_token(m.group(1)):
            subs = _split_on_marker(query, span)
            if subs:
                return subs
    return None


def _with_marks(query: str, span: tuple[int, int]) -> tuple[int, int]:
    """`span` widened over the invisible marks (category Cf: right-to-left and left-to-right
    marks) that touch it, so a mark beside a marker never becomes a word of a leg."""
    start, end = span
    while start > 0 and unicodedata.category(query[start - 1]) == "Cf":
        start -= 1
    while end < len(query) and unicodedata.category(query[end]) == "Cf":
        end += 1
    return start, end


def _hebrew_clean_legs(subs: list[str] | None, prefixes: tuple[str, ...]) -> list[str] | None:
    """Comparison glue at a leg's edges dropped, as _clean_edge does for the English words."""
    if not subs:
        return None
    glue = attached_re(VERSUS_WORDS + COMPARE_WORDS + _HE_BETWEEN, prefixes)
    out: list[str] = []
    for sub in subs:
        words = sub.split()
        while words and glue.fullmatch(_strip_token(words[0])):
            words.pop(0)
        while words and glue.fullmatch(_strip_token(words[-1])):
            words.pop()
        out.append(" ".join(words))
    if any(len(s) < _MIN_PATH_CHARS for s in out) or out[0].lower() == out[1].lower():
        return None
    return out


def _hebrew_comparative_paths(query: str, prefixes: tuple[str, ...]) -> list[str] | None:
    """The English rule order in Hebrew words: versus, difference between, between with a compare
    word, then the narrow and / or forms with a compare word. None when no form applies."""
    return _hebrew_clean_legs(_hebrew_marker_split(query, prefixes), prefixes)


def _hebrew_marker_split(query: str, prefixes: tuple[str, ...]) -> list[str] | None:
    m = attached_re(VERSUS_WORDS, prefixes).search(query)
    if m:
        span = _with_marks(query, (m.start(), m.end()))
        if not query[: span[0]].split():
            return _split_top_placed(query, span)
        return _split_on_marker(query, span)
    subs = _hebrew_narrow(query, attached_re(FACING_WORDS, prefixes))
    if subs:
        return subs
    m = attached_re(DIFFERENCE_WORDS, prefixes).search(query)
    if m:
        marker = _hebrew_pair_marker(query, m.end(), prefixes)
        return _split_on_marker(query, marker) if marker else None
    has_compare = attached_re(COMPARE_WORDS, prefixes).search(query) is not None
    m = attached_re(_HE_BETWEEN, prefixes).search(query)
    if m and has_compare:
        marker = _hebrew_pair_marker(query, m.end(), prefixes)
        return _split_on_marker(query, marker) if marker else None
    if has_compare:
        return _hebrew_narrow_and(query, prefixes) or _hebrew_narrow(
            query, attached_re(_HE_OR, prefixes)
        )
    return None


def _identifier_spans(query: str) -> list[tuple[int, int]]:
    spans: list[tuple[int, int]] = []
    for rx in (DOCNO_RE, MSG_RE, MEMBER_RE):
        for m in rx.finditer(query):
            spans.append((m.start(), m.end()))
    # Also catch lowercase-typed codes: parse_query unions the uppercased
    # copy, so match those spans too (word-char class is case-stable).
    # Members likewise via the query-side pattern: a lowercase-typed
    # member (issue #133) strips at the same span its folded form
    # filters on.
    for rx in (DOCNO_RE, MSG_RE):
        for m in rx.finditer(query.upper()):
            spans.append((m.start(), m.end()))
    for m in MEMBER_QUERY_RE.finditer(query):
        spans.append((m.start(), m.end()))
    return sorted(spans)


def strip_identifiers(query: str) -> str:
    """Original query minus identifier token spans, whitespace-collapsed."""
    spans = _identifier_spans(query)
    if not spans:
        return " ".join(query.split())
    out: list[str] = []
    pos = 0
    for s, e in spans:
        out.append(query[pos:s])
        pos = max(pos, e)
    out.append(query[pos:])
    return " ".join(" ".join(out).split())


def split_query(
    query: str,
    *,
    comparative_enabled: bool,
    diagnostic_enabled: bool,
    hebrew_prefixes: tuple[str, ...] = (),
    settings: Settings | None = None,
) -> tuple[list[str], str]:
    """Decompose into 1–2 retrieval paths. Gated entirely by flags +
    query shape; trap and bypass rules live here so both twins inherit
    them from one call (one rule per concept). `hebrew_prefixes` (empty
    unless QUERY_HEBREW_MARKERS_ENABLED) lets a question with no English
    marker split on the Hebrew comparison words. `settings` decide whether the
    screen reads the Hebrew trap shapes."""
    if not query or not query.strip():
        return ([query], "single")
    if screen_query(query, settings=settings) == "trap":
        return ([query], "single")
    identifiers = parse_query(query)
    # Exact anchors (doc numbers, message ids) keep the single exact-code
    # path: the cross-encoder/rerank lesson (#117) applies — splitting an
    # exact-code comparison shreds the anchor. Member mentions alone do
    # not block: they are filter context shared verbatim by both legs
    # (filters always come from the original query), not the anchor.
    if comparative_enabled and not (identifiers.doc_ids or identifiers.message_ids):
        subs = _comparative_paths(query)
        if not subs and hebrew_prefixes and has_hebrew(query):
            subs = _hebrew_comparative_paths(query, hebrew_prefixes)
        if subs:
            return (subs, "comparative")
    if (
        diagnostic_enabled
        and identifiers.has_identifiers
        and _DIAGNOSTIC_SIGNAL_RE.search(query)
        and not _FACTOID_RE.match(query)
    ):
        stripped = strip_identifiers(query)
        words = stripped.split()
        if len(stripped) >= _MIN_STRIPPED_CHARS and len(words) >= _MIN_STRIPPED_WORDS:
            return ([query, stripped], "diagnostic")
    return ([query], "single")
