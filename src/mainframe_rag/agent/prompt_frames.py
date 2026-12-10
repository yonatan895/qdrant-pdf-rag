# mypy: disallow_untyped_defs=True, disallow_untyped_calls=True, disallow_any_generics=True, warn_return_any=True, no_implicit_reexport=True, strict_equality=True, warn_unused_ignores=True
"""The frames that hold source text in the answer prompt and the two planning prompts, and the
one rule that keeps that text from opening or closing any of them (ADR-0012 D6, ADR-0013,
ADR-0017 D5).

Source text sits in frames: retrieved excerpts between `<retrieved-excerpt>` tags in the
answer prompt, excerpt heads between `<<<EXCERPTS_DATA>>>` lines in the tool-research and
research-mode planning prompts, and each read of a site source between its
`--- BEGIN/END UNTRUSTED <SOURCE> OBSERVATION` lines. Those builders take these delimiters
from here, and a frame line can be built only for a frame listed here. `neutralize_frames`
makes a lookalike of every listed frame's delimiter inert, whatever frame the text sits in, so
a read from one source cannot present itself as another source's read or as excerpts. Text
that holds no lookalike is returned unchanged. Not covered here: the user's own question,
image transcriptions and caller-supplied Splunk context in the answer prompt (the excerpt-tag
escape alone, or nothing), and other prompts with frames of their own (the state of play)."""

from __future__ import annotations

import re
import unicodedata
from typing import Final

# The answer prompt's excerpt frame. Delimiters carry no attributes and bodies are escaped
# first, so the only exact delimiter lines are ours.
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


def observation_lookalike(source: str) -> re.Pattern[str]:
    """A line shaped like either delimiter of a source's observation frame, from its dashes to
    the line end (the z/OS bridge applies the same pattern to what it frames)."""
    name = re.escape(_listed(source, OBSERVATION_FRAMES))
    return re.compile(rf"(?i)(---\s*(?:BEGIN|END)\s+UNTRUSTED\s+{name}\s+OBSERVATION[^\n]*)")


OBSERVATION_MARKER_TEXT: Final = "[neutralized-observation-marker]"
DELIMITER_TEXT: Final = "[neutralized-delimiter]"
_OBSERVATION_LOOKALIKES: Final = tuple(observation_lookalike(source) for source in OBSERVATION_FRAMES)
# A data-frame delimiter whatever its case and the spacing, `_` or `-` between its words; its
# `<<<` and `>>>` become the inert text the planning prompt writes for every `<<<` and `>>>`.
_DATA_LOOKALIKE: Final = re.compile(
    r"(?i)<<<(\s*(?:END[\s_-]*)?(?:"
    + "|".join(r"[\s_-]*".join(map(re.escape, name.split("_"))) for name in DATA_FRAMES)
    + r")\s*)>>>"
)

# Excerpt-tag lookalikes: a "<"-like bracket starts a candidate, compared with
# the tag name under NFKD, case folding and Cyrillic/Greek and slash/minus lookalike folding,
# skipping whitespace, `_`, dashes, format characters and combining marks. Each scan stops at
# its first mismatch, so the pass is linear.
_TAG_BRACKET_RE = re.compile("[<\uff1c\ufe64\u2039\u3008\u2329\u27e8\u276c\u29fc\u02c2\u226e]")
_TAG_NAME = "/retrievedexcerpt"
_TAG_FOLD = str.maketrans({
    "\u0435": "e", "\u0415": "e", "\u03b5": "e", "\u0395": "e",
    "\u0441": "c", "\u0421": "c", "\u03f2": "c", "\u03f9": "c",
    "\u0440": "p", "\u0420": "p", "\u03c1": "p", "\u03a1": "p",
    "\u0445": "x", "\u0425": "x", "\u03c7": "x", "\u03a7": "x",
    "\u0442": "t", "\u0422": "t", "\u03c4": "t", "\u03a4": "t",
    "\u0456": "i", "\u0406": "i", "\u03b9": "i", "\u0399": "i", "\u0131": "i",
    "\u0433": "r", "\u0413": "r",
    "\u03bd": "v", "\u0475": "v", "\u0474": "v",
    "\u0501": "d", "\u0500": "d",
    "\u2215": "/", "\u2044": "/", "\u29f8": "/",
    "\u2212": "-",
})
_TAG_SKIP_CATEGORIES = frozenset({"Cf", "Mn", "Me", "Pd"})


def _tag_follows(text: str, pos: int) -> bool:
    """True when normalized characters from `pos` spell the tag name (leading `/` optional)."""
    want = 0
    for k in range(pos, len(text)):  # index loop: no per-candidate tail copy
        for c in unicodedata.normalize("NFKD", text[k]).translate(_TAG_FOLD).casefold():
            if c in "-_" or c.isspace() or unicodedata.category(c) in _TAG_SKIP_CATEGORIES:
                continue
            if want == 0 and c != "/":
                want = 1
            if c != _TAG_NAME[want]:
                return False
            want += 1
            if want == len(_TAG_NAME):
                return True
    return False


def escape_excerpt_tags(text: str) -> str:
    """Neutralize delimiter-shaped tags (the bracket becomes `&lt;`) so chunk text cannot close or
    reopen its frame; manual text never carries the tag, so real excerpts stay byte-identical."""
    pieces: list[str] = []
    last = 0
    for m in _TAG_BRACKET_RE.finditer(text):
        if _tag_follows(text, m.end()):
            pieces.append(text[last : m.start()])
            pieces.append("&lt;")
            last = m.end()
    if not pieces:
        return text
    pieces.append(text[last:])
    return "".join(pieces)


def neutralize_frames(text: str) -> str:
    """`text` with a lookalike of every listed frame's delimiters made inert: an excerpt tag's
    bracket becomes `&lt;`, a data delimiter's `<<<` and `>>>` become `[neutralized-delimiter]`,
    and an observation delimiter line becomes `[neutralized-observation-marker]`. The one rule
    for source text in the prompts these frames belong to; text with no lookalike is returned
    unchanged."""
    text = escape_excerpt_tags(text)
    text = _DATA_LOOKALIKE.sub(lambda m: f"{DELIMITER_TEXT}{m.group(1)}{DELIMITER_TEXT}", text)
    for lookalike in _OBSERVATION_LOOKALIKES:
        text = lookalike.sub(OBSERVATION_MARKER_TEXT, text)
    return text
