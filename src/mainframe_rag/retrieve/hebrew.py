"""Hebrew prefix variants for the sparse query (docs/retrieval.md#hebrew-prefix-variants).

Hebrew writes the article, most prepositions and the conjunction as a letter attached to the
next word, and the BM25 leg holds each attached form as its own term, so a question that
writes a word bare misses a section that writes it with a prefix, and the other way round.
With the switch on, the SPARSE query text gains, for each Hebrew word of the question, the
variants a fixed prefix list produces: the word with a leading listed prefix removed (when at
least two letters remain), then every listed prefix attached to the word and to each of
those stripped forms. Deterministic and model-free, like the acronym glossary: no model
call, no change to the dense leg, to filters or to the text the reranker scores. A question
without a Hebrew letter is returned unchanged.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from functools import lru_cache
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from mainframe_rag.config import Settings

# The 27 Hebrew letters, final forms included (U+05D0 to U+05EA). Points and marks are
# outside, so a pointed word is read as its letter runs, as the BM25 tokenizer reads it.
HEBREW_WORD_RE = re.compile("[\u05d0-\u05ea]+")
# What the prefix-list key accepts: one or two Hebrew letters per prefix, comma-separated,
# at most 40 prefixes (config.Settings and scripts/airgap/tunables.py hold the same shape).
PREFIX_LIST_PATTERN = "^[\u05d0-\u05ea]{1,2}(?:,[\u05d0-\u05ea]{1,2}){0,39}$"
# A stripped form keeps at least this many letters.
MIN_BASE_LETTERS = 2
# The shipped prefix list: the QUERY_HEBREW_PREFIXES default, and the fixed list of the trap
# screen (retrieve/screen.py), which a retrieval key must not narrow.
DEFAULT_PREFIXES: tuple[str, ...] = (
    "ה", "ב", "ל", "מ", "ש", "ו", "כ", "וה", "שה", "מה",
    "וב", "ול", "ומ", "וש", "וכ", "שב", "של", "שמ", "כש", "מש",
)
# A prefix may also reach its word through a hyphen or a maqaf (ב-IEASYS00, ה־PTF).
PREFIX_JOINERS = "-\u05be"


def parse_prefixes(text: str) -> tuple[str, ...]:
    """The key's comma-separated prefixes, in their written order, without repeats."""
    return tuple(dict.fromkeys(part for part in text.split(",") if part))


def prefix_variants(query: str, prefixes: tuple[str, ...], max_terms: int) -> list[str]:
    """The added terms, in a fixed order, at most `max_terms`: first every stripped form of
    every Hebrew word (question order), then the prefixed forms word by word. A term the
    question already holds is not added again. Terms past the ceiling are dropped, never an
    error; the question itself is always kept whole."""
    words = list(dict.fromkeys(HEBREW_WORD_RE.findall(query)))
    if not words or not prefixes or max_terms <= 0:
        return []
    seen = set(words)
    stripped: list[str] = []
    bases: list[list[str]] = []
    for word in words:
        own = [word]
        for prefix in prefixes:
            rest = word[len(prefix):]
            if word.startswith(prefix) and len(rest) >= MIN_BASE_LETTERS and rest not in own:
                own.append(rest)
                stripped.append(rest)
        bases.append(own)
    attached = [prefix + base for own in bases for base in own for prefix in prefixes]
    added: list[str] = []
    for term in (*stripped, *attached):
        if term in seen:
            continue
        if len(added) >= max_terms:
            break
        seen.add(term)
        added.append(term)
    return added


def attached_pattern(words: Iterable[str], prefixes: tuple[str, ...]) -> str:
    """Regex source for a whole word written bare or with one of `prefixes` attached, directly or
    through a hyphen or maqaf: the one definition of "a word with an attached prefix" for every
    question-side stage (the trap screen, the comparison split, the complexity class). `words`
    are regex fragments; a phrase's prefix attaches to its first word."""
    alternation = "|".join(words)
    listed = "|".join(sorted((re.escape(p) for p in prefixes), key=len, reverse=True))
    lead = f"(?:(?:{listed})[{PREFIX_JOINERS}]?)?" if listed else ""
    return rf"(?<!\w){lead}(?:{alternation})(?!\w)"


@lru_cache(maxsize=64)
def attached_re(words: tuple[str, ...], prefixes: tuple[str, ...]) -> re.Pattern[str]:
    """`attached_pattern` compiled once per (words, prefixes)."""
    return re.compile(attached_pattern(words, prefixes))


# Hebrew comparison words, one definition for the split (retrieve/split.py) and the complexity
# class (agent/answer.py); each is read with attached prefixes. Regex fragments.
VERSUS_WORDS = ("לעומת",)
DIFFERENCE_WORDS = (r"הבדל(?:ים)?\s+בין",)
COMPARE_WORDS = (
    "השווה", "השוואה", "השוואת", "השוואות", "תשווה", "להשוות", "משווה", "משווים", "השוו",
)
# "מול": a comparison only between two entity-shaped words (it also means "against").
FACING_WORDS = ("מול",)


def has_hebrew(text: str) -> bool:
    """True when the text holds a Hebrew letter."""
    return HEBREW_WORD_RE.search(text) is not None


def marker_prefixes(settings: Settings | None) -> tuple[str, ...]:
    """The prefixes the Hebrew comparison and complexity words are read with: the
    QUERY_HEBREW_PREFIXES list while QUERY_HEBREW_MARKERS_ENABLED is on, else none (no Hebrew
    word is read, and every request takes the English-only path)."""
    if settings is None or not settings.query_hebrew_markers_enabled:
        return ()
    return parse_prefixes(settings.query_hebrew_prefixes)


def sparse_variant_text(query: str, prefixes: tuple[str, ...], max_terms: int) -> str:
    """The sparse leg's text: the question, then its added terms; the question unchanged
    when nothing is added (no Hebrew letter, or an empty list)."""
    added = prefix_variants(query, prefixes, max_terms)
    return query + " " + " ".join(added) if added else query
