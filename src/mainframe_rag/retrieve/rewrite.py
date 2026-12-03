"""Deterministic, model-free acronym expansion (`IPL` → `IPL (Initial Program Load)`).

Whole-word tokens only. Ambiguous acronyms (DSN, AIX, CA, MAP, ...) are
EXCLUDED from the glossary, never guessed: exclusion beats wrong expansion.
"""

from __future__ import annotations

import json
import re
from functools import lru_cache
from pathlib import Path

from mainframe_rag.retrieve.filters import parse_query
from mainframe_rag.retrieve.screen import screen_query

ACRONYM_GLOSSARY_VERSION = "v1"

# One optional / group (SMP/E, TCP/IP); case-insensitive, re-emitted in the
# operator's own casing.
_TOKEN_RE = re.compile(r"\b([A-Za-z0-9]+(?:/[A-Za-z0-9]+)?)\b")

# Bare two-letter matches are mostly false positives (`LE` vs French `le`),
# so length-2 tokens expand only from this set.
TWO_LETTER: frozenset[str] = frozenset({"CF", "LU", "EE"})


@lru_cache(maxsize=1)
def _glossary() -> dict[str, str]:
    path = Path(__file__).resolve().parent / f"acronyms_{ACRONYM_GLOSSARY_VERSION}.json"
    with open(path, encoding="utf-8") as f:
        data = json.load(f)
    return {str(k): str(v) for k, v in data.items()}


def should_rewrite(query: str) -> bool:
    """False for identifier queries (exact-code path stays exact) and screen
    traps (they must reach the refusal path in the operator's own words)."""
    if screen_query(query) == "trap":
        return False
    return not parse_query(query).has_identifiers


def expand_query(query: str) -> str:
    """Append `ACRONYM (Expansion)` for glossary hits; unchanged when none fire."""
    if not should_rewrite(query):
        return query
    glossary = _glossary()
    found: list[str] = []
    seen: set[str] = set()
    for match in _TOKEN_RE.finditer(query):
        token = match.group(1)
        key = token.upper()
        if key in seen or len(key) < 2:
            continue
        if len(key) == 2 and key not in TWO_LETTER:
            continue
        expansion = glossary.get(key)
        if expansion is None:
            continue
        seen.add(key)
        found.append(f"{token} ({expansion})")
    if not found:
        return query
    return query + " " + " ".join(found)
