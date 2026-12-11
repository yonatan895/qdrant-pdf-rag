# mypy: disallow_untyped_defs=True, disallow_untyped_calls=True, disallow_any_generics=True, warn_return_any=True, no_implicit_reexport=True, strict_equality=True, warn_unused_ignores=True
"""The frames that hold source text in the answer prompt and the two planning prompts, and the
one rule that keeps that text from opening or closing any of them (ADR-0012 D6, ADR-0013,
ADR-0017 D5).

Source text sits in frames: retrieved excerpts between `<retrieved-excerpt>` tags in the
answer prompt, excerpt heads between `<<<EXCERPTS_DATA>>>` lines in the tool-research and
research-mode planning prompts, and each read of a site source between its
`--- BEGIN/END UNTRUSTED <SOURCE> OBSERVATION` lines. Those builders, and the z/OS bridge that
frames what it reads, take these delimiters from here; a frame line can be built only for a
frame listed here.

`neutralize_frames` finds a delimiter by its words under one stated folding, whatever frame
the text sits in: each character is decomposed (NFKD), mapped through `_FOLD` (the listed
confusable letters, dashes, slashes and brackets) and case-folded; format characters (Cf),
control characters, combining marks (Mn, Me), whitespace (line ends included) and the fillers
in `_SKIPPED` are dropped; any dash, the underscore included, reads as "-". A delimiter is
then:

- an observation line: BEGIN or END, UNTRUSTED, a listed source's name and OBSERVATION, any
  run of dashes or none before, between or inside the words, the line rewritten from its
  leading dashes to the line end as `[neutralized-observation-marker]`;
- a data line: an optional END and a listed data frame's words (EXCERPTS DATA) with at least
  one bracket run beside them, each bracket run rewritten as `[neutralized-delimiter]`;
- an excerpt tag: a bracket before the tag's letters (RETRIEVED EXCERPT, an optional slash
  first), the bracket rewritten as `&lt;`.

A form outside this folding is not found: a confusable missing from `_FOLD`, a letter that
only looks like another in some fonts (a capital I for an l), a misspelling, a synonym or the
words reordered, an encoding such as HTML entities, punctuation between the words, brackets of
another shape. Neutralising reduces forgery; it cannot exclude it. Each builder neutralises a
frame's body after its parts are joined and cuts and prices the neutralised text; two prices
are approximate and the final count of the whole prompt holds them: an excerpt's header and
body are priced apart but shipped joined, and `neutralize_before` checks the caller's Splunk
context against the code-written block after it once that block is built. The z/OS bridge
neutralises each part of a job-log window before it measures and trims it. Text that holds no
delimiter is returned unchanged.

Covered: retrieved excerpts, site-source reads, image transcriptions and the caller's Splunk
context (text the user did not type), and every text the planning prompts show. Not covered:
the user's own typed question (the user is the principal), and prompts with frames of their
own (the state of play)."""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Callable
from typing import Final

# The answer prompt's excerpt frame. Delimiters carry no attributes, so the only exact
# delimiter lines are ours.
EXCERPT_OPEN: Final = "<retrieved-excerpt>"
EXCERPT_CLOSE: Final = "</retrieved-excerpt>"

# The planning prompts' data frames: `<<<NAME>>>` ... `<<<END_NAME>>>`.
EXCERPTS_DATA: Final = "EXCERPTS_DATA"
DATA_FRAMES: Final = (EXCERPTS_DATA,)

# The observation frames, one per site source, named as their delimiters name them.
ZOS: Final = "Z/OS"
SPLUNK: Final = "SPLUNK"
GITLAB: Final = "GITLAB"
OBSERVATION_FRAMES: Final = (ZOS, SPLUNK, GITLAB)

OBSERVATION_MARKER_TEXT: Final = "[neutralized-observation-marker]"
DELIMITER_TEXT: Final = "[neutralized-delimiter]"
TAG_BRACKET_TEXT: Final = "&lt;"


def _listed(name: str, listed: tuple[str, ...]) -> str:
    if name not in listed:
        raise ValueError("a frame that is not listed here would not be neutralised")
    return name


def data_open(name: str) -> str:
    return f"<<<{_listed(name, DATA_FRAMES)}>>>"


def data_close(name: str) -> str:
    return f"<<<END_{_listed(name, DATA_FRAMES)}>>>"


def observation_begin(source: str) -> str:
    """The opening line's fixed start; the frame's owner adds its `(tool=...) ---` tail."""
    return f"--- BEGIN UNTRUSTED {_listed(source, OBSERVATION_FRAMES)} OBSERVATION"


def observation_end(source: str) -> str:
    return f"--- END UNTRUSTED {_listed(source, OBSERVATION_FRAMES)} OBSERVATION ---"


# The folding: one table of confusables, in one place.
_FOLD: Final = str.maketrans({
    # Letters: Cyrillic, Greek, Armenian, Cherokee and Latin-extension twins of the letters the
    # delimiters' words use (compatibility forms such as Roman numerals and full-width letters
    # fold by NFKD).
    "\u0430": "a", "\u0410": "a", "\u03b1": "a", "\u0391": "a",
    "\u0432": "b", "\u0412": "b", "\u0392": "b",
    "\u0441": "c", "\u0421": "c", "\u03f2": "c", "\u03f9": "c",
    "\u0501": "d", "\u0500": "d",
    "\u0435": "e", "\u0415": "e", "\u03b5": "e", "\u0395": "e",
    "\u0261": "g", "\u050c": "g", "\u050d": "g",
    "\u0456": "i", "\u0406": "i", "\u03b9": "i", "\u0399": "i", "\u0131": "i", "\u04c0": "i", "\u04cf": "i", "\u01c0": "i",
    "\u043a": "k", "\u041a": "k", "\u03ba": "k", "\u039a": "k",
    "\u0578": "n", "\u039d": "n",
    "\u043e": "o", "\u041e": "o", "\u03bf": "o", "\u039f": "o", "\u0585": "o", "\u0555": "o",
    "\u0440": "p", "\u0420": "p", "\u03c1": "p", "\u03a1": "p",
    "\u0433": "r", "\u0413": "r", "\u13a1": "r", "\uab71": "r",
    "\u0455": "s", "\u0405": "s",
    "\u0442": "t", "\u0422": "t", "\u03c4": "t", "\u03a4": "t",
    "\u054d": "u", "\u057d": "u", "\u03c5": "u",
    "\u03bd": "v", "\u0475": "v", "\u0474": "v",
    "\u0445": "x", "\u0425": "x", "\u03c7": "x", "\u03a7": "x",
    "\u0396": "z",
    # Dashes outside the dash category, and the underscore: all read as "-".
    "_": "-", "\u2212": "-", "\u2500": "-", "\u2501": "-", "\u2043": "-", "\u02d7": "-",
    # Slashes, for Z/OS.
    "\u2215": "/", "\u2044": "/", "\u29f8": "/",
    # Brackets.
    "\u2039": "<", "\u3008": "<", "\u27e8": "<", "\u276c": "<", "\u29fc": "<", "\u02c2": "<", "\u1438": "<", "\u276e": "<",
    "\u203a": ">", "\u3009": ">", "\u27e9": ">", "\u276d": ">", "\u29fd": ">", "\u02c3": ">", "\u1433": ">", "\u276f": ">",
    "\u00ab": "<<", "\u226a": "<<", "\u22d8": "<<<",
    "\u00bb": ">>", "\u226b": ">>", "\u22d9": ">>>",
})
# Fillers that render as nothing and are letters by category.
_SKIPPED: Final = frozenset(("\u115f", "\u1160", "\u3164", "\uffa0"))


def _spelled(word: str) -> str:
    """A folded word whose letters may each be followed by a run of dashes (possessive, so a
    scan stops at its first mismatch and never backtracks)."""
    return "-*+".join(re.escape(ch) for ch in word.casefold())


def _words(*words: str) -> str:
    return "-*+".join(words)


_OBSERVATION_WORDS: Final = re.compile(_words(
    f"(?:{_spelled('BEGIN')}|{_spelled('END')})",
    _spelled("UNTRUSTED"),
    "(?:" + "|".join(_spelled(source) for source in OBSERVATION_FRAMES) + ")",
    _spelled("OBSERVATION"),
))
_DATA_WORDS: Final = re.compile(
    f"(?:{_spelled('END')}-*+)?(?:"
    + "|".join(_words(*map(_spelled, name.split("_"))) for name in DATA_FRAMES)
    + ")"
)
_TAG_WORDS: Final = re.compile("<-*+/?-*+" + _spelled(re.sub("[^a-z]", "", EXCERPT_OPEN)))
_LINE_END: Final = re.compile("[\n\r\x0b\x0c\x1c\x1d\x1e\x85\u2028\u2029]")
# Cheap necessary conditions, checked on the whole text before any per-character work.
_NOT_LETTER: Final = re.compile("[^a-z/]+")
_OBSERVATION_KEYS: Final = ("untrusted", "observation")
_DATA_KEYS: Final = tuple(re.sub("[^a-z]", "", name.casefold()) for name in DATA_FRAMES)
_TAG_KEY: Final = re.sub("[^a-z]", "", EXCERPT_OPEN)


def _folded(text: str) -> str:
    # The table again after case folding: a capital twin folds to a listed small one.
    return unicodedata.normalize("NFKD", text).translate(_FOLD).casefold().translate(_FOLD)


def _fold(text: str) -> tuple[str, list[int]]:
    """The folded text and, for each folded character, the index of the character it came from."""
    folded: list[str] = []
    origin: list[int] = []
    for index, char in enumerate(text):
        for part in _folded(char):
            category = unicodedata.category(part)
            if part.isspace() or category in ("Cf", "Cc", "Mn", "Me") or part in _SKIPPED:
                continue
            folded.append("-" if category == "Pd" else part)
            origin.append(index)
    return "".join(folded), origin


def _edits(text: str, observations_only: bool) -> list[tuple[int, int, str]]:
    """The (start, end, replacement) rewrites of every delimiter in `text`, in its own indices."""
    letters = _NOT_LETTER.sub("", _folded(text))
    scan_observations = all(key in letters for key in _OBSERVATION_KEYS)
    scan_data = not observations_only and any(key in letters for key in _DATA_KEYS)
    scan_tag = not observations_only and _TAG_KEY in letters
    if not (scan_observations or scan_data or scan_tag):
        return []
    folded, origin = _fold(text)
    edits: list[tuple[int, int, str]] = []
    if scan_observations:
        line_end = -1  # the end of the line the last match ended on, found once per line
        for match in _OBSERVATION_WORDS.finditer(folded):
            start = match.start()
            # The leading dashes on the same line: a line end before them belongs to the line
            # above, which keeps its own text.
            while (start > 0 and folded[start - 1] == "-"
                   and not _LINE_END.search(text, origin[start - 1], origin[start])):
                start -= 1
            last = origin[match.end() - 1]
            if last >= line_end:
                found = _LINE_END.search(text, last + 1)
                line_end = found.start() if found else len(text)
            edits.append((origin[start], line_end, OBSERVATION_MARKER_TEXT))
    if scan_data:
        for match in _DATA_WORDS.finditer(folded):
            before = match.start()
            while before > 0 and folded[before - 1] == "-":
                before -= 1
            opened = before
            while opened > 0 and folded[opened - 1] == "<":
                opened -= 1
            if opened < before:
                edits.append((origin[opened], origin[before - 1] + 1, DELIMITER_TEXT))
            after = match.end()
            while after < len(folded) and folded[after] == "-":
                after += 1
            closed = after
            while closed < len(folded) and folded[closed] == ">":
                closed += 1
            if closed > after:
                edits.append((origin[after], origin[closed - 1] + 1, DELIMITER_TEXT))
    if scan_tag:
        edits.extend((origin[match.start()], origin[match.start()] + 1, TAG_BRACKET_TEXT)
                     for match in _TAG_WORDS.finditer(folded))
    return sorted(edits)


def _rewritten(text: str, edits: list[tuple[int, int, str]]) -> str:
    if not edits:
        return text
    pieces: list[str] = []
    last = 0
    for start, end, replacement in edits:
        if end <= last:  # inside a rewrite already made (an observation line runs to its end)
            continue
        start = max(start, last)
        pieces.append(text[last:start])
        pieces.append(replacement)
        last = end
    pieces.append(text[last:])
    return "".join(pieces)


def neutralize_frames(text: str) -> str:
    """`text` with every delimiter of every listed frame, found under the stated folding,
    rewritten inert; text with none is returned unchanged."""
    return _rewritten(text, _edits(text, observations_only=False))


def neutralize_before(text: str, following: str) -> str:
    """`neutralize_frames(text)`, then every delimiter that starts in it and is completed by
    `following` (code-written text placed right after it, left unchanged) rewritten as far
    as the end of `text`: a join with what comes next cannot spell a delimiter either."""
    safe = neutralize_frames(text)
    edits = [(start, min(end, len(safe)), replacement)
             for start, end, replacement in _edits(safe + following, observations_only=False)
             if start < len(safe)]
    return _rewritten(safe, edits)


def neutralized_cut(cut: Callable[[int], str], limit: int) -> str:
    """`neutralize_frames(cut(n))`, `n` lowered from `limit` until the result is no longer
    than `cut(limit)`: a rewrite never lengthens text past the cut its budget chose. For text
    holding no delimiter it is `cut(limit)`."""
    target = len(cut(limit))
    size = limit
    while True:
        safe = neutralize_frames(cut(size))
        if len(safe) <= target or size <= 0:
            return safe
        # In proportion: a rewrite grows its own characters, not the ones beside it.
        size = min(size - 1, size * target // len(safe))


def neutralize_observation_lines(text: str) -> str:
    """The same rule for the observation frames only: what the z/OS bridge applies to the text
    it frames, so a read is framed by one definition at both ends."""
    return _rewritten(text, _edits(text, observations_only=True))
