"""Re-judge stored answers under evidence rules 1 and 2 and print counts only.

`python -m mainframe_rag.eval.judge_rule_compare --report REPORT` reads an answer-eval report
written with `--keep-evidence-text` (private) and judges each eligible answer twice with the L2
faithfulness judge, the served reasoning model from the environment's settings: once on rule 1's
evidence (the joined cited excerpts cut to their first 6,000 characters) and once on rule 2's
(`eval.judge_evidence`, bounded by `LLM_MAX_MODEL_LEN`). Both judgements see the same answer and
the same cited excerpts (the packed excerpts the answer's citation lines name), so the evidence
rule is the only difference. stdout is one JSON object of counts; no answer, excerpt or judge
reply text is printed. Exit 0 printed; 2 refused before any judge call."""
from __future__ import annotations

import argparse
import json
import sys
from collections import Counter
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from mainframe_rag.eval.judge_evidence import judge_evidence, judge_evidence_max_chars
from mainframe_rag.eval.judging import (
    JUDGE_MAX_EVIDENCE_CHARS,
    _bounded_evidence,
    judge_chat,
    judge_messages,
    parse_judge_label,
)

NO_EVIDENCE_TEXT = ("judge-rule comparison: the report holds no evidence text; rerun the answer "
                    "eval with --keep-evidence-text")
UNREADABLE = "judge-rule comparison: the report is not a readable answer-eval report"


def cited_texts(row: dict[str, Any]) -> list[str] | None:
    """The kept text of every excerpt the answer cited, in packed order; None without text."""
    meta, texts = row.get("supplied_evidence_meta"), row.get("supplied_evidence_text")
    if not isinstance(meta, list) or not isinstance(texts, list):
        return None
    by_index = {t.get("index"): t.get("text") for t in texts if isinstance(t, dict)}
    cited = [m.get("index") for m in meta if isinstance(m, dict) and m.get("cited") is True]
    out = [by_index.get(index) for index in cited]
    return None if any(not isinstance(text, str) for text in out) else [str(t) for t in out]


def _eligible(row: Any) -> bool:
    """The L2 judge's rows: an LLM-path answer row with citations and no failure."""
    return (isinstance(row, dict) and row.get("path") == "llm"
            and row.get("expected_behavior") == "answer" and bool(row.get("citations"))
            and not row.get("failures") and isinstance(row.get("answer"), str))


def compare(rows: list[dict[str, Any]], client: Any, window_tokens: int) -> dict[str, Any]:
    """Counts of the two rules' labels on the same answers."""
    changed: Counter[str] = Counter()
    counts = {"answers": 0, "judged_both": 0, "verdicts_equal": 0, "old_rule_cut": 0,
              "new_rule_unjudged": 0, "judge_errors": 0}
    for row in rows:
        texts = cited_texts(row)
        if not texts:
            continue
        counts["answers"] += 1
        answer = row["answer"]
        old = _bounded_evidence(texts)
        counts["old_rule_cut"] += len("\n\n---\n\n".join(texts)) > JUDGE_MAX_EVIDENCE_CHARS
        new, _chars, _cut = judge_evidence(texts, judge_evidence_max_chars(window_tokens, answer))
        if new is None:
            counts["new_rule_unjudged"] += 1
            continue
        try:
            labels = [parse_judge_label(judge_chat(client, judge_messages(answer, ev)).content)
                      for ev in (old, new)]
        except Exception:  # noqa: BLE001 — counted, never printed: replies may quote the excerpts
            counts["judge_errors"] += 1
            continue
        counts["judged_both"] += 1
        if labels[0] == labels[1]:
            counts["verdicts_equal"] += 1
        else:
            changed[f"{labels[0]}->{labels[1]}"] += 1
    return {**counts, "verdicts_changed": dict(sorted(changed.items()))}


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--report", type=Path, required=True,
                        help="answer-eval JSON report written with --keep-evidence-text")
    args = parser.parse_args(argv)
    try:
        report = json.loads(args.report.read_text(encoding="utf-8"))
        results = report["results"]
        keep = report.get("params", {}).get("keep_evidence_text")
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        print(UNREADABLE, file=sys.stderr)
        return 2
    if keep is not True or not isinstance(results, list):
        print(NO_EVIDENCE_TEXT, file=sys.stderr)
        return 2

    from mainframe_rag.agent.answer import HttpxLLMClient
    from mainframe_rag.config import load_settings

    settings = load_settings()
    client = HttpxLLMClient(settings)
    try:
        result = compare([r for r in results if _eligible(r)], client, int(settings.llm_max_model_len))
    finally:
        client.close()
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
