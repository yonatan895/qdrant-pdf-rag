#!/usr/bin/env python3
"""Retrieval accuracy eval: recall@k and MRR against a golden set.

Runs the real pipeline (build_embedder, retrieve, a real Qdrant) without the agent HTTP hop. Golden
schema and scoring live in mainframe_rag.eval.datasets / .retrieval; this script owns CLI and label drafting.
Exit codes: 0 green or no gate; 1 regressions or query failures; 2 a requested gate could not be applied
(a skip is not a pass) or a baseline was requested from an unservable collection.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import NotRequired, TypedDict

_REPO = Path(__file__).resolve().parents[1]
if str(_REPO / "src") not in sys.path:
    sys.path.insert(0, str(_REPO / "src"))

from mainframe_rag.config import load_settings
from mainframe_rag.eval.datasets import (
    GENERATED_BASELINE_REFUSAL,
    DatasetError,
    default_retrieval_paths,
    has_generated_entries,
    load_golden,
    require_rc_for_collection,
    require_rc_for_golden,
)
from mainframe_rag.eval.retrieval import (
    EVAL_ABSOLUTE_GATED_METRICS,
    EVAL_GATED_METRICS,
    _finite_number,
    _get,
    check_baseline,
    evaluate,
    refuse_generated_report_path,
    summary_markdown,
    text_free_report,
    update_baseline,
    write_generated_report,
)
from mainframe_rag.manifest import write_run_manifest


class _LabelDraft(TypedDict):
    query: str
    expected_doc_ids: list[str]
    note: str
    expected_heading: NotRequired[str]


def label_draft(collection: str, settings, docs: int) -> list[_LabelDraft]:
    """Draft entries from collection payload (identifier and heading-topic queries per doc); humans edit
    the queries, the expectations are payload facts."""
    from qdrant_client import QdrantClient

    client = QdrantClient(
        url=settings.qdrant_url, api_key=settings.qdrant_api_key,
        timeout=settings.qdrant_timeout_s,
    )
    points, _ = client.scroll(
        collection,
        limit=docs,
        with_payload=["doc_id", "title", "heading_path", "message_ids"],
    )
    drafts: list[_LabelDraft] = []
    for point in points:
        payload = point.payload or {}
        doc_id = str(payload.get("doc_id") or "")
        title = str(payload.get("title") or "")
        heading = str(payload.get("heading_path") or "")
        if not doc_id:
            continue
        drafts.append({"query": doc_id, "expected_doc_ids": [doc_id], "note": f"title: {title[:60]}"})
        for msg in list(payload.get("message_ids") or [])[:1]:
            drafts.append({
                "query": str(msg), "expected_doc_ids": [doc_id],
                "note": f"message id in {title[:50]}",
            })
        leaf = heading.split(">")[-1].strip()
        if leaf:
            drafts.append({
                "query": leaf, "expected_doc_ids": [doc_id],
                "expected_heading": leaf.lower(),
                "note": f"heading of {title[:50]} - EDIT the query to read naturally",
            })
    seen, unique = set(), []
    for d in drafts:
        if d["query"].lower() not in seen:
            seen.add(d["query"].lower())
            unique.append(d)
    return unique


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--suite", choices=("dev", "paraphrase"), default="dev", help="dataset/baseline defaults (default: dev)")
    parser.add_argument("--golden", type=Path, default=None, help="override the suite golden JSONL path")
    parser.add_argument("--out", type=Path, default=None, help="write the JSON report here")
    parser.add_argument("--summary", type=Path, default=None, help="write a markdown table here")
    parser.add_argument("--check", type=Path, nargs="?", const=True, default=None, help="require a gate against PATH, or the suite/mode baseline when bare (when omitted: gate only if the default exists)")
    parser.add_argument("--no-check", action="store_true", help="disable baseline gating entirely")
    parser.add_argument("--update-baseline", type=Path, nargs="?", const=True, default=None, help="record a baseline at PATH, or the suite/mode default when bare")
    parser.add_argument(
        "--label-draft", action="store_true",
        help="draft golden entries from collection payload instead of scoring",
    )
    parser.add_argument("--docs", type=int, default=40, help="label-draft: docs to sample")
    parser.add_argument("--rerank", action="store_true", help="enable cross-encoder reranking")
    args = parser.parse_args(argv)
    if args.check and args.update_baseline:
        parser.error("--check and --update-baseline are mutually exclusive")
    if args.check and (args.no_check or args.label_draft):
        parser.error("--check cannot be combined with --no-check or --label-draft")

    settings = load_settings()
    golden_default, baseline_default = default_retrieval_paths(settings.embed_mode, args.suite)
    if args.golden is None:
        args.golden = golden_default
        # True is a bare operation flag; resolve after Settings normalization, keep explicit Paths.
    if args.check is True:
        args.check = baseline_default
    if args.update_baseline is True:
        args.update_baseline = baseline_default
    try:
        # The frozen holdout and the real-corpus collection are RC-only instruments.
        require_rc_for_golden([args.golden])
        require_rc_for_collection(settings.qdrant_collection)
    except DatasetError as exc:
        print(f"FAIL: {exc}", file=sys.stderr)
        return 2
    if args.rerank:
        settings = settings.model_copy(update={"rerank_enabled": True})
    if args.label_draft:
        drafts = label_draft(settings.qdrant_collection, settings, args.docs)
        for d in drafts:
            print(json.dumps(d, ensure_ascii=False))
        return 0

    try:
        entries = load_golden(args.golden)
    except DatasetError as exc:
        print(f"FAIL: {exc}", file=sys.stderr)
        return 2
    if args.update_baseline and has_generated_entries(entries):
        print(f"FAIL: {GENERATED_BASELINE_REFUSAL}", file=sys.stderr)
        return 2
    generated = has_generated_entries(entries)
    if generated:
        # Refuse a git-trackable report path before any query runs.
        for report_path in (args.out, args.summary):
            refusal = refuse_generated_report_path(report_path)
            if refusal:
                print(f"FAIL: {refusal}", file=sys.stderr)
                return 2
    report = evaluate(entries, settings)
    if generated:
        report = text_free_report(report)
    servable = report["representation"]["servable"]
    if args.update_baseline and not servable:
        print(
            "FAIL: refusing to record a baseline from a collection the agent would not serve "
            f"(representation outcome {report['representation']['outcome']!r})",
            file=sys.stderr,
        )
        return 2

    baseline = None
    regressions: list[str] = []
    check_path = args.check
    if check_path is None and not args.no_check and not args.update_baseline:
        # A missing mode-keyed baseline warns, never gates.
        candidate = baseline_default
        if candidate.exists():
            check_path = candidate
        else:
            print(f"warn: no baseline for embed_mode={settings.embed_mode} ({candidate}); nothing gated", file=sys.stderr)
    gate_skipped = False
    if check_path is not None and not servable:
        print(
            "warn: the collection is not servable under these settings (representation outcome "
            f"{report['representation']['outcome']!r}); the requested gate cannot be applied — "
            "exit 2 so a skip cannot read as pass",
            file=sys.stderr,
        )
        gate_skipped = True
    elif check_path is not None:
        if not check_path.exists():
            print(
                f"warn: baseline {check_path} missing; the requested gate cannot be applied — "
                "exit 2 so a missing gate cannot read as pass",
                file=sys.stderr,
            )
            gate_skipped = True
        else:
            baseline = json.loads(check_path.read_text(encoding="utf-8"))
            meta = baseline.get("_meta") or {}
            if meta.get("embed_mode") and meta["embed_mode"] != settings.embed_mode:
                print(
                    f"warn: baseline embed_mode={meta['embed_mode']} but this run is {settings.embed_mode}; "
                    "the numbers are not comparable; skipping gate — exit 2",
                    file=sys.stderr,
                )
                baseline = None
                gate_skipped = True
            if meta.get("collection") and meta["collection"] != settings.qdrant_collection:
                print(
                    f"warn: baseline collection {meta['collection']!r} != run collection "
                    f"{settings.qdrant_collection!r}; skipping gate (different corpora) — "
                    "exit 2 so a skip cannot read as pass (issue #159)",
                    file=sys.stderr,
                )
                baseline = None
                gate_skipped = True
            else:
                regressions = check_baseline(report, baseline)
                if baseline is not None and not regressions and not any(
                    _finite_number(_get(baseline, key))
                    for key in (*EVAL_GATED_METRICS, *EVAL_ABSOLUTE_GATED_METRICS)
                ):
                    regressions.append("baseline has no applicable comparison rule; requested gate unavailable")
                    gate_skipped = True
    if args.update_baseline and report["failures"] > 0:
        # Only the baseline write is refused; the report and manifest still record the failed run.
        print(
            "FAIL: refusing to record a baseline from a run with query "
            f"failures ({report['failures']} failed)",
            file=sys.stderr,
        )
    elif args.update_baseline:
        update_baseline(report, args.update_baseline)
        print(f"baseline written to {args.update_baseline}", file=sys.stderr)

    if check_path is None:
        gate_status = "not_requested"
    elif gate_skipped:
        gate_status = "skipped"
    elif regressions or report["failures"] > 0:
        gate_status = "failed"
    else:
        gate_status = "passed"
    report["gate"] = {"status": gate_status, "problems": regressions}
    summary = summary_markdown(report, baseline)
    summary += f"\n\nGate: {gate_status} (ungated diagnostics are not acceptance).\n"
    print(summary, file=sys.stderr)
    payload = json.dumps(report, indent=2, ensure_ascii=False)
    try:
        if args.summary:
            if generated:
                write_generated_report(args.summary, summary)
            else:
                args.summary.parent.mkdir(parents=True, exist_ok=True)
                args.summary.write_text(summary)
        if args.out:
            if generated:
                write_generated_report(args.out, payload + "\n")
            else:
                args.out.parent.mkdir(parents=True, exist_ok=True)
                args.out.write_text(payload + "\n")
    except OSError as exc:
        if not generated:
            raise
        print(f"FAIL: {exc}", file=sys.stderr)
        return 2
    if not args.out:
        print(payload)

    try:
        metrics = {
            k: report[k]
            for k in (
                "n", "scored", "gate", "failures", "recall@1", "recall@3", "recall@5", "mrr",
                "identifier", "nl", "classes", "abstain", "must_not", "page",
            )
            if k in report
        }
        if (report.get("passage") or {}).get("checked"):
            metrics["passage"] = report["passage"]
        manifest = write_run_manifest("eval", settings, metrics)
        print(
            f"run manifest appended to evals/runs/eval_runs.jsonl (sha={manifest['git_sha'][:8]})",
            file=sys.stderr,
        )
    except Exception as exc:  # noqa: BLE001
        print(f"warn: failed to append run manifest: {exc}", file=sys.stderr)

    if regressions and not gate_skipped:
        print("REGRESSIONS:", file=sys.stderr)
        for r in regressions:
            print(f"  {r}", file=sys.stderr)
        return 1
    if report["failures"] > 0:
        return 1
    if gate_skipped:
        # A requested gate that could not be applied is not a pass.
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
