"""Dev kit image contracts: every command the gap scripts call and every agent tool is in the built
image, and the runtime uid cannot change OpenCode's managed config or its kit plugin directory.

Checks KIT_COMMANDS and AGENT_COMMANDS against the image (test_devkit_pack_install.py checks the recipe). Needs Docker and
MFR_DEVKIT_IMAGE or the local devkit-pin.txt digest (never pulled), else it skips (not a pass).
Run after changing the kit's RPMs, tools, base or /etc/opencode, or when a gap script calls a new
command. The plugin-directory check fails on a kit pinned before that directory existed, and the
follower-plugin checks on a kit built before that plugin was added, the advisor check on a kit built
before mfr-advisor (MFR_DEVKIT_ADVISOR_FROM_TREE=1 proves this tree's copy on the pinned image)."""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from tests.helpers_devkit_commands import AGENT_COMMANDS, KIT_COMMANDS

REPO = Path(__file__).resolve().parent.parent
# The arbitrary non-root UID in group 0 that OpenShift restricted-v2 assigns (devkit.yml).
SMOKE_USER = "1000770000:0"
COMMANDS = {**KIT_COMMANDS, **AGENT_COMMANDS}


def _image() -> str:
    explicit = os.environ.get("MFR_DEVKIT_IMAGE")
    if explicit:
        return explicit
    digest = re.search(r"^digest: *(sha256:[0-9a-f]{64})$",
                       (REPO / "scripts/tools/devkit-pin.txt").read_text(encoding="utf-8"), re.MULTILINE)
    assert digest, "scripts/tools/devkit-pin.txt has no digest"
    return f"ghcr.io/yonatan895/qdrant-pdf-rag-devkit@{digest.group(1)}"


@pytest.fixture(scope="module")
def image() -> str:
    if shutil.which("docker") is None:
        pytest.skip("docker is not available")
    name = _image()
    if subprocess.run(["docker", "image", "inspect", name], capture_output=True, check=False).returncode != 0:
        pytest.skip(f"{name} is not present locally (never pulled here)")
    return name


@pytest.fixture(scope="module")
def resolved(image) -> dict[str, tuple[str, str]]:
    """{command: (path from `command -v` on the image's own PATH, owning RPM or '-')}."""
    probe = (
        'for c in "$@"; do p=$(command -v "$c" 2>/dev/null) || p=-; '
        'o=-; case "$p" in /*) o=$(rpm -qf --qf "%{NAME}" "$p" 2>/dev/null) || o=-;; esac; '
        'printf "%s\\t%s\\t%s\\n" "$c" "$p" "$o"; done')
    run = subprocess.run(["docker", "run", "--rm", "--network", "none", "--user", SMOKE_USER, image,
                          "sh", "-c", probe, "sh", *sorted(COMMANDS)],
                         capture_output=True, text=True, timeout=120, check=False)
    assert run.returncode == 0, run.stderr[-2000:]
    out: dict[str, tuple[str, str]] = {}
    for line in run.stdout.splitlines():
        name, path, owner = line.split("\t")
        out[name] = (path, owner)
    assert set(out) == set(COMMANDS)
    return out


def test_every_gap_command_is_on_the_kit_images_path(resolved):
    missing = sorted(name for name, (path, _) in resolved.items() if path == "-")
    assert missing == [], f"the kit image lacks commands the gap scripts call: {missing}"


def test_each_command_comes_from_its_recorded_provider(resolved):
    wrong = []
    for name, provider in sorted(COMMANDS.items()):
        path, owner = resolved[name]
        kind, _, detail = provider.partition(":")
        if kind == "rpm":
            ok = owner == detail
        elif kind in ("tool", "kit-bin"):
            ok = path == f"/usr/local/bin/{name}" and owner == "-"
        elif kind == "app-root":
            ok = path == f"/opt/app-root/bin/{name}"
        else:
            ok = False
        if not ok:
            wrong.append(f"{name}: recorded {provider}, image has {path} (rpm {owner})")
    assert wrong == []


def test_no_agent_tool_shadows_a_system_command_and_each_runs_offline(image):
    probe = ('for c in "$@"; do for d in /usr/bin /bin /usr/sbin /opt/app-root/bin; do '
             '[ -e "$d/$c" ] && echo "shadows $d/$c"; done; "$c" --version >/dev/null 2>&1 || echo "$c fails"; done')
    run = subprocess.run(["docker", "run", "--rm", "--network", "none", "--user", SMOKE_USER, image,
                          "sh", "-c", probe, "sh", *sorted(AGENT_COMMANDS)],
                         capture_output=True, text=True, timeout=120, check=False)
    assert (run.returncode, run.stdout) == (0, ""), run.stdout + run.stderr[-2000:]


def _docker(*args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    done = subprocess.run(["docker", *args], stdin=subprocess.DEVNULL, capture_output=True, text=True,
                          timeout=300, check=False)
    if check:
        assert done.returncode == 0, done.stdout[-1000:] + done.stderr[-2000:]
    return done


# A fake hc and OpenCode: start and collect run for real on the image's Python and git.
WORKERS_SETUP = r"""set -e
mkdir -p /work/bin /work/home
printf '%s\n' '#!/bin/sh' 'case "$1" in wait) echo "{\"ended\":true,\"reason\":\"exit\",\"exit_code\":0}";; esac' \
  > /work/bin/hc
printf '%s\n' '#!/bin/sh' 'mkdir -p "$HOME/.local/share/opencode" && : > "$HOME/.local/share/opencode/opencode.db"' \
  > /work/bin/mfr-opencode
chmod 0755 /work/bin/hc /work/bin/mfr-opencode
git init -q -b main /work/repo
git -C /work/repo -c user.email=t@example.com -c user.name=T commit -q --allow-empty -m seed
printf 'one\tWrite RESULT.txt\n' > /work/tasks.txt
"""


def test_workers_record_and_check_the_standing_decisions_on_the_kit_image(tmp_path):
    """Runs the image's own mfr-agent-workers; MFR_DEVKIT_WORKERS_FROM_TREE=1 mounts this tree's
    copy over it, to prove a change before the kit is rebuilt."""
    if shutil.which("docker") is None:
        pytest.skip("docker is not available")
    image = _image()
    if _docker("image", "inspect", image, check=False).returncode != 0:
        pytest.skip(f"{image} is not present locally (never pulled here)")
    decisions = tmp_path / "standing-decisions.md"
    decisions.write_bytes(b"- 2026-12-01 first\n")
    decisions.chmod(0o644)
    target = "/etc/mfr-agents/standing-decisions.md"
    name = f"mfr-workers-contract-{os.getpid()}"
    overlay = []
    if os.environ.get("MFR_DEVKIT_WORKERS_FROM_TREE") == "1":
        overlay = ["--volume", f"{REPO / 'images/devkit/bin/mfr-agent-workers'}:/usr/local/bin/mfr-agent-workers:ro"]
    _docker("run", "-d", "--rm", "--name", name, "--network", "none", "--user", SMOKE_USER, "--memory", "256m",
            "--tmpfs", "/work:rw,exec,mode=1777", "--env", "HOME=/work/home", "--env", f"MFR_DECISIONS_FILE={target}",
            "--env", "MFR_AGENT_MIN_FREE_GIB=2",  # the site's lowest floor: the host's free disk is not the subject
            "--volume", f"{decisions}:{target}:ro", *overlay, image, "sleep", "600")
    try:
        _docker("exec", name, "sh", "-c", WORKERS_SETUP)

        def workers(*args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
            return _docker("exec", "--env", "MFR_HC_BIN=/work/bin/hc", name, "sh", "-c",
                           'PATH=/work/bin:$PATH exec mfr-agent-workers "$@"', "sh", *args, check=check)

        sha = hashlib.sha256(decisions.read_bytes()).hexdigest()
        started = workers("start", "--repo", "/work/repo", "--tasks", "/work/tasks.txt")
        assert started.stdout.splitlines()[0] == f"standing-decisions=sha256:{sha} decisions=1"
        brief = _docker("exec", name, "cat", "/work/agent-worktrees/.briefs/w-one.md").stdout
        assert brief.startswith(f"STANDING DECISIONS sha256:{sha}\n\nTASK BRIEF\n")
        meta = json.loads(_docker("exec", name, "cat", "/work/agent-worktrees/.briefs/w-one.meta.json").stdout)
        assert (meta["decisions_sha256"], meta["decisions_bytes"]) == (sha, 19)
        collect = ("collect", "--tasks", "/work/tasks.txt", "--logs", "/work/logs", "--repo", "/work/repo",
                   "--strict-decisions")
        assert workers(*collect).stdout.splitlines()[-1] == "workers=1 failures=0 stale-decisions=0 advisor=absent"
        with decisions.open("ab") as handle:  # in place: the read-only mount shows it
            handle.write(b"- 2026-12-04 second\n")
        stale = workers(*collect, check=False)
        assert stale.returncode == 1 and stale.stdout.splitlines()[0].endswith(" decisions=stale")
        # Saved by rename on the host: the mount keeps the old inode, and the tool says so.
        replacement = decisions.with_name("standing-decisions.md.new")
        replacement.write_bytes(decisions.read_bytes())
        replacement.chmod(0o644)
        replacement.replace(decisions)
        replaced = workers(*collect, check=False)
        assert replaced.returncode == 1 and "was replaced on the host" in replaced.stderr
    finally:
        _docker("rm", "-f", name, check=False)

# Each attempt as the runtime uid; "refused" unless the write took effect.
MANAGED_WRITES = r"""
for d in /etc/opencode /etc/opencode/plugins /etc/opencode/plugins/mfr-follower.js /etc/opencode/controller \
    /etc/opencode/controller/AGENTS.md /etc/opencode/controller/opencode.json /etc/opencode/instructions \
    /etc/opencode/instructions/search.md /etc/opencode/instructions/habits.md; do
  stat -c "%n %u:%g %a" "$d"
done
ls -A /etc/opencode/controller
try() { if sh -c "$2" 2>/dev/null; then echo "$1 written"; else echo "$1 refused"; fi; }
try plugin-file 'echo x > /etc/opencode/plugins/x.js'
try kit-plugin-overwrite 'echo x > /etc/opencode/plugins/mfr-follower.js'
try plugin-dir-rename 'mv /etc/opencode/plugins /etc/opencode/p2'
try plugin-dir-chmod 'chmod 0777 /etc/opencode/plugins'
try config-overwrite 'echo {} > /etc/opencode/opencode.json'
try config-rename 'mv /etc/opencode/opencode.json /etc/opencode/o2'
try controller-file 'mkdir -p /etc/opencode/controller/plugins'
try controller-rename 'mv /etc/opencode/controller /etc/opencode/c2'
try controller-notes 'echo x > /etc/opencode/controller/AGENTS.md'
try search-guidance 'echo x > /etc/opencode/instructions/search.md'
try habits-guidance 'echo x > /etc/opencode/instructions/habits.md'
try controller-profile 'echo {} > /etc/opencode/controller/opencode.json'
"""


def test_the_runtime_uid_cannot_write_the_managed_config_or_the_kit_plugin_directory(image):
    # The managed policy loads plugins only from /etc/opencode/plugins (docs/agents-vm.md#required-settings);
    # the controller TUI looks only in /etc/opencode/controller, which holds only the kit's AGENTS.md and the
    # opencode.json selecting the controller profile (docs/agents-vm.md#controller-plugins, #controller-profile).
    run = subprocess.run(["docker", "run", "--rm", "--network", "none", "--user", SMOKE_USER, image,
                          "sh", "-c", MANAGED_WRITES], capture_output=True, text=True, timeout=120, check=False)
    assert run.returncode == 0, run.stderr[-2000:]
    assert run.stdout.splitlines() == [
        "/etc/opencode 0:0 755", "/etc/opencode/plugins 0:0 755", "/etc/opencode/plugins/mfr-follower.js 0:0 644",
        "/etc/opencode/controller 0:0 755", "/etc/opencode/controller/AGENTS.md 0:0 644",
        "/etc/opencode/controller/opencode.json 0:0 644", "/etc/opencode/instructions 0:0 755",
        "/etc/opencode/instructions/search.md 0:0 644", "/etc/opencode/instructions/habits.md 0:0 644",
        "AGENTS.md", "opencode.json",
        "plugin-file refused", "kit-plugin-overwrite refused", "plugin-dir-rename refused", "plugin-dir-chmod refused",
        "config-overwrite refused", "config-rename refused", "controller-file refused", "controller-rename refused",
        "controller-notes refused", "search-guidance refused", "habits-guidance refused", "controller-profile refused"]


PATH_WRITES = r"""
for d in $(echo "$PATH" | tr : ' '); do
    [ -d "$d" ] || { echo "$d missing"; continue; }
    [ -w "$d" ] && echo "$d writable" || echo "$d ok"
done
mkdir -p /opt/app-root/src/bin /opt/app-root/src/.local/bin 2>/dev/null
printf '#!/bin/sh\necho planted\n' > /opt/app-root/src/bin/sh 2>/dev/null && chmod +x /opt/app-root/src/bin/sh
cp /opt/app-root/src/bin/sh /opt/app-root/src/.local/bin/git 2>/dev/null
sh -c 'echo real'; git --version >/dev/null && echo git-real
"""


@pytest.mark.parametrize("user", [SMOKE_USER, "2000:0"])
def test_path_lists_only_directories_neither_the_worker_nor_the_controller_uid_can_write(image, user):
    run = subprocess.run(["docker", "run", "--rm", "--network", "none", "--user", user, image, "sh", "-c", PATH_WRITES],
                         capture_output=True, text=True, timeout=120, check=False)
    lines = run.stdout.splitlines()
    assert [line for line in lines if not line.endswith(" ok")] == ["real", "git-real"], lines
    assert not [line for line in lines if "app-root/src" in line], lines


# A worker run as the runtime uid, offline, against the stub model inside the container: it reaches the
# stub only through the managed config's provider, so this proves OpenCode reads that config.
WORKER_RUN = r"""
set -u
mkdir -p /tmp/h /tmp/r && cd /tmp/r
python3 -I /probe/helpers_opencode_stub.py 4010 /tmp/stub.jsonl /tmp/mode.json &
i=0; while [ ! -e /tmp/stub.jsonl.ready ] && [ $i -lt 100 ]; do sleep 0.1; i=$((i+1)); done
printf '{"instructions": ["/tmp/brief.md"]}' > /tmp/w-1.json && printf 'TASK BRIEF\n' > /tmp/brief.md
HOME=/tmp/h MFR_LLM_BASE_URL=http://127.0.0.1:4010/v1 MFR_LLM_MODEL=site-model MFR_LEDGER_DIR=/tmp/ledger \
  timeout 120 mfr-opencode run --mfr-config /tmp/w-1.json --mfr-worker w-1 "Start now" >/tmp/run.log 2>&1
echo "rc=$?"
python3 -I -c 'import json; print(json.dumps([[r["k"], r["w"], r.get("outcome")] for r in map(json.loads, open("/tmp/ledger/w-1.jsonl"))]))' \
  2>/dev/null || echo '"no ledger"'
python3 -I -c 'import json, os; p = "/tmp/stub.jsonl"; rs = map(json.loads, open(p)) if os.path.exists(p) else []
print(json.dumps(sorted({(r["kind"], r["body"].get("model")) for r in rs if "body" in r})))'
"""


def test_a_worker_as_the_runtime_uid_runs_on_the_managed_config(image, tmp_path):
    secret = tmp_path / "key"
    secret.write_text("image-contract-not-a-key\n")
    secret.chmod(0o644)
    run = subprocess.run(["docker", "run", "--rm", "--network", "none", "--memory", "1g", "--user", SMOKE_USER,
                          "-v", f"{REPO / 'tests'}:/probe:ro", "-v", f"{secret}:/run/secrets/mfr-dev-litellm:ro",
                          image, "sh", "-c", WORKER_RUN], capture_output=True, text=True, timeout=300, check=False)
    lines = run.stdout.splitlines()
    assert lines[:1] == ["rc=0"], run.stdout[-2000:] + run.stderr[-2000:]
    assert ["primary", "site-model"] in json.loads(lines[-1]), lines
    # The kit's follower plugin loaded from /etc/opencode/plugins and kept the worker's ledger, named by
    # the launch line's --mfr-worker (docs/agents-vm.md#follower-plugin).
    assert json.loads(lines[1]) == [["start", "w-1", None], ["step", "w-1", None], ["end", "w-1", "succeeded"]], lines


ADVISOR_SETUP = r"""set -e
git init -q -b main /work/repo
git -C /work/repo -c user.email=t@example.com -c user.name=T commit -q --allow-empty -m base
BASE=$(git -C /work/repo rev-parse HEAD)
git -C /work/repo worktree add -q -b agents/w-1 /work/agent-worktrees/w-1 HEAD
mkdir -p /work/agent-worktrees/.briefs /work/.mfr/ledger /work/side
printf 'TASK BRIEF\n\n- WHERE: docs/\n' > /work/agent-worktrees/.briefs/w-1.md
printf '{"decisions_sha256": null, "base": "%s"}' "$BASE" > /work/agent-worktrees/.briefs/w-1.meta.json
mkdir -p /work/agent-worktrees/w-1/src && echo 'x = 1' > /work/agent-worktrees/w-1/src/x.py
git -C /work/agent-worktrees/w-1 add -A
git -C /work/agent-worktrees/w-1 -c user.email=t@example.com -c user.name=T commit -q -m work
L=/work/.mfr/ledger/w-1.jsonl
echo '{"v":1,"t":1,"w":"w-1","s":"s","n":0,"k":"start","cwd":"/work/agent-worktrees/w-1"}' > $L
for n in 1 2 3; do
  echo '{"v":1,"t":1,"w":"w-1","s":"s","n":'$n',"k":"tool","phase":"after","tool":"shell","status":"error","cmd":"git push origin HEAD","exit":null}' >> $L
done
echo '{"v":1,"t":1,"w":"w-1","s":"s","n":4,"k":"tool","phase":"after","tool":"write","status":"completed","op":"write","path":"src/x.py"}' >> $L
echo '{"v":1,"t":1,"w":"w-1","s":"s","n":5,"k":"end","outcome":"succeeded"}' >> $L
"""


def test_the_advisor_and_mfr_notes_run_on_the_kit_images_python_and_git(image):
    """Runs the image's own mfr-advisor and mfr-notes; MFR_DEVKIT_ADVISOR_FROM_TREE=1 mounts this tree's
    copies over them, to prove a change before the kit is rebuilt (a kit built before the advisor fails)."""
    name = f"mfr-advisor-contract-{os.getpid()}"
    overlay = []
    if os.environ.get("MFR_DEVKIT_ADVISOR_FROM_TREE") == "1":
        for tool in ("mfr-advisor", "mfr-notes"):
            overlay += ["--volume", f"{REPO / 'images/devkit/bin' / tool}:/usr/local/bin/{tool}:ro"]
    _docker("run", "-d", "--rm", "--name", name, "--network", "none", "--user", SMOKE_USER, "--memory", "256m",
            "--tmpfs", "/work:rw,exec,mode=1777", "--env", "HOME=/work/home", *overlay, image, "sleep", "600")
    try:
        _docker("exec", name, "sh", "-c", ADVISOR_SETUP)
        once = _docker("exec", "--env", "MFR_ADVISOR_WORK=/work", "--env", "MFR_ADVISOR_NOTES=/work/side/notes",
                       "--env", "MFR_ADVISOR_STATE=/work/side/state", name, "mfr-advisor", "once")
        assert once.stdout == "worker=w-1 notes=3 dropped_no_evidence=0 suppressed=0\n"
        listed = _docker("exec", "--env", "MFR_NOTES_DIR=/work/side/notes", "--env", "MFR_NOTES_ACKS=/work/acks.jsonl",
                         name, "mfr-notes", "list", "--worker", "w-1", "--count")
        assert listed.stdout == "3\n"
        rows = [json.loads(line) for line in _docker("exec", name, "cat", "/work/side/notes/notes.jsonl").stdout
                .splitlines()]
        assert sorted(r["check"] for r in rows) == ["C3", "C5", "C8"]
    finally:
        _docker("rm", "-f", name, check=False)
