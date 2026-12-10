"""Dotted data set names as a phrase on stored text (docs/retrieval.md#dotted-name-phrase).

The BM25 leg reads PROD.PAY.MASTER as three separate qualifiers, so chunks that hold the
same qualifiers in other names compete with the one that holds the name. With the switch
on, a question that names a data set (the ADR-0012 grammar of mainframe_rag/zos_names.py)
is also searched with a filter that keeps only chunks whose stored `text` holds one of
the names as a phrase. Those chunks come first, up to half of the result; the ordinary
search fills the rest. A chunk that holds the name mentions it; it is no proof that the
chunk uses it. Deterministic and model-free: no model call, no change to the query text.
"""

from __future__ import annotations

import math
import re
from collections.abc import Callable, Hashable, Sequence

from qdrant_client import models

from mainframe_rag.zos_names import MVS_DSN_MAX, MVS_NAME_RE

# The payload field the phrase is matched on, and the full-text index the ingest key builds
# on it (word tokenizer, lower case, phrase matching; ingest/qdrant_io.py).
PHRASE_FIELD = "text"
# Names taken from one question; a longer list is a listing, not a lookup.
MAX_PHRASE_NAMES = 4
# A name stands alone: no name character or dot-and-qualifier continues it on either side,
# so a sentence's full stop or a JCL comma ends it and a longer name is never cut. A hyphen
# before it is a boundary only after a Hebrew letter (a prefix written with a hyphen, as in
# a one-letter prefix and hyphen before a Latin name), the junction rule identifiers use.
_NAME_SCAN_RE = re.compile(
    r"(?:(?<![A-Z0-9#$@.-])|(?<=[\u05d0-\u05ea]-))("
    + MVS_NAME_RE.pattern
    + r")(?![A-Z0-9#$@(-]|\.[A-Z0-9#$@])"
)
_ASCII_UPPER = str.maketrans("abcdefghijklmnopqrstuvwxyz", "ABCDEFGHIJKLMNOPQRSTUVWXYZ")
# A lower-case dotted token is a host or package name, not a data set, when its first
# qualifier is www or its first or last qualifier is one of these top-level domains.
_HOST_LABELS = frozenset({"com", "org", "net", "edu", "gov", "mil", "int", "io"})
_WORD_HEAD_RE = re.compile(r"\S*$")


def _host_name(question: str, start: int, end: int) -> bool:
    """Whether the dotted token at question[start:end] is a host or package name: anything
    after `://` in the same word (a URL, in any case), or a token written all in lower case
    whose first qualifier is www or whose first or last qualifier is a common top-level
    domain (www.ibm.com, com.ibm.mq)."""
    head = _WORD_HEAD_RE.search(question, 0, start)
    if head is not None and "://" in head.group(0):
        return True
    token = question[start:end]
    if token != token.lower():
        return False
    labels = token.split(".")
    return labels[0] == "www" or labels[0] in _HOST_LABELS or labels[-1] in _HOST_LABELS


def dataset_names(question: str) -> list[str]:
    """The data set names a question holds, upper-cased, in question order, without
    repeats, at most MAX_PHRASE_NAMES. Only ASCII letters are folded, so no other character
    becomes a name letter. A name needs three qualifiers (as on the docs path, a bare A.B is
    too weak). A name written with a member, NAME(MEMBER), is left to the identifier lane:
    the member's own text rarely holds its library's name, so a phrase on the name would
    favour chunks that do not hold the member. A host or package name is not a data set
    (_host_name)."""
    names: list[str] = []
    for match in _NAME_SCAN_RE.finditer(question.translate(_ASCII_UPPER)):
        dsn, member = match.group(2), match.group(3)
        if len(dsn) > MVS_DSN_MAX or member is not None or dsn.count(".") < 2:
            continue
        if _host_name(question, match.start(2), match.end(2)):
            continue
        if dsn not in names:
            names.append(dsn)
            if len(names) == MAX_PHRASE_NAMES:
                break
    return names


def phrase_filter(names: list[str], prefixes: Sequence[str] = ()) -> models.Filter | None:
    """A chunk whose stored text holds at least one of the names as a phrase, or one of them
    with a listed prefix glued to its first qualifier; None when the question names none.
    The server's word tokenizer reads a letter that touches the name and the name's first
    qualifier as one token (a Hebrew prefix letter written straight before it), so the bare
    phrase misses that text; each listed prefix asks for that token too. At most
    MAX_PHRASE_NAMES x (1 + 40) conditions."""
    if not names:
        return None
    phrases = [variant for name in names for variant in (name, *(p + name for p in prefixes))]
    return models.Filter(should=[
        models.FieldCondition(key=PHRASE_FIELD, match=models.MatchPhrase(phrase=phrase))
        for phrase in dict.fromkeys(phrases)
    ])


def phrase_slots(limit: int) -> int:
    """How many of a result's `limit` places the phrase hits may take: half, rounded up,
    at least one. Half keeps the measured name lookups (the named chunk was within the
    phrase search's first four in every full-name question; docs/retrieval.md section 7c)
    and leaves the other half to the question's topic, which a name hit says nothing
    about."""
    return max(1, math.ceil(limit / 2))


def phrase_first[T](
    named: Sequence[T], ordinary: Sequence[T], limit: int, key: Callable[[T], Hashable]
) -> list[T]:
    """The phrase rule's order without the diversification caps: the phrase hits first, in
    their own order, at most phrase_slots(limit) of them, then the ordinary hits in their
    own order without the ones already taken, cut at `limit`. Search also applies the caps
    (retrieve/query.py _phrase_candidates, then diversify_hits)."""
    head = list(named[: phrase_slots(limit)])
    taken = {key(item) for item in head}
    return (head + [item for item in ordinary if key(item) not in taken])[:limit]
