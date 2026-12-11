"""Key-point grading of answer reports (docs/eval.md "Key-point grading").

Synthetic rows only; every text carries a SENTINEL so the tests can prove no question, key-point,
cue or answer text reaches the summary, stdout or stderr. The judge is a loopback stand-in on
127.0.0.1; expected scores are computed by hand in the comments."""

from __future__ import annotations

import hashlib
import json
import os
import socket
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

from mainframe_rag.agent.answer import VERIFICATION_STATES
from mainframe_rag.eval import keypoints as kp
from mainframe_rag.eval.judging import JudgeError
from mainframe_rag.eval.release_kit import DEFAULT_PRIVATE_DIR as RELEASE_DIR

KEY = "sk-sentinel-judge-key-0123"
FENCE = chr(96) * 3

GOLDEN = [
    {"id": "G-1", "query": "SENTINELQ1 question one", "query_class": "alpha"},
    {"id": "G-2", "query": "SENTINELQ2 question two", "query_class": "alpha"},
    {"id": "G-3", "query": "SENTINELQ3 question three", "query_class": "beta"},
    {"id": "G-4", "query": "SENTINELQ4 question four", "query_class": "beta"},
    {"id": "G-5", "query": "SENTINELQ5 question five", "query_class": "beta"},
]


def _kp(kp_id: str, tier: str, anchors: list[Any] | None = None) -> dict[str, Any]:
    point: dict[str, Any] = {"kp_id": kp_id, "text": f"SENTINELKP {kp_id} fact", "tier": tier,
                             "source": {"doc_id": "DOC-1", "physical_page": 1, "heading": "h",
                                        "excerpt_sha256": "0" * 64}}
    if anchors is not None:
        point["anchors"] = anchors
    return point


def graded_rows() -> list[dict[str, Any]]:
    return [
        {"id": "G-1", "query_class": "alpha", "key_points": [
            _kp("K1", "essential", ["WX7"]), _kp("K2", "essential", [["fooA", "fooB"]]),
            _kp("K3", "essential"), _kp("K4", "supporting", ["SUP1"])]},
        {"id": "G-2", "query_class": "alpha", "key_points": [
            _kp("K1", "essential", ["ZZ9"]), _kp("K2", "essential", ["QQ1"])]},
        {"id": "G-3", "query_class": "beta", "key_points": [
            _kp("K1", "essential", ["RR5"]), _kp("K2", "supporting", ["RR6"])]},
        {"id": "G-4", "query_class": "beta", "contradiction_cues": ["SENTINELCUE set to 9"],
         "key_points": [_kp("K1", "essential"), _kp("K2", "supporting", ["TT1"])]},
        {"id": "G-5", "query_class": "beta", "key_points": [_kp("K1", "essential", ["MM2"])]},
    ]


def answer(rid: str, text: str, state: str = "accepted", verdict: str = "pass", **kw: Any) -> dict[str, Any]:
    query = next(g["query"] for g in GOLDEN if g["id"] == rid) if rid.startswith("G-") else "SENTINELQX"
    return {"id": rid, "query": query, "answer": text, "expected_behavior": "answer",
            "verification_state": state, "verdict": verdict, **kw}


def report_rows() -> list[dict[str, Any]]:
    return [
        answer("G-1", "Use WX7 then fooB. [1] SENTINELANS1", script=None),
        answer("G-2", "Only ZZ9 here SENTINELANS2"),
        answer("G-3", "RR5 and RR6 SENTINELANS3", state="insufficient_evidence", verdict="fail"),
        answer("G-4", "TT1 is set to 5 SENTINELANS4"),
        answer("G-5", "MM2 is the value SENTINELANS5", script="  "),
        answer("X-9", "ungraded SENTINELANS9"),
    ]


def _write_pinned(path: Path, data: str) -> str:
    path.write_text(data, encoding="utf-8")
    digest = hashlib.sha256(data.encode("utf-8")).hexdigest()
    path.with_name(path.name + ".sha256").write_text(f"{digest}  {path.name}\n", encoding="utf-8")
    return digest


def build(tmp: Path, *, rows: list[dict[str, Any]] | None = None, report: Any = None,
          graded_name: str = "graded_set.jsonl", bind_golden: list[dict[str, Any]] | None = None,
          extra_line: dict[str, Any] | None = None, holdout_pin: str | None = None) -> dict[str, Any]:
    """Writes the golden, a pinned graded set bound to bind_golden (default: the golden) and a report."""
    data_dir = tmp / "private"
    data_dir.mkdir(exist_ok=True)
    gpath = tmp / "golden.jsonl"
    gpath.write_text("".join(json.dumps(g) + "\n" for g in GOLDEN), encoding="utf-8")
    if holdout_pin is not None:
        (tmp / "holdout.jsonl.sha256").write_text(f"{holdout_pin}  evals/holdout.jsonl\n", encoding="utf-8")
    bind = bind_golden if bind_golden is not None else GOLDEN
    line_sha = {g["id"]: hashlib.sha256(json.dumps(g).encode("utf-8")).hexdigest() for g in bind}
    manifest = {"record": "manifest", "set_id": "graded-test", "version": "0.1",
                "golden_sha256": hashlib.sha256(gpath.read_bytes()).hexdigest()}
    lines: list[dict[str, Any]] = [manifest]
    for r in rows if rows is not None else graded_rows():
        lines.append({"record": "row", "origin": "dev_golden", "row_type": "lookup",
                      "expected_behavior": "answer", "status": "draft",
                      "golden_row_sha256": line_sha.get(r["id"], "f" * 64), **r})
    if extra_line is not None:
        lines.append(extra_line)
    graded = data_dir / graded_name
    sha = _write_pinned(graded, "".join(json.dumps(x) + "\n" for x in lines))
    rep = data_dir / "report.json"
    body = report if report is not None else {"params": {"sample": {"datasets": [
        {"name": "golden.jsonl", "sha256": "1" * 64}]}}, "results": report_rows()}
    rep.write_text(body if isinstance(body, str) else json.dumps(body), encoding="utf-8")
    return {"golden": gpath, "graded": graded, "graded_sha": sha, "report": rep, "dir": data_dir}


REPLIES = {
    # K2's span is not in the answer (downgraded, one fault); K3's span crosses the removed [1].
    "SENTINELANS1": json.dumps({"points": [
        {"kp": "K1", "status": "covered", "span": "Use WX7 then"},
        {"kp": "K2", "status": "covered", "span": "fooA appears here"},
        {"kp": "K3", "status": "covered", "span": "fooB. SENTINELANS1"},
        {"kp": "K4", "status": "missing"}]}),
    "SENTINELANS2": "The answer covers K1 and K2 well.",
    "SENTINELANS4": FENCE + "json\n" + json.dumps({"points": [
        {"kp": "K1", "status": "contradicted", "span": "TT1 is set to 5"},
        {"kp": "K2", "status": "covered", "span": "TT1 is set"}]}) + "\n" + FENCE,
    # K1's span is in the script; K2's span straddles the body-script join.
    "SENTINELANS6": json.dumps({"points": [
        {"kp": "K1", "status": "covered", "span": "//STEP1 EXEC PGM=QQ1"},
        {"kp": "K2", "status": "covered", "span": "SENTINELANS6 body //STEP1"}]}),
    "SENTINELANS5": json.dumps({"points": [{"kp": "K1", "status": "covered", "span": "MM2 is the value"}]}),
}


class StandIn:
    """OpenAI-compatible chat/completions stand-in; replies by the answer sentinel it finds."""

    def __init__(self, status: int = 200, finish_reason: str = "stop", null_content: bool = False) -> None:
        self.requests: list[dict[str, Any]] = []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args: Any) -> None:
                return

            def do_POST(self) -> None:
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                outer.requests.append({"path": self.path, "headers": dict(self.headers), "body": body})
                user = body["messages"][-1]["content"]
                content = None if null_content else next((v for k, v in REPLIES.items() if k in user), "{}")
                payload = json.dumps({"choices": [{"message": {"content": content}, "finish_reason": finish_reason}],
                                      "usage": {"prompt_tokens": 11, "completion_tokens": 7}}).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}/v1"
        threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture
def judge():
    srv = StandIn()
    yield srv
    srv.close()


def grade_argv(paths: dict[str, Any], out: Path, summary: Path | None = None) -> list[str]:
    argv = ["grade", "--graded-set", str(paths["graded"]), "--golden", str(paths["golden"]),
            "--report", str(paths["report"]), "--out", str(out)]
    return argv + (["--summary", str(summary)] if summary is not None else [])


def judge_argv(url: str, key_file: Path) -> list[str]:
    return ["--judge-url", url, "--judge-model", "judge-x", "--judge-key-file", str(key_file),
            "--judge-header", "X-Route: dev", "--judge-seed", "7", "--judge-max-tokens", "512",
            "--judge-reasoning-effort", "low"]


def assert_text_free(*texts: str) -> None:
    for text in texts:
        assert "SENTINEL" not in text
        assert KEY not in text


def test_grade_with_judge_scores_gates_faults_and_writes_no_text(tmp_path, judge, capsys):
    paths = build(tmp_path)
    key_file = tmp_path / "key"
    key_file.write_text(KEY + "\n", encoding="utf-8")
    out, summary = paths["dir"] / "grades.json", tmp_path / "summary.json"

    code = kp.main(grade_argv(paths, out, summary) + judge_argv(judge.url, key_file))
    captured = capsys.readouterr()

    assert code == 1  # one judge error makes the run nonzero
    s = json.loads(summary.read_text(encoding="utf-8"))
    lex, jdg = s["lexical"], s["judge"]
    # Lexical, anchored essential points; G-3 is a false refusal (0, kept); G-4 has none (left out).
    # G-1 2/2, G-2 1/2, G-3 0, G-5 1/1 -> (1 + 0.5 + 0 + 1) / 4.
    assert lex["essential"] == {"n": 4, "mean": 0.625, "rows_below_1": 2, "left_out": 1,
                                "by_class": {"alpha": {"n": 2, "mean": 0.75}, "beta": {"n": 2, "mean": 0.5}}}
    assert lex["essential_ungated"]["mean"] == 0.875  # G-3 scores 1/1 without the gate
    # Supporting leaves gated rows out: G-1 0/1, G-4 1/1.
    assert (lex["supporting"]["n"], lex["supporting"]["mean"]) == (2, 0.5)
    # Judge, every essential point: G-1 2/3 (K2 span not in the answer), G-2 error, G-3 false
    # refusal (no call), G-4 contradicted essential, G-5 1/1 -> (2/3 + 0 + 0 + 0 + 1) / 5.
    assert (jdg["answers_to_judge"], jdg["judged"], jdg["errored"]) == (4, 3, 1)
    assert (jdg["essential"]["n"], jdg["essential"]["mean"], jdg["essential"]["error_answers_at_0"]) == (5, 0.3333, 1)
    # Without the error row: (2/3 + 0 + 0 + 1) / 4.
    assert (jdg["essential_judged_only"]["n"], jdg["essential_judged_only"]["mean"]) == (4, 0.4167)
    assert (jdg["supporting"]["n"], jdg["supporting"]["mean"]) == (1, 0.0)
    assert jdg["gates"] == {"contradicted_essential": 1, "false_refusal": 1, "judge_error": 1}
    assert jdg["errors"] == {"judge_reply_unparseable": 1} and jdg["error_ids"] == ["G-2"]
    assert jdg["faults"] == {"span_not_in_answer": 1} and jdg["calls"] == 4
    # Anchored points judged without error: G-1 K1 K2 K4, G-4 K2, G-5 K1; only G-1 K2 disagrees.
    assert jdg["agreement"] == {"points": 5, "agree": 4, "rate": 0.8, "both_covered": 3,
                                "lexical_only": 1, "judge_only": 0, "neither": 1}
    assert jdg["calibration"] == kp.UNCALIBRATED
    graded_sha = hashlib.sha256(paths["graded"].read_bytes()).hexdigest()
    assert jdg["identity"] == {"model": "judge-x", "prompt_sha256": kp.PROMPT_SHA256,
                               "keypoint_set_sha256": graded_sha, "seed": 7, "temperature": 0,
                               "max_tokens": 512, "reasoning_effort": "low",
                               "endpoint_host": judge.url.split("/")[2]}
    assert s["report"]["ungraded_rows"] == 1 and s["rows_not_in_report"] == []
    # A missing, None or blank script is no script: the graded text is the body alone.
    assert {a["id"]: a["script"] for a in json.loads(out.read_text(encoding="utf-8"))["answers"]}["G-5"] == {
        "present": False, "chars": 0}

    first = judge.requests[0]
    assert len(judge.requests) == 4 and first["path"] == "/v1/chat/completions"
    assert first["headers"]["Authorization"] == f"Bearer {KEY}" and first["headers"]["X-Route"] == "dev"
    assert first["body"]["temperature"] == 0 and first["body"]["seed"] == 7
    assert first["body"]["max_tokens"] == 512 and first["body"]["reasoning_effort"] == "low"
    sent = first["body"]["messages"][-1]["content"]
    assert "SENTINELANS1" in sent and "[1]" not in sent  # the judge never sees citation markers

    assert_text_free(summary.read_text(encoding="utf-8"), captured.out, captured.err)
    record = out.read_text(encoding="utf-8")
    assert oct(os.stat(out).st_mode & 0o777) == "0o600"
    assert "fooB. SENTINELANS1" in record and KEY not in record  # spans stay in the private record
    # The raw reply, finish reason and usage stay in the private record, so it can be re-parsed.
    g2 = next(a for a in json.loads(record)["answers"] if a["id"] == "G-2")["judge"]["reply"]
    assert g2 == {"content": REPLIES["SENTINELANS2"], "finish_reason": "stop",
                  "usage": {"prompt_tokens": 11, "completion_tokens": 7}}
    # Judged and errored counts come before any mean on the log line.
    assert captured.out.index("judged 3 of 4") < captured.out.index("essential")


def test_error_and_incomplete_rows_score_zero_without_a_judge_call(tmp_path, judge):
    # Producer shapes: an error row keeps the entry fields and has no answer; an incomplete row
    # has text that would cover every point. G-1 0, G-2 0, G-5 1/1 -> 1/3; one call (G-5).
    assert {kp.GENERATION_INCOMPLETE, kp.INSUFFICIENT_EVIDENCE} <= VERIFICATION_STATES
    error_row = {"id": "G-1", "query": GOLDEN[0]["query"], "query_class": "alpha",
                 "expected_behavior": "answer", "verdict": "error", "failures": ["request error: X"]}
    rows = [error_row, answer("G-2", "ZZ9 QQ1 SENTINELANS2", state=kp.GENERATION_INCOMPLETE),
            answer("G-5", "MM2 is the value SENTINELANS5")]
    paths = build(tmp_path, report={"results": rows})
    argv = grade_argv(paths, paths["dir"] / "g.json", tmp_path / "s.json")
    assert kp.main(argv + ["--judge-url", judge.url, "--judge-model", "m"]) == 0
    s = json.loads((tmp_path / "s.json").read_text(encoding="utf-8"))
    assert (s["lexical"]["essential"]["n"], s["lexical"]["essential"]["mean"]) == (3, 0.3333)
    assert s["lexical"]["gates"] == {"error": 1, "incomplete_generation": 1}
    assert s["judge"]["calls"] == 1 and len(judge.requests) == 1


def test_lexical_rule_casefolds_normalises_whitespace_and_reads_lists_as_any_of():
    text = "Set the  VALUE\nTwo words here"
    assert kp.lexical_covered((("value",), ("two words",)), text) is True
    assert kp.lexical_covered((("absent", "two  WORDS"),), text) is True
    assert kp.lexical_covered((("value",), ("absent",)), text) is False
    assert kp.lexical_covered((), text) is None


SHOWN = "first clause here; second clause there"
ROW = kp.GradedRow(id="R-1", query_class="c", question="q", cues=(), points=(
    kp.KeyPoint("K1", "t", "essential", (), ()), kp.KeyPoint("K2", "t", "essential", (), ())))


def _reply(*items: tuple[str, str, str | None]) -> str:
    return json.dumps({"points": [{"kp": k, "status": s, "span": sp} for k, s, sp in items]})


@pytest.mark.parametrize(("reply", "shown", "statuses", "faults"), [
    # At least 8 non-space characters, at most 200, from the answer, and not the whole answer.
    (_reply(("K1", "covered", ""), ("K2", "covered", "second clause there")), SHOWN,
     {"K1": "missing", "K2": "covered"}, {"span_too_short": 1}),
    (_reply(("K1", "covered", "first"), ("K2", "contradicted", SHOWN)), SHOWN,
     {"K1": "missing", "K2": "missing"}, {"span_too_short": 1, "span_whole_answer": 1}),
    (_reply(("K1", "covered", "x" * 201), ("K2", "covered", "not in the answer")), "x" * 201 + " tail",
     {"K1": "missing", "K2": "missing"}, {"span_too_long": 1, "span_not_in_answer": 1}),
    (_reply(("K1", "contradicted", "first clause here"), ("K9", "missing", None)), SHOWN,
     {"K1": "contradicted", "K2": "missing"}, {"unknown_point": 1, "point_omitted": 1}),
    # With a script, the whole body and the whole script are each "the whole answer".
    (_reply(("K1", "covered", "first clause here"), ("K2", "covered", "second clause there")),
     ("first clause here", "second clause there"), {"K1": "missing", "K2": "missing"}, {"span_whole_answer": 2}),
    # A repeated point is a fault and the worst status wins, in either order.
    (_reply(("K1", "covered", "first clause here"), ("K1", "contradicted", "second clause there"),
            ("K2", "missing", None)), SHOWN, {"K1": "contradicted", "K2": "missing"}, {"duplicate_point": 1}),
    (_reply(("K1", "contradicted", "second clause there"), ("K1", "covered", "first clause here"),
            ("K2", "covered", "first clause here"), ("K2", "missing", None)), SHOWN,
     {"K1": "contradicted", "K2": "missing"}, {"duplicate_point": 2}),
])
def test_judge_reply_span_and_point_faults(reply, shown, statuses, faults):
    points, found = kp.parse_judge_reply(reply, ROW, shown)
    assert {k: v["status"] for k, v in points.items()} == statuses
    assert dict(found) == faults


@pytest.mark.parametrize("reply", [
    "covered", '{"points": "covered"}', '{"points": [{"kp": "K1", "status": "partial"}]}'])
def test_judge_reply_without_the_shape_is_an_error_with_no_text(reply):
    with pytest.raises(JudgeError) as caught:
        kp.parse_judge_reply(reply, ROW, SHOWN)
    assert str(caught.value) == "judge_reply_unparseable"


@pytest.mark.parametrize("failure", ["status", "transport", "truncated"])
def test_judge_transport_failures_are_error_rows(tmp_path, capsys, failure):
    paths = build(tmp_path, rows=graded_rows()[4:], report={"results": [report_rows()[4]]})
    srv = {"status": StandIn(status=500), "truncated": StandIn(finish_reason="length", null_content=True)
           }.get(failure)
    if srv is not None:
        url = srv.url
    else:
        with socket.socket() as s:  # a loopback port with no listener
            s.bind(("127.0.0.1", 0))
            url = f"http://127.0.0.1:{s.getsockname()[1]}/v1"
    try:
        code = kp.main(grade_argv(paths, paths["dir"] / "g.json", tmp_path / "s.json")
                       + ["--judge-url", url, "--judge-model", "judge-x"])
    finally:
        if srv is not None:
            srv.close()
    captured = capsys.readouterr()
    s = json.loads((tmp_path / "s.json").read_text(encoding="utf-8"))
    reason = {"status": "judge_http_status", "transport": "judge_transport",
              "truncated": "judge_truncated"}[failure]
    assert code == 1 and s["judge"]["errors"] == {reason: 1}
    assert (s["judge"]["judged"], s["judge"]["errored"]) == (0, 1) and "judged 0 of 1" in captured.out
    assert s["judge"]["essential"]["mean"] == 0.0 and s["lexical"]["essential"]["mean"] == 1.0
    assert_text_free(captured.out, captured.err)


def _datasets(name: str, sha: str) -> dict[str, Any]:
    return {"params": {"sample": {"datasets": [{"name": name, "sha256": sha}]}}, "results": report_rows()}


FEEDBACK = json.dumps({"kind": "header", "format": "feedback-export", "version": 1}) + "\n"
CHANGED = [dict(g, query="SENTINELQ changed") if g["id"] == "G-2" else g for g in GOLDEN]
ECHO = [dict(r, key_points=[_kp("K1", "essential", ["question"])]) if r["id"] == "G-5" else r
        for r in graded_rows()]


@pytest.mark.parametrize(("case", "build_kw", "argv_extra", "code"), [
    ("holdout name", {"graded_name": "holdout.jsonl"}, [], "protected_set"),
    ("release record", {"extra_line": {"record": "case", "id": "REL-001"}}, [], "protected_set"),
    ("report from holdout", {"report": _datasets("holdout.jsonl", "2" * 64)}, [], "protected_set"),
    ("report by holdout pin", {"report": _datasets("dev.jsonl", "3" * 64), "holdout_pin": "3" * 64}, [],
     "protected_set"),
    ("release id", {"report": {"results": [*report_rows(), answer("REL-001", "SENTINELANS")]}}, [],
     "protected_set"),
    ("feedback export", {"report": FEEDBACK}, [], "feedback"),
    ("graded release id", {"rows": [*graded_rows(), {**graded_rows()[0], "id": "REL-001"}]}, [], "protected_set"),
    ("golden row changed", {"bind_golden": CHANGED}, [], "binding"),
    ("anchor in question", {"rows": ECHO}, [], "anchor_echo"),
    ("report query differs", {"report": {"results": [dict(report_rows()[0], query="SENTINELQ other")]}},
     [], "report_mismatch"),
    ("new row", {"rows": [*graded_rows()[:1], {**graded_rows()[1], "origin": "new"}]}, [], "new_rows"),
    ("secret header", {}, ["--judge-header", "Authorization: Bearer SENTINELKEY"], "judge_options"),
])
def test_refusals_happen_before_any_judge_call(tmp_path, judge, capsys, case, build_kw, argv_extra, code):
    paths = build(tmp_path, **build_kw)
    argv = grade_argv(paths, paths["dir"] / "g.json") + ["--judge-url", judge.url, "--judge-model", "m"]
    assert kp.main(argv + argv_extra) == 2, case
    err = capsys.readouterr().err
    assert kp.REFUSALS[code] in err and judge.requests == []
    assert "SENTINEL" not in err and not (paths["dir"] / "g.json").exists()


def test_graded_set_pin_mismatch_is_refused(tmp_path, capsys):
    paths = build(tmp_path)
    paths["graded"].write_text(paths["graded"].read_text(encoding="utf-8") + "\n", encoding="utf-8")
    assert kp.main(grade_argv(paths, paths["dir"] / "g.json")) == 2
    assert kp.REFUSALS["graded_pin"] in capsys.readouterr().err


def test_repeats_average_within_their_row(tmp_path):
    rows = [answer("G-2", "ZZ9 SENTINELANS", repeat=1), answer("G-2", "ZZ9 QQ1 SENTINELANS", repeat=2)]
    paths = build(tmp_path, report={"results": rows})
    assert kp.main(grade_argv(paths, paths["dir"] / "g.json", tmp_path / "s.json")) == 0
    s = json.loads((tmp_path / "s.json").read_text(encoding="utf-8"))
    assert (s["lexical"]["essential"]["n"], s["lexical"]["essential"]["mean"]) == (1, 0.75)
    assert s["report"]["graded_answers"] == 2


def _record(tmp: Path, name: str, answers: list[dict[str, Any]] | None = None, **build_kw: Any) -> Path:
    (tmp / name).mkdir()
    paths = build(tmp / name, report={"results": answers} if answers is not None else None, **build_kw)
    out = paths["dir"] / "g.json"
    kp.main(grade_argv(paths, out))
    return out


def test_compare_pairs_rows_and_reports_the_seeded_interval(tmp_path, capsys):
    # A: G-1 1/2, G-2 1/2, G-3 false refusal (0), G-5 1/1. B: G-1 2/2, G-2 2/2, G-3 1/1.
    # Paired deltas 0.5, 0.5, 1.0 (G-5 only in A). Every resample mean is in {0.5, 2/3, 5/6, 1};
    # P(all three draws 0.5) = 8/27 > 2.5% and P(all three 1.0) = 1/27 > 2.5%, so the 95% interval
    # is exactly [0.5, 1.0].
    a = _record(tmp_path, "a", [answer("G-1", "WX7 SENTINELANS"), answer("G-2", "ZZ9 SENTINELANS"),
                                answer("G-3", "RR5 SENTINELANS", state="insufficient_evidence"),
                                answer("G-5", "MM2 SENTINELANS")])
    b = _record(tmp_path, "b", [answer("G-1", "WX7 fooA SENTINELANS"), answer("G-2", "ZZ9 QQ1 SENTINELANS"),
                                answer("G-3", "RR5 SENTINELANS")])
    out = tmp_path / "cmp.json"
    assert kp.main(["compare", "--a", str(a), "--b", str(b), "--summary", str(out)]) == 0
    text = out.read_text(encoding="utf-8")
    c = json.loads(text)
    lex = c["metrics"]["lexical"]
    assert (lex["pairs"], lex["mean_delta"], lex["ci95"]) == (3, 0.6667, [0.5, 1.0])
    assert (lex["rows_up"], lex["rows_down"], lex["ties"]) == (["G-1", "G-2", "G-3"], [], 0)
    assert (lex["only_in_a"], lex["only_in_b"]) == (["G-5"], [])
    assert lex["gate_changes"] == {"new": [], "cleared": ["G-3"], "changed": []}
    assert lex["by_class"] == {"alpha": {"n": 2, "mean_delta": 0.5}, "beta": {"n": 1, "mean_delta": 1.0}}
    assert c["metrics"]["judge"] is None and "improv" not in text
    assert_text_free(text, capsys.readouterr().out)


@pytest.mark.parametrize(("flag", "value"), [
    ("--judge-seed", "8"), ("--judge-max-tokens", "256"), ("--judge-reasoning-effort", "high")])
def test_compare_with_a_judge_and_refusal_of_another_judge_identity(tmp_path, judge, capsys, flag, value):
    key_file = tmp_path / "key"
    key_file.write_text(KEY, encoding="utf-8")
    recs = {}
    for name in ("a", "b", "c"):
        (tmp_path / name).mkdir()
        paths = build(tmp_path / name)
        recs[name] = paths["dir"] / "g.json"
        argv = judge_argv(judge.url, key_file)
        if name == "c":
            argv[argv.index(flag) + 1] = value
        kp.main(grade_argv(paths, recs[name]) + argv)
    out = tmp_path / "cmp.json"
    assert kp.main(["compare", "--a", str(recs["a"]), "--b", str(recs["b"]), "--summary", str(out)]) == 0
    jdg = json.loads(out.read_text(encoding="utf-8"))["metrics"]["judge"]
    # The stand-in replies alike, so all five rows pair with a zero difference.
    assert (jdg["pairs"], jdg["mean_delta"], jdg["ci95"], jdg["ties"]) == (5, 0.0, [0.0, 0.0], 5)
    capsys.readouterr()
    assert kp.main(["compare", "--a", str(recs["a"]), "--b", str(recs["c"])]) == 2
    assert kp.REFUSALS["compare_identity"] in capsys.readouterr().err


def test_compare_refuses_records_of_different_graded_sets(tmp_path, capsys):
    a = _record(tmp_path, "a")
    b = _record(tmp_path, "b", rows=graded_rows()[:4])
    assert kp.main(["compare", "--a", str(a), "--b", str(b)]) == 2
    assert kp.REFUSALS["compare_identity"] in capsys.readouterr().err


GOLDEN_DIGEST = hashlib.sha256("".join(json.dumps(g) + "\n" for g in GOLDEN).encode("utf-8")).hexdigest()


@pytest.mark.parametrize("where", ["beside the golden", "repository", "release set directory"])
def test_a_renamed_protected_set_as_golden_is_refused_by_its_digest(tmp_path, judge, capsys, monkeypatch, where):
    # The synthetic golden plays a renamed copy of a protected set: its own digest equals a pin.
    pin_dir = {"beside the golden": tmp_path, "repository": tmp_path / "repo" / "evals",
               "release set directory": tmp_path / "release"}[where]
    pin_dir.mkdir(parents=True, exist_ok=True)
    name = "release_set.jsonl" if where == "release set directory" else "holdout.jsonl"
    (pin_dir / f"{name}.sha256").write_text(f"{GOLDEN_DIGEST}  {name}\n", encoding="utf-8")
    monkeypatch.setattr(kp, "REPOSITORY_ROOT", tmp_path / "repo")
    monkeypatch.setattr(kp, "RELEASE_SET_DIR", tmp_path / "release")
    paths = build(tmp_path)
    argv = grade_argv(paths, paths["dir"] / "g.json") + ["--judge-url", judge.url, "--judge-model", "m"]
    assert kp.main(argv) == 2
    assert kp.REFUSALS["protected_set"] in capsys.readouterr().err and judge.requests == []


def test_the_default_pins_include_the_repository_holdout_and_the_release_set():
    pins = kp.protected_pin_files(Path("anywhere/golden.jsonl"))
    assert kp.REPOSITORY_ROOT / "evals" / "holdout.jsonl.sha256" in pins
    assert (kp.REPOSITORY_ROOT / "evals" / "holdout.jsonl.sha256").is_file()
    assert RELEASE_DIR / "release_set.jsonl.sha256" in pins


@pytest.mark.parametrize("credential", ["cl" + chr(233) + "-secret", "line-one\nline-two-secret"])
def test_a_credential_that_cannot_be_a_header_is_refused(tmp_path, judge, capsys, credential):
    paths = build(tmp_path)
    key_file = tmp_path / "key"
    key_file.write_text(credential, encoding="utf-8")
    argv = grade_argv(paths, paths["dir"] / "g.json") + judge_argv(judge.url, key_file)
    assert kp.main(argv) == 2
    err = capsys.readouterr().err
    assert kp.REFUSALS["judge_credential"] in err and judge.requests == [] and "secret" not in err


def test_summary_path_equal_to_the_record_is_refused(tmp_path, capsys):
    paths = build(tmp_path)
    out = paths["dir"] / "g.json"
    assert kp.main(grade_argv(paths, out, out)) == 2
    assert kp.REFUSALS["output"] in capsys.readouterr().err and not out.exists()


def test_the_graded_text_is_the_body_plus_the_extracted_script(tmp_path, judge):
    # The product moves a code fence into "script". Lexical: ZZ9 in the body, QQ1 only in the
    # script -> 2/2 (body-only would be 1/2). Judge: K1's span in the script passes, K2's span
    # straddles the join and is downgraded -> 1/2.
    script = "  //STEP1 EXEC PGM=QQ1 SENTINELSCRIPT\n"
    row = answer("G-2", "Only ZZ9 here [2] SENTINELANS6 body", script=script)
    paths = build(tmp_path, report={"results": [row]})
    out = paths["dir"] / "g.json"
    argv = grade_argv(paths, out, tmp_path / "s.json") + ["--judge-url", judge.url, "--judge-model", "m"]
    assert kp.main(argv) == 0
    s = json.loads((tmp_path / "s.json").read_text(encoding="utf-8"))
    assert s["lexical"]["essential"]["mean"] == 1.0
    assert s["judge"]["essential"]["mean"] == 0.5 and s["judge"]["faults"] == {"span_not_in_answer": 1}
    sent = judge.requests[0]["body"]["messages"][-1]["content"]
    assert "//STEP1 EXEC PGM=QQ1 SENTINELSCRIPT" in sent and "[2]" not in sent
    entry = json.loads(out.read_text(encoding="utf-8"))["answers"][0]
    assert entry["script"] == {"present": True, "chars": len(script.strip())}
    assert "SENTINELSCRIPT" not in (tmp_path / "s.json").read_text(encoding="utf-8")


def test_importing_the_grader_does_not_load_onnxruntime():
    code = "import sys, mainframe_rag.eval.keypoints; print('onnxruntime' in sys.modules)"
    env = {**os.environ, "ORT_DISABLE_TELEMETRY": "1"}
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, env=env, check=True)
    assert out.stdout.strip() == "False"


def _edit_grading_sha(s: dict[str, Any]) -> None:
    s["grading_identity"] = {**s["grading_identity"], "sha256": "0" * 64}


def _drop_grading(s: dict[str, Any]) -> None:
    del s["grading_identity"]


def _edit_prompt(s: dict[str, Any]) -> None:
    s["judge"]["identity"] = {**s["judge"]["identity"], "prompt_sha256": "0" * 64}


@pytest.mark.parametrize(("edit", "code"), [
    (_edit_grading_sha, "compare_identity"), (_drop_grading, "compare_unversioned"),
    (_edit_prompt, "compare_identity")])
def test_compare_refuses_another_or_a_missing_grading_or_prompt_identity(tmp_path, judge, capsys, edit, code):
    # A grading rule change (graded text, lexical or span rule) or a judge prompt or assembly
    # change must never read as a difference between two configurations.
    recs = []
    for name in ("a", "b"):
        (tmp_path / name).mkdir()
        paths = build(tmp_path / name)
        recs.append(paths["dir"] / "g.json")
        kp.main(grade_argv(paths, recs[-1]) + ["--judge-url", judge.url, "--judge-model", "m"])
    record = json.loads(recs[1].read_text(encoding="utf-8"))
    assert record["summary"]["grading_identity"]["version"] == kp.GRADING_RULE_VERSION
    edit(record["summary"])
    recs[1].write_text(json.dumps(record), encoding="utf-8")
    capsys.readouterr()
    assert kp.main(["compare", "--a", str(recs[0]), "--b", str(recs[1])]) == 2
    assert kp.REFUSALS[code] in capsys.readouterr().err


# Pins of the two identities. A failure means a hashed source file changed (see
# kp.IDENTITY_SOURCES): records graded before the edit no longer compare with records graded
# after it. Update a pin only deliberately, after checking the edit; when the graded text or a
# rule changes meaning, also bump kp.GRADING_RULE_VERSION.
GRADING_SHA256_PIN = "9104ee7271660ffbdd2d99a9b0d05d69a90d9790e281cb5176c788b961b58fa4"
PROMPT_SHA256_PIN = "938898e93df8ed4aa68f9ff49d91b339a82effcaf6f851e2615c4eb57c55bae2"


def test_identity_sources_are_the_grader_and_the_module_holding_the_shared_text_rules():
    assert [p.name for p in kp.IDENTITY_SOURCES] == ["keypoints.py", "judging.py"]
    assert kp.gold_text.__module__ == "mainframe_rag.eval.judging"


def test_grading_identity_changes_only_deliberately():
    assert kp.GRADING_IDENTITY == {"version": "2", "sha256": GRADING_SHA256_PIN}, (
        "a grading source file changed: bump the pin deliberately (see the comment above)")


def test_prompt_identity_changes_only_deliberately():
    assert kp.PROMPT_SHA256 == PROMPT_SHA256_PIN, (
        "a judge prompt or assembly source file changed: bump the pin deliberately (see above)")
