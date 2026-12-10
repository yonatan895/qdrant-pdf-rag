"""scripts/airgap/site_eval.sh: the scheduled site evaluation's read-only status and
its rehearse command.

Hermetic: the cluster client is a recording fake serving Kubernetes-shaped objects
from a state file; the script's own formatting runs on them. Every client call is
recorded, so each test proves which verbs ran: status reads only, rehearse adds
exactly one create of a Job from the CronJob."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from datetime import UTC, datetime
from pathlib import Path

import pytest

from tests.helpers_airgap import make_bin_tree, system_path, write_stub

NS = "site-ns"
APP = "rag-site-eval"
PAGE_START = "SITE EVALUATION (text-free; nothing here was applied)"
SCHEDULED_NAME = re.compile(r"^rag-site-eval-[0-9]+$")
# Free text the cluster or a log can hold; none of it may reach the output.
CANARY = "CANARY-free-text-7f3a"

# A fake client: records argv as one JSON line per call, serves the objects in
# the state file (kind -> list of objects), filters by name, label and event
# type, and answers only the output forms the script asks for.
FAKE_KC = r'''#!/usr/bin/env python3
import json, os, sys
a = sys.argv[1:]
with open(os.environ["FAKE_KC_LOG"], "a") as f:
    f.write(json.dumps(a) + "\n")
state_path = os.environ["FAKE_KC_STATE"]
s = json.load(open(state_path))
def flag(name):
    return a[a.index(name) + 1] if name in a else None
if a[:2] != ["-n", "site-ns"]:
    sys.exit(9)
verb = a[2]
if verb in s.get("fail", []) or (len(a) > 3 and a[3] in s.get("fail", [])):
    print("Error from server (Forbidden): " + os.environ.get("CANARY", ""), file=sys.stderr)
    sys.exit(1)
if verb == "get":
    kind = a[3]
    objs = list(s.get(kind, []))
    if flag("-l"):
        key, value = flag("-l").split("=", 1)
        objs = [o for o in objs if o["metadata"].get("labels", {}).get(key) == value]
    if flag("--field-selector"):
        key, value = flag("--field-selector").split("=", 1)
        objs = [o for o in objs if o.get(key) == value]
    out = flag("-o")
    if len(a) > 4 and not a[4].startswith("-"):
        objs = [o for o in objs if o["metadata"]["name"] == a[4]]
        if not objs:
            if "--ignore-not-found" in a:
                sys.exit(0)
            print("Error from server (NotFound)", file=sys.stderr)
            sys.exit(1)
        if out == "name":
            print(kind + ".batch/" + a[4])
        elif out == "json":
            print(json.dumps(objs[0]))
        else:
            sys.exit(8)
    elif out == "json":
        print(json.dumps({"kind": "List", "items": objs}))
    elif kind == "jobs" and out.startswith("jsonpath=") and ".status.conditions" in out:
        for o in objs:
            conds = "".join(c["type"] + "=" + c["status"] + "," for c in o.get("status", {}).get("conditions", []))
            print(o["metadata"]["name"] + "|" + conds)
    else:
        sys.exit(8)
elif verb == "logs":
    pod = a[3].split("/", 1)[1]
    if flag("-c") != "site-eval" or pod not in s.get("logs", {}):
        sys.exit(1)
    print(s["logs"][pod], end="")
elif verb == "create" and a[3] == "job":
    source, name = a[4], a[5]
    if source != "--from=cronjob/rag-site-eval" or not s.get("cronjob"):
        sys.exit(1)
    s.setdefault("jobs", []).append({"metadata": {"name": name, "labels": {"app": "rag-site-eval"}},
                                     "status": {}})
    json.dump(s, open(state_path, "w"))
    print("job.batch/" + name + " created")
else:
    sys.exit(7)
'''


def _minute(stamp: str) -> int:
    return int(datetime.strptime(stamp, "%Y-%m-%dT%H:%MZ").replace(tzinfo=UTC).timestamp()) // 60


NIGHT = f"{APP}-{_minute('2026-12-09T01:30Z')}"


def _cronjob():
    return {"metadata": {"name": APP, "labels": {"app": APP}},
            "spec": {"schedule": "30 1 * * *", "suspend": False},
            "status": {"lastScheduleTime": "2026-12-09T01:30:00Z", "lastSuccessfulTime": "2026-12-09T03:02:11Z"}}


def _claim():
    return {"metadata": {"name": APP, "labels": {"app": APP}}, "spec": {"accessModes": ["ReadWriteOnce"]},
            "status": {"phase": "Bound", "capacity": {"storage": "1Gi"}}}


def _job(name, created, conditions=(), **status):
    return {"metadata": {"name": name, "labels": {"app": APP}, "creationTimestamp": created},
            "status": {"conditions": [{"type": t, "status": "True", "reason": r, "message": CANARY}
                                      for t, r in conditions], **status}}


def _pod(name, job, created, phase, exit_code=None, message=None, waiting=None):
    container = {"name": "site-eval", "state": {"running": {"startedAt": created}}}
    if exit_code is not None:
        container["state"] = {"terminated": {"exitCode": exit_code, "reason": "Completed" if exit_code == 0 else "Error",
                                             "message": message or ""}}
    if waiting:
        container["state"] = {"waiting": {"reason": waiting, "message": CANARY}}
    return {"metadata": {"name": name, "labels": {"app": APP, "job-name": job}, "creationTimestamp": created},
            "status": {"phase": phase, "containerStatuses": [container]}}


def _event(kind, name, reason, count, last, type_="Warning"):
    return {"type": type_, "involvedObject": {"kind": kind, "name": name}, "reason": reason, "count": count,
            "lastTimestamp": last, "message": f"0/3 nodes are available: {CANARY}"}


@pytest.fixture
def tree(tmp_path):
    make_bin_tree(tmp_path, ["common.sh", "site_eval.sh"])
    for name in ("kubectl", "oc"):
        write_stub(tmp_path / "bin" / name, FAKE_KC)
    return tmp_path


def _state(tree, **state):
    (tree / "state.json").write_text(json.dumps(state))


def _run(tree, *args, **env):
    full = {"PATH": system_path(tree / "bin"), "NAMESPACE": NS, "FAKE_KC_LOG": str(tree / "calls.jsonl"),
            "FAKE_KC_STATE": str(tree / "state.json"), "CANARY": CANARY}
    full.update(env)
    if not (tree / "state.json").exists():
        _state(tree)
    return subprocess.run(["sh", str(tree / "scripts" / "airgap" / "site_eval.sh"), *args], env=full, cwd=tree,
                          capture_output=True, text=True, timeout=60, check=False)


def _calls(tree):
    path = tree / "calls.jsonl"
    return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


def _assert_read_only(tree):
    verbs = [call[2] for call in _calls(tree)]
    assert verbs and set(verbs) <= {"get", "logs"}, verbs


def _no_free_text(result):
    assert CANARY not in result.stdout and CANARY not in result.stderr


def test_status_with_the_evaluation_off_prints_one_line_and_exits_0(tree):
    result = _run(tree, "status")
    assert result.returncode == 0, result.stderr
    assert result.stdout == f"site evaluation: off (no cronjob/{APP} in namespace {NS})\n"
    _assert_read_only(tree)
    assert _calls(tree) == [["-n", NS, "get", "cronjob", APP, "--ignore-not-found", "--request-timeout=30s",
                             "-o", "name"]]


def test_status_of_a_completed_night_shows_its_job_pod_receipt_and_page(tree):
    receipt = {"night": NIGHT, "status": "ran", "reason": "rehearsed", "units": 4, "seconds_p50": 18.2}
    log = f"start-up line {CANARY}\n{PAGE_START}\nnight      status  reason\n{NIGHT}  ran  rehearsed\n"
    _state(tree, cronjob=[_cronjob()], pvc=[_claim()],
           jobs=[_job(NIGHT, "2026-12-09T01:30:00Z", [("Complete", "")], startTime="2026-12-09T01:30:02Z",
                      completionTime="2026-12-09T01:41:09Z", succeeded=1)],
           pods=[_pod(f"{NIGHT}-abcde", NIGHT, "2026-12-09T01:30:02Z", "Succeeded", 0,
                      json.dumps(receipt, indent=1) + "\n")],
           events=[_event("Pod", f"{NIGHT}-abcde", "BackOff", 1, "2026-12-09T01:31:00Z")],
           logs={f"{NIGHT}-abcde": log})
    result = _run(tree, "status")
    assert result.returncode == 0, result.stderr
    out = result.stdout
    assert out.startswith(f"site evaluation: on (cronjob/{APP})\n== schedule\n"
                          "schedule: 30 1 * * * (the cluster's CronJob clock); suspended: false; "
                          "last scheduled: 2026-12-09T01:30:00Z; last successful: 2026-12-09T03:02:11Z\n")
    assert f"claim: {APP}; phase: Bound; capacity: 1Gi; access: ReadWriteOnce\n" in out
    assert (f"job: {NIGHT}; scheduled 2026-12-09T01:30Z; state: Complete; started: 2026-12-09T01:30:02Z; "
            "ended: 2026-12-09T01:41:09Z; pods succeeded: 1; failed: -\n") in out
    assert f"pod: {NIGHT}-abcde; job: {NIGHT}; phase: Succeeded; exit: 0; reason: Completed\n" in out
    assert "  receipt: " + json.dumps(receipt, separators=(",", ":")) + "\n" in out
    # Only Job and CronJob events are the cluster's reason for a night.
    assert "BackOff" not in out
    assert out.endswith(f"== the page, as the newest pod printed it (pod {NIGHT}-abcde)\n"
                        f"{PAGE_START}\nnight      status  reason\n{NIGHT}  ran  rehearsed\n")
    assert "start-up line" not in out
    _no_free_text(result)
    _assert_read_only(tree)
    assert ["-n", NS, "logs", f"pod/{NIGHT}-abcde", "-c", "site-eval", "--request-timeout=30s"] in _calls(tree)


def test_status_of_a_failed_night_shows_exit_3_and_its_receipt(tree):
    receipt = {"night": NIGHT, "status": "failed", "reason": "model_unreachable"}
    _state(tree, cronjob=[_cronjob()], pvc=[_claim()],
           jobs=[_job(NIGHT, "2026-12-09T01:30:00Z", [("Failed", "PodFailurePolicy")], failed=1)],
           pods=[_pod(f"{NIGHT}-x1", NIGHT, "2026-12-09T01:30:02Z", "Failed", 3, json.dumps(receipt))],
           logs={f"{NIGHT}-x1": f"{PAGE_START}\n{NIGHT}  failed  model_unreachable\n"})
    result = _run(tree, "status")
    assert result.returncode == 0, result.stderr
    assert f"job: {NIGHT}; scheduled 2026-12-09T01:30Z; state: Failed/PodFailurePolicy;" in result.stdout
    assert f"pod: {NIGHT}-x1; job: {NIGHT}; phase: Failed; exit: 3; reason: Error\n" in result.stdout
    assert "  receipt: " + json.dumps(receipt, separators=(",", ":")) + "\n" in result.stdout
    assert result.stdout.endswith(f"{PAGE_START}\n{NIGHT}  failed  model_unreachable\n")
    _no_free_text(result)
    _assert_read_only(tree)


def test_status_of_a_night_that_got_no_pod_shows_the_clusters_reason(tree):
    earlier = f"{APP}-{_minute('2026-12-08T01:30Z')}"
    _state(tree, cronjob=[_cronjob()], pvc=[_claim()],
           jobs=[_job(earlier, "2026-12-08T01:30:00Z", [("Complete", "")], succeeded=1),
                 _job(NIGHT, "2026-12-09T01:30:00Z")],
           pods=[_pod(f"{earlier}-p", earlier, "2026-12-08T01:30:02Z", "Succeeded", 0, '{"status":"ran"}')],
           events=[_event("Job", NIGHT, "FailedCreate", 3, "2026-12-09T01:35:00Z"),
                   _event("CronJob", APP, "MissSchedule", 1, "2026-12-07T02:31:00Z"),
                   _event("Job", "ingest", "FailedCreate", 1, "2026-12-09T01:00:00Z"),
                   _event("Job", NIGHT, "Created", 1, "2026-12-09T01:30:00Z", type_="Normal")],
           logs={f"{earlier}-p": f"{PAGE_START}\nearlier page\n"})
    result = _run(tree, "status")
    assert result.returncode == 0, result.stderr
    assert f"job: {NIGHT}; scheduled 2026-12-09T01:30Z; state: no pod running;" in result.stdout
    section = result.stdout.split("Warning events of the CronJob and its Jobs)\n", 1)[1].split("== ", 1)[0]
    assert section == (f"cronjob: {APP}; reason: MissSchedule; count: 1; last: 2026-12-07T02:31:00Z\n"
                       f"job: {NIGHT}; reason: FailedCreate; count: 3; last: 2026-12-09T01:35:00Z\n")
    # The newest pod is the earlier night's: its page is the last one printed.
    assert result.stdout.endswith(f"(pod {earlier}-p)\n{PAGE_START}\nearlier page\n")
    _no_free_text(result)
    _assert_read_only(tree)


def test_status_marks_a_job_started_by_hand_and_withholds_a_termination_message_that_is_not_a_receipt(tree):
    hand = f"{APP}-rehearse-20261208101500"
    huge = f"{APP}-{'9' * 40}"
    _state(tree, cronjob=[_cronjob()],
           jobs=[_job(huge, "2026-12-07T10:15:00Z", [("Complete", "")]), _job(hand, "2026-12-08T10:15:00Z", active=1)],
           pods=[_pod(f"{hand}-q", hand, "2026-12-08T10:15:01Z", "Failed", 1, f"Traceback: {CANARY}"),
                 _pod(f"{hand}-r", hand, "2026-12-08T10:16:01Z", "Pending", waiting="ImagePullBackOff")],
           logs={})
    result = _run(tree, "status")
    assert result.returncode == 0, result.stderr
    assert f"claim: absent (no pvc/{APP})\n" in result.stdout
    assert f"job: {hand}; by hand; state: running;" in result.stdout
    assert f"job: {huge}; scheduled -; state: Complete;" in result.stdout
    assert "receipt: not shown (the termination message is not one JSON object of at most 4096 bytes)\n" \
        in result.stdout
    assert f"pod: {hand}-r; job: {hand}; phase: Pending; waiting: ImagePullBackOff\n" in result.stdout
    assert result.stdout.endswith(f"(pod {hand}-r)\nnot readable (the pod's log cannot be read)\n")
    _no_free_text(result)
    _assert_read_only(tree)


@pytest.mark.parametrize("unreadable", ["cronjob", "pods", "events"])
def test_status_refuses_with_a_fixed_message_when_a_read_fails(tree, unreadable):
    _state(tree, cronjob=[_cronjob()], fail=[unreadable])
    result = _run(tree, "status")
    assert result.returncode == 1
    assert result.stderr.startswith("FAIL: cannot read ")
    assert "nothing was changed" in result.stderr
    _no_free_text(result)
    _assert_read_only(tree)


def test_rehearse_creates_exactly_one_job_under_a_name_that_is_never_a_scheduled_one(tree):
    _state(tree, cronjob=[_cronjob()],
           jobs=[_job(NIGHT, "2026-12-09T01:30:00Z", [("Complete", "")]),
                 _job(f"{APP}-rehearse-20261208101500", "2026-12-08T10:15:00Z", [("Failed", "PodFailurePolicy")])])
    before = datetime.now(UTC).strftime("%Y%m%d%H%M%S")
    result = _run(tree, "rehearse")
    after = datetime.now(UTC).strftime("%Y%m%d%H%M%S")
    assert result.returncode == 0, result.stderr
    name = result.stdout.splitlines()[0]
    assert re.fullmatch(r"rag-site-eval-rehearse-[0-9]{14}", name)
    assert before <= name.rsplit("-", 1)[1] <= after
    assert not SCHEDULED_NAME.match(name)
    calls = _calls(tree)
    writes = [c for c in calls if c[2] not in ("get", "logs")]
    assert writes == [["-n", NS, "create", "job", f"--from=cronjob/{APP}", name, "--request-timeout=30s"]]
    # It returns at once: no wait, no log follow after the create.
    assert calls[-1] == writes[0]
    created = json.loads((tree / "state.json").read_text())["jobs"]
    assert [j["metadata"]["name"] for j in created][-1] == name


def test_rehearse_without_the_cronjob_refuses_and_creates_nothing(tree):
    result = _run(tree, "rehearse")
    assert result.returncode == 1
    assert result.stderr == (f"FAIL: no cronjob/{APP} in namespace {NS}: the site evaluation is off "
                             "(deploy with SITE_EVAL_ENABLED=true first); nothing was created\n")
    _assert_read_only(tree)


@pytest.mark.parametrize("conditions", [(), (("Suspended", ""),)], ids=["running", "suspended"])
def test_rehearse_while_an_evaluation_job_has_not_finished_refuses_and_creates_nothing(tree, conditions):
    _state(tree, cronjob=[_cronjob()], jobs=[_job(NIGHT, "2026-12-09T01:30:00Z", conditions, active=1)])
    result = _run(tree, "rehearse")
    assert result.returncode == 1
    assert "an evaluation Job in namespace site-ns has not finished" in result.stderr
    _assert_read_only(tree)


@pytest.mark.parametrize("command", ["status", "rehearse"])
def test_dry_run_calls_no_client(tree, command):
    _state(tree, cronjob=[_cronjob()])
    result = _run(tree, command, AIRGAP_DRYRUN="1")
    assert result.returncode == 0, result.stderr
    assert result.stdout.startswith("[dryrun] ")
    assert _calls(tree) == []


@pytest.mark.parametrize("args", [(), ("start",), ("status", "rehearse"), ("rehearse", "--now")])
def test_bad_arguments_refuse_before_any_client_call(tree, args):
    result = _run(tree, *args)
    assert result.returncode == 2
    assert result.stderr.startswith("FAIL: ")
    assert _calls(tree) == []



def _drawn_arm_values(count: int = 8) -> list[str]:
    """Values of the arms grammar over the registry's own key names (the keys an unquoted
    assignment word would set if the value could act as shell text): seeded, so a failure
    replays."""
    import random

    from scripts.airgap.operator_keys import operator_env_keys

    rng = random.Random(20261210)
    keys = sorted(operator_env_keys())
    words = ["true", "false", "low", "xhigh", "0", "32", "016", "999999"]
    values = ["none", "default"]
    while len(values) < count:
        values.append(",".join(
            "+".join(f"{rng.choice(keys)}:{rng.choice(words)}" for _ in range(rng.randint(1, 4)))
            for _ in range(rng.randint(1, 4))))
    return values


def test_an_arm_value_sourced_in_any_quoting_sets_only_its_key(tmp_path):
    """The property that replaces any scan of airgap.env: a value of the grammar, written bare,
    single- or double-quoted, with or without export, and sourced by dash, sets SITE_EVAL_ARMS
    to exactly the value and nothing else (a serving key preset as a canary keeps its value,
    no other variable appears or changes), runs nothing and creates no file."""
    from mainframe_rag.eval import site_arms

    dash = shutil.which("dash") or "sh"
    marker = "@@SOURCED@@"
    script = f'set; echo {marker}; . ./airgap.env; set; echo {marker}; printf "%s" "$SITE_EVAL_ARMS"'

    def names(block: str) -> dict[str, str]:
        found = {}
        for line in block.splitlines():
            m = re.match(r"([A-Za-z_][A-Za-z0-9_]*)=(.*)", line)
            if m:
                found[m.group(1)] = m.group(2)
        return found

    for number, value in enumerate(_drawn_arm_values()):
        assert re.fullmatch(site_arms.PATTERN, value), value
        for prefix in ("", "export "):
            for quote in ("", "'", '"'):
                work = tmp_path / f"{number}-{len(prefix)}-{len(quote) and ord(quote)}"
                work.mkdir()
                (work / "airgap.env").write_text(f"{prefix}SITE_EVAL_ARMS={quote}{value}{quote}\n")
                r = subprocess.run([dash, "-c", script], cwd=work, capture_output=True, text=True, check=False,
                                   env={"PATH": "/usr/bin:/bin", "ANSWER_SELECT_ENABLED": "canary"}, timeout=5)
                assert r.returncode == 0 and r.stderr == "", (value, prefix, quote, r.stderr)
                before, after, seen = r.stdout.split(marker + "\n")
                changed = {k for k, v in names(after).items() if names(before).get(k) != v}
                assert changed == {"SITE_EVAL_ARMS"}, (value, prefix, quote, changed)
                assert seen == value and names(after)["ANSWER_SELECT_ENABLED"] == "'canary'"
                assert [p.name for p in work.iterdir()] == ["airgap.env"]


def test_the_arms_grammar_admits_no_character_outside_its_alphabet():
    """The alphabet is letters, digits and _ : + , only, and PATTERN admits nothing else: no
    character sh treats specially in an assignment word (space, quotes, $, backquote, backslash, = ; & | # < > ( ) * ? [ ~ !,
    a NUL, a non-ASCII space). Inserted anywhere in a valid value, any other character makes it
    a refusal for the parser, validate and the chart schema alike, which share PATTERN."""
    import json
    import string

    from scripts.airgap import operator_keys

    from mainframe_rag.eval import site_arms

    assert frozenset(string.ascii_letters + string.digits + "_:+,") == site_arms.ALPHABET
    valid = "ANSWER_HIT_LIMIT:32+ANSWER_SELECT_ENABLED:false,RERANK_ENABLED:true"
    assert re.fullmatch(site_arms.PATTERN, valid)
    outside = [c for c in map(chr, [*range(256), 0x2003, 0x3000]) if c not in site_arms.ALPHABET]
    for c in outside:
        for at in range(len(valid) + 1):
            assert not re.fullmatch(site_arms.PATTERN, valid[:at] + c + valid[at:]), (repr(c), at)
    schema_path = Path(__file__).resolve().parents[1] / "charts/mainframe-rag/values.schema.json"
    schema = json.loads(schema_path.read_text())
    assert schema["properties"]["siteEval"]["properties"]["arms"]["pattern"] == site_arms.PATTERN
    assert site_arms.FORM in operator_keys.OPERATOR_KEYS_BY_NAME["SITE_EVAL_ARMS"].description
