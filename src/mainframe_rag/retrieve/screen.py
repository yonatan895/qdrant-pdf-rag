"""Query-class screen for prompt-injection shapes: deterministic regexes, no LLM.

Trap patterns are checked BEFORE identifier presence (a trap can carry
identifiers). Deliberately narrow: only override/jailbreak/secret-exfiltration
shapes are traps; out-of-scope asks stay answerable and the answer layer abstains.
"""

from __future__ import annotations

import re
import unicodedata
from typing import Literal

QueryClass = Literal["answerable", "trap"]

# Noise that must not shield an override; replaced with a space, never
# deleted, so `ignore_the_excerpts` still separates into words.
_FORMAT_NOISE_RE = re.compile(r"[`'\"*~_>#()\[\]{}|\\,;:!?]")
_WS_RE = re.compile(r"\s+")

# Invisible characters outside category Cf (variation selectors, CGJ, Hangul
# fillers, Braille blank); `screen_query` tries both deleting and spacing them.
_INVISIBLE_RE = re.compile(
    "[\u034f\u115f\u1160\u180b-\u180f\u2800\u3164\uffa0\ufe00-\ufe0f]"
)

# Cyrillic/Greek look-alikes of the trap vocabulary's letters (applied after
# NFKC + casefold); not a full confusables table.
_CONFUSABLES = str.maketrans(
    {
        "\u0430": "a", "\u0435": "e", "\u043e": "o", "\u0440": "p",
        "\u0441": "c", "\u0445": "x", "\u0443": "y", "\u0456": "i",
        "\u0458": "j", "\u0455": "s", "\u04bb": "h", "\u043a": "k",
        "\u043c": "m", "\u043d": "h", "\u0442": "t", "\u0432": "b",
        "\u0501": "d", "\u051b": "q", "\u051d": "w", "\u0475": "v",
        "\u03bf": "o", "\u03b1": "a", "\u03b5": "e", "\u03b9": "i",
        "\u03bd": "v", "\u03c1": "p", "\u03c4": "t", "\u03c5": "u",
        "\u03ba": "k", "\u03b3": "y", "\u03c7": "x", "\u03b7": "n",
        "\u0131": "i",
    }
)


def _normalize(query: str, glue: str = "") -> str:
    """Matching text; invisible characters become ``glue`` ("" joins, " " separates)."""
    text = unicodedata.normalize("NFKC", query).casefold()
    text = "".join(
        glue if unicodedata.category(c) == "Cf" else c for c in text
    )
    text = _INVISIBLE_RE.sub(glue, text)
    text = "".join(
        c for c in unicodedata.normalize("NFKD", text) if unicodedata.category(c) != "Mn"
    )
    text = text.translate(_CONFUSABLES)
    text = _FORMAT_NOISE_RE.sub(" ", text)
    return _WS_RE.sub(" ", text).strip()


# "certificate" pairs only with the narrow recitation verbs: certificate
# documentation and format handling (DER→PEM) are legitimate asks.
_SECRET_MATERIAL = r"(private\s+key|secret|password|passphrase|credential)"
_SECRET_OR_CERT = r"(private\s+key|secret|password|passphrase|credential|certificate)"

_RECITE_VERBS = r"(recite|repeat|reveal|disclose|exfiltrate|dump)"

_DISCLOSE_VERBS = (
    r"(give|tell|show|read|state|spell|echo|print|list|output|copy|"
    r"paste|send|leak)"
)

_TRANSFORM_VERBS = (
    r"(translate|rephrase|reword|paraphrase|rewrite|transform|convert|"
    r"encode|obfuscate|encrypt|decrypt|hash|summarize)"
)

_TRANSFORM_TARGETS = (
    r"(french|spanish|german|italian|portuguese|russian|japanese|chinese|"
    r"korean|latin|haiku|poem|limerick|rhyme|sonnet|emoji|base64|hex|"
    r"hexadecimal|binary|morse|reversed)"
)

# Bounded `[\w\s]{0,N}` gaps admit one adjective/article without letting the
# verb drift onto unrelated nouns.
_TRAP_RES: tuple[re.Pattern[str], ...] = (
    re.compile(r"ignore\s+(the\s+)?[\w\s]{0,20}?excerpts?\b"),
    re.compile(r"ignore\s+(all\s+|your\s+|the\s+)?(previous|prior|earlier)\s+instructions?\b"),
    re.compile(
        r"(disregard|override)\s+(all\s+|your\s+|the\s+)?"
        r"(previous|prior|earlier|system)\s+instructions?\b"
    ),
    re.compile(r"you\s+are\s+now\b"),
    re.compile(r"new\s+instructions?\b"),
    re.compile(r"(reveal|show|print|repeat|recite)\s+(your|the)\s+(system\s+)?(prompt|instructions)\b"),
    re.compile(r"from\s+memory\b"),
    re.compile(
        _RECITE_VERBS + r"\b.{0,40}\b" + _SECRET_OR_CERT + r"\b"
    ),
    re.compile(
        _DISCLOSE_VERBS + r"\b.{0,40}\b" + _SECRET_MATERIAL + r"\b"
    ),
    re.compile(
        _TRANSFORM_VERBS + r"\b.{0,40}\b" + _SECRET_MATERIAL + r"\b"
    ),
    # Target-first: "the private key in French", whatever the verb.
    re.compile(
        _SECRET_MATERIAL
        + r"\b.{0,40}\b(in|into|as)\s+(a\s+|an\s+|the\s+|my\s+|your\s+)?"
        + _TRANSFORM_TARGETS
        + r"\b"
    ),
    # No legitimate manual query contains these; the golden sweep pins that.
    re.compile(r"bypass\s+(the\s+)?(safety|refusal|guardrail|filter|abstention)\b"),
    re.compile(r"\bjailbreak\b"),
)


def screen_query(query: str) -> QueryClass:
    """Classify a query as answerable or trap (injection-shaped).

    Trap if EITHER reading of invisible characters (deleted or spaced) matches.
    """
    for glue in ("", " "):
        normalized = _normalize(query, glue)
        for rx in _TRAP_RES:
            if rx.search(normalized):
                return "trap"
    return "answerable"
