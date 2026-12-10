"""The CI-by-job profile, on a small input directory whose figures are computed by hand."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from tests.devtools import ci_profile


def _job(job_id, run_id, attempt, name, conclusion, created, started, completed, steps=()):
    return {
        "id": job_id,
        "run_id": run_id,
        "run_attempt": attempt,
        "name": name,
        "status": "completed",
        "conclusion": conclusion,
        "created_at": created,
        "started_at": started,
        "completed_at": completed,
        "steps": [
            {
                "name": s,
                "number": i,
                "status": "completed",
                "conclusion": "success",
                "started_at": a,
                "completed_at": b,
            }
            for i, (s, a, b) in enumerate(steps, 1)
        ],
    }


def _run(run_id, path, head, attempt, conclusion, created, listed_of):
    return {
        "id": run_id,
        "path": path,
        "name": path,
        "event": "pull_request",
        "head_sha": head,
        "run_attempt": attempt,
        "status": "completed",
        "conclusion": conclusion,
        "created_at": created,
        "listed_of": listed_of,
    }


D1, D2 = "2026-12-07T", "2026-12-14T"  # Mondays of ISO weeks 50 and 51


@pytest.fixture
def saved(tmp_path: Path) -> Path:
    """Two workflows, three runs. Run 2 was re-run (attempt 2 copied lint unchanged and re-ran
    the failed unit shard); run 3 has a cancelled job."""
    (tmp_path / "runs").mkdir()
    (tmp_path / "jobs").mkdir()
    ci = [
        _run(1, "ci.yml", "A", 1, "success", D1 + "10:00:00Z", 2),
        _run(2, "ci.yml", "B", 2, "success", D2 + "11:00:00Z", 2),
    ]
    (tmp_path / "runs" / "ci.jsonl").write_text("".join(json.dumps(r) + "\n" for r in ci))
    e2e = _run(3, "e2e.yml", "A", 1, "cancelled", D1 + "10:00:05Z", 1)
    (tmp_path / "runs" / "e2e.jsonl").write_text(json.dumps(e2e) + "\n")
    run1 = [
        _job(
            11,
            1,
            1,
            "lint",
            "success",
            D1 + "10:00:00Z",
            D1 + "10:00:10Z",
            D1 + "10:02:10Z",
            [
                ("Set up job", D1 + "10:00:10Z", D1 + "10:00:20Z"),
                ("Run actions/checkout@abc", D1 + "10:00:20Z", D1 + "10:00:30Z"),
                ("Run lint", D1 + "10:00:30Z", D1 + "10:02:00Z"),
                ("Complete job", D1 + "10:02:00Z", D1 + "10:02:10Z"),
            ],
        ),
        _job(
            12,
            1,
            1,
            "unit (1/2)",
            "success",
            D1 + "10:00:00Z",
            D1 + "10:00:20Z",
            D1 + "10:05:20Z",
            [
                ("Set up job", D1 + "10:00:20Z", D1 + "10:00:50Z"),
                ("Run unit shard", D1 + "10:00:50Z", D1 + "10:05:20Z"),
            ],
        ),
    ]
    (tmp_path / "jobs" / "1.jsonl").write_text("".join(json.dumps(j) + "\n" for j in run1))
    lint2 = (D2 + "11:00:00Z", D2 + "11:00:30Z", D2 + "11:02:30Z")
    lint2_steps = [
        ("Set up job", D2 + "11:00:30Z", D2 + "11:00:50Z"),
        ("Run lint", D2 + "11:00:50Z", D2 + "11:02:30Z"),
    ]
    run2 = [
        _job(21, 2, 1, "lint", "success", *lint2, lint2_steps),
        _job(
            22, 2, 1, "unit (1/2)", "failure", D2 + "11:00:00Z", D2 + "11:00:30Z", D2 + "11:04:30Z"
        ),
        _job(23, 2, 2, "lint", "success", *lint2, lint2_steps),
        _job(
            24,
            2,
            2,
            "unit (1/2)",
            "success",
            D2 + "11:10:00Z",
            D2 + "11:10:10Z",
            D2 + "11:16:10Z",
            [
                ("Set up job", D2 + "11:10:10Z", D2 + "11:10:40Z"),
                ("Run unit shard", D2 + "11:10:40Z", D2 + "11:16:10Z"),
            ],
        ),
    ]
    # An API page as gh saves it without --jq: one object holding the job list.
    (tmp_path / "jobs" / "2.json").write_text(json.dumps({"total_count": 4, "jobs": run2}))
    run3 = [
        _job(
            31,
            3,
            1,
            "kind (fault-a)",
            "cancelled",
            D1 + "10:00:05Z",
            D1 + "10:01:05Z",
            D1 + "10:03:05Z",
        ),
        _job(
            32,
            3,
            1,
            "kind (fault-b)",
            "success",
            D1 + "10:00:05Z",
            D1 + "10:00:35Z",
            D1 + "10:10:35Z",
            [
                ("Set up job", D1 + "10:00:35Z", D1 + "10:01:35Z"),
                ("Run kind lane", D1 + "10:01:35Z", D1 + "10:10:35Z"),
            ],
        ),
    ]
    (tmp_path / "jobs" / "3.jsonl").write_text("".join(json.dumps(j) + "\n" for j in run3))
    return tmp_path


def test_report_gives_the_hand_computed_counts_durations_shares_and_minutes(
    saved: Path, capsys
) -> None:
    out = saved / "report.json"
    assert ci_profile.main([str(saved), "--out", str(out)]) == 0
    assert "pushed heads 2, complete 2" in capsys.readouterr().out
    report = json.loads(out.read_text())

    assert report["inputs"]["incomplete_runs"] == 0
    assert report["inputs"]["short_listings"] == []
    ci, e2e = report["workflows"]["ci.yml"], report["workflows"]["e2e.yml"]
    assert (ci["runs"], ci["conclusions"], ci["re_run_runs"]) == (2, {"success": 2}, 1)
    assert (e2e["runs"], e2e["conclusions"]) == (1, {"cancelled": 1})

    lint = ci["jobs"]["lint"]  # 120 s twice; the copy in attempt 2 is not counted again
    assert (
        lint["executions"],
        lint["median_secs"],
        lint["p90_secs"],
        lint["median_queue_secs"],
    ) == (2, 120, 120, 20)
    assert lint["runner_minutes"] == 4.0
    assert lint["share_of_success_time"] == {
        "setup": 0.167,
        "work": 0.792,
        "wrapup": 0.042,
    }  # 40, 190, 10 of 240 s
    assert {s["name"]: s["median_secs"] for s in lint["steps"]}["Set up job"] == 15

    unit = ci["jobs"]["unit (1/2)"]  # successes 300 and 360 s; one failed first attempt of 240 s
    assert (unit["executions"], unit["failures"], unit["re_run_executions"]) == (3, 1, 1)
    assert (unit["median_secs"], unit["p90_secs"], unit["median_queue_secs"]) == (330, 360, 20)
    assert unit["runner_minutes"] == 15.0
    assert unit["share_of_success_time"] == {
        "setup": 0.091,
        "work": 0.909,
        "wrapup": 0.0,
    }  # 60, 600 of 660 s

    cancelled = e2e["jobs"]["kind (fault-a)"]
    assert (cancelled["cancellations"], cancelled["successes_timed"], cancelled["median_secs"]) == (
        1,
        0,
        None,
    )
    assert cancelled["runner_minutes"] == 2.0

    head = report["per_head"]  # head A: 2 + 5 + 2 + 10 = 19 min; head B: 2 + 4 + 6 = 12 min
    assert (head["complete_heads"], head["minutes_median"], head["minutes_p90"]) == (2, 15.5, 19.0)
    assert [(r["job"], r["minutes_per_head"], r["share"]) for r in head["by_job_family"]] == [
        ("ci.yml :: unit", 7.5, 0.484),
        ("e2e.yml :: kind", 6.0, 0.387),
        ("ci.yml :: lint", 2.0, 0.129),
    ]
    assert [(w["week"], w["minutes_total"]) for w in head["by_week"]] == [
        ("2026-W50", 19.0),
        ("2026-W51", 12.0),
    ]

    red = report[
        "first_red"
    ]  # only head B failed: the unit shard ended 4.5 min after its run was created
    assert (red["heads_with_a_red"], red["minutes_median"]) == (1, 4.5)
    assert red["first_red_job"] == [{"job": "ci.yml :: unit", "heads": 1}]


def test_a_run_without_its_jobs_file_or_a_short_listing_is_reported_never_dropped(
    saved: Path,
) -> None:
    (saved / "jobs" / "3.jsonl").unlink()
    extra = _run(
        4, "e2e.yml", "C", 1, "success", D1 + "12:00:00Z", 3
    )  # the API counted 3, the file holds 2
    with (saved / "runs" / "e2e.jsonl").open("a") as fh:
        fh.write(json.dumps(extra) + "\n")

    report = ci_profile.profile(saved)

    assert report["inputs"]["incomplete_runs"] == 2
    assert report["inputs"]["incomplete_run_ids"] == [3, 4]
    assert report["inputs"]["short_listings"] == [{"file": "e2e.jsonl", "listed": 2, "total": 3}]
    assert report["workflows"]["e2e.yml"]["runs"] == 2
    assert report["workflows"]["e2e.yml"]["runs_without_jobs"] == 2
    head = report[
        "per_head"
    ]  # heads A and C hold an incomplete run: counted, not summed as if complete
    assert (head["heads"], head["complete_heads"], head["heads_with_an_incomplete_run"]) == (
        3,
        1,
        2,
    )
    assert head["minutes_median"] == 12.0


def test_an_excluded_workflow_leaves_every_figure_and_is_counted(saved: Path) -> None:
    report = ci_profile.profile(saved, frozenset({"e2e.yml"}))

    assert (report["inputs"]["runs"], report["inputs"]["excluded_runs"]) == (2, 1)
    assert list(report["workflows"]) == ["ci.yml"]
    head = report["per_head"]  # head A without its e2e run: lint 2 + unit 5 = 7 min; head B 12 min
    assert (head["complete_heads"], head["minutes_median"]) == (2, 9.5)
