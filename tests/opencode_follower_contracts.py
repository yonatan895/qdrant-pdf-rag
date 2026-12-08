"""The kit's follower plugin on the pinned OpenCode: ledger, decisions injection and the launch line.

Host-run, never collected by CI: runs the pinned OpenCode in the sandbox of helpers_opencode_sandbox.py
(user, net, mount and pid namespaces plus bwrap; a stub model; egress sinks) with the kit's managed config
and its plugins in /etc/opencode/plugins, as in the image. Workers start through the launch line
mfr-agent-workers uses (mfr-opencode run --mfr-config ... --mfr-worker ...). The standing-decisions
file is a single-file read-only bind, as agents_vm.py mounts it, so a save by rename on the host shows
the old inode with no links inside. Needs unshare, bwrap and MFR_OPENCODE_BIN naming the pinned binary;
the hc tests also need MFR_HC_BIN naming the pinned herdr-core. Otherwise it skips (not a pass). Run it
after changing the follower plugin, the launch line, the start queue, the containers' main program line
(keeper in scripts/devkit/_agents_vm/containers.py), the OpenCode pin or the herdr-core pin:

    MFR_OPENCODE_BIN=/path/to/opencode MFR_HC_BIN=/path/to/herdr-core \
        mfr-pytest -m 2000 <checkout> tests/opencode_follower_contracts.py

The hc test runs its own core inside the sandbox (HOME and the runtime directory under the probe's
/work), never the host's. Owner doc: docs/agents-vm.md#follower-plugin.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shlex
from pathlib import Path

import pytest
from scripts.devkit import agents_vm as vm

from tests import helpers_devkit_kit as kit
from tests import helpers_opencode_sandbox as oc
from tests import test_devkit_advisor as advisor_tests
from tests import test_devkit_agent_tools as agent_tools_tests

DECISIONS = "/etc/mfr-agents/standing-decisions.md"
FIRST = "- 2026-12-01 first decision\n"
SECOND = "- 2026-12-01 first decision\n- 2026-12-04 second decision\n"
HEAD = "STANDING DECISIONS sha256:{} (newest last; a decision newer than your brief wins over it)\n"
UNAVAILABLE = "STANDING DECISIONS unavailable"
LAUNCH = 'mfr-opencode run --mfr-config /work/briefs/{name}.json --mfr-worker {name} "Start now"'
# mfr-agent-workers start puts its time-limit supervisor in front of the launch line.
SUPERVISED = "python3 /opt/kit/mfr-agent-workers supervise --limit 3300 -- " + LAUNCH
SCRIPT = [{"tool": "shell", "args": {"command": "git status"}},
          {"tool": "write", "args": {"path": "src/x.txt", "content": "abc"}}]
HC_PIN = oc.REPO / "images/devkit/agents/herdr-core-pin.txt"


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


@pytest.fixture(scope="module")
def binary() -> Path:
    why = oc.unavailable()
    if why:
        pytest.skip(f"OpenCode sandbox: {why}")
    path, why = oc.pinned_binary()
    if path is None:
        pytest.skip(f"OpenCode sandbox: {why}")
    return path


def _worker(binary: Path, root: Path, *, on_primary: dict | None = None, env: dict | None = None,
            binds: list | None = None) -> tuple[oc.Sandbox, Path]:
    """A sandbox with the decisions file bound from the host, a brief config, and the stub's script."""
    root.mkdir(parents=True, exist_ok=True)
    decisions = root / "host-decisions.md"
    decisions.write_text(FIRST, encoding="utf-8")
    sb = oc.Sandbox(root / "sb", binary, binds=[(decisions, DECISIONS), *(binds or [])],
                    env={"MFR_DECISIONS_FILE": DECISIONS, **(env or {})})
    sb.host("/work/briefs/w-1.md").parent.mkdir(parents=True, exist_ok=True)
    sb.host("/work/briefs/w-1.md").write_text("TASK BRIEF\n\nWrite src/x.txt\n", encoding="utf-8")
    sb.write_json("/work/briefs/w-1.json", {"instructions": ["/work/briefs/w-1.md"]})
    mode: dict = {"script": SCRIPT, "final": "DONE"}
    if on_primary:
        mode["on_primary"] = {str(n): {**act, "path": str(decisions)} for n, act in on_primary.items()}
    sb.write_json("/work/stub-mode.json", mode)
    return sb, decisions


def _ledger(sb: oc.Sandbox, name: str = "w-1") -> list[dict]:
    path = sb.work / ".mfr/ledger" / f"{name}.jsonl"
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()] if path.exists() else []


def _decisions_text(result: oc.Result) -> list[str]:
    """Per primary request, the system-prompt text from the first STANDING DECISIONS line on."""
    out = []
    for request in (r for r in result.stub if r.get("kind") == "primary"):
        parts = []
        for message in request["body"].get("messages", []):
            if message.get("role") == "system":
                content = message.get("content")
                parts += [content] if isinstance(content, str) else [p.get("text", "") for p in content or []]
        system = "\n".join(parts)
        at = system.rfind("STANDING DECISIONS")
        out.append(system[at:] if at >= 0 else "")
    return out


def test_a_worker_run_writes_start_tool_step_and_end_to_its_ledger(binary, tmp_path):
    sb, _ = _worker(binary, tmp_path)
    result = sb.run(LAUNCH.format(name="w-1"))
    assert result.rc == 0, result.output
    assert result.sinks == []  # the plugin loads offline and sends nothing
    ledger = _ledger(sb)
    assert [r["n"] for r in ledger] == list(range(len(ledger)))
    assert [(r["k"], r.get("phase"), r.get("tool")) for r in ledger if r["k"] != "step"] == [
        ("start", None, None), ("tool", "before", "shell"), ("tool", "after", "shell"),
        ("tool", "before", "write"), ("tool", "after", "write"), ("end", None, None)]
    start, end = ledger[0], ledger[-1]
    version = re.search(r"^version: *(\S+)$", oc.PIN.read_text(encoding="utf-8"), re.MULTILINE)
    assert start["w"] == "w-1" and start["cwd"] == "/work/repo" and start["opencode"] == version.group(1)
    assert start["decisions_sha256"] == _sha(FIRST)
    assert start["brief_sha256"] == _sha("TASK BRIEF\n\nWrite src/x.txt\n")
    shell = next(r for r in ledger if r.get("tool") == "shell" and r.get("phase") == "after")
    assert (shell["cmd"], shell["exit"], shell["status"]) == ("git status", 0, "completed")
    write = next(r for r in ledger if r.get("tool") == "write" and r.get("phase") == "after")
    assert (write["path"], write["bytes"]) == ("src/x.txt", 3)
    assert end["outcome"] == "succeeded" and end["head"] == start["head"]
    assert sum(r["k"] == "step" for r in ledger) == 3 and all(r["tokens_in"] == 100 for r in ledger if r["k"] == "step")
    raw = (sb.work / ".mfr/ledger/w-1.jsonl").read_text(encoding="utf-8")
    for absent in ("abc", "Start now", "TASK BRIEF", "first decision", "sandbox-not-a-key", "/run/secrets"):
        assert absent not in raw, absent


def test_a_rate_limited_request_counts_in_its_step_and_in_the_end_records_total(binary, tmp_path):
    # The stub answers the second primary request 429 once; OpenCode retries it and the run goes on.
    sb, _ = _worker(binary, tmp_path)
    mode = json.loads(sb.host("/work/stub-mode.json").read_text(encoding="utf-8"))
    sb.write_json("/work/stub-mode.json", {**mode, "status_once": {"1": 429}})
    result = sb.run(LAUNCH.format(name="w-1"))
    assert result.rc == 0, result.output
    assert [r["status"] for r in result.stub if r.get("kind") == "stub-status"] == [429]
    assert sum(r.get("kind") == "primary" and r["ntool"] == 1 for r in result.stub) == 2  # served on the retry
    ledger = _ledger(sb)
    assert [r["retry"] for r in ledger if r["k"] == "step"] == [0, 1, 0]
    end = ledger[-1]
    assert (end["k"], end["outcome"], end["retry"], end["retry_total"]) == ("end", "succeeded", 0, 1)
    assert ledger[0]["plugin"] == "3"


def test_the_decisions_reach_every_request_and_an_in_place_edit_reaches_the_next(binary, tmp_path):
    # The stub rewrites the host file in place while it serves request 1; request 2 carries the new text.
    sb, _ = _worker(binary, tmp_path, on_primary={1: {"content": SECOND}})
    result = sb.run(LAUNCH.format(name="w-1"))
    assert result.rc == 0, result.output
    first, second = HEAD.format(_sha(FIRST)[:12]) + FIRST, HEAD.format(_sha(SECOND)[:12]) + SECOND
    assert _decisions_text(result) == [first, first, second]
    assert [r["sha256"] for r in _ledger(sb) if r["k"] == "decisions"] == [_sha(SECOND)]


def test_a_save_by_rename_on_the_host_injects_the_unavailable_line_never_the_old_text(binary, tmp_path):
    sb, _ = _worker(binary, tmp_path, on_primary={1: {"content": SECOND, "replace": True}})
    result = sb.run(LAUNCH.format(name="w-1"))
    assert result.rc == 0, result.output
    first = HEAD.format(_sha(FIRST)[:12]) + FIRST
    assert _decisions_text(result) == [first, first, UNAVAILABLE]
    errors = [r for r in _ledger(sb) if r["k"] == "error"]
    assert [(r["where"], set(r)) for r in errors] == [("decisions-replaced", {"v", "t", "w", "s", "n", "k", "where"})]


def test_a_read_only_ledger_directory_leaves_the_run_and_the_injection_alone(binary, tmp_path):
    sb, _ = _worker(binary, tmp_path, env={"MFR_LEDGER_DIR": "/etc/opencode/ledger"})
    (sb.root / "etc-opencode/ledger").mkdir()  # inside the read-only /etc/opencode bind
    result = sb.run(LAUNCH.format(name="w-1"))
    assert result.rc == 0, result.output
    assert list((sb.root / "etc-opencode/ledger").iterdir()) == []
    assert _decisions_text(result) == [HEAD.format(_sha(FIRST)[:12]) + FIRST] * 3


def test_a_worker_stopped_by_sigterm_exits_143_and_its_ledger_ends_failed(binary, tmp_path):
    # The stub holds request 1 for 30 s; the run is stopped while it waits, as hc kill or a restart would.
    sb, _ = _worker(binary, tmp_path, on_primary={1: {"content": FIRST, "sleep": 30}})
    result = sb.run(f"{LAUNCH.format(name='w-1')} & p=$!; sleep 6; kill -TERM $p; wait $p; echo worker-rc=$?")
    assert result.rc == 0 and "worker-rc=143" in result.output, result.output
    ledger = _ledger(sb)
    assert [(r["k"], r.get("outcome")) for r in ledger if r["k"] in ("start", "end")] == [
        ("start", None), ("end", "failed")]


@pytest.fixture(scope="module")
def hc_binary(binary) -> Path:
    named = os.environ.get("MFR_HC_BIN", "")
    if not Path(named).is_file():
        pytest.skip("MFR_HC_BIN names no herdr-core binary")
    want = re.search(r"^binary-sha256: *([0-9a-f]{64})$", HC_PIN.read_text(encoding="utf-8"), re.MULTILINE)
    assert want, "herdr-core-pin.txt has no binary-sha256"
    if hashlib.sha256(Path(named).read_bytes()).hexdigest() != want.group(1):
        pytest.skip("MFR_HC_BIN is not the binary pinned in herdr-core-pin.txt")
    return Path(named)


HC_SCRIPT = r"""
mkdir -p /work/home/run && chmod 700 /work/home/run
hc server start > /dev/null || exit 90
mfr-opencode run "warm up" > /dev/null 2>&1
hc run --bg --json --name w-1 --cwd /work/repo --no-parent --label herdr.space=mfr --label herdr.tab=w-1 \
    -- LAUNCH > /work/hc-run.json
sleep 3
hc ls --json > /work/hc-ls-live.json
hc wait w-1 --timeout 90 --json > /work/hc-wait.json
hc get w-1 --json > /work/hc-get.json
hc server stop > /dev/null
"""


# One call per refusal kind a headless worker meets, between allowed calls (docs/agents-vm.md#follower-plugin).
REFUSING = [{"tool": "shell", "args": {"command": "git status"}},
            {"tool": "shell", "args": {"command": "git push origin main"}},
            {"tool": "shell", "args": {"command": "make build"}},
            {"tool": "read", "args": {"path": "/etc/hostname"}},
            {"tool": "edit", "args": {"path": ".opencode/x", "oldString": "hello", "newString": "bye"}},
            {"tool": "write", "args": {"path": ".opencode/y", "content": "CONTENT-MARKER"}},
            {"tool": "webfetch", "args": {"url": "http://example.invalid/"}},
            {"tool": "read", "args": {"path": "missing.txt"}},  # fails, but nothing refused it
            {"tool": "shell", "args": {"command": "echo ok"}}]


def _refusing(binary: Path, root: Path, **kw) -> oc.Sandbox:
    sb, _ = _worker(binary, root, **kw)
    mode = json.loads(sb.host("/work/stub-mode.json").read_text(encoding="utf-8"))
    sb.write_json("/work/stub-mode.json", {**mode, "script": REFUSING})
    (sb.repo / ".opencode").mkdir()
    (sb.repo / ".opencode/x").write_text("hello\n", encoding="utf-8")
    return sb


def test_every_refused_call_writes_one_refusal_record_and_the_end_counts_them(binary, tmp_path):
    sb = _refusing(binary, tmp_path)
    result = sb.run(LAUNCH.format(name="w-1"))
    assert result.rc == 0, result.output
    ledger = _ledger(sb)
    calls = {r["call"]: r["tool"] for r in ledger if r["k"] == "tool" and r["phase"] == "before"}
    order = list(calls)
    refusals = [{k: v for k, v in r.items() if k not in ("v", "t", "w", "s", "n", "k", "call")}
                | {"at": order.index(r["call"])} for r in ledger if r["k"] == "refusal"]
    untrusted = {"untrusted": True}
    assert refusals == [
        {"at": 1, "tool": "shell", "kind": "deny", "permission": "shell", "pattern": "git push*",
         "subject": "git push origin main", **untrusted},
        {"at": 2, "tool": "shell", "kind": "ask-rejected", "permission": "shell", "pattern": None,
         "subject": "make build", **untrusted},
        {"at": 3, "tool": "read", "kind": "external-directory", "permission": "external_directory", "pattern": None,
         "subject": "/etc/*", **untrusted},
        {"at": 4, "tool": "edit", "kind": "policy", "permission": "edit", "pattern": None, "subject": ".opencode/x",
         **untrusted},
        {"at": 5, "tool": "write", "kind": "policy", "permission": "edit", "pattern": None, "subject": ".opencode/y",
         **untrusted},
        {"at": 6, "tool": "webfetch", "kind": "unavailable", "permission": None, "pattern": None, "subject": None},
    ], refusals
    # The allowed git status and echo, and the read of a missing file: no refusal.
    assert [calls[c] for c in order] == [s["tool"] for s in REFUSING]
    missing = next(r for r in ledger if r["k"] == "tool" and r["phase"] == "after" and r["call"] == order[7])
    assert (missing["tool"], missing["status"], missing["path"]) == ("read", "error", "missing.txt")
    end = ledger[-1]
    assert (end["k"], end["outcome"], end["refusals"]) == ("end", "succeeded", 6)
    raw = (sb.work / ".mfr/ledger/w-1.jsonl").read_text(encoding="utf-8")
    for absent in ("CONTENT-MARKER", "hostname", "example.invalid", '"rules"', "non-interactive"):
        assert absent not in raw, absent


# The forms the kit's habits guidance names (docs/agents-vm.md#worker-habits), then the refused forms of the
# 2026-12-04 calibration they replace: an environment prefix, git stash, a /tmp write and a multi-line
# command, which is refused whole for one unlisted line (lines that are each allowed pass, run on the pin).
SANCTIONED = [{"tool": "shell", "args": {"command": "mkdir -p .scratch"}},
              {"tool": "write", "args": {"path": ".scratch/notes.txt", "content": "scratch"}},
              {"tool": "shell", "args": {"command": "mfr-test --limit 30 tests/test_none.py"}},
              {"tool": "shell", "args": {"command": "mfr-test --base tests/test_none.py"}},
              {"tool": "shell", "args": {"command": "git status"}}]
REPLACED = [{"tool": "shell", "args": {"command": "MFR_TEST_LIMIT_S=30 mfr-test tests/test_none.py"}},
            {"tool": "shell", "args": {"command": "mkdir -p .scratch\ncp README.md .scratch/r"}},
            {"tool": "shell", "args": {"command": "git stash push -- README.md"}},
            {"tool": "write", "args": {"path": "/tmp/opencode/notes.txt", "content": "scratch"}}]


def test_a_worker_using_the_habits_forms_meets_no_refusal_and_the_replaced_forms_are_refused(binary, tmp_path):
    sb, _ = _worker(binary, tmp_path)
    mode = json.loads(sb.host("/work/stub-mode.json").read_text(encoding="utf-8"))
    sb.write_json("/work/stub-mode.json", {**mode, "script": SANCTIONED + REPLACED})
    (sb.repo / "README.md").write_text("readme\n", encoding="utf-8")
    result = sb.run(LAUNCH.format(name="w-1"))
    assert result.rc == 0, result.output
    ledger = _ledger(sb)
    order = [r["call"] for r in ledger if r["k"] == "tool" and r["phase"] == "before"]
    assert len(order) == len(SANCTIONED + REPLACED), result.output
    refused = [(order.index(r["call"]), r["kind"], r["pattern"]) for r in ledger if r["k"] == "refusal"]
    at = len(SANCTIONED)
    assert refused == [(at, "ask-rejected", None), (at + 1, "ask-rejected", None), (at + 2, "deny", "git stash*"),
                       (at + 3, "external-directory", None)], refused
    assert (sb.repo / ".scratch/notes.txt").read_text(encoding="utf-8") == "scratch"
    assert ledger[-1]["refusals"] == len(REPLACED)


def test_the_follower_changes_no_refusal_and_an_unwritable_ledger_changes_no_outcome(binary, tmp_path):
    # The same script with the plugin, with the plugin and a read-only ledger directory, and without it:
    # every call gets the same result, and the refused edit and write change nothing.
    outcomes = {}
    for name, kw in (("plugin", {}), ("read-only", {"env": {"MFR_LEDGER_DIR": "/etc/opencode/ledger"}}),
                     ("no-plugin", {})):
        sb = _refusing(binary, tmp_path / name, **kw)
        if name == "read-only":
            (sb.root / "etc-opencode/ledger").mkdir()
        if name == "no-plugin":
            (sb.root / "etc-opencode/plugins/mfr-follower.js").unlink()
        result = sb.run(LAUNCH.format(name="w-1"))
        assert result.rc == 0, result.output
        assert (sb.repo / ".opencode/x").read_text(encoding="utf-8") == "hello\n"
        assert not (sb.repo / ".opencode/y").exists()
        outcomes[name] = result.tool_results()
    assert len(outcomes["plugin"]) == len(REFUSING)
    assert outcomes["plugin"] == outcomes["read-only"] == outcomes["no-plugin"]
    assert not list((tmp_path / "read-only/sb/etc-opencode/ledger").iterdir())


def test_hc_runs_the_launch_line_with_its_labels_and_reports_the_exit(binary, hc_binary, tmp_path):
    """The launch line of mfr-agent-workers, time-limit supervisor included, under the pinned hc. hc names
    the agent after the program it started (the supervisor's interpreter, python3 here; mfr-opencode when
    it ran first, env behind an env wrapper) and a headless run reports no status, so the viewer's
    working/idle state comes from elsewhere (docs/agents-vm.md#follower-plugin, known gaps)."""
    sb, _ = _worker(binary, tmp_path, on_primary={1: {"content": FIRST, "sleep": 8}},
                    binds=[(hc_binary, "/opt/hc/hc")])
    sb.env.update({"PATH": "/opt/kit:/opt/oc:/opt/hc:/usr/bin:/bin", "XDG_RUNTIME_DIR": "/work/home/run"})
    result = sb.run(HC_SCRIPT.replace("LAUNCH", SUPERVISED.format(name="w-1")), timeout=200)
    assert result.rc == 0, result.output
    live = json.loads((sb.work / "hc-ls-live.json").read_text())["terminals"]
    assert [(t["name"], t["state"], t["agent"]) for t in live] == [("w-1", "live", "python3")]
    waited = json.loads((sb.work / "hc-wait.json").read_text())
    assert {k: waited[k] for k in ("ended", "reason", "exit_code", "status")} == {
        "ended": True, "reason": "exit", "exit_code": 0, "status": None}
    got = json.loads((sb.work / "hc-get.json").read_text())
    assert got["labels"] == {"herdr.space": "mfr", "herdr.tab": "w-1"} and got["keep"] is False
    assert got["argv"] == ["python3", "/opt/kit/mfr-agent-workers", "supervise", "--limit", "3300", "--",
                           "mfr-opencode", "run", "--mfr-config", "/work/briefs/w-1.json", "--mfr-worker", "w-1",
                           "Start now"], got["argv"]
    assert _ledger(sb)[-1]["outcome"] == "succeeded"


# What the workers' container is started with (scripts/devkit/_agents_vm/containers.py run_args) and what the
# command creating a terminal holds instead: hc run passes no caller environment, so a worker's terminal has
# the core's, and the core has to have the container's whoever started it.
CONTAINER = {"MFR_LLM_BASE_URL": "http://container.invalid/v1", "MFR_LLM_MODEL": "container-model",
             "KUBECONFIG": "/dev/null"}
CALLER = {"MFR_LLM_BASE_URL": "http://caller.invalid/v1", "MFR_LLM_MODEL": "caller-model",
          "KUBECONFIG": "/work/caller-kubeconfig"}
# Stands in for a connect key (ssh, the forced command, then podman exec -i mfr-agents hc connect): hc connect
# against the workers' core with the environment the container was started with, whatever hc appends.
VIA = """#!/bin/sh
echo call >> /work/via-calls
exec env -i PATH=/opt/hc:/usr/bin:/bin HOME=/work/home XDG_RUNTIME_DIR=/work/home/run \\
    HC_SOCKET=/work/hc/hc.sock @CONTAINER@ hc connect
"""
CORE_ENV_SCRIPT = r"""
mkdir -p /work/home/run /work/hc /work/viewer/run && chmod 700 /work/home/run /work/viewer/run
: > /work/via-calls
terminal() {  # as mfr-agent-workers start creates a worker's terminal; its program writes down what it was given
  env @CALLER@ hc run --bg --json --name "$1" --cwd /work/repo --no-parent --label herdr.space=mfr \
      --label "herdr.tab=$1" -- sh -c "env > /work/env-$1.tmp && mv /work/env-$1.tmp /work/env-$1.txt; sleep 60" \
      > /dev/null || exit 91
  i=0; while [ $i -lt 100 ] && [ ! -e "/work/env-$1.txt" ]; do sleep 0.1; i=$((i+1)); done
}
core_up() {  # by its socket: an hc call here would start a core itself
  i=0; while [ $i -lt 200 ] && [ ! -S /work/hc/hc.sock ]; do sleep 0.1; i=$((i+1)); done
  [ -S /work/hc/hc.sock ] && sleep 2
}
viewer() { HOME=/work/viewer XDG_RUNTIME_DIR=/work/viewer/run HC_SOCKET=/work/viewer/run/hc.sock hc "$@"; }
# The container's main program brings the core up; then a worker's terminal.
@KEEPER@ &
keeper=$!
core_up || exit 90
terminal w-start
# A viewer row connects. The core stops while the main program is between two passes; the row reconnects.
kill $keeper
viewer server start > /dev/null || exit 92
viewer machine add --name workers --via /work/via.sh > /dev/null 2>&1 || exit 93
i=0; while [ $i -lt 60 ] && ! viewer machine ls --json | grep -q '"state": *"connected"'; do sleep 0.5; i=$((i+1)); done
[ $i -lt 60 ] || exit 94
calls=$(wc -l < /work/via-calls)
hc server stop > /dev/null || exit 95
i=0; while [ $i -lt 300 ] && [ "$(wc -l < /work/via-calls)" -le "$calls" ]; do sleep 0.1; i=$((i+1)); done
[ $i -lt 300 ] || exit 96
core_up || exit 97
# The main program's next pass; then a worker's terminal.
@KEEPER@ &
sleep 3
terminal w-back
hc server stop > /dev/null
viewer server stop > /dev/null
"""


def test_a_workers_terminal_has_the_containers_settings_at_start_and_after_a_viewer_row_restarts_the_core(
        binary, hc_binary, tmp_path):
    """The launch path of the workers' core under the pinned hc: the kit's own main program line (keeper, as
    agents_vm.py start passes it) brings the core up, and a terminal created as mfr-agent-workers start
    creates one holds the model settings and KUBECONFIG the container was started with, not the caller's and
    not a login shell's. The same holds once the core stopped with a viewer row connected and the row's
    hc connect was the first to reach the socket again, ahead of the main program's next pass. A core that
    gives terminals another environment when a command starts it on demand fails here; the other hc tests
    start their core themselves and cannot see it."""
    sb = oc.Sandbox(tmp_path / "sb", binary, binds=[(hc_binary, "/opt/hc/hc")],
                    env={**CONTAINER, "HC_SOCKET": "/work/hc/hc.sock", "XDG_RUNTIME_DIR": "/work/home/run",
                         "PATH": "/opt/kit:/opt/oc:/opt/hc:/usr/bin:/bin"})

    def assignments(values: dict[str, str]) -> str:
        return " ".join(f"{key}={shlex.quote(value)}" for key, value in values.items())

    (sb.work / "via.sh").write_text(VIA.replace("@CONTAINER@", assignments(CONTAINER)), encoding="utf-8")
    (sb.work / "via.sh").chmod(0o755)
    script = CORE_ENV_SCRIPT.replace("@KEEPER@", shlex.join(vm.keeper("002"))).replace("@CALLER@", assignments(CALLER))
    result = sb.run(script, timeout=180)
    assert result.rc == 0, result.output

    def given(name: str) -> dict[str, str | None]:
        lines = (sb.work / f"env-{name}.txt").read_text(encoding="utf-8").splitlines()
        held = dict(line.split("=", 1) for line in lines if "=" in line)
        return {key: held.get(key) for key in CONTAINER}

    assert {"at container start": given("w-start"), "after a viewer row restarted the core": given("w-back")} == {
        "at container start": CONTAINER, "after a viewer row restarted the core": CONTAINER}


QUEUE_SCRIPT = r"""
mkdir -p /work/home/run && chmod 700 /work/home/run
hc server start > /dev/null || exit 90
mkdir -p /work/home/.local/share/opencode && : > /work/home/.local/share/opencode/opencode.db
python3 /work/disk_harness.py /opt/kit/mfr-agent-workers start --repo /work/repo --tasks /work/tasks.txt --max-parallel 2 \
    --stagger 0 > /work/start.out 2>&1 || exit 91
python3 /opt/kit/mfr-agent-workers collect --repo /work/repo --tasks /work/tasks.txt --timeout 150 \
    --logs /work/logs > /work/collect.out 2>&1
echo "collect-rc=$?" >> /work/collect.out
hc server stop > /dev/null
"""
# Stands in for mfr-opencode: records when each worker runs.
FAKE_WORKER = """#!/bin/sh
name=$5  # run --mfr-config <config> --mfr-worker <name> <start line>
echo "start $name $(date +%s.%N)" >> /work/runs.log
sleep 6
echo "end $name $(date +%s.%N)" >> /work/runs.log
"""


def test_a_batch_of_six_with_max_parallel_two_never_runs_more_than_two(binary, hc_binary, tmp_path):
    """Paced starts under the pinned hc (docs/agents-vm.md#paced-starts): start gives all six workers their
    terminals at once, their supervisors' queue lets two run at a time, and collect sees all six end."""
    sb = oc.Sandbox(tmp_path / "sb", binary, binds=[(hc_binary, "/opt/hc/hc")])
    sb.env.update({"PATH": "/work/bin:/opt/kit:/opt/oc:/opt/hc:/usr/bin:/bin", "XDG_RUNTIME_DIR": "/work/home/run"})
    (sb.work / "bin").mkdir()
    (sb.work / "bin/mfr-opencode").write_text(FAKE_WORKER, encoding="utf-8")
    (sb.work / "bin/mfr-opencode").chmod(0o755)
    names = [f"t{i}" for i in range(6)]
    (sb.work / "tasks.txt").write_text("".join(f"{n}\ttask {n}\n" for n in names), encoding="utf-8")
    (sb.work / "disk_harness.py").write_text(DISK_HARNESS, encoding="utf-8")  # the sandbox's / is a small tmpfs
    result = sb.run(QUEUE_SCRIPT, timeout=300)
    assert result.rc == 0, result.output
    started = (sb.work / "start.out").read_text(encoding="utf-8")
    assert "pacing max-parallel=2 stagger=0" in started, started
    events = []
    for line in (sb.work / "runs.log").read_text(encoding="utf-8").splitlines():
        kind, name, when = line.split()
        events.append((float(when), 0 if kind == "end" else 1, name))
    assert sorted(n for _, k, n in events if k == 1) == sorted(f"w-{n}" for n in names)
    assert sorted(n for _, k, n in events if k == 0) == sorted(f"w-{n}" for n in names)
    running = peak = 0
    for _, starts, _ in sorted(events):
        running += 1 if starts else -1
        peak = max(peak, running)
    assert peak == 2, sorted(events)
    collected = (sb.work / "collect.out").read_text(encoding="utf-8").splitlines()
    assert collected[-2:] == ["workers=6 failures=0 stale-decisions=0 advisor=absent", "collect-rc=0"], collected


# start refuses under 20 GiB free on / and the sandbox's root is a small tmpfs: the contract runs the
# kit's script with os.statvfs reporting plenty (the guard has its own unit tests); OpenCode, hc and git
# are the real ones.
DISK_HARNESS = """import os, runpy, sys
os.statvfs = lambda path: os.statvfs_result((4096, 4096, 1 << 30, 1 << 29, 1 << 29, 0, 0, 0, 0, 255))
sys.argv = sys.argv[1:]
runpy.run_path(sys.argv[0], run_name="__main__")
"""

PRUNE_SCRIPT = r"""
mkdir -p /work/home/run && chmod 700 /work/home/run
hc server start > /dev/null || exit 90
W="python3 /work/disk_harness.py /opt/kit/mfr-agent-workers"
sessions() { python3 -c 'import sqlite3, sys; c = sqlite3.connect("/work/home/.local/share/opencode/opencode.db"); print(" ".join(sorted(r[0] for r in c.execute("SELECT directory FROM session_v2 WHERE directory LIKE ?", ("/work/agent-worktrees/%",)))))'; }
size() { python3 -c 'import os; p = "/work/home/.local/share/opencode/opencode.db"; print(sum(os.path.getsize(f) for f in (p, p + "-wal") if os.path.exists(f)))'; }
$W start --repo /work/repo --tasks /work/tasks.txt > /work/start-1.out 2>&1 || exit 91
hc wait w-1 --timeout 90 --json > /dev/null; hc wait w-2 --timeout 90 --json > /dev/null
sessions > /work/sessions-before.txt; size > /work/size-before.txt
$W prune --repo /work/repo --older-than 0 > /work/prune-unknown.out 2>&1 || exit 94
mkdir -p /work/.mfr/notes && python3 -c 'import json, time; print(json.dumps({"epoch": int(time.time())}))' > /work/.mfr/notes/advisor.json
$W prune --repo /work/repo --older-than 0 --compact > /work/prune.out 2> /work/prune.err || exit 92
sessions > /work/sessions-after.txt; size > /work/size-after.txt
ls /work/agent-worktrees > /work/trees-after.txt
$W collect --tasks /work/tasks.txt --repo /work/repo --timeout 5 --logs /work/logs > /work/collect-pruned.out 2>&1
echo "rc=$?" >> /work/collect-pruned.out
$W start --repo /work/repo --tasks /work/tasks.txt > /work/start-2.out 2>&1 || exit 93
hc wait w-1 --timeout 90 --json > /work/wait-2.json; hc wait w-2 --timeout 90 --json > /dev/null
sessions > /work/sessions-again.txt
hc server stop > /dev/null
"""


def test_prune_after_real_workers_frees_their_names_sessions_and_space(binary, hc_binary, tmp_path):
    """Two workers that never commit run to their end under the pinned OpenCode and hc; prune keeps both
    while mfr-notes cannot count their notes (no advisor heartbeat), then, with one, (age 0, --compact)
    removes both: their worktrees, branches and sessions go, the database is no larger, a
    collect of the pruned ids answers without waiting, and the next ordinary start of the same ids works
    (docs/agents-vm.md#retention-and-disk). The advisor's side of a restarted name is unit-tested only."""
    sb, _ = _worker(binary, tmp_path, binds=[(hc_binary, "/opt/hc/hc")])
    sb.env.update({"PATH": "/opt/kit:/opt/oc:/opt/hc:/usr/bin:/bin", "XDG_RUNTIME_DIR": "/work/home/run"})
    sb.model([], final="DONE")
    (sb.work / "disk_harness.py").write_text(DISK_HARNESS, encoding="utf-8")
    # Two different briefs: start refuses a batch whose briefs are the same.
    (sb.work / "tasks.txt").write_text("1\tReply DONE\n2\tReply DONE as well\n", encoding="utf-8")
    result = sb.run(PRUNE_SCRIPT, timeout=400)
    assert result.rc == 0, result.output
    trees = ["/work/agent-worktrees/w-1", "/work/agent-worktrees/w-2"]
    assert (sb.work / "sessions-before.txt").read_text().split() == trees
    # With no advisor heartbeat mfr-notes answers unknown, and unknown keeps every worker.
    unknown = (sb.work / "prune-unknown.out").read_text().splitlines()
    assert unknown[:2] == [f"worker=w-{n} pruned=no reason=advisor-notes-unknown" for n in (1, 2)], unknown
    lines = (sb.work / "prune.out").read_text().splitlines()
    assert [line.split(" archive=")[0] for line in lines[:2]] == [
        "worker=w-1 pruned=yes proof=base sessions=1", "worker=w-2 pruned=yes proof=base sessions=1"], lines
    assert re.fullmatch(r"pruned=2 kept=0 failed=0 sessions=2 compact=done db_bytes_before=\d+ db_bytes_after=\d+", lines[-1])
    # The pruned sessions are gone, and with --compact the database is no larger.
    assert (sb.work / "sessions-after.txt").read_text().split() == []
    assert int((sb.work / "size-after.txt").read_text()) <= int((sb.work / "size-before.txt").read_text())
    assert (sb.work / "trees-after.txt").read_text().split() == []
    # collect of the pruned ids answers at once (their terminals are gone) and says so.
    collected = (sb.work / "collect-pruned.out").read_text().splitlines()
    assert [line.split(" log=")[0] for line in collected if line.startswith("worker=")] == [
        f"worker=w-{n} ended=None reason=None exit_code=None ok=no" for n in (1, 2)], collected
    assert collected[-1] == "rc=1"
    # The evidence survived; the names start again, on fresh ledgers, and run to their end.
    archived = sorted((sb.work / ".mfr/archive").glob("w-1-*"))
    assert len(archived) == 1 and (archived[0] / "ledger/w-1.jsonl").is_file()
    assert json.loads((archived[0] / "prune.json").read_text())["state"] == "done"
    assert json.loads((sb.work / "wait-2.json").read_text())["exit_code"] == 0
    assert (sb.work / "sessions-again.txt").read_text().split() == trees
    ledger = _ledger(sb)
    assert ledger[0]["k"] == "start" and ledger[-1]["outcome"] == "succeeded"


def test_a_masked_test_run_keeps_its_exit_in_mfr_tests_record_inside_the_calls_time(binary, tmp_path):
    """MFR_WORKER reaches the shell tool's commands, so mfr-test records the run the wrapper masks; the
    record lies inside the shell call's time as the follower writes it (the advisor's match)."""
    sb, _ = _worker(binary, tmp_path, env={"MFR_TEST_PYTHON": "/work/fake-python"})
    fake = sb.host("/work/fake-python")
    fake.write_text('#!/bin/sh\nprintf "F.\\n1 failed, 1 passed in 0.02s\\n"\nexit 1\n', encoding="utf-8")
    fake.chmod(0o755)
    command = 'mfr-test tests/test_x.py; echo "EXIT=$?"'
    sb.write_json("/work/stub-mode.json", {"script": [{"tool": "shell", "args": {"command": command}}], "final": "DONE"})
    result = sb.run(LAUNCH.format(name="w-1"))
    assert result.rc == 0, result.output
    shell = next(r for r in _ledger(sb) if r.get("tool") == "shell" and r.get("phase") == "after")
    assert (shell["cmd"], shell["exit"]) == (command, 0)
    assert shell["out_bytes"] == len(b"F.\n1 failed, 1 passed in 0.02s\nEXIT=1\n")  # the output passes through
    runs = (sb.work / ".mfr/tests/w-1.jsonl").read_text(encoding="utf-8").splitlines()
    [run] = [json.loads(line) for line in runs]
    assert (run["w"], run["exit"], run["failed"], run["passed"], run["argv"]) == ("w-1", 1, 1, 1, ["tests/test_x.py"])
    assert shell["t"] - shell["ms"] <= run["t"] and run["t"] + run["ms"] <= shell["t"]


# The follower plugin's unit cases from test_devkit_agent_tools.py and test_devkit_advisor.py on the pinned OpenCode's own runtime (BUN_BE_BUN=1),
# which is what loads the plugin in the image; CI runs them on node only. The same test functions and the
# follower and advisor fixtures are imported; this module's js_runtime fixture names the pinned binary.
@pytest.fixture
def js_runtime() -> tuple[list[str], dict[str, str]]:
    path, why = oc.pinned_binary()
    if path is None:
        pytest.skip(f"OpenCode runtime: {why}")
    return [str(path)], {"BUN_BE_BUN": "1"}


follower = kit.follower
world = kit.world
test_follower_ledger_holds_start_tool_step_and_end_records_from_recorded_payloads = agent_tools_tests.test_follower_ledger_holds_start_tool_step_and_end_records_from_recorded_payloads
test_follower_records_each_refused_call_once_with_its_kind_from_a_recorded_headless_run = agent_tools_tests.test_follower_records_each_refused_call_once_with_its_kind_from_a_recorded_headless_run
test_follower_records_a_refusal_once_whatever_order_its_events_arrive_in = agent_tools_tests.test_follower_records_a_refusal_once_whatever_order_its_events_arrive_in
test_follower_refusal_subject_is_cut_at_300_characters_and_never_holds_contents = agent_tools_tests.test_follower_refusal_subject_is_cut_at_300_characters_and_never_holds_contents
test_follower_refusals_lose_records_not_the_run_when_the_ledger_is_unwritable = agent_tools_tests.test_follower_refusals_lose_records_not_the_run_when_the_ledger_is_unwritable
test_follower_records_a_reused_call_id_once_per_call = agent_tools_tests.test_follower_records_a_reused_call_id_once_per_call
test_follower_names_the_deny_rule_as_opencode_matches_it = agent_tools_tests.test_follower_names_the_deny_rule_as_opencode_matches_it
test_follower_never_records_contents_output_prompts_env_values_or_outside_paths = agent_tools_tests.test_follower_never_records_contents_output_prompts_env_values_or_outside_paths
test_follower_caps_a_line_at_4_kib_and_the_ledger_at_16_mib_then_stops = agent_tools_tests.test_follower_caps_a_line_at_4_kib_and_the_ledger_at_16_mib_then_stops
test_follower_injects_the_decisions_with_their_hash_and_a_rewrite_reaches_the_next_request = agent_tools_tests.test_follower_injects_the_decisions_with_their_hash_and_a_rewrite_reaches_the_next_request
test_follower_injects_the_fixed_unavailable_line_and_one_error_record_never_stale_text = (
    agent_tools_tests.test_follower_injects_the_fixed_unavailable_line_and_one_error_record_never_stale_text)
test_follower_takes_a_file_of_exactly_8_kib_and_adds_nothing_without_a_file = agent_tools_tests.test_follower_takes_a_file_of_exactly_8_kib_and_adds_nothing_without_a_file
test_a_throwing_fs_never_escapes_a_hook_or_setup = agent_tools_tests.test_a_throwing_fs_never_escapes_a_hook_or_setup
test_a_read_only_ledger_directory_loses_records_not_the_run = agent_tools_tests.test_a_read_only_ledger_directory_loses_records_not_the_run
test_without_a_valid_worker_name_the_ledger_is_named_after_the_process = agent_tools_tests.test_without_a_valid_worker_name_the_ledger_is_named_after_the_process
test_failed_interrupted_and_unreported_runs_end_failed_with_their_retries = agent_tools_tests.test_failed_interrupted_and_unreported_runs_end_failed_with_their_retries
test_the_advisor_reads_the_refusal_records_the_follower_writes_from_a_recorded_run = advisor_tests.test_the_advisor_reads_the_refusal_records_the_follower_writes_from_a_recorded_run
