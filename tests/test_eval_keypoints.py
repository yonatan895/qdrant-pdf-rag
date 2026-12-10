"""Key-point grading of answer reports (docs/eval.md "Key-point grading").

Synthetic rows only; every text carries a SENTINEL so the tests can prove no question, key-point,
cue or answer text reaches the summary, stdout or stderr. The judge is a loopback stand-in on
127.0.0.1; expected scores are computed by hand in the comments."""

from __future__ import annotations

import hashlib
import json
import os
import socket
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

from mainframe_rag.agent.answer import VERIFICATION_STATES
from mainframe_rag.eval import keypoints as kp
from mainframe_rag.eval.judging import JudgeError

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
        answer("G-1", "Use WX7 then fooB. [1] SENTINELANS1"),
        answer("G-2", "Only ZZ9 here SENTINELANS2"),
        answer("G-3", "RR5 and RR6 SENTINELANS3", state="insufficient_evidence", verdict="fail"),
        answer("G-4", "TT1 is set to 5 SENTINELANS4"),
        answer("G-5", "MM2 is the value SENTINELANS5"),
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
        {"kp": "K1", "status": "covered", "span": "WX7"},
        {"kp": "K2", "status": "covered", "span": "fooA appears"},
        {"kp": "K3", "status": "covered", "span": "fooB. SENTINELANS1"},
        {"kp": "K4", "status": "missing"}]}),
    "SENTINELANS2": "The answer covers K1 and K2 well.",
    "SENTINELANS4": FENCE + "json\n" + json.dumps({"points": [
        {"kp": "K1", "status": "contradicted", "span": "set to 5"},
        {"kp": "K2", "status": "covered", "span": "TT1"}]}) + "\n" + FENCE,
    "SENTINELANS5": json.dumps({"points": [{"kp": "K1", "status": "covered", "span": "MM2"}]}),
}


class StandIn:
    """OpenAI-compatible chat/completions stand-in; replies by the answer sentinel it finds."""

    def __init__(self, status: int = 200) -> None:
        self.requests: list[dict[str, Any]] = []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args: Any) -> None:
                return

            def do_POST(self) -> None:
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                outer.requests.append({"path": self.path, "headers": dict(self.headers), "body": body})
                user = body["messages"][-1]["content"]
                content = next((v for k, v in REPLIES.items() if k in user), "{}")
                payload = json.dumps({"choices": [{"message": {"content": content}}]}).encode()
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
    assert (jdg["essential"]["n"], jdg["essential"]["mean"]) == (5, 0.3333)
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
                               "max_tokens": 512, "reasoning_effort": "low"}
    assert s["report"]["ungraded_rows"] == 1 and s["rows_not_in_report"] == []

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


ROW = kp.GradedRow(id="R-1", query_class="c", question="q", cues=(), points=(
    kp.KeyPoint("K1", "t", "essential", (), ()), kp.KeyPoint("K2", "t", "essential", (), ())))


@pytest.mark.parametrize(("reply", "statuses", "faults"), [
    (('{"points": [{"kp": "K1", "status": "covered", "span": ""}, '
      '{"kp": "K2", "status": "covered", "span": "two"}]}'),
     {"K1": "missing", "K2": "covered"}, {"span_not_in_answer": 1}),
    ('{"points": [{"kp": "K1", "status": "contradicted", "span": "one"}, {"kp": "K9", "status": "missing"}]}',
     {"K1": "contradicted", "K2": "missing"}, {"unknown_point": 1, "point_omitted": 1}),
])
def test_judge_reply_span_and_point_faults(reply, statuses, faults):
    points, found = kp.parse_judge_reply(reply, ROW, "one two")
    assert {k: v["status"] for k, v in points.items()} == statuses
    assert dict(found) == faults


@pytest.mark.parametrize("reply", [
    "covered", '{"points": "covered"}', '{"points": [{"kp": "K1", "status": "partial"}]}'])
def test_judge_reply_without_the_shape_is_an_error_with_no_text(reply):
    with pytest.raises(JudgeError) as caught:
        kp.parse_judge_reply(reply, ROW, "one two")
    assert str(caught.value) == "judge_reply_unparseable"


@pytest.mark.parametrize("failure", ["status", "transport"])
def test_judge_transport_failures_are_error_rows(tmp_path, capsys, failure):
    paths = build(tmp_path, rows=graded_rows()[4:], report={"results": [report_rows()[4]]})
    srv = StandIn(status=500) if failure == "status" else None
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
    reason = {"status": "judge_http_status", "transport": "judge_transport"}[failure]
    assert code == 1 and s["judge"]["errors"] == {reason: 1}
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


def test_compare_with_a_judge_and_refusal_of_another_judge_identity(tmp_path, judge, capsys):
    key_file = tmp_path / "key"
    key_file.write_text(KEY, encoding="utf-8")
    recs = {}
    for name, seed in (("a", "7"), ("b", "7"), ("c", "8")):
        (tmp_path / name).mkdir()
        paths = build(tmp_path / name)
        recs[name] = paths["dir"] / "g.json"
        argv = judge_argv(judge.url, key_file)
        argv[argv.index("--judge-seed") + 1] = seed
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
