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

# The 27 Hebrew letters, final forms included (U+05D0 to U+05EA). Points and marks are
# outside, so a pointed word is read as its letter runs, as the BM25 tokenizer reads it.
HEBREW_WORD_RE = re.compile("[\u05d0-\u05ea]+")
# What the prefix-list key accepts: one or two Hebrew letters per prefix, comma-separated,
# at most 40 prefixes (config.Settings and scripts/airgap/tunables.py hold the same shape).
PREFIX_LIST_PATTERN = "^[\u05d0-\u05ea]{1,2}(?:,[\u05d0-\u05ea]{1,2}){0,39}$"
# A stripped form keeps at least this many letters.
MIN_BASE_LETTERS = 2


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


def sparse_variant_text(query: str, prefixes: tuple[str, ...], max_terms: int) -> str:
    """The sparse leg's text: the question, then its added terms; the question unchanged
    when nothing is added (no Hebrew letter, or an empty list)."""
    added = prefix_variants(query, prefixes, max_terms)
    return query + " " + " ".join(added) if added else query
