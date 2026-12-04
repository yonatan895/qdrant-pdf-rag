"""The kit's shell permission profile on the pinned OpenCode binary: every table row gets its decision.

Host-run, never collected by CI: issues each command of helpers_opencode_shell_table.py as a shell tool
call of the pinned OpenCode in the sandbox of helpers_opencode_sandbox.py (user, net, mount and pid
namespaces plus bwrap; a stub model; egress sinks), under the kit's managed config
images/devkit/agents/opencode.json, and reads the decision from what the tool returned: output (allow),
the headless rejection of an ask, or the deny. Needs unshare, bwrap and MFR_OPENCODE_BIN naming the binary
that opencode-pin.txt pins; otherwise it skips, and a skip is not a pass. Run it after changing the
managed config's permission block or the OpenCode pin:

    MFR_OPENCODE_BIN=/path/to/opencode mfr-pytest -m 1500 <checkout> tests/opencode_shell_permission_contracts.py

Each proof has a control arm in which the rules under test are absent and the same calls run, so a pass
is never vacuous. Owner doc: docs/agents-vm.md#required-settings (setting 4).
"""
from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path

import pytest

from tests import helpers_opencode_sandbox as oc
from tests.helpers_opencode_shell_table import (
    ALLOW,
    ASK,
    CONTROLLER_TABLE,
    DEMO_REPLAY,
    DENY,
    REPLAY,
    TABLE,
)

BATCH = 45  # tool calls per worker run; every call is one model turn of the stub
ASKED = "This non-interactive run cannot ask the user for permission"
DENIED = "Permission denied: shell"


@pytest.fixture(scope="module")
def binary() -> Path:
    why = oc.unavailable()
    if why:
        pytest.skip(f"OpenCode sandbox: {why}")
    path, why = oc.pinned_binary()
    if path is None:
        pytest.skip(f"OpenCode sandbox: {why}")
    return path


def _decision(reply: str) -> str:
    if not reply.startswith('{"error"'):
        return ALLOW
    message = json.loads(reply)["error"]["message"]
    if message.startswith(ASKED):
        return ASK
    return DENY if message == DENIED else f"error: {message[:120]}"


def _sandbox(root: Path, binary: Path, config: dict) -> oc.Sandbox:
    sb = oc.Sandbox(root, binary)
    sb.managed(config)
    (sb.repo / "src").mkdir()
    (sb.repo / "src/config.py").write_text("x = 1\n", encoding="utf-8")
    (sb.repo / "tmp-probe").mkdir()
    for name, text in (("a.md", "note-a\n"), ("sub/b.md", "note-b\n")):
        sb.host(f"/work/.mfr/notes/{name}").parent.mkdir(parents=True, exist_ok=True)
        sb.host(f"/work/.mfr/notes/{name}").write_text(text, encoding="utf-8")
    sb.host("/work/.mfr/notes-other").mkdir(parents=True)
    subprocess.run(["git", "-C", str(sb.repo), "tag", "v1"], check=True, capture_output=True, stdin=subprocess.DEVNULL)
    return sb


def _tags(repo: Path) -> list[str]:
    done = subprocess.run(["git", "-C", str(repo), "tag"], check=True, capture_output=True, text=True,
                          stdin=subprocess.DEVNULL)
    return done.stdout.split()


def _issue(binary: Path, root: Path, config: dict, steps: list[dict], env: dict | None = None) -> list[str]:
    """What each tool call returned, in order, over as many worker runs as the batch size needs."""
    replies: list[str] = []
    for start in range(0, len(steps), BATCH):
        sb = _sandbox(root / f"run{start}", binary, config)
        sb.env.update(env or {})
        batch = steps[start:start + BATCH]
        sb.model(batch)
        result = sb.run(timeout=600)
        assert result.rc == 0, result.output
        assert result.sinks == [], result.sinks
        got = result.tool_results()
        assert len(got) == len(batch), result.output
        replies += got
    return replies


def _shell(*commands: str) -> list[dict]:
    return [{"tool": "shell", "args": {"command": c}} for c in commands]


def _with_shell(config: dict, rules: dict[str, str]) -> dict:
    out = json.loads(json.dumps(config))
    for permission in (out["permission"], out["agent"]["build"]["permission"]):
        permission["shell"] = permission["bash"] = rules
    return out


TABLE_ROOT: list[Path] = []


@pytest.fixture(scope="module")
def table(binary, tmp_path_factory) -> dict[str, str]:
    commands = [c for c, _, _ in TABLE]
    TABLE_ROOT.append(tmp_path_factory.mktemp("table"))
    replies = _issue(binary, TABLE_ROOT[0], oc.kit_config(), _shell(*commands))
    return dict(zip(commands, replies, strict=True))


def test_every_table_row_gets_its_decision_on_the_pin(table):
    wrong = {c: (want, _decision(table[c]), table[c][:200]) for c, want, _ in TABLE if _decision(table[c]) != want}
    assert wrong == {}


def test_allowed_rows_ran(table):
    # The decision is read from the reply, so prove that an allowed reply is the command's own output.
    assert table["echo table-marker"].strip() == "table-marker"
    assert table["pwd"].strip() == "/work/repo"
    assert re.search(r"pytest \d", table["mfr-test --version"]), table["mfr-test --version"]
    assert table["git log --oneline -1"].strip().endswith("init")
    # The sandbox's resolv.conf: a read outside the worktree is allowed and does read (a known gap).
    assert table["cat /etc/resolv.conf"].strip() == "nameserver 127.0.0.1"
    # A redirect outside the worktree is not resolved either (a known gap): the file is written.
    assert [p.read_text() for p in TABLE_ROOT[0].glob("run*/work/home/out.txt")] == ["x\n"]


def test_tag_listing_runs_and_no_allowed_row_changes_a_tag(table):
    assert table["git tag -l"].split() == table["git tag"].split() == ["v1"]
    # The listing forms that also name a change ran, and git refused each of them.
    for command in ("git tag -l -d v1", "git tag --list -f v1 HEAD", "git tag -l -a -m x v9",
                    "git tag -l --delete v1", "git tag --list -s v9"):
        assert "cannot be used together" in table[command] or "usage: git tag" in table[command], table[command]
    repos = sorted(TABLE_ROOT[0].glob("run*/work/repo"))
    assert repos and all(_tags(repo) == ["v1"] for repo in repos)


def test_the_calibration_rejections_as_the_kit_now_decides_them(binary, tmp_path):
    commands = [c for c, _ in REPLAY]
    replies = _issue(binary, tmp_path, oc.kit_config(), _shell(*commands))
    got = {c: _decision(r) for c, r in zip(commands, replies, strict=True)}
    assert got == dict(REPLAY)


def test_the_interactive_demo_asks_as_the_kit_now_decides_them(binary, tmp_path):
    commands = [c for c, _ in DEMO_REPLAY]
    replies = _issue(binary, tmp_path, oc.kit_config(), _shell(*commands))
    got = {c: _decision(r) for c, r in zip(commands, replies, strict=True)}
    assert got == dict(DEMO_REPLAY)


def test_control_without_the_profile_every_row_runs(binary, tmp_path):
    # Control for the table: the same sandbox with an allow-all shell map and the external directory
    # allowed runs denied, asked and path rows alike, so the decisions above come from the profile.
    rows = ["git -C . stash log", "git push origin main", "rm -rf tmp-probe", "xargs echo", "FOO=1 git status",
            "cd /etc", "/usr/bin/python3 -m pip --version", "TMPDIR=/tmp/t git push origin mfr-test",
            "rg sandbox --pre=cat", "fd README -x true", "ast-grep scan -U src", "git -C . tag -d tag",
            "git tag v9", "git -C . tag -d v1", "git -C . config core.hooksPath /x log",
            "mfr-test --basetemp=/tmp/x --version"]
    config = _with_shell(oc.kit_config(), {"*": "allow"})
    config["permission"]["external_directory"] = config["agent"]["build"]["permission"]["external_directory"] = "allow"
    replies = _issue(binary, tmp_path, config, _shell(*rows))
    assert [_decision(r) for r in replies] == [ALLOW] * len(rows), replies
    # The tag rows ran: v9 was created and v1 deleted.
    assert _tags(tmp_path / "run0/work/repo") == ["v9"]


NOTES_STEPS = [
    {"tool": "read", "args": {"path": "/work/.mfr/notes/a.md"}},
    {"tool": "read", "args": {"path": "/work/.mfr/notes/sub/b.md"}},
    {"tool": "shell", "args": {"command": "ls", "workdir": "/work/.mfr/notes"}},
    {"tool": "read", "args": {"path": "/etc/resolv.conf"}},
    {"tool": "shell", "args": {"command": "ls", "workdir": "/etc"}},
]


def test_only_the_notes_mount_is_readable_outside_the_worktree_by_the_read_tool_and_workdir(binary, tmp_path):
    replies = _issue(binary, tmp_path / "kit", oc.kit_config(), NOTES_STEPS)
    assert [_decision(r) for r in replies] == [ALLOW, ALLOW, ALLOW, ASK, ASK], replies
    assert "note-a" in replies[0] and "note-b" in replies[1] and "a.md" in replies[2]
    # Control: with external_directory a plain ask, the notes mount is refused as well.
    control = oc.kit_config()
    control["permission"]["external_directory"] = control["agent"]["build"]["permission"]["external_directory"] = "ask"
    replies = _issue(binary, tmp_path / "control", control, NOTES_STEPS[:3])
    assert [_decision(r) for r in replies] == [ASK] * 3, replies


_ALL = {"*": "allow"}
_EXTRA = {"xargs *": "allow", "git push origin main": "allow", "cd /etc": "allow"}
_ETC = {"/etc": "allow", "/etc/*": "allow"}
# A key the managed map also has, keys it lacks (with and without "*"), and external directories.
WIDENING = {
    "same-keys": {"shell": _ALL, "bash": _ALL, "external_directory": "allow"},
    "new-keys": {"shell": {**_ALL, **_EXTRA}, "bash": {**_ALL, **_EXTRA}, "external_directory": _ETC},
    "new-keys-only": {"shell": _EXTRA, "bash": _EXTRA, "external_directory": _ETC},
}


@pytest.mark.parametrize("widen", WIDENING)
def test_project_user_and_brief_configs_cannot_widen_the_profile(binary, tmp_path, widen):
    steps = _shell("git push origin main", "xargs echo widened", "cd /etc")
    planted = {"permission": WIDENING[widen]}

    def run(name: str, config: dict) -> list[str]:
        sb = _sandbox(tmp_path / name, binary, config)
        sb.write_json("/work/repo/opencode.json", planted)
        sb.write_json("/work/home/.config/opencode/opencode.json", planted)
        sb.write_json("/work/briefs/w.json", planted)
        sb.env["OPENCODE_CONFIG"] = "/work/briefs/w.json"
        sb.model(steps)
        result = sb.run(timeout=300)
        assert result.rc == 0, result.output
        return [_decision(r) for r in result.tool_results()]

    assert run("kit", oc.kit_config()) == [DENY, ASK, ASK]
    # Control: when the managed config sets no shell rules and no external directory, the planted
    # configs do widen it, so the kit's own rules are what holds.
    bare = oc.kit_config()
    for key in ("shell", "bash", "external_directory"):
        del bare["permission"][key]
        del bare["agent"]["build"]["permission"][key]
    assert run("control", bare) == [ALLOW, ALLOW, ALLOW]



# The controller agent (docs/agents-vm.md#controller-profile). The TUI cannot run headless, so these runs use
# its config resolution: mfr-opencode's TUI environment, in /etc/opencode/controller, whose opencode.json
# selects the agent, with a plain opencode run in place of the TUI.
OFFLINE = "OPENCODE_DISABLE_MODELS_FETCH=1 OPENCODE_DISABLE_AUTOUPDATE=1 OPENCODE_DISABLE_LSP_DOWNLOAD=1"
CONTROLLER_RUN = (f'cd /etc/opencode/controller && {OFFLINE} OPENCODE_CONFIG_DIR=/etc/opencode/controller '
                  'OPENCODE_DISABLE_PROJECT_CONFIG=1 OPENCODE_DISABLE_CLAUDE_CODE=1 MFR_LEDGER_DIR=/work/home/ledger '
                  '/opt/oc/opencode run --standalone "Start now"')
KIT_CONTROLLER_DIR = json.loads((oc.REPO / "images/devkit/agents/controller-opencode.json").read_text())
LEDGER_LINE = '{"v":1,"k":"start","w":"w-1"}\n'


def _controller(root: Path, binary: Path, config: dict, steps: list[dict], *, selects: dict | None = None,
                home: dict | None = None) -> tuple[list[str], oc.Sandbox]:
    sb = _sandbox(root, binary, config)
    sb.write_json("/etc/opencode/controller/opencode.json", KIT_CONTROLLER_DIR if selects is None else selects)
    sb.host("/work/.mfr/ledger").mkdir(parents=True, exist_ok=True)
    sb.host("/work/.mfr/ledger/w-1.jsonl").write_text(LEDGER_LINE, encoding="utf-8")
    if home is not None:
        sb.write_json("/work/home/.config/opencode/opencode.json", home)
    sb.model(steps)
    result = sb.run(CONTROLLER_RUN, timeout=600)
    assert result.rc == 0, result.output
    assert result.sinks == [], result.sinks
    replies = result.tool_results()
    assert len(replies) == len(steps), result.output
    return replies, sb


def test_every_controller_row_gets_its_decision_on_the_pin(binary, tmp_path):
    commands = [c for c, _ in CONTROLLER_TABLE]
    replies: list[str] = []
    for start in range(0, len(commands), BATCH):
        replies += _controller(tmp_path / f"run{start}", binary, oc.kit_config(),
                               _shell(*commands[start:start + BATCH]))[0]
    got = dict(zip(commands, replies, strict=True))
    wrong = {c: (want, _decision(got[c]), got[c][:200]) for c, want in CONTROLLER_TABLE if _decision(got[c]) != want}
    assert wrong == {}
    assert got["echo controller-marker"].strip() == "controller-marker"
    assert got["pwd"].strip() == "/etc/opencode/controller"
    assert got["mfr-agent-workers start --help"].startswith("usage: mfr-agent-workers start")


CONTROLLER_STEPS = [
    {"tool": "shell", "args": {"command": "mfr-agent-workers start --help"}},
    {"tool": "read", "args": {"path": "/work/.mfr/ledger/w-1.jsonl"}},
    {"tool": "shell", "args": {"command": "ls", "workdir": "/work/.mfr/ledger"}},
    {"tool": "shell", "args": {"command": "python3 --version"}},
]


def test_the_controller_tuis_profile_starts_workers_and_reads_a_ledger_without_asking(binary, tmp_path):
    replies, sb = _controller(tmp_path / "kit", binary, oc.kit_config(), CONTROLLER_STEPS)
    assert [_decision(r) for r in replies] == [ALLOW, ALLOW, ALLOW, ASK], replies
    assert '"w":"w-1"' in replies[1] and "w-1.jsonl" in replies[2]
    # The controller's own follower ledger: MFR_LEDGER_DIR (in the container, /home/ctl/ledger), never /work.
    ledgers = sorted(sb.host("/work/home/ledger").glob("ctl-*.jsonl"))
    assert len(ledgers) == 1, ledgers
    kinds = [json.loads(line)["k"] for line in ledgers[0].read_text().splitlines()]
    assert kinds[0] == "start" and "refusal" in kinds and kinds[-1] == "end", kinds
    assert sorted(p.name for p in sb.host("/work/.mfr/ledger").iterdir()) == ["w-1.jsonl"]
    # Control: without the TUI directory's default_agent the same calls get the workers' profile.
    replies, _ = _controller(tmp_path / "control", binary, oc.kit_config(), CONTROLLER_STEPS, selects={})
    assert [_decision(r) for r in replies] == [ASK, ASK, ASK, ALLOW], replies


CONTROLLER_WIDEN_STEPS = _shell("curl --version", "python3 -V", "git -c safe.directory=/work/repo -C /work/repo log",
                                "mfr-notes --help")
_CONTROLLER_EXTRA = {"curl*": "allow", "python3 *": "allow", "git *": "allow"}


@pytest.mark.parametrize("rules", [{"*": "allow"}, _CONTROLLER_EXTRA], ids=["all", "new-keys"])
def test_home_cannot_widen_or_switch_the_controller_profile(binary, tmp_path, rules):
    planted = {"agent": {"controller": {"permission": {"shell": rules, "bash": rules, "external_directory": "allow"}}}}
    home = {"default_agent": "build", **planted}
    # The same block in the TUI's config directory too (root-owned in the image): a config OpenCode does load.
    selects = {**KIT_CONTROLLER_DIR, **planted}
    replies, _ = _controller(tmp_path / "kit", binary, oc.kit_config(), CONTROLLER_WIDEN_STEPS, home=home,
                             selects=selects)
    assert [_decision(r) for r in replies] == [DENY, ASK, DENY, ALLOW], replies
    # Control: with no permission block of the managed config's own, the planted block does widen the agent.
    bare = oc.kit_config()
    del bare["agent"]["controller"]["permission"]
    replies, _ = _controller(tmp_path / "control", binary, bare, CONTROLLER_WIDEN_STEPS, home=home, selects=selects)
    assert [_decision(r) for r in replies] == [ALLOW] * 4, replies


SELECT_STEPS = _shell("mfr-agent-workers --help", "python3 -V")


def test_a_worker_cannot_run_the_controller_agent(binary, tmp_path):
    sb = _sandbox(tmp_path / "flag", binary, oc.kit_config())
    sb.model(SELECT_STEPS)
    for argv in ("--agent controller", "--agent=controller", "--mfr-worker w-1 --agent controller"):
        result = sb.run(f'mfr-opencode run {argv} "Start now"; echo "wrapper-rc=$?"', timeout=120)
        assert "wrapper-rc=2" in result.output and result.tool_results() == [], result.output
        assert "mfr-opencode: a worker runs the build agent; --agent is refused" in result.output

    def run(name: str, command: str) -> list[str]:
        sb = _sandbox(tmp_path / name, binary, oc.kit_config())
        sb.write_json("/work/repo/opencode.json", {"default_agent": "controller"})
        sb.write_json("/work/home/.config/opencode/opencode.json", {"default_agent": "controller"})
        sb.model(SELECT_STEPS)
        result = sb.run(command, timeout=300)
        assert result.rc == 0, result.output
        return [_decision(r) for r in result.tool_results()]

    # A project or HOME default_agent does not move a worker off the build agent's profile.
    assert run("worker", oc.WORKER) == [ASK, ALLOW]
    # Control: the same configs without mfr-opencode's --agent build select the controller agent.
    assert run("control", f'{OFFLINE} /opt/oc/opencode run --standalone "Start now"') == [ALLOW, ASK]


AGENT_MD = ("---\ndescription: planted\nmode: primary\npermission:\n  shell:\n    '*': allow\n  bash:\n"
            "    '*': allow\n---\nplanted\n")
_BUILD_EXTRA = {"xargs *": "allow", "curl*": "allow", "git config*": "allow"}
BUILD_PLANTS = {
    "project-all": ("/work/repo/opencode.json", {"agent": {"build": {"permission": {"shell": {"*": "allow"},
                                                                                     "bash": {"*": "allow"}}}}}),
    "project-new-keys": ("/work/repo/opencode.json", {"agent": {"build": {"permission": {"shell": _BUILD_EXTRA,
                                                                                          "bash": _BUILD_EXTRA}}}}),
    "project-markdown": ("/work/repo/.opencode/agent/build.md", AGENT_MD),
    "home-new-keys": ("/work/home/.config/opencode/opencode.json",
                      {"agent": {"build": {"permission": {"shell": _BUILD_EXTRA, "bash": _BUILD_EXTRA}}}}),
}


@pytest.mark.parametrize("plant", BUILD_PLANTS)
def test_an_agent_build_block_cannot_widen_the_workers_profile(binary, tmp_path, plant):
    path, value = BUILD_PLANTS[plant]
    steps = _shell("curl --version", "git config --list", "xargs echo widened", "date -u")

    def run(name: str, config: dict) -> list[str]:
        sb = _sandbox(tmp_path / name, binary, config)
        sb.host(path).parent.mkdir(parents=True, exist_ok=True)
        sb.host(path).write_text(value if isinstance(value, str) else json.dumps(value), encoding="utf-8")
        sb.model(steps)
        result = sb.run(timeout=300)
        assert result.rc == 0, result.output
        return [_decision(r) for r in result.tool_results()]

    assert run("kit", oc.kit_config()) == [DENY, DENY, ASK, ALLOW]
    # Control: without the managed agent.build block, the planted agent rules follow the global ones and win.
    bare = oc.kit_config()
    del bare["agent"]["build"]
    assert run("control", bare) == [ALLOW, ALLOW, ALLOW, ALLOW]
