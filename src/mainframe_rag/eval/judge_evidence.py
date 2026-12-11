"""The faithfulness judge's evidence: every passage an answer cited, bounded by the served window.

The L2 judge is the served reasoning model (`answer_tier.run_l2` builds it from the same
settings), so its prompt must fit that model's window (`llm_max_model_len`). The bound counts one
character per token, which overstates the tokens of ordinary text: the evidence may take the
window less `JUDGE_RESERVED_TOKENS` (the judge's instructions and its reply) less the answer's own
characters. A prompt that still does not fit fails the judge call, which gates; it is never cut
without a mark.

Evidence within the bound is the cited passages joined as rule 1 joined them, byte for byte.
Above it no passage is dropped whole: passages no longer than an equal share of the room stay
whole, the rest split what is left, and each cut passage ends with `CUT_MARKER`. The judge never
gets less than rule 1 gave it: when the bound is below `RULE_1_EVIDENCE_CHARS` and the evidence
does not fit whole, or a cut passage would keep no character, there is no evidence to judge and
the row is not judged (`UNJUDGED_REASON`). The L2 row records the evidence size and whether
anything was cut.

Rule versions (`JUDGE_EVIDENCE_RULE`, recorded in every L2 metrics block and L4 reference):
1 cut the joined evidence to its first 6,000 characters (records without the field);
2 is this module. Citation mapping and the judge prompt stay in `eval.judging`."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

from mainframe_rag.eval import judging as _judging
from mainframe_rag.eval.judging import _expansion_added, _split_citation, citation_to_hit

JUDGE_EVIDENCE_RULE_VERSION = "2"
# Tokens kept free for the judge's fixed instructions, the prompt frame and its short reply.
JUDGE_RESERVED_TOKENS = 4096
PASSAGE_SEPARATOR = "\n\n---\n\n"
CUT_MARKER = "\n…[truncated for the judge]"
# What rule 1 showed the judge: the floor of this rule's evidence.
RULE_1_EVIDENCE_CHARS = 6000
UNJUDGED_REASON = "the cited evidence does not fit the judge's window"


def _rule_digest() -> str:
    """sha256 over the rule's literals, then this module's and `eval.judging`'s exact bytes."""
    literals = [JUDGE_EVIDENCE_RULE_VERSION, str(JUDGE_RESERVED_TOKENS), PASSAGE_SEPARATOR, CUT_MARKER,
                str(RULE_1_EVIDENCE_CHARS)]
    digest = hashlib.sha256(json.dumps(literals).encode("utf-8"))
    for path in (Path(__file__).resolve(), Path(str(_judging.__file__)).resolve()):
        digest.update(path.name.encode("utf-8") + b"\0")
        digest.update(path.read_bytes())
    return digest.hexdigest()


JUDGE_EVIDENCE_RULE = {"version": JUDGE_EVIDENCE_RULE_VERSION, "sha256": _rule_digest()}


def rule_label(rule: Any) -> str:
    """'<version> (<first 12 of sha256>)' of a recorded rule; 'not recorded' without one."""
    if not isinstance(rule, dict):
        return "not recorded"
    return f"{rule.get('version')} ({str(rule.get('sha256'))[:12]})"


def judge_evidence_max_chars(window_tokens: int, answer: str) -> int:
    """Evidence characters the judge prompt may carry beside `answer` in the served window."""
    return max(0, window_tokens - JUDGE_RESERVED_TOKENS - len(answer))


def cited_passages(citations: list[str], hits: list[dict[str, Any]]) -> tuple[list[str], list[str]]:
    """The pool hit text behind each citation, in citation order, plus the unmapped citations."""
    passages: list[str] = []
    unmapped: list[str] = []
    for c in citations:
        hit = citation_to_hit(c, hits)
        if hit is None:
            unmapped.append(c)
        else:
            passages.append(str(hit.get("text") or ""))
    return passages, unmapped


def expanded_cited_passages(
    citations: list[str], pool: list[dict[str, Any]],
    hits: list[dict[str, Any]], supplied: list[dict[str, Any]],
) -> tuple[list[str], list[str]]:
    """`cited_passages` for an expanded streamed final, with `judging.evidence_for_expanded_citations`'s
    join: a `[n]` naming an added excerpt reads it alone; a pooled cite reads the pool hit plus
    (bare) its added excerpts, its own chunk once; an unpooled cite reads its added excerpts, or is
    unmapped without any."""
    passages: list[str] = []
    unmapped: list[str] = []
    for c in citations:
        cite, slot = _split_citation(c)
        added = _expansion_added(cite, hits, supplied, pool)
        exact = [item for item in added if item["index"] == slot]
        hit = citation_to_hit(c, pool)
        if exact:
            chosen = exact
        elif hit is not None:
            passages.append(str(hit.get("text") or ""))
            pooled_id = hit.get("chunk_id")
            chosen = [] if slot is not None else [
                item for item in added
                if not isinstance(pooled_id, str) or hits[item["index"] - 1].get("chunk_id") != pooled_id
            ]
        else:
            chosen = added if slot is None else []
            if not chosen:
                unmapped.append(c)
        passages.extend(str(item.get("text") or "") for item in chosen)
    return passages, unmapped


def judge_evidence(passages: list[str], max_chars: int) -> tuple[str | None, int, bool]:
    """(evidence text, characters before any cut, whether anything was cut) for `max_chars`;
    the text is None when the row cannot be judged (fewer than rule 1's characters, or a cut
    passage left with none)."""
    whole = PASSAGE_SEPARATOR.join(passages)
    if len(whole) <= max_chars:
        return whole, len(whole), False
    if max_chars < RULE_1_EVIDENCE_CHARS:
        return None, len(whole), True
    room = max_chars - len(PASSAGE_SEPARATOR) * (len(passages) - 1)
    kept: dict[int, str] = {}
    left, remaining = room, len(passages)
    for i in sorted(range(len(passages)), key=lambda i: len(passages[i])):
        if len(passages[i]) > left // remaining:
            break
        kept[i] = passages[i]
        left -= len(passages[i])
        remaining -= 1
    share = (left - remaining * len(CUT_MARKER)) // remaining
    if share < 1:
        return None, len(whole), True
    shown = [kept[i] if i in kept else passages[i][:share] + CUT_MARKER for i in range(len(passages))]
    return PASSAGE_SEPARATOR.join(shown), len(whole), True
