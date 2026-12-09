"""Shared identifier regexes (Appendix A of docs/retrieval.md).

Single source of truth imported by ingest and retrieve.
"""

import re

DOCNO_RE = re.compile(r"\b([A-Z]{2,4}\d{2}-\d{4}(?:-\d{2})?)\b")
# Word boundaries of the identifier patterns below: Python's \b, except that a Hebrew letter
# (U+05D0 to U+05EA, final forms included) also ends a word. \b counts every Unicode letter as a
# word character, so an identifier written straight after a Hebrew letter (a one-letter prefix
# such as "בIEASYS00", "הIEA500I") had no boundary and was never read. Every other character
# keeps \b's reading: beside an accented Latin letter, another script's letter or digit, or a
# letter such as U+00F0 an identifier is not read, and Hebrew points and cantillation marks
# (not letters, not word characters) are boundaries as before. Only the boundaries change: \d
# and the flags stay, so every identifier \b found is still found at the same place, and a new
# match is one with a Hebrew letter directly before or after it. Every identifier starts and
# ends with a word character, so \b there is "no word character beside it".
# DOCNO_RE and the file-name doc-number pattern keep \b: they feed doc ids.
WORD_START = r"(?<![^\W\u05D0-\u05EA])"
WORD_END = r"(?![^\W\u05D0-\u05EA])"
# Message ids: classic 3-letter form (IEA500I) plus the families the 3-letter
# shape misses (issue #120, measured on real Broadcom/IBM corpora):
# - CICS DFH cards with 0-2 middle letters and no trailing severity
#   (DFHAC2006, DFHSI1579, DFH0690);
# - IMS DFS codes with optional trailing severity (DFS058 alongside DFS058I);
# - 4-letter-prefix codes (DSNA670I, TSSC001E, BPXI040I, CSLM000I).
# One shared pattern on purpose: ingest payloads and query parsing use the
# same helper, so a token either matches on both sides or neither — there
# is no asymmetric false positive, only term matching. Tune before widening
# further; see retrieval.md Appendix A.
MSG_RE = re.compile(
    WORD_START
    + r"([A-Z]{3}\d{2,5}[A-Z]|DFH[A-Z]{0,2}\d{4,5}|DFS\d{3,4}[A-Z]?|[A-Z]{4}\d{2,5}[A-Z])"
    + WORD_END
)
# Prefer precision: xx-suffixed PARMLIB-style names (IEASYSxx, PROGxx) or short
# member-shaped tokens. Tune before widening; see retrieval.md Appendix A.
MEMBER_RE = re.compile(WORD_START + r"([A-Z]{3,8}(?:xx|\d{2}))" + WORD_END)

# Back/front matter bookmark titles to skip entirely. IBM titles often carry
# prefixes ("Appendix A. Notices"), so match titles ENDING with these words.
SKIP_ALWAYS_RE = re.compile(
    r"(notices?|trademarks?|reader'?s comments|bibliography|copyright|index)\s*$",
    re.IGNORECASE,
)
# Early Contents/Figures/Tables are front matter; a mid-book chapter with the
# same name must NOT be skipped (architecture.md section 4.1).
FRONT_MATTER_RE = re.compile(r"^(contents|figures|tables|summary of changes)$", re.IGNORECASE)


def find_docnos(text: str) -> list[str]:
    return sorted(set(DOCNO_RE.findall(text)))


def find_message_ids(text: str) -> list[str]:
    return sorted(set(MSG_RE.findall(text)))


def find_members(text: str) -> list[str]:
    return sorted(set(MEMBER_RE.findall(text)))


# System/user/wait-state completion codes (issue #591).
#
# Shape alone cannot carry these: 3 hex characters is far too common an
# English word fragment ("add", "fee", "bad") and an S-prefix collides with
# model numbers (S390) and form numbers (SC23-6862). So the family is
# context-gated, and each family is normalised to the form the manual's
# entry line uses, which is what ingest stores and the filter matches.
#
# Self-contexting (the token shape carries the meaning):
#   S0C4    -> 0C4    system completion code
#   SB37    -> B37    subsystem abend (S + hex letter is a real family)
#   X'0C4'  -> 0C4    hex literal spelling of the same
#   U4038   -> U4038  user completion code (U + 4 digits is unambiguous)
# Wait states are gated on the phrase, never on a bare W-token: `wait state
# 064` -> W064, while "wait state 064" in prose stays a phrase.
#
# Bare 3-hex (0C4, 806, 222) carries no meaning on its own and is the case
# measured as noisy in issue #591: a run of bare codes is an index, and a
# 3-letter word is a word. It is accepted only ADJACENT to a code phrase
# ("abend 0C4", "completion code 222", "system code 0C4") and must carry a
# digit.
#
# Adjacency, not mere presence, is what keeps prose out of the identifier
# path. The window is deliberately tight — the code, optionally preceded by
# ONE connector word, immediately after the phrase — because a wider window
# re-admits the false positives a bare scan produced: with three words of
# slack, "my job abended after it read 100 records …" yielded 100.
#
# The digit requirement is the family's precision rule, applied to BOTH the
# bare form and the S-prefixed one: every real completion code carries a digit
# (SB37, S80A, S0C4, S806, 0C4, 806) and no English word does. Without it the
# S-prefix admits any S + three hex letters, which swallows ordinary operator
# vocabulary — "safe" -> AFE, "seed" -> EED — and each of those flips the
# query onto identifier ranking.
#
# All-letter codes (AFB, BFB, CFB, DFB, EFB: about 1% of a real system-codes
# manual) are the one exception. Each is admitted only when it is written in
# uppercase AND sits immediately after the code phrase ("abend AFB",
# "abend SAFB", "completion code CFB"). "safe" and "seed" never sit there in
# uppercase, and lowercase prose ("abended bad record") never qualifies.
# The code patterns take the identifier word boundaries (see WORD_START); the code-phrase
# context patterns below are English words and keep theirs.
_SYSCODE_S_RE = re.compile(
    WORD_START + r"S([0-9A-F]{3})" + WORD_END + r"(?![\d-]*-\d{4})", re.IGNORECASE
)
_SYSCODE_HEX_RE = re.compile(WORD_START + r"X'([0-9A-F]{3})'(?![0-9A-F])", re.IGNORECASE)
_USERCODE_RE = re.compile(WORD_START + r"U(\d{4})" + WORD_END, re.IGNORECASE)
_WAITSTATE_RE = re.compile(
    WORD_START + r"wait\s+state\s+([0-9A-F]{3})" + WORD_END, re.IGNORECASE
)
_SYSCODE_BARE_RE = re.compile(WORD_START + r"([0-9A-F]{3})" + WORD_END, re.IGNORECASE)
# Code phrase that licenses an adjacent bare code: "abend", "abended",
# "completion code", "system code", "reason code". At most ONE connector
# word may sit between phrase and code, and it must be a code-ish word:
# "abend code 0C4" qualifies, "abend after 300 seconds" does not. Allowing
# any single word made the window structurally identical to the false
# positives it was meant to exclude.
_SYSCODE_CONNECTOR = r"(?:(?:codes?|error|status|value|hex)\s+)?"
# "reason code" is deliberately absent. Reason codes (DYNALLOC's and the
# rest) are a different family, and admitting the phrase routes unrelated
# reason codes into the completion-code filter: "reason code 004 from
# DYNALLOC" selected the system-codes book. An operator asking for a reason
# code now takes the NL path rather than a filter pointed at the wrong book.
_SYSCODE_PHRASE = r"(?:abend\w*|(?:completion|system)\s+codes?)"
# The text before a code ends with the phrase, blanks and the optional connector: the phrase
# and connector are written backwards here and matched on the reversed text from the code's
# start. That decides exactly what searching the whole prefix with the forward form anchored at
# its end decided (a forward match of the phrase, blanks and connector ends at the code, or one
# blank short of it before a final newline that the last blanks take as well), while looking
# back only over the runs next to the code, so the cost no longer grows with the prefix.
_SYSCODE_CONTEXT_BEFORE_REVERSED_RE = re.compile(
    r"(?:\s+(?:s?edoc|rorre|sutats|eulav|xeh))?\s+(?:\w*dneba|s?edoc\s+(?:noitelpmoc|metsys))",
    re.IGNORECASE,
)
# Matched at the code's end (no copy of the rest of the text).
_SYSCODE_CONTEXT_AFTER_RE = re.compile(
    r"\s*" + _SYSCODE_CONNECTOR + _SYSCODE_PHRASE + r"\b",
    re.IGNORECASE,
)
# Model numbers that share the S+3-hex shape. Listed, not pattern-guessed:
# every exclusion is a reviewed token, so a new architecture number is a
# deliberate addition rather than an accident.
# Same boundaries as _SYSCODE_S_RE, so every S390 that pattern could read is blanked first.
_SYSCODE_MODEL_RE = re.compile(WORD_START + r"S(?:370|390)" + WORD_END, re.IGNORECASE)


def _after_code_phrase(reversed_text: str, start: int) -> bool:
    """The text before `start` ends with the code phrase and its optional connector;
    `reversed_text` is the whole text reversed."""
    return _SYSCODE_CONTEXT_BEFORE_REVERSED_RE.match(reversed_text, len(reversed_text) - start) is not None


def _is_letter_code(m: re.Match[str], reversed_text: str) -> bool:
    """An all-letter completion code: uppercase as written and immediately
    after the code phrase (see the all-letter note above)."""
    return m.group(0).isupper() and _after_code_phrase(reversed_text, m.start())


def find_system_codes(text: str) -> list[str]:
    """System/user/wait-state completion codes in canonical form (issue #591).

    `0C4` for system codes, `U4038` for user codes, `W064` for wait states.
    Callers must not feed this a whole document: bare 3-hex needs a code
    phrase adjacent to it, so prose that merely discusses hex values yields
    nothing. Returns a sorted, de-duplicated list.
    """
    codes: set[str] = set()
    # Model numbers are codes-shaped but never completion codes; blanking
    # them keeps S390 from yielding both 390 and a spurious match.
    text = _SYSCODE_MODEL_RE.sub(" ", text)
    reversed_text = text[::-1]
    for m in _SYSCODE_S_RE.finditer(text):
        token = m.group(1).upper()
        # Same digit rule as the bare form: SB37/S80A/S0C4/S806 carry one,
        # SAFE/SEED/SACE do not. Without it the S-prefix swallows ordinary
        # operator words and flips them onto identifier ranking.
        if any(ch.isdigit() for ch in token) or _is_letter_code(m, reversed_text):
            codes.add(token)
    for m in _SYSCODE_HEX_RE.finditer(text):
        codes.add(m.group(1).upper())
    for m in _USERCODE_RE.finditer(text):
        codes.add(f"U{m.group(1)}")
    for m in _WAITSTATE_RE.finditer(text):
        codes.add(f"W{m.group(1).upper()}")
    for m in _SYSCODE_BARE_RE.finditer(text):
        token = m.group(1).upper()
        # A code carries a digit (806, 222, 0C4); ADD/FEE/BAD do not, unless
        # written as an all-letter code right after the phrase.
        if not any(ch.isdigit() for ch in token):
            if _is_letter_code(m, reversed_text):
                codes.add(token)
            continue
        if _after_code_phrase(reversed_text, m.start()) or _SYSCODE_CONTEXT_AFTER_RE.match(text, m.end()):
            codes.add(token)
    return sorted(codes)
