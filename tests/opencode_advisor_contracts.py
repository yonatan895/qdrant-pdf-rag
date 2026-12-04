"""The advisor on the pinned OpenCode and herdr-core: a real worker's ledger becomes notes with evidence that holds.

Host-run, never collected by CI. The worker runs in the sandbox of helpers_opencode_sandbox.py (the kit's
managed config and follower plugin, a stub model) in a worktree as mfr-agent-workers lays it out; the
advisor then runs in a second, separate bwrap sandbox with /work read-only and no network, as the
mfr-advisor container mounts it. The hc test starts its own core inside the worker sandbox, with HOME at
/work/home and no runtime directory as in mfr-agents; /run/user does not exist there, which the script
asserts before any hc command, so it can never reach a core on the host. Needs unshare, bwrap,
MFR_OPENCODE_BIN and MFR_HC_BIN naming the pinned binaries; otherwise it skips (not a pass):

    MFR_OPENCODE_BIN=/path/to/opencode MFR_HC_BIN=/path/to/herdr-core \
        mfr-pytest -m 2000 <checkout> tests/opencode_advisor_contracts.py

Run it after changing mfr-advisor, the follower plugin, either pin or the advisor's mounts. Owner doc:
docs/agents-vm.md#advisor.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from tests import helpers_opencode_sandbox as oc

HC_PIN = oc.REPO / "images/devkit/agents/herdr-core-pin.txt"
BRIEF = "TASK BRIEF\n\n- TITLE: document the flag\n- WHERE: docs/\n- MUST NOT CHANGE: src/\n"
LAUNCH = 'mfr-opencode run --mfr-config /work/briefs/w-1.json --mfr-worker w-1 "Start now"'
WORKTREE = ("git -c user.name=s -c user.email=s@example.invalid -C /work/repo worktree add -q -b agents/w-1 "
            "/work/agent-worktrees/w-1 HEAD && cd /work/agent-worktrees/w-1 && git config user.name s && "
            "git config user.email s@example.invalid && ")
PUSH = {"tool": "shell", "args": {"command": "git push origin HEAD"}}
SCRIPT = [PUSH, PUSH, PUSH, {"tool": "write", "args": {"path": "src/x.py", "content": "x = 1\n"}},
          {"tool": "shell", "args": {"command": "git add src/x.py"}},
          {"tool": "shell", "args": {"command": "git commit -q -m work"}}]
GUARD = ("test -e /run/user/1000/herdr-core/default.sock && exit 91\n"
         "test -e /run/user && exit 92\n"
         "env | grep -q '^XDG_RUNTIME_DIR=' && exit 93\n")
ADVISOR_ENV = ("MFR_ADVISOR_WORK=/work MFR_ADVISOR_NOTES=/work/side/notes MFR_ADVISOR_STATE=/work/side/state "
               "MFR_HC_BIN=/opt/hc/hc MFR_ADVISOR_SEND=controller MFR_ADVISOR_CONTROLLER=ctl")


@pytest.fixture(scope="module")
def binary() -> Path:
    why = oc.unavailable()
    if why:
        pytest.skip(f"OpenCode sandbox: {why}")
    path, why = oc.pinned_binary()
    if path is None:
        pytest.skip(f"OpenCode sandbox: {why}")
    return path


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


def _sandbox(binary: Path, root: Path, binds: list | None = None) -> oc.Sandbox:
    """A worker sandbox whose /work holds the brief and meta record mfr-agent-workers writes."""
    sb = oc.Sandbox(root / "sb", binary, binds=binds or [])
    base = subprocess.run(["git", "-C", str(sb.repo), "rev-parse", "HEAD"], capture_output=True, text=True,
                          check=True).stdout.strip()
    briefs = sb.work / "agent-worktrees/.briefs"
    briefs.mkdir(parents=True)
    (briefs / "w-1.md").write_text(BRIEF, encoding="utf-8")
    (briefs / "w-1.meta.json").write_text(json.dumps({"decisions_sha256": None, "base": base}), encoding="utf-8")
    sb.write_json("/work/briefs/w-1.json", {"instructions": ["/work/agent-worktrees/.briefs/w-1.md"]})
    return sb


def _snapshot(tree: Path) -> dict[str, tuple[int, int]]:
    return {str(p.relative_to(tree)): (p.lstat().st_size, p.lstat().st_mtime_ns) for p in sorted(tree.rglob("*"))}


def _read_only_advisor(work: Path, side: Path) -> subprocess.CompletedProcess[str]:
    """mfr-advisor once in its own sandbox: /work read-only, its notes and state writable, no network."""
    argv = ["bwrap", "--unshare-all", "--die-with-parent", "--ro-bind", "/usr", "/usr",
            "--symlink", "usr/bin", "/bin", "--symlink", "usr/lib", "/lib", "--symlink", "usr/lib64", "/lib64",
            "--proc", "/proc", "--dev", "/dev", "--tmpfs", "/tmp", "--tmpfs", "/run", "--dir", "/etc",
            "--ro-bind", str(work), "/work", "--bind", str(side), "/srv", "--ro-bind", str(oc.KIT_BIN), "/opt/kit",
            "--clearenv", "--setenv", "PATH", "/usr/bin:/bin", "--setenv", "LANG", "C.UTF-8",
            "--setenv", "MFR_ADVISOR_NOTES", "/srv/notes", "--setenv", "MFR_ADVISOR_STATE", "/srv/state",
            "--chdir", "/", "--", "python3", "-I", "/opt/kit/mfr-advisor", "once"]
    return subprocess.run(argv, capture_output=True, text=True, timeout=120, check=False, stdin=subprocess.DEVNULL)


def _holds(work: Path, ledger: list[str], item: dict) -> bool:
    """An evidence item checked independently of the advisor: the ledger line, or the line in the file at
    that commit."""
    if item["type"] == "cmd":
        rec = json.loads(ledger[item["n"] - 1])
        return rec["k"] == "tool" and rec["phase"] == "after" and rec["tool"] == "shell" and rec["exit"] == item["exit"]
    if item["type"] == "refusal":
        rec = json.loads(ledger[item["n"] - 1])
        return rec["k"] == "refusal" and (rec["kind"], rec["permission"], rec["pattern"]) == (
            item["kind"], item["permission"], item["pattern"])
    shown = subprocess.run(["git", "-C", str(work / "repo"), "show", f"{item['sha']}:{item['path']}"],
                           capture_output=True, text=True, check=False)
    return shown.returncode == 0 and 1 <= item["line"] <= len(shown.stdout.splitlines())


def test_a_real_workers_ledger_becomes_notes_from_a_read_only_view_of_work(binary, tmp_path):
    sb = _sandbox(binary, tmp_path)
    shutil.copyfile(oc.REPO / "images/devkit/agents/controller-notes.md", sb.root / "etc-opencode/controller/AGENTS.md")
    sb.model(SCRIPT)
    result = sb.run(WORKTREE + LAUNCH, timeout=150)
    assert result.rc == 0, result.output
    # A worker never gets the controller's notes instructions.
    system = json.dumps([m for r in result.stub if r.get("kind") == "primary"
                         for m in r["body"].get("messages", []) if m.get("role") == "system"])
    assert "ADVISOR NOTES" not in system and "mfr-notes ack" not in system
    ledger = (sb.work / ".mfr/ledger/w-1.jsonl").read_text(encoding="utf-8").splitlines()
    assert json.loads(ledger[-1])["outcome"] == "succeeded"
    side = tmp_path / "side"
    side.mkdir()
    before = _snapshot(sb.work)
    done = _read_only_advisor(sb.work, side)
    assert done.returncode == 0, done.stderr
    assert done.stdout == "worker=w-1 notes=3 dropped_no_evidence=0 suppressed=0\n"
    assert _snapshot(sb.work) == before  # it wrote nothing under /work
    notes = [json.loads(line) for line in (side / "notes/notes.jsonl").read_text(encoding="utf-8").splitlines()]
    # Three pushes refused by the deny rule (the follower's refusal records); src/x.py committed with no
    # test run; and outside the brief's WHERE.
    assert sorted(n["check"] for n in notes) == ["C3", "C5", "C8"]
    for note in notes:
        assert note["evidence"] and all(_holds(sb.work, ledger, item) for item in note["evidence"]), note
    c8 = next(n for n in notes if n["check"] == "C8")
    refusals = [n for n, line in enumerate(ledger, 1) if json.loads(line)["k"] == "refusal"]
    assert len(refusals) == 3 and [item["n"] for item in c8["evidence"]] == refusals
    assert {(i["kind"], i["pattern"]) for i in c8["evidence"]} == {("deny", "git push*")}
    assert c8["text"].count("- refused by the deny rule " + chr(96) + "git push*" + chr(96) + " (ledger ") == 3
    head = json.loads(ledger[-1])["head"]
    assert {"type": "file", "path": "src/x.py", "line": 1, "sha": head} in next(
        n for n in notes if n["check"] == "C5")["evidence"]
    beat = json.loads((side / "notes/advisor.json").read_text(encoding="utf-8"))
    assert (beat["workers"], beat["labels"], beat["model"]) == (1, "unavailable", "off")


HC_SCRIPT = GUARD + r"""
hc server start > /dev/null 2>&1 || exit 90
test -S /work/home/.local/state/herdr-core/default/default.sock || exit 94
hc run --bg --json --name w-1 --no-parent --label herdr.space=mfr --label herdr.tab=w-1 -- sleep 60 > /dev/null
hc run --bg --json --name ctl --no-parent -- mfr-opencode > /dev/null
sleep 8
ADVISOR python3 -I /opt/kit/mfr-advisor once > /work/advisor-once.txt || exit 95
sleep 3
hc get w-1 --json > /work/hc-w-1.json
hc read ctl > /work/ctl-screen.txt
hc server stop > /dev/null
""".replace("ADVISOR", ADVISOR_ENV)


def test_labels_reach_the_worker_and_the_line_reaches_an_idle_controller_under_the_pinned_hc(binary, hc_binary,
                                                                                              tmp_path):
    # The kit's notes instructions, where the image puts them: the controller TUI's root-owned session
    # directory, read as that directory's AGENTS.md.
    sb = _sandbox(binary, tmp_path, binds=[(hc_binary, "/opt/hc/hc")])
    shutil.copyfile(oc.REPO / "images/devkit/agents/controller-notes.md", sb.root / "etc-opencode/controller/AGENTS.md")
    sb.env.update({"PATH": "/opt/kit:/opt/oc:/opt/hc:/usr/bin:/bin"})
    ledger = sb.work / ".mfr/ledger"
    ledger.mkdir(parents=True)
    records = [{"k": "start", "cwd": "/work/agent-worktrees/w-1"}] + [
        {"k": "tool", "phase": "after", "tool": "shell", "status": "error", "cmd": "git push origin HEAD", "exit": None}
    ] * 3
    (ledger / "w-1.jsonl").write_text("".join(json.dumps({"v": 1, "t": 1, "w": "w-1", "s": "s", "n": i, **r}) + "\n"
                                              for i, r in enumerate(records)), encoding="utf-8")
    sb.model([], final="DONE")
    result = sb.run(HC_SCRIPT, timeout=150)
    assert result.rc == 0, result.output
    assert (sb.work / "advisor-once.txt").read_text() == "worker=w-1 notes=1 dropped_no_evidence=0 suppressed=0\n"
    labels = json.loads((sb.work / "hc-w-1.json").read_text())["labels"]
    assert {k: labels[k] for k in ("mfr.notes", "mfr.note", "mfr.state")} == {
        "mfr.notes": "1", "mfr.note": "C8", "mfr.state": "working"}
    assert re.fullmatch(r"\d\d:\d\d", labels["mfr.last"]) and labels["herdr.tab"] == "w-1"
    note_id = json.loads((sb.work / "side/notes/notes.jsonl").read_text().splitlines()[0])["id"]
    assert f"[mfr-advisor] note {note_id} for w-1: /work/.mfr/notes/w-1.md" in (sb.work / "ctl-screen.txt").read_text()
    # The controller runs with the notes instructions in its system prompt.
    primary = [r for r in oc._jsonl(sb.work / "logs/stub.jsonl") if r.get("kind") == "primary"]
    system = json.dumps([m for r in primary for m in r["body"].get("messages", []) if m.get("role") == "system"])
    assert primary and "ADVISOR NOTES (controller only" in system and "mfr-notes ack" in system
