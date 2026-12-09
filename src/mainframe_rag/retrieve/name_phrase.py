"""Dotted data set names as a phrase on stored text (docs/retrieval.md#dotted-name-phrase).

The BM25 leg reads PROD.PAY.MASTER as three separate qualifiers, so chunks that hold the
same qualifiers in other names compete with the one that holds the name. With the switch
on, a question that names a data set (the ADR-0012 grammar of mainframe_rag/zos_names.py)
is first searched with a filter that keeps only chunks whose stored `text` holds one of the
names as a phrase; when that filter leaves both legs empty, the ordinary search runs
unchanged. Deterministic and model-free: no model call, no change to the query text.
"""

from __future__ import annotations

import re

from qdrant_client import models

from mainframe_rag.zos_names import MVS_DSN_MAX, MVS_NAME_RE

# The payload field the phrase is matched on, and the full-text index the ingest key builds
# on it (word tokenizer, lower case, phrase matching; ingest/qdrant_io.py).
PHRASE_FIELD = "text"
# Names taken from one question; a longer list is a listing, not a lookup.
MAX_PHRASE_NAMES = 4
# A name stands alone: no name character or dot-and-qualifier continues it on either side,
# so a sentence's full stop or a JCL comma ends it and a longer name is never cut.
_NAME_SCAN_RE = re.compile(
    r"(?<![A-Z0-9#$@.-])(" + MVS_NAME_RE.pattern + r")(?![A-Z0-9#$@(-]|\.[A-Z0-9#$@])"
)
_ASCII_UPPER = str.maketrans("abcdefghijklmnopqrstuvwxyz", "ABCDEFGHIJKLMNOPQRSTUVWXYZ")


def dataset_names(question: str) -> list[str]:
    """The data set names a question holds, upper-cased, in question order, without
    repeats, at most MAX_PHRASE_NAMES. Only ASCII letters are folded, so no other character
    becomes a name letter. A name needs three qualifiers (as on the docs path, a bare A.B is
    too weak). A name written with a member, NAME(MEMBER), is left to the identifier lane:
    the member's own text rarely holds its library's name, so a phrase on the name would
    drop the member's chunks."""
    names: list[str] = []
    for match in _NAME_SCAN_RE.finditer(question.translate(_ASCII_UPPER)):
        dsn, member = match.group(2), match.group(3)
        if len(dsn) > MVS_DSN_MAX or member is not None or dsn.count(".") < 2:
            continue
        if dsn not in names:
            names.append(dsn)
            if len(names) == MAX_PHRASE_NAMES:
                break
    return names


def phrase_filter(names: list[str]) -> models.Filter | None:
    """A chunk whose stored text holds at least one of the names as a phrase; None when the
    question names none."""
    if not names:
        return None
    return models.Filter(should=[
        models.FieldCondition(key=PHRASE_FIELD, match=models.MatchPhrase(phrase=name))
        for name in names
    ])
