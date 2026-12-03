"""Deterministic comparative/diagnostic query splitting; sub-queries feed embed + prefetch only.

Filters and query_kind always come from the original query. Comparative sub-queries
are built by removal (original minus marker minus the other entity); slash pairs
(``A/B``) do not split (ambiguous, measured negative).
"""

from __future__ import annotations

import re

from mainframe_rag.regexes import DOCNO_RE, MEMBER_RE, MSG_RE
from mainframe_rag.retrieve.filters import MEMBER_QUERY_RE, parse_query
from mainframe_rag.retrieve.screen import screen_query

# Stripped from sub-query edges only; content words stay as retrieval signal.
_COMPARE_WORDS = frozenset({"compare", "compares", "compared", "comparing", "comparison", "versus", "vs", "difference", "differences", "between"})

# Most-specific first; word boundaries tolerate markdown wrapping (``**versus**``).
_VERSUS_RE = re.compile(r"\bversus\b|\bvs\.?\b", re.IGNORECASE)
_DIFF_BETWEEN_RE = re.compile(r"\bdifferences?\s+between\b", re.IGNORECASE)
_COMPARE_RE = re.compile(r"\bcompar(?:e|es|ed|ing|ison)\b", re.IGNORECASE)
_BETWEEN_AND_RE = re.compile(r"\bbetween\b(.+?)\band\b", re.IGNORECASE | re.DOTALL)

# "word number" entities (level 1, TYPE 2).
_WORD_NUM_RE = re.compile(r"^([A-Za-z]+)\s+(\d+)$")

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

# Leg floors: a shorter sub-query is noise, not a path (``MXT`` qualifies).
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

# Never an entity: a side whose only adjacent token is one (``versus what?``) stays single-path.
_QUESTION_WORDS = frozenset(
    {
        "what", "which", "when", "how", "why", "where", "who", "whom",
        "whose", "is", "are", "was", "were", "does", "do", "did", "each",
        "it", "this", "that", "these", "those",
    }
)


def _entity_span(words: list[str], *, side: str) -> tuple[int, int] | None:
    """Word span of the entity adjacent to the marker; None when the side has none.

    A lone entity token stays single so shared context is never stripped from the other leg.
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
    left_part = query[: marker[0]]
    right_part = query[marker[1]:]
    left_words = left_part.split()
    right_words = right_part.split()
    if left_ent is None or right_ent is None:
        return None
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
    """Leading marker (``Versus JES3, JES2 ...``): head before the first comma/colon vs the tail."""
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
    """Whole-phrase spans when the sides mirror (``RACF dataset profiles vs ACF2 ...``).

    The adjacent-pair heuristic cuts these unevenly; None when the shape does not apply.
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
    # Raw word lists: entity spans index them, so pre-cleaning would misalign spans.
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
            return _split_top_placed(query, (m.start(), m.end()))
        return _split_on_marker(query, (m.start(), m.end()))
    m = _DIFF_BETWEEN_RE.search(query)
    if m:
        tail = query[m.end():]
        am = re.search(r"\band\b", tail, re.IGNORECASE)
        if am:
            base = m.end()
            return _split_on_marker(query, (base + am.start(), base + am.end()))
        return None
    m = _BETWEEN_AND_RE.search(query)
    if m and _COMPARE_RE.search(query):
        and_m = re.search(r"\band\b", m.group(1), re.IGNORECASE)
        if and_m:
            base = m.start(1)
            return _split_on_marker(query, (base + and_m.start(), base + and_m.end()))
        return None
    # Narrow "X and/or Y": bare and/or in diagnostics must not shred the query.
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


def _identifier_spans(query: str) -> list[tuple[int, int]]:
    spans: list[tuple[int, int]] = []
    for rx in (DOCNO_RE, MSG_RE, MEMBER_RE):
        for m in rx.finditer(query):
            spans.append((m.start(), m.end()))
    # Lowercase-typed codes too, matching parse_query's uppercased union.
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
) -> tuple[list[str], str]:
    """Decompose into 1–2 retrieval paths and a mode (single/comparative/diagnostic).

    Trap queries always stay single-path."""
    if not query or not query.strip():
        return ([query], "single")
    if screen_query(query) == "trap":
        return ([query], "single")
    identifiers = parse_query(query)
    # Doc/message anchors stay on the exact-code path; members are shared filter context.
    if comparative_enabled and not (identifiers.doc_ids or identifiers.message_ids):
        subs = _comparative_paths(query)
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
