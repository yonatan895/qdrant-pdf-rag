"""CI by workflow and job, from saved GitHub Actions API responses.

Reads files only; it makes no network call. The epilog of --help prints the
read-only gh api commands that save the inputs:

- <dir>/runs/*.jsonl: workflow runs. Each file holds JSON values: either API
  pages (objects with "workflow_runs" and "total_count") or single run objects,
  optionally carrying "listed_of" (the total_count of the query that listed them).
- <dir>/jobs/<run id>.jsonl: the jobs of one run, every attempt (filter=all), as
  API pages (objects with "jobs") or single job objects.

The report counts runs, failures, cancellations and re-runs per workflow and
job; median and 90th-percentile job duration; median queue wait; median seconds
per step with each step's class (set-up, work, wrap-up); runner minutes per
pushed head, overall, by job family and by week; and the time from a push to
its first failed job. A completed run with no jobs file, or a listing shorter
than the API's total, is reported as incomplete, never dropped. Percentiles are
nearest-rank. Output holds ids, names, counts and timings only.
"""

from __future__ import annotations

import argparse
import json
import math
import re
import statistics
import sys
from collections import defaultdict
from collections.abc import Iterator
from datetime import datetime
from pathlib import Path
from typing import Any

FETCH_COMMANDS = r"""
Saving the inputs (read-only GET requests; set R, SINCE and D first):

  R=OWNER/REPO SINCE=2026-11-10 DAYS=30 D=ci-profile-input
  mkdir -p "$D/runs" "$D/jobs"
  # Runs, one query per workflow and day (a filtered query lists at most 1,000).
  for wf in $(gh api "repos/$R/actions/workflows?per_page=100" --jq '.workflows[].id'); do
    d=0
    while [ "$d" -lt "$DAYS" ]; do
      day=$(date -u -d "$SINCE + $d day" +%F)
      [ -f "$D/runs/$wf-$day.jsonl" ] && { d=$((d + 1)); continue; }
      gh api --paginate "repos/$R/actions/workflows/$wf/runs?per_page=100&created=$day" \
        --jq '.total_count as $t | .workflow_runs[] | {id, workflow_id, name, path, event, head_branch, head_sha, run_attempt, status, conclusion, created_at, run_started_at, updated_at, listed_of: $t}' \
        > "$D/runs/$wf-$day.part" && mv "$D/runs/$wf-$day.part" "$D/runs/$wf-$day.jsonl"
      d=$((d + 1))
    done
  done
  # Jobs with their steps, every attempt, for each completed run that was not skipped.
  cat "$D"/runs/*.jsonl | jq -r 'select(.status == "completed" and .conclusion != "skipped") | .id' |
  while read -r id; do
    [ -f "$D/jobs/$id.jsonl" ] && continue
    # The hourly API limit is shared: wait while fewer than 1,500 calls remain, and keep to about 20 a minute.
    while [ "$(gh api rate_limit --jq .resources.core.remaining)" -lt 1500 ]; do sleep 300; done
    sleep 3
    gh api --paginate "repos/$R/actions/runs/$id/jobs?per_page=100&filter=all" \
      --jq '.jobs[] | {id, run_id, run_attempt, name, status, conclusion, created_at, started_at, completed_at, labels, steps: [.steps[]? | {name, number, status, conclusion, started_at, completed_at}]}' \
      > "$D/jobs/$id.part" && mv "$D/jobs/$id.part" "$D/jobs/$id.jsonl"
  done

The jobs step costs one call per run (thousands for a month). A workflow with very many short runs can be
sampled instead (fetch every Nth run) and left out of the per-head figures with --exclude-workflow.
A completed run without a jobs file is reported as incomplete: fetch it or state the gap.
The --jq filters keep no commit message and no account detail.
"""

# Events whose runs belong to the commit that was pushed. Runs of other events
# (schedule, workflow_run, issue_comment, dispatch) carry the default branch's head
# and are reported as totals of their own.
PUSH_EVENTS = frozenset({"push", "pull_request", "pull_request_target"})

# Step classes, by case-insensitive substring of the step name; everything else is work.
SETUP_MARKERS = (
    "set up job",
    "check out",
    "actions/checkout",
    "actions/setup-",
    "actions/cache",
    "prepare",
    "install",
    "download",
    "docker pull",
    "fetch",
    "verify prepared",
    "github_path",
    "login",
)
WRAPUP_MARKERS = ("complete job", "retain", "upload")

_MATRIX_SUFFIX = re.compile(r"\s*\([^()]*\)\s*$")


def step_class(name: str) -> str:
    """Return 'setup', 'wrapup' or 'work' for a step name."""
    low = name.lower()
    if low.startswith("post ") or any(m in low for m in WRAPUP_MARKERS):
        return "wrapup"
    if any(m in low for m in SETUP_MARKERS):
        return "setup"
    return "work"


def job_family(name: str) -> str:
    """A job name without its trailing matrix label: 'unit (3/8)' becomes 'unit'."""
    return _MATRIX_SUFFIX.sub("", name) or name


def _ts(value: str | None) -> datetime | None:
    if not value:
        return None
    return datetime.fromisoformat(value)


def _created(run: dict[str, Any]) -> datetime:
    return datetime.fromisoformat(str(run["created_at"]))


def _secs(start: str | None, end: str | None) -> float | None:
    a, b = _ts(start), _ts(end)
    if a is None or b is None:
        return None
    return (b - a).total_seconds()


def median(values: list[float]) -> float | None:
    return statistics.median(values) if values else None


def p90(values: list[float]) -> float | None:
    """Nearest-rank 90th percentile."""
    if not values:
        return None
    ordered = sorted(values)
    return ordered[max(0, math.ceil(0.9 * len(ordered)) - 1)]


def _round(value: float | None, digits: int = 1) -> float | None:
    return None if value is None else round(value, digits)


def _json_values(path: Path) -> Iterator[Any]:
    """Every JSON value in a file: one document, JSON lines, or pages written back to back."""
    text = path.read_text(encoding="utf-8")
    decoder = json.JSONDecoder()
    pos = 0
    while True:
        while pos < len(text) and text[pos].isspace():
            pos += 1
        if pos >= len(text):
            return
        value, pos = decoder.raw_decode(text, pos)
        yield value


def _records(path: Path, page_key: str) -> tuple[list[dict[str, Any]], int | None]:
    """The records of one file, and the largest total the API gave for its query."""
    records: list[dict[str, Any]] = []
    total: int | None = None
    for value in _json_values(path):
        for item in value if isinstance(value, list) else [value]:
            if not isinstance(item, dict):
                continue
            if page_key in item:
                records.extend(r for r in item[page_key] if isinstance(r, dict))
                if isinstance(item.get("total_count"), int):
                    total = max(total or 0, item["total_count"])
            else:
                records.append(item)
                if isinstance(item.get("listed_of"), int):
                    total = max(total or 0, item["listed_of"])
    return records, total


def _distinct_executions(records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """One record per job id, and a job that a later attempt copied unchanged (same
    name, start and end) only once."""
    seen_ids: set[Any] = set()
    seen_spans: set[tuple[Any, Any, Any]] = set()
    kept: list[dict[str, Any]] = []
    for job in sorted(records, key=lambda j: (int(j.get("run_attempt") or 1), str(j.get("id")))):
        span = (job.get("name"), job.get("started_at"), job.get("completed_at"))
        if job.get("id") in seen_ids or (job.get("started_at") and span in seen_spans):
            continue
        seen_ids.add(job.get("id"))
        if job.get("started_at"):
            seen_spans.add(span)
        kept.append(job)
    return kept


def load(
    directory: Path,
) -> tuple[dict[int, dict[str, Any]], dict[int, list[dict[str, Any]]], list[dict[str, Any]]]:
    """Runs by id, jobs by run id, and the listings shorter than their API total."""
    runs: dict[int, dict[str, Any]] = {}
    short: list[dict[str, Any]] = []
    for path in sorted((directory / "runs").glob("*.json*")):
        records, total = _records(path, "workflow_runs")
        if total is not None and len(records) < total:
            short.append({"file": path.name, "listed": len(records), "total": total})
        for run in records:
            kept = runs.get(int(run["id"]))
            if kept is None or int(run.get("run_attempt") or 1) >= int(
                kept.get("run_attempt") or 1
            ):
                runs[int(run["id"])] = run
    jobs: dict[int, list[dict[str, Any]]] = {}
    for path in sorted((directory / "jobs").glob("*.json*")):
        stem = path.name.split(".", 1)[0]
        if stem.isdigit():
            jobs[int(stem)] = _distinct_executions(_records(path, "jobs")[0])
    return runs, jobs, short


def _executed(job: dict[str, Any]) -> float | None:
    """Seconds a job held a runner, or None when it never ran."""
    if job.get("status") != "completed" or job.get("conclusion") == "skipped":
        return None
    secs = _secs(job.get("started_at"), job.get("completed_at"))
    return None if secs is None or secs < 0 else secs


def _workflow_key(run: dict[str, Any]) -> str:
    return str(run.get("path") or run.get("name") or run.get("workflow_id"))


def _family_key(run: dict[str, Any], job: dict[str, Any]) -> str:
    return f"{_workflow_key(run)} :: {job_family(str(job.get('name')))}"


def _new_job_acc() -> dict[str, Any]:
    return {
        "executions": 0,
        "runs": set(),
        "conclusions": defaultdict(int),
        "re_run_executions": 0,
        "success_secs": [],
        "queue_secs": [],
        "runner_secs": 0.0,
        "steps": defaultdict(list),
        "class_secs": defaultdict(float),
        "class_base_secs": 0.0,
    }


def _add_job(acc: dict[str, Any], run_id: int, job: dict[str, Any]) -> None:
    acc["conclusions"][str(job.get("conclusion") or job.get("status"))] += 1
    secs = _executed(job)
    if secs is None:
        return
    acc["executions"] += 1
    acc["runs"].add(run_id)
    acc["runner_secs"] += secs
    if int(job.get("run_attempt") or 1) > 1:
        acc["re_run_executions"] += 1
    queue = _secs(job.get("created_at"), job.get("started_at"))
    if queue is not None and queue >= 0:
        acc["queue_secs"].append(queue)
    if job.get("conclusion") != "success":
        return
    acc["success_secs"].append(secs)
    acc["class_base_secs"] += secs
    for step in job.get("steps") or []:
        step_secs = _secs(step.get("started_at"), step.get("completed_at"))
        if step_secs is None or step_secs < 0 or step.get("conclusion") == "skipped":
            continue
        acc["steps"][str(step.get("name"))].append(step_secs)
        acc["class_secs"][step_class(str(step.get("name")))] += step_secs


def _job_row(acc: dict[str, Any]) -> dict[str, Any]:
    base = acc["class_base_secs"]
    conclusions = dict(acc["conclusions"])
    return {
        "executions": acc["executions"],
        "runs": len(acc["runs"]),
        "conclusions": conclusions,
        "failures": conclusions.get("failure", 0) + conclusions.get("timed_out", 0),
        "cancellations": conclusions.get("cancelled", 0),
        "re_run_executions": acc["re_run_executions"],
        "successes_timed": len(acc["success_secs"]),
        "median_secs": _round(median(acc["success_secs"])),
        "p90_secs": _round(p90(acc["success_secs"])),
        "median_queue_secs": _round(median(acc["queue_secs"])),
        "runner_minutes": _round(acc["runner_secs"] / 60),
        "share_of_success_time": {
            cls: _round(acc["class_secs"].get(cls, 0.0) / base, 3) if base else None
            for cls in ("setup", "work", "wrapup")
        },
        "steps": [
            {
                "name": name,
                "class": step_class(name),
                "count": len(vals),
                "median_secs": _round(median(vals)),
            }
            for name, vals in acc["steps"].items()
        ],
    }


def profile(directory: Path, exclude: frozenset[str] = frozenset()) -> dict[str, Any]:
    """The whole report for one input directory. Runs of an excluded workflow (by path or
    name) are left out of every figure and counted in inputs.excluded_runs."""
    runs, jobs, short = load(directory)
    excluded = {
        rid for rid, r in runs.items() if r.get("path") in exclude or r.get("name") in exclude
    }
    runs = {rid: r for rid, r in runs.items() if rid not in excluded}
    completed = {rid: r for rid, r in runs.items() if r.get("status") == "completed"}
    incomplete = sorted(
        rid for rid, r in completed.items() if r.get("conclusion") != "skipped" and rid not in jobs
    )
    incomplete_by_wf: dict[str, int] = defaultdict(int)
    for rid in incomplete:
        incomplete_by_wf[_workflow_key(runs[rid])] += 1

    workflows: dict[str, dict[str, Any]] = {}
    job_accs: dict[tuple[str, str], dict[str, Any]] = {}
    for rid, run in runs.items():
        key = _workflow_key(run)
        wf = workflows.setdefault(
            key,
            {
                "name": run.get("name"),
                "runs": 0,
                "conclusions": defaultdict(int),
                "re_run_runs": 0,
                "runs_without_jobs": incomplete_by_wf.get(key, 0),
            },
        )
        wf["runs"] += 1
        wf["conclusions"][str(run.get("conclusion") or run.get("status"))] += 1
        if int(run.get("run_attempt") or 1) > 1:
            wf["re_run_runs"] += 1
        for job in jobs.get(rid, []):
            _add_job(job_accs.setdefault((key, str(job.get("name"))), _new_job_acc()), rid, job)
    for wf in workflows.values():
        wf["conclusions"] = dict(wf["conclusions"])
        wf["jobs"] = {}
    for (key, name), acc in sorted(job_accs.items()):
        workflows[key]["jobs"][name] = _job_row(acc)

    return {
        "inputs": {
            "runs": len(runs),
            "excluded_runs": len(excluded),
            "excluded_workflows": sorted(exclude),
            "runs_with_jobs": sum(1 for rid in runs if rid in jobs),
            "runs_not_completed": len(runs) - len(completed),
            "skipped_runs_without_jobs": sum(
                1
                for rid, r in completed.items()
                if r.get("conclusion") == "skipped" and rid not in jobs
            ),
            "incomplete_runs": len(incomplete),
            "incomplete_runs_by_workflow": dict(sorted(incomplete_by_wf.items())),
            "incomplete_run_ids": incomplete,
            "short_listings": short,
            "first_run_created": min(
                (r["created_at"] for r in runs.values() if r.get("created_at")), default=None
            ),
            "last_run_created": max(
                (r["created_at"] for r in runs.values() if r.get("created_at")), default=None
            ),
        },
        "workflows": dict(sorted(workflows.items())),
        "per_head": _per_head(runs, jobs, set(incomplete)),
        "other_events": _other_events(runs, jobs),
        "first_red": _first_red(runs, jobs),
    }


def _head_groups(runs: dict[int, dict[str, Any]]) -> dict[str, list[int]]:
    heads: dict[str, list[int]] = defaultdict(list)
    for rid, run in runs.items():
        if (
            run.get("event") in PUSH_EVENTS
            and run.get("head_sha")
            and run.get("status") == "completed"
        ):
            heads[str(run["head_sha"])].append(rid)
    return heads


def _per_head(
    runs: dict[int, dict[str, Any]], jobs: dict[int, list[dict[str, Any]]], incomplete: set[int]
) -> dict[str, Any]:
    """Runner minutes per pushed head; a head with an incomplete run is counted, not summed."""
    heads = _head_groups(runs)
    totals: list[float] = []
    by_family: dict[str, float] = defaultdict(float)
    heads_with_family: dict[str, int] = defaultdict(int)
    by_week: dict[str, list[float]] = defaultdict(list)
    for rids in heads.values():
        if any(rid in incomplete for rid in rids):
            continue
        minutes = 0.0
        families: set[str] = set()
        for rid in rids:
            for job in jobs.get(rid, []):
                secs = _executed(job)
                if secs is not None:
                    by_family[_family_key(runs[rid], job)] += secs / 60
                    families.add(_family_key(runs[rid], job))
                    minutes += secs / 60
        for fam in families:
            heads_with_family[fam] += 1
        totals.append(minutes)
        year, week, _ = min(_created(runs[rid]) for rid in rids).isocalendar()
        by_week[f"{year}-W{week:02d}"].append(minutes)
    n, total = len(totals), sum(totals)
    return {
        "heads": len(heads),
        "complete_heads": n,
        "heads_with_an_incomplete_run": len(heads) - n,
        "minutes_median": _round(median(totals)),
        "minutes_p90": _round(p90(totals)),
        "minutes_mean": _round(total / n) if n else None,
        "by_job_family": [
            {
                "job": fam,
                "minutes_per_head": _round(mins / n, 2),
                "share": _round(mins / total, 3) if total else None,
                "heads_where_it_ran": heads_with_family[fam],
            }
            for fam, mins in sorted(by_family.items(), key=lambda kv: -kv[1])
        ],
        "by_week": [
            {
                "week": week,
                "heads": len(vals),
                "minutes_median": _round(median(vals)),
                "minutes_p90": _round(p90(vals)),
                "minutes_total": _round(sum(vals)),
            }
            for week, vals in sorted(by_week.items())
        ],
    }


def _other_events(
    runs: dict[int, dict[str, Any]], jobs: dict[int, list[dict[str, Any]]]
) -> list[dict[str, Any]]:
    """Runner minutes of runs that do not belong to a pushed head, by workflow and event."""
    rows: dict[tuple[str, str], dict[str, Any]] = {}
    for rid, run in runs.items():
        if run.get("event") in PUSH_EVENTS:
            continue
        key = (_workflow_key(run), str(run.get("event")))
        row = rows.setdefault(
            key, {"workflow": key[0], "event": key[1], "runs": 0, "runs_with_jobs": 0, "secs": 0.0}
        )
        row["runs"] += 1
        if rid in jobs:
            row["runs_with_jobs"] += 1
            row["secs"] += sum(s for s in (_executed(j) for j in jobs[rid]) if s is not None)
    out = []
    for _, row in sorted(rows.items()):
        row["runner_minutes"] = _round(row.pop("secs") / 60)
        out.append(row)
    return out


def _first_red(
    runs: dict[int, dict[str, Any]], jobs: dict[int, list[dict[str, Any]]]
) -> dict[str, Any]:
    """Per pushed head: minutes from its first run's creation to its first failed job (first attempts)."""
    delays: list[float] = []
    first_job: dict[str, int] = defaultdict(int)
    heads = _head_groups(runs)
    for rids in heads.values():
        pushed = min(_created(runs[rid]) for rid in rids)
        reds = [
            (datetime.fromisoformat(str(job["completed_at"])), _family_key(runs[rid], job))
            for rid in rids
            for job in jobs.get(rid, [])
            if int(job.get("run_attempt") or 1) == 1
            and job.get("conclusion") in ("failure", "timed_out")
            and job.get("completed_at")
        ]
        if not reds:
            continue
        done, fam = min(reds)
        delays.append((done - pushed).total_seconds() / 60)
        first_job[fam] += 1
    return {
        "heads": len(heads),
        "heads_with_a_red": len(delays),
        "minutes_median": _round(median(delays)),
        "minutes_p90": _round(p90(delays)),
        "first_red_job": [
            {"job": k, "heads": v} for k, v in sorted(first_job.items(), key=lambda kv: -kv[1])
        ],
    }


def summary(report: dict[str, Any]) -> str:
    """A short text view of the report."""
    inp, head, red = report["inputs"], report["per_head"], report["first_red"]
    lines = [
        (
            f"runs {inp['runs']} ({inp['first_run_created']} .. {inp['last_run_created']}), with jobs "
            f"{inp['runs_with_jobs']}, incomplete {inp['incomplete_runs']} {inp['incomplete_runs_by_workflow']}, "
            f"short listings {len(inp['short_listings'])}"
        ),
        (
            f"pushed heads {head['heads']}, complete {head['complete_heads']}: runner minutes per head median "
            f"{head['minutes_median']} p90 {head['minutes_p90']} mean {head['minutes_mean']}"
        ),
        "job families by runner minutes per complete head (minutes, share):",
    ]
    lines += [
        f"  {row['minutes_per_head']:>8}  {row['share']:>6}  {row['job']}"
        for row in head["by_job_family"][:12]
    ]
    lines.append(
        f"first red: {red['heads_with_a_red']} of {red['heads']} heads, minutes after the push median "
        f"{red['minutes_median']} p90 {red['minutes_p90']}"
    )
    lines.append(
        "workflow :: job | runs failures cancellations re-runs | median p90 queue (s) | setup work wrapup"
    )
    for key, wf in report["workflows"].items():
        for name, job in wf["jobs"].items():
            share = job["share_of_success_time"]
            lines.append(
                f"  {key} :: {name} | {job['runs']} {job['failures']} {job['cancellations']} "
                f"{job['re_run_executions']} | {job['median_secs']} {job['p90_secs']} {job['median_queue_secs']} | "
                f"{share['setup']} {share['work']} {share['wrapup']}"
            )
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m tests.devtools.ci_profile",
        description="Profile CI by workflow and job from saved GitHub Actions API responses (no network).",
        epilog=FETCH_COMMANDS,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("directory", type=Path, help="the directory holding runs/ and jobs/")
    parser.add_argument("--out", type=Path, help="write the full report as JSON to this file")
    parser.add_argument(
        "--exclude-workflow",
        action="append",
        default=[],
        metavar="PATH_OR_NAME",
        help="leave this workflow's runs out of every figure (counted in inputs.excluded_runs); repeatable",
    )
    args = parser.parse_args(argv)
    if not (args.directory / "runs").is_dir():
        parser.error(f"{args.directory} has no runs/ directory")
    report = profile(args.directory, frozenset(args.exclude_workflow))
    if args.out:
        args.out.write_text(json.dumps(report, indent=1, sort_keys=True) + "\n", encoding="utf-8")
    print(summary(report))
    return 0


if __name__ == "__main__":
    sys.exit(main())
