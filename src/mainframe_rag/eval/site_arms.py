"""The arms the scheduled site evaluation may compare (ADR-0020; docs/deploy.md
`SITE_EVAL_ARMS`; docs/eval.md "Scheduled evaluation at a site").

An arm is one or more operator keys with the values the night's candidate agent process is
started with; everything else is the serving configuration. `ARM_KEYS` is the whole
allow-list: one entry per key, with the kind of row field that shows the arm. A key joins it
by one entry. Tool research, z/OS reads, feedback and every other integration have no entry
and never will: an arm changes how an answer is retrieved, packed or reasoned, nothing else.

Stdlib only and loadable as a file: validate (scripts/airgap/site_eval_arms.py, `python3 -I` on
the bastion, which cannot import the package) loads this file by its path; the night imports
it. Written for the bastion's oldest python3: no syntax newer than 3.9 runs here.
"""

from __future__ import annotations

import re
from collections.abc import Collection, Sequence

# What in the rows shows an arm (docs/eval.md, the arm must show in the rows).
PACKED = "packed"           # excerpts packed per answer move in the arm's direction
SPREAD = "spread"           # manuals among the packed excerpts move against the arm's direction
NEIGHBOURS = "neighbours"   # neighbour hits appear (expansion on) or disappear (off)
RERANKED = "reranked"       # hits carry a rerank score (rerank on) or none do (off)
EFFORT = "effort"           # reasoning tokens move in the arm's direction
RESEARCH = "research"       # follow-up searches (beyond the first) appear (mode on) or vanish (off)
RESEARCH_LIMIT = "research_limit"   # searches per answer move in the arm's direction
RESEARCH_PACKED = "research_packed"  # research mode's packed cap: excerpts packed move with it
OFFERED = "offered"         # candidates offered to the selection call move in the arm's direction
WINDOW = "window"           # reading-window chunks appear (window on) or disappear (off)
WINDOW_SIZE = "window_size"  # reading-window chunks per answer move in the arm's direction
WHOLE = "whole"             # documents read whole appear (whole reading on) or disappear (off)
RESEARCH_SELECT = "research_select"  # research turns with a selection call appear or disappear
SELECT_TIMEOUT = "select_timeout"   # turns whose selection call the bound cut appear or disappear
UNSEEN = "unseen"           # no row field shows it: the process read-back alone
KINDS = (PACKED, SPREAD, NEIGHBOURS, RERANKED, EFFORT, RESEARCH, RESEARCH_LIMIT, RESEARCH_PACKED,
         OFFERED, WINDOW, WINDOW_SIZE, WHOLE, RESEARCH_SELECT, SELECT_TIMEOUT, UNSEEN)

# The release's allow-list of keys an arm may set, and the kind that shows each.
ARM_KEYS: dict[str, str] = {
    "ANSWER_HIT_LIMIT": PACKED,
    "RETRIEVE_MAX_CHUNKS_PER_DOC": SPREAD,
    "ANSWER_SELECT_ENABLED": UNSEEN,
    "ANSWER_EXPAND_ENABLED": NEIGHBOURS,
    "LLM_REASONING_EFFORT_SIMPLE": EFFORT,
    "LLM_REASONING_EFFORT_COMPLEX": EFFORT,
    "LLM_THINKING_RESERVE_TOKENS_SIMPLE": UNSEEN,
    "LLM_THINKING_RESERVE_TOKENS_COMPLEX": UNSEEN,
    "RERANK_ENABLED": RERANKED,
    "RESEARCH_MODE_ENABLED": RESEARCH,
    "RESEARCH_MAX_ROUNDS": RESEARCH_LIMIT,
    "RESEARCH_MAX_SEARCHES": RESEARCH_LIMIT,
    "RESEARCH_MAX_PACKED_EXCERPTS": RESEARCH_PACKED,
    "ANSWER_SELECT_CANDIDATES": OFFERED,
    "ANSWER_SELECT_TIMEOUT_S": SELECT_TIMEOUT,
    "ANSWER_WINDOW_ENABLED": WINDOW,
    "ANSWER_WINDOW_PER_SIDE": WINDOW_SIZE,
    "ANSWER_WINDOW_HITS": WINDOW_SIZE,
    "ANSWER_WINDOW_BUDGET": WINDOW_SIZE,
    "READ_WHOLE_ENABLED": WHOLE,
    # Meaningful on research turns only: its arm is a research arm (asked on the chat route
    # with research mode, refused while research mode stays off), and beside the research
    # switch its own kind alone shows the arm.
    "RESEARCH_SELECT_ENABLED": RESEARCH_SELECT,
}
# The keys whose arm asks on the chat route with research mode (the only route that runs it).
RESEARCH_SWITCH = "RESEARCH_MODE_ENABLED"
# The reading window's switch: beside it, the window's sizes show no kind of their own.
WINDOW_SWITCH = "ANSWER_WINDOW_ENABLED"
# Kinds that only a turn on a research route can show.
RESEARCH_KINDS = (RESEARCH, RESEARCH_LIMIT, RESEARCH_PACKED, RESEARCH_SELECT)
EFFORT_ORDER = ("low", "medium", "high", "xhigh")

# PROPOSED, PENDING THE MAINTAINER (which arms run unattended, and in what order): the release
# list the night runs when SITE_EVAL_ARMS is the word RELEASE_LIST. Unset runs no arm, so an
# upgrade alone never adds load to a site that already runs the night. Depth 32; neighbour expansion against its
# control (expansion off at the same total, 16 hits + a budget of 16 at the defaults); selection
# off; three chunks per manual; then the lowest and the highest effort, each void unless the
# reasoning tokens move. An arm this site cannot run (equal to its serving value, or a value
# its configuration refuses) is closed as not applicable, and the next one runs.
DEFAULT_ARMS = (
    "ANSWER_HIT_LIMIT:32,"
    "ANSWER_EXPAND_ENABLED:false+ANSWER_HIT_LIMIT:32,"
    "ANSWER_SELECT_ENABLED:false,"
    "RETRIEVE_MAX_CHUNKS_PER_DOC:3,"
    "LLM_REASONING_EFFORT_COMPLEX:low+LLM_REASONING_EFFORT_SIMPLE:low,"
    "LLM_REASONING_EFFORT_COMPLEX:xhigh+LLM_REASONING_EFFORT_SIMPLE:xhigh"
)
# The word for no arm (unset means the same): the night compares the serving configuration
# with itself only.
NO_ARMS = "none"
# The word for the release list, DEFAULT_ARMS.
RELEASE_LIST = "default"
MAX_ARMS = 12
MAX_KEYS_PER_ARM = 4

# THE GRAMMAR, defined once here: validate (scripts/airgap/site_eval_arms.py) and the night
# parse with parse_arms; the chart schema's pattern and the registry description mirror PATTERN
# and FORM, and tests/test_airgap_site_eval_sh.py holds both to it. One arm is KEY:value pairs
# joined by '+'; arms are joined by ','; or one of the words none and default. The value lives
# in airgap.env, which sh sources: ALPHABET (letters, digits and _ : + ,; PATTERN admits no
# other character) holds no character sh treats specially in an
# assignment word, so however the line is quoted the value is one word that sets this key
# and nothing else, runs nothing and expands nothing.
ALPHABET = frozenset("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_:+,")
ARM_SEP = ","
PAIR_SEP = "+"
KEY_SEP = ":"
_KEY_FORM = r"[A-Z][A-Z0-9_]{0,63}"
# Every value an allow-listed key can take is digits or a closed word: nothing else is read.
_VALUE_FORM = r"[0-9]{1,6}|true|false|low|medium|high|xhigh"
_PAIR = _KEY_FORM + r":(" + _VALUE_FORM + r")"
_ARM = _PAIR + r"(\+" + _PAIR + r"){0," + str(MAX_KEYS_PER_ARM - 1) + r"}"
# The whole value (empty: unset): its alphabet and shape, as typed (a padded integer and pairs
# in any order included). The chart schema's siteEval.arms pattern is this string; parse_arms
# narrows further (the allow-list, a key twice in an arm, a repeated arm, at most MAX_ARMS
# arms), and validate refuses what it refuses.
PATTERN = r"^(|none|default|" + _ARM + r"(," + _ARM + r")*)$"
FORM = "KEY:value pairs joined by '+', arms joined by ','"

_KEY = re.compile(_KEY_FORM)
_VALUE = re.compile(_VALUE_FORM)

GRAMMAR = ("SITE_EVAL_ARMS must be none, default, or arms of one to four " + FORM
           + ", for example ANSWER_HIT_LIMIT:32,ANSWER_SELECT_ENABLED:false+ANSWER_HIT_LIMIT:24")

# A runtime alias: builtin generics evaluate on 3.9.
Arm = tuple[tuple[str, str], ...]


class ArmError(ValueError):
    """A refusal with a fixed message: an arm's position and a registry key name at most,
    never the supplied text."""


def parse_arms(text: str, operator_keys: Collection[str] | None = None) -> tuple[Arm, ...]:
    """The arms of a SITE_EVAL_ARMS value, in order; each arm's pairs sorted by key, an integer
    value without leading zeros. `none` is no arm. With `operator_keys` (validate's registry)
    a key outside the allow-list is refused as not an operator key or, naming the registry
    key, as one an arm may not set. Raises ArmError."""
    if text == NO_ARMS:
        return ()
    if text == RELEASE_LIST:
        return parse_arms(DEFAULT_ARMS, operator_keys)
    if not text or not re.fullmatch(PATTERN, text):
        raise ArmError(GRAMMAR)
    arms = text.split(ARM_SEP)
    if len(arms) > MAX_ARMS:
        raise ArmError(f"SITE_EVAL_ARMS holds more than {MAX_ARMS} arms")
    out = []
    seen = set()
    for number, raw in enumerate(arms, start=1):
        pairs = raw.split(PAIR_SEP)
        if not raw or len(pairs) > MAX_KEYS_PER_ARM:
            raise ArmError(GRAMMAR)
        arm: dict[str, str] = {}
        for pair in pairs:
            key, sep, value = pair.partition(KEY_SEP)
            if not sep or not _KEY.fullmatch(key) or not _VALUE.fullmatch(value):
                raise ArmError(GRAMMAR)
            if key not in ARM_KEYS:
                if operator_keys is not None and key not in operator_keys:
                    raise ArmError(f"SITE_EVAL_ARMS arm {number} sets a key that is not an operator key")
                if operator_keys is not None:
                    raise ArmError(f"SITE_EVAL_ARMS arm {number}: {key} is not a key an arm may set")
                raise ArmError(f"SITE_EVAL_ARMS arm {number} sets a key that is not one an arm may set")
            if key in arm:
                raise ArmError(f"SITE_EVAL_ARMS arm {number} sets {key} twice")
            arm[key] = str(int(value)) if value.isdigit() else value
        canonical = tuple(sorted(arm.items()))
        if canonical in seen:
            raise ArmError(f"SITE_EVAL_ARMS arm {number} repeats an earlier arm")
        seen.add(canonical)
        out.append(canonical)
    return tuple(out)


def label(arm: Arm) -> str:
    """An arm in the grammar (its identity in the ledger and on the page): KEY:value pairs
    joined by '+'."""
    return PAIR_SEP.join(f"{key}{KEY_SEP}{value}" for key, value in arm)


def render(arms: Sequence[Arm]) -> str:
    """Arms in the grammar, in order: none for no arm."""
    return ARM_SEP.join(label(arm) for arm in arms) if arms else NO_ARMS


def assignments(text: str) -> str:
    """An arm's label as the operator file sets it: KEY=value, ' and ' between."""
    return " and ".join(pair.replace(KEY_SEP, "=", 1) for pair in text.split(PAIR_SEP))


def research_arm(arm: Arm) -> bool:
    """Whether the arm is asked on the chat route with research mode (any research key)."""
    return any(ARM_KEYS[key] in RESEARCH_KINDS for key, _ in arm)
