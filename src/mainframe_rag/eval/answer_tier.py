"""Harness L2, answer tier: citation precision/recall, faithfulness judge, truncation rate and
syntax-shape compliance on the live stack (L4 adds relevance). Measurements: docs/eval.md section 4.

Structural FAILs gate; rates are trend data (sampling is not run-deterministic). No retries:
/v1/answer is single-shot. Live stack only, never under plain pytest or a PR gate."""

from __future__ import annotations

import json
import logging
import re
import sys
from collections import Counter
from collections.abc import Callable
from pathlib import Path
from typing import Any

from mainframe_rag.eval.answers import (
    AnswerCapture,
    ResponseJoin,
    answer_completeness,
    failure_bucket,
    inferred_index_off_gold,
    run_query,
    select_sample,
    why_mode,
)
from mainframe_rag.eval.judge_evidence import (
    JUDGE_EVIDENCE_RULE,
    UNJUDGED_REASON,
    cited_passages,
    expanded_cited_passages,
    judge_evidence,
    judge_evidence_max_chars,
    rule_label,
)
from mainframe_rag.eval.judging import (
    INLINE_CITE_RE,
    JUDGE_LABELS,
    RELEVANCE_LABELS,
    JudgeError,
    cited_doc_ids,
    expansion_citation_excerpts,
    judge_chat,
    judge_messages,
    parse_judge_label,
    parse_relevance_label,
    precision_recall,
    relevance_messages,
)


class _AlertCapture(logging.Handler):
    """Buffers 'agent' finish_reason != stop alerts by request_id; buffered responses omit
    finish_reason."""

    def __init__(self) -> None:
        super().__init__(level=logging.WARNING)
        self.alerts: dict[str, str] = {}

    def emit(self, record: logging.LogRecord) -> None:
        try:
            payload = json.loads(record.getMessage())
        except json.JSONDecodeError:
            return
        if payload.get("action") == "answer_alert" and payload.get("alert") == "finish_reason_non_stop":
            rid = str(payload.get("request_id") or "")
            if rid:
                self.alerts[rid] = str(payload.get("finish_reason") or "non-stop")


def syntax_check(pattern: str, body: str, script: str | None) -> bool:
    """True when the answer (or its fenced script) matches the syntax-shape gold. An invalid
    pattern raises JudgeError: it must gate loudly, never silently pass."""
    try:
        rx = re.compile(pattern)
    except re.error as exc:
        raise JudgeError(f"invalid syntax_pattern {pattern!r}: {exc}") from exc
    hay = f"{body}\n{script or ''}"
    return rx.search(hay) is not None


def summarize_l2(results: list[dict[str, Any]]) -> dict[str, Any]:
    """Aggregate L2 rows: rates are trend data, structural fails gate."""
    judged = [r for r in results if r.get("verdict") in ("pass", "fail")]
    answer_llm = [
        r for r in judged
        if r["expected_behavior"] == "answer" and r.get("path") == "llm"
    ]
    syntax_rows = [r for r in answer_llm if r.get("query_class") == "syntax"]

    def rate(num: int, den: int) -> float | None:
        return round(num / den, 4) if den else None

    precs = [r["citation_precision"] for r in judged if r.get("citation_precision") is not None]
    recs = [r["citation_recall"] for r in judged if r.get("citation_recall") is not None]
    labels = [r["judge_label"] for r in judged if r.get("judge_label") in JUDGE_LABELS]
    judge_errs = sum(1 for r in judged if r.get("judge_error"))
    # Rows whose cited evidence was assembled for the judge, and those where any of it was cut.
    evidence_rows = [r for r in judged if "judge_evidence_cut" in r]
    relevances = [r["relevance_label"] for r in judged if r.get("relevance_label") in RELEVANCE_LABELS]
    relevance_errs = sum(1 for r in judged if r.get("relevance_error"))
    n_answer = len(answer_llm)
    metrics: dict[str, Any] = {
        "queries": len(results),
        "judged": len(judged),
        "errors": sum(1 for r in results if r.get("verdict") == "error"),
        "structural_fails": sum(1 for r in judged if r["verdict"] == "fail"),
        "answer_llm_n": n_answer,
        "grounded_rate": rate(
            sum(1 for r in answer_llm if r.get("citations") and not r.get("citations_inferred")),
            n_answer,
        ),
        "inferred_citations": sum(1 for r in judged if r.get("citations_inferred")),
        "citation_precision": round(sum(precs) / len(precs), 4) if precs else None,
        "citation_recall": round(sum(recs) / len(recs), 4) if recs else None,
        "truncation_rate": rate(sum(1 for r in answer_llm if r.get("truncated")), n_answer),
        "syntax_compliance": (
            round(sum(1 for r in syntax_rows if r.get("syntax_ok")) / len(syntax_rows), 4)
            if syntax_rows else None
        ),
        "syntax_n": len(syntax_rows),
        "faithfulness": {
            "judged": len(labels),
            "judge_errors": judge_errs,
            **{lbl: rate(sum(1 for l in labels if l == lbl), len(labels)) for lbl in JUDGE_LABELS},
            "evidence_n": len(evidence_rows),
            "evidence_cut": sum(1 for r in evidence_rows if r["judge_evidence_cut"]),
            "unjudged": sum(1 for r in judged if r.get("judge_unjudged")),
        },
        "relevance": {
            "judged": len(relevances),
            "judge_errors": relevance_errs,
            **{
                lbl: rate(sum(1 for l in relevances if l == lbl), len(relevances))
                for lbl in RELEVANCE_LABELS
            },
        },
        "unmapped_citations": sum(len(r.get("unmatched_citations") or []) for r in judged),
        "by_complexity": _by_complexity_truncation(answer_llm, rate),
        "by_class": _by_class_pr(judged),
        "by_failure": _by_failure_histogram(judged),
        "by_why": _by_why(judged),
        "inferred_index_off_gold": sum(1 for r in judged if inferred_index_off_gold(r)),
    }
    metrics["answer_completeness_n"], metrics["answer_completeness"] = answer_completeness(judged)
    # Served state per judged row; mismatches count only rows that opt in with an expected state.
    by_state: Counter[str] = Counter(
        str(r.get("verification_state") or "unknown") for r in judged
    )
    metrics["by_verification_state"] = dict(sorted(by_state.items()))
    metrics["state_mismatches"] = sum(
        1
        for r in judged
        if r.get("expected_verification_state") is not None
        and r.get("verification_state") != r["expected_verification_state"]
    )
    metrics["faithfulness_by_class"] = _faithfulness_by_class(judged, rate)
    return metrics


def _faithfulness_by_class(
    judged: list[dict[str, Any]], rate: Callable[[int, int], float | None]
) -> dict[str, dict[str, Any]]:
    """Faithfulness label shares per query class; advisory, never a runtime proof."""
    out: dict[str, dict[str, Any]] = {}
    for cls in sorted({str(r.get("query_class") or "unknown") for r in judged}):
        rows = [r for r in judged if str(r.get("query_class") or "unknown") == cls]
        labels = [r["judge_label"] for r in rows if r.get("judge_label") in JUDGE_LABELS]
        out[cls] = {
            "judged": len(labels),
            **{
                lbl: rate(sum(1 for lbl_ in labels if lbl_ == lbl), len(labels))
                for lbl in JUDGE_LABELS
            },
        }
    return out


def _by_why(judged: list[dict[str, Any]]) -> dict[str, int]:
    hist: dict[str, int] = {}
    for r in judged:
        mode = why_mode(r)
        hist[mode] = hist.get(mode, 0) + 1
    return dict(sorted(hist.items()))


def _by_class_pr(judged: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Mean P/R per query class over rows that carry the metric."""
    precs: dict[str, list[float]] = {}
    recs: dict[str, list[float]] = {}
    ns: dict[str, int] = {}
    for r in judged:
        cls = str(r.get("query_class") or "unknown")
        ns[cls] = ns.get(cls, 0) + 1
        if r.get("citation_precision") is not None:
            precs.setdefault(cls, []).append(r["citation_precision"])
        if r.get("citation_recall") is not None:
            recs.setdefault(cls, []).append(r["citation_recall"])
    out: dict[str, dict[str, Any]] = {}
    for cls in sorted(ns):
        out[cls] = {
            "n": ns[cls],
            "citation_precision": (
                round(sum(precs[cls]) / len(precs[cls]), 4) if cls in precs else None
            ),
            "citation_recall": (
                round(sum(recs[cls]) / len(recs[cls]), 4) if cls in recs else None
            ),
        }
    return out


def _by_failure_histogram(judged: list[dict[str, Any]]) -> dict[str, int]:
    hist: dict[str, int] = {}
    for r in judged:
        for f in r.get("failures") or []:
            bucket = failure_bucket(f)
            hist[bucket] = hist.get(bucket, 0) + 1
    return dict(sorted(hist.items()))


def _by_complexity_truncation(
    answer_llm: list[dict[str, Any]], rate: Any
) -> dict[str, dict[str, int | float | None]]:
    groups: dict[str, list[dict[str, Any]]] = {}
    for row in answer_llm:
        groups.setdefault(row.get("query_complexity") or "unknown", []).append(row)
    return {
        complexity: {
            "n": len(crows),
            "truncated": sum(1 for r in crows if r.get("truncated")),
            "truncation_rate": rate(sum(1 for r in crows if r.get("truncated")), len(crows)),
        }
        for complexity, crows in sorted(groups.items())
    }


def gate_l2(metrics: dict[str, Any]) -> tuple[str, list[str]]:
    """Structural gate: only fails and judge/request errors hold the verdict; rates never do."""
    reasons: list[str] = []
    if metrics["structural_fails"]:
        reasons.append(f"{metrics['structural_fails']} structural failure(s)")
    if metrics["errors"]:
        reasons.append(f"{metrics['errors']} request error(s)")
    if metrics["faithfulness"]["judge_errors"]:
        reasons.append(f"{metrics['faithfulness']['judge_errors']} faithfulness judge error(s)")
    if metrics["relevance"]["judge_errors"]:
        reasons.append(f"{metrics['relevance']['judge_errors']} relevance judge error(s)")
    return ("hold" if reasons else "pass"), reasons


def write_summary(path: Path, results: list[dict[str, Any]], metrics: dict[str, Any]) -> None:
    f = metrics["faithfulness"]
    lines: list[str] = [
        "# Harness L2 — answer tier",
        "",
        f"- queries: {metrics['queries']} (judged {metrics['judged']}, errors {metrics['errors']})",
        (
            f"- citation pool depth: {metrics.get('pool_depth')} (sibling /v1/search hits, "
            "the answer's answer_hit_limit; older records used 8)"
        ),
        f"- grounded rate: {metrics['grounded_rate']} (n={metrics['answer_llm_n']} LLM-path answers)",
        (
            f"- answer completeness (gold in pool): {metrics.get('answer_completeness')} "
            f"(n={metrics.get('answer_completeness_n')}: answer rows whose expected docs were "
            "retrieved; share whose validated citations cover all of them)"
        ),
        (
            "- citation precision/recall (doc-level): "
            f"{metrics['citation_precision']} / {metrics['citation_recall']}  "
            "(precision: mean over rows with ≥1 citation; recall: over all answer rows "
            "with gold, zero cites = 0 — recall is the stricter half)"
        ),
        f"- truncation rate: {metrics['truncation_rate']} (non-stop finishes, from the app's alert logs)",
        (
            "- by complexity (served query complexity from the answer log line; "
            "unknown = rows without the join): "
            + ", ".join(
                f"{complexity} {block['truncated']}/{block['n']} ({block['truncation_rate']})"
                for complexity, block in (metrics.get("by_complexity") or {}).items()
            )
        ),
        (
            f"- syntax compliance: {metrics['syntax_compliance']} (n={metrics['syntax_n']})  "
            "(keyword-presence gold: the construct was NAMED, not that valid syntax was produced)"
        ),
        (
            f"- faithfulness: entailed {f['entailed']}, neutral {f['neutral']}, "
            f"contradiction {f['contradiction']} (judged {f['judged']}, judge errors {f['judge_errors']})"
        ),
        (
            f"- judge evidence: rule {rule_label(metrics.get('judge_evidence_rule'))}, cut on "
            f"{f.get('evidence_cut')} of {f.get('evidence_n')} judged answers (records without a "
            "rule cut it at 6,000 characters)"
        ),
        (
            f"- judge evidence not judged: {f.get('unjudged')} answers whose cited evidence does not "
            "fit the judge's window (out of the faithfulness rates)"
        ),
        f"- structural fails: {metrics['structural_fails']} (gates), unmapped citations: {metrics['unmapped_citations']} (each fails its row)",
        "- by class P/R (means over rows carrying the metric): "
        + ", ".join(
            f"{cls} n={b['n']} P/R {b['citation_precision']}/{b['citation_recall']}"
            for cls, b in (metrics.get("by_class") or {}).items()
        ),
        "- by failure: "
        + ", ".join(
            f"{bucket} x{count}" for bucket, count in (metrics.get("by_failure") or {}).items()
        ),
        "- by citation WHY mode: "
        + ", ".join(
            f"{mode} x{count}" for mode, count in (metrics.get("by_why") or {}).items()
        )
        + f"; inferred indices off gold: {metrics.get('inferred_index_off_gold')}",
        "",
    ]
    fails = [r for r in results if r.get("verdict") in ("fail", "error")]
    if fails:
        lines.append("## Failures")
        for r in fails:
            lines.append(f"### {r['id']} ({r['verdict']}, {r['expected_behavior']})")
            lines.append(f"- query: {r['query']}")
            for failure in r.get("failures") or []:
                lines.append(f"- FAIL: {failure}")
            if r.get("judge_error"):
                lines.append(f"- judge error: {r['judge_error']}")
            if r.get("syntax_ok") is False:
                lines.append(f"- syntax pattern missed: {r.get('syntax_pattern')}")
            if r.get("citations") is not None:
                lines.append(f"- citations: {r['citations']}")
            lines.append("")
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def apply_l2_measurements(
    row: dict[str, Any],
    entry: dict[str, Any],
    hits: list[dict[str, Any]],
    alerts: dict[str, str],
    expansion: ResponseJoin | None = None,
) -> None:
    """Attach L2 measurements to one row, failing it closed on an unmapped validated citation
    (P/R over a broken join) or a missing request_id on an LLM row (truncation unmeasured).
    With `expansion`, an unpooled citation is grounded only by `expansion_citation_excerpts`."""
    rid = row.get("request_id")
    if row.get("path") == "llm":
        if rid is None:
            row["truncated"] = None
            row.setdefault("failures", []).append("truncation unverifiable: response had no request_id")
            row["verdict"] = "fail"
        else:
            row["truncated"] = str(rid) in alerts

    cited, unmatched = cited_doc_ids(row.get("citations") or [], hits)
    if (
        unmatched and expansion is not None
        and expansion.hits is not None and expansion.supplied is not None
    ):
        added: list[str] = []
        for citation in unmatched:
            excerpts = expansion_citation_excerpts(
                citation, expansion.hits, expansion.supplied, hits)
            if excerpts:
                added.append(citation)
                cited.update(str(item["doc_id"]) for item in excerpts)
        if added:
            unmatched = [c for c in unmatched if c not in added]
            row["expansion_citations"] = added
    row["cited_doc_ids"] = sorted(cited)
    row["unmatched_citations"] = unmatched
    gold = set(entry.get("expected_doc_ids") or [])
    if row["expected_behavior"] == "answer" and gold:
        prec, rec = precision_recall(cited, gold)
        row["citation_precision"] = prec
        row["citation_recall"] = rec
    if unmatched and row.get("path") == "llm":
        row.setdefault("failures", []).append(
            f"{len(unmatched)} validated citation(s) not in the fetched hit set: {unmatched}"
        )
        row["verdict"] = "fail"

    # Validated citations over a vacuous body would show healthy P/R over zero substance;
    # script answers carry substance in code, abstentions are judged by the refusal verdict.
    if (
        row.get("path") == "llm"
        and row.get("expected_behavior") == "answer"
        and (row.get("citations") or [])
        and not row.get("script")
        and not INLINE_CITE_RE.sub("", row.get("answer") or "").strip()
    ):
        row.setdefault("failures", []).append(
            "answer body has no substantive prose outside citations: "
            "validated citations over a vacuous body"
        )
        row["verdict"] = "fail"

    # Syntax gold on LLM rows with real model text only (zero-hits already fails structurally).
    pattern = entry.get("syntax_pattern")
    if pattern and row.get("path") == "llm" and not row.get("failures"):
        row["syntax_pattern"] = pattern
        try:
            row["syntax_ok"] = syntax_check(pattern, row.get("answer") or "", row.get("script"))
            if not row["syntax_ok"]:
                row.setdefault("failures", []).append(f"syntax pattern missed: {pattern}")
                row["verdict"] = "fail"
        except JudgeError as exc:
            row["syntax_ok"] = None
            row.setdefault("failures", []).append(str(exc))
            row["verdict"] = "fail"


def run_l2(
    entries: list[dict[str, Any]],
    max_queries: int | None,
    judge_enabled: bool = True,
    relevance_enabled: bool = False,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Live run: sibling /v1/search pool, /v1/answer per entry, then the L2 measurements.
    Returns (rows, metrics); `relevance_enabled` adds the L4 relevance judge."""
    from fastapi.testclient import TestClient

    import mainframe_rag.agent.app as app_mod
    from mainframe_rag.agent.answer import HttpxLLMClient
    from mainframe_rag.config import load_settings

    settings = load_settings()
    # The in-process app's own retrieval depth; with candidate selection on, a selected hit
    # ranked below it is still outside the pool.
    pool_depth = int(settings.answer_hit_limit)
    # The judge is this served model, so its evidence is bounded by the same window.
    window_tokens = int(settings.llm_max_model_len)
    # With expansion on, only the streamed final records which hits expansion added.
    stream = getattr(settings, "answer_expand_enabled", False) is True
    sample = entries if max_queries is None else select_sample(entries, max_queries)
    print(f"[*] harness L2: {len(sample)} of {len(entries)} entries", file=sys.stderr)

    capture = _AlertCapture()
    logging.getLogger("agent").addHandler(capture)
    answers = AnswerCapture()
    logging.getLogger("agent").addHandler(answers)

    judge_client: Any = None
    if judge_enabled:
        judge_client = HttpxLLMClient(settings)

    results: list[dict[str, Any]] = []
    try:
        with TestClient(app_mod.app) as client:
            search_cache: dict[str, list[dict[str, Any]]] = {}

            def hits_for(query: str) -> list[dict[str, Any]]:
                if query not in search_cache:
                    resp = client.post("/v1/search", json={"query": query, "limit": pool_depth})
                    search_cache[query] = (
                        list(resp.json().get("hits", [])) if resp.status_code == 200 else []
                    )
                return search_cache[query]

            for i, entry in enumerate(sample, 1):
                hits = hits_for(entry["query"])
                # L2/L4 stay at the server-default temperature (None): their thresholds
                # were recorded under it.
                join = ResponseJoin() if stream else None
                row = run_query(client, entry, answers.signals, hits, temperature=None,
                                stream=stream, response_join=join)
                if stream and "client_first_token_ms" in row:
                    # The in-process client buffers the stream: its first-token
                    # time is the total time, so neither field is a measurement.
                    row["client_first_token_ms"] = row["decode_tps"] = None
                apply_l2_measurements(row, entry, hits, capture.alerts, join)

                if (
                    judge_client is not None
                    and row.get("path") == "llm"
                    and row["expected_behavior"] == "answer"
                    and row.get("citations")
                    and not row.get("failures")
                ):
                    if join is not None and join.hits is not None and join.supplied is not None:
                        passages, _unmapped = expanded_cited_passages(
                            row["citations"], hits, join.hits, join.supplied)
                    else:
                        passages, _unmapped = cited_passages(row["citations"], hits)
                    evidence, row["judge_evidence_chars"], cut = judge_evidence(
                        passages, judge_evidence_max_chars(window_tokens, row["answer"] or ""))
                    if evidence is None:
                        # No label from less than rule 1's evidence: out of the rates, counted apart.
                        row["judge_unjudged"] = UNJUDGED_REASON
                    else:
                        row["judge_evidence_cut"] = cut
                        try:
                            chat = judge_chat(judge_client, judge_messages(row["answer"], evidence))
                            row["judge_label"] = parse_judge_label(chat.content)
                        except Exception as exc:  # noqa: BLE001 — judge infra fails closed
                            row["judge_error"] = f"{type(exc).__name__}: {exc}"
                            row.setdefault("failures", []).append(
                                f"faithfulness judge failed: {row['judge_error']}")
                            row["verdict"] = "fail"

                if (
                    relevance_enabled
                    and judge_client is not None
                    and row.get("path") == "llm"
                    and row["expected_behavior"] == "answer"
                    and row.get("citations")
                    and not row.get("failures")
                ):
                    try:
                        chat = judge_chat(
                            judge_client, relevance_messages(entry["query"], row["answer"])
                        )
                        row["relevance_label"] = parse_relevance_label(chat.content)
                    except Exception as exc:  # noqa: BLE001 — judge infra fails closed
                        row["relevance_error"] = f"{type(exc).__name__}: {exc}"
                        row.setdefault("failures", []).append(f"relevance judge failed: {row['relevance_error']}")
                        row["verdict"] = "fail"

                results.append(row)
                marker = row.get("verdict", "?").upper()
                extra = ""
                if row.get("judge_label"):
                    extra = f" judge={row['judge_label'][:4]}"
                if row.get("relevance_label"):
                    extra += f" rel={row['relevance_label'][:3]}"
                print(
                    f"[{i:>3}/{len(sample)}] {marker:5s} {row['id']:8s} {row['query'][:52]}{extra}",
                    file=sys.stderr,
                )
                for failure in row.get("failures") or []:
                    print(f"        FAIL {failure}", file=sys.stderr)
    finally:
        logging.getLogger("agent").removeHandler(capture)
        logging.getLogger("agent").removeHandler(answers)
        if judge_client is not None:
            judge_client.close()

    metrics = summarize_l2(results)
    # Per run, so reports at different depths are not compared as like for like.
    metrics["pool_depth"] = pool_depth
    # Records without it judged a 6,000-character prefix of the cited evidence.
    metrics["judge_evidence_rule"] = dict(JUDGE_EVIDENCE_RULE)
    return results, metrics
