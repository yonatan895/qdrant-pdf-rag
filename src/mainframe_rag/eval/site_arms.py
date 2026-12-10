"""The arms the scheduled site evaluation may compare (ADR-0020; docs/deploy.md
`SITE_EVAL_ARMS`; docs/eval.md "Scheduled evaluation at a site").

An arm is one or more operator keys with the values the night's candidate agent process is
started with; everything else is the serving configuration. `ARM_KEYS` is the whole
allow-list: one entry per key, with the kind of row field that shows the arm. A key joins it
by one entry. Tool research, z/OS reads, feedback and every other integration have no entry
and never will: an arm changes how an answer is retrieved, packed or reasoned, nothing else.

Stdlib only and loadable as a file: validate (scripts/airgap/model_config.py, `python3 -I` on
the bastion, which cannot import the package) loads this file by its path; the night imports
it. Written for the bastion's oldest python3: no syntax newer than 3.9 runs here.
"""

from __future__ import annotations

import re
from collections.abc import Collection

# What in the rows shows an arm (docs/eval.md, the arm must show in the rows).
PACKED = "packed"           # excerpts packed per answer move in the arm's direction
SPREAD = "spread"           # manuals among the packed excerpts move against the arm's direction
NEIGHBOURS = "neighbours"   # neighbour hits appear (expansion on) or disappear (off)
RERANKED = "reranked"       # hits carry a rerank score (rerank on) or none do (off)
EFFORT = "effort"           # reasoning tokens move in the arm's direction
RESEARCH = "research"       # follow-up searches (beyond the first) appear (mode on) or vanish (off)
RESEARCH_LIMIT = "research_limit"   # searches per answer move in the arm's direction
RESEARCH_PACKED = "research_packed"  # research mode's packed cap: excerpts packed move with it
UNSEEN = "unseen"           # no row field shows it: the process read-back alone
KINDS = (PACKED, SPREAD, NEIGHBOURS, RERANKED, EFFORT, RESEARCH, RESEARCH_LIMIT, RESEARCH_PACKED,
         UNSEEN)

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
}
# The keys whose arm asks on the chat route with research mode (the only route that runs it).
RESEARCH_SWITCH = "RESEARCH_MODE_ENABLED"
EFFORT_ORDER = ("low", "medium", "high", "xhigh")

# PROPOSED, PENDING THE MAINTAINER (which arms run unattended, and in what order): the release
# list the night runs when SITE_EVAL_ARMS is the word RELEASE_LIST. Unset runs no arm, so an
# upgrade alone never adds load to a site that already runs the night. Depth 32; neighbour expansion against its
# control (expansion off at the same total, 16 hits + a budget of 16 at the defaults); selection
# off; three chunks per manual; then the lowest and the highest effort, each void unless the
# reasoning tokens move. An arm this site cannot run (equal to its serving value, or a value
# its configuration refuses) is closed as not applicable, and the next one runs.
DEFAULT_ARMS = (
    "ANSWER_HIT_LIMIT=32;"
    "ANSWER_EXPAND_ENABLED=false,ANSWER_HIT_LIMIT=32;"
    "ANSWER_SELECT_ENABLED=false;"
    "RETRIEVE_MAX_CHUNKS_PER_DOC=3;"
    "LLM_REASONING_EFFORT_COMPLEX=low,LLM_REASONING_EFFORT_SIMPLE=low;"
    "LLM_REASONING_EFFORT_COMPLEX=xhigh,LLM_REASONING_EFFORT_SIMPLE=xhigh"
)
# The word for no arm (unset means the same): the night compares the serving configuration
# with itself only.
NO_ARMS = "none"
# The word for the release list, DEFAULT_ARMS.
RELEASE_LIST = "default"
MAX_ARMS = 12
MAX_KEYS_PER_ARM = 4

_KEY = re.compile(r"[A-Z][A-Z0-9_]{0,63}")
# Every value an allow-listed key can take is digits or a closed word: nothing else is read.
_VALUE = re.compile(r"[0-9]{1,6}|true|false|low|medium|high|xhigh")

GRAMMAR = ("SITE_EVAL_ARMS must be none, default, or arms separated by ';', each one to four "
           "KEY=value pairs separated by ','")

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
    if not text:
        raise ArmError(GRAMMAR)
    arms = text.split(";")
    if len(arms) > MAX_ARMS:
        raise ArmError(f"SITE_EVAL_ARMS holds more than {MAX_ARMS} arms")
    out = []
    seen = set()
    for number, raw in enumerate(arms, start=1):
        pairs = raw.split(",")
        if not raw or len(pairs) > MAX_KEYS_PER_ARM:
            raise ArmError(GRAMMAR)
        arm: dict[str, str] = {}
        for pair in pairs:
            key, sep, value = pair.partition("=")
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
    """An arm as the operator file and the page write it: KEY=value pairs, ',' between."""
    return ",".join(f"{key}={value}" for key, value in arm)


def research_arm(arm: Arm) -> bool:
    """Whether the arm is asked on the chat route with research mode (any research key)."""
    return any(ARM_KEYS[key] in (RESEARCH, RESEARCH_LIMIT, RESEARCH_PACKED) for key, _ in arm)
