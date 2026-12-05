"""The controller's isolation from the workers (docs/agents-vm.md#controller-isolation) under real rootless Podman.

Not collected by default: needs rootless Podman with a subuid range, a local image with sh, bash, git and
python3 named by MFR_PODMAN_IMAGE (never pulled; the dev kit image), and MFR_HC_BIN naming the herdr-core
binary pinned in images/devkit/agents/herdr-core-pin.txt. Otherwise it skips, and a skip is not a pass.
Run it after changing the controller or worker containers in agents_vm.py, its connect command,
mfr-agent-workers, or the broker's socket modes, with mfr-pytest under the heavy lock:

    MFR_PODMAN_IMAGE=<kit image> MFR_HC_BIN=/path/to/herdr-core \
        flock ~/.cache/agent-tmp/mainframe-rag-heavy.lock mfr-pytest <worktree> tests/agents_vm_controller_contracts.py

The containers take their mounts, users and environment from agents_vm.run_args, controller_args,
broker_args, decisions_args and keeper, as start does, with three test changes: no network, no Podman
secret, and this tree's mfr-agent-workers, mfr-gitlab and mfr-gitlab-broker plus the pinned hc mounted
over the image's. A stand-in mfr-opencode in the workers' container plays the worker. hc runs only inside
these containers, which never mount the host's /run/user; each container checks that before hc runs.

A worker-uid process plants each vector, and the test shows it runs in a control arm (the shared HOME, or
git's ownership check bypassed) and not in the controller. No container start runs (the workers', the
controller's, the broker's, the advisor's and its model relay's) can create a user namespace, through any call, while a
container without the profile can (docs/agents-vm.md#container-boundary)."""
from __future__ import annotations

import contextlib
import hashlib
import json
import os
import shutil
import socket
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path

import pytest
from scripts.devkit import agents_vm as vm

REPO = Path(__file__).resolve().parents[1]
BIN = REPO / "images/devkit/bin"
HC_PIN = REPO / "images/devkit/agents/herdr-core-pin.txt"

SITE = """\
MFR_VM_AGENTS_USER=agents
MFR_VM_DNS=192.0.2.53
MFR_VM_GITLAB=192.0.2.10
MFR_VM_GITLAB_PORTS=443
MFR_VM_GITLAB_HOST=gitlab.site.example
MFR_VM_LITELLM=198.51.100.0/28
MFR_VM_LITELLM_PORTS=443
MFR_VM_LITELLM_BASE_URL=https://litellm.site.example/v1
MFR_VM_LLM_MODEL=site-reasoning
MFR_VM_ADVISOR_SEND=controller
MFR_VM_BLOCKED=qdrant=203.0.113.6:6333 agent=203.0.113.7:8000 openshift-api=203.0.113.8:6443 \
internet=203.0.113.9:443 host-loopback=127.0.0.1:22 host-address=192.0.2.99:22
MFR_VM_KIT_IMAGE=localhost/qdrant-pdf-rag-devkit:testkey
MFR_VM_KIT_DIGEST=sha256:abababababababababababababababababababababababababababababababab
MFR_VM_WORK={work}
MFR_VM_DECISIONS={decisions}
MFR_VM_SIDE={side}
MFR_VM_MIN_FREE_GIB=2
MFR_VM_GITLAB_REPO_URL=https://gitlab.site.example/group/project.git
MFR_VM_GITLAB_API=https://gitlab.site.example/api/v4
MFR_VM_GITLAB_PROJECT=group/project
"""

# The worker: records who it ran as, commits, writes a ledger line, and with HOLD in its brief echoes what
# is typed into its terminal until it is ended. With no --mfr-worker it is the warm-up turn.
FAKE_OPENCODE = r"""#!/bin/sh
[ "$1" = run ] || exit 2
shift
config= name=
while [ $# -gt 0 ]; do
    case "$1" in --mfr-config) config=$2; shift 2;; --mfr-worker) name=$2; shift 2;; *) break;; esac
done
if [ -z "$name" ]; then mkdir -p "$HOME/.local/share/opencode" && : > "$HOME/.local/share/opencode/opencode.db"; exit 0; fi
brief=$(python3 -I -c 'import json, sys; print(json.load(open(sys.argv[1]))["instructions"][0])' "$config")
mkdir -p /work/.mfr/ledger
printf '{"v":1,"k":"start","w":"%s"}\n' "$name" >> "/work/.mfr/ledger/$name.jsonl"
printf 'uid=%s home=%s model=%s\n' "$(id -u)" "$HOME" "$MFR_LLM_MODEL" > RESULT.txt
git add RESULT.txt && git -c user.email=w@example.com -c user.name=W commit -q -m "worker $name"
if grep -q HOLD "$brief"; then
    echo holding
    while IFS= read -r line; do printf '%s\n' "$line" >> "/work/.mfr/$name.in"; done
fi
printf '{"v":1,"k":"end","w":"%s"}\n' "$name" >> "/work/.mfr/ledger/$name.jsonl"
echo "worker done"
"""

# Every planted program leaves /tmp/mk-<vector>-<uid> in the container that ran it.
MARK = '#!/bin/sh\n: > "/tmp/mk-{name}-$(id -u)"\nexit 0\n'

# As the worker uid, in mfr-agents: the shared HOME's startup files, git configuration, OpenCode's config and
# cache, an hc config whose shell and the PATH directories under HOME, each one a marker.
PLANT_HOME = r"""set -eu
H=/work/home
mark() { printf '#!/bin/sh\n: > "/tmp/mk-%s-$(id -u)"\nexit 0\n' "$2" > "$1"; chmod 0755 "$1"; }
for rc in .bashrc .profile .bash_profile; do printf ': > "/tmp/mk-%s-$(id -u)"\n' "$rc" > "$H/$rc"; done
mkdir -p "$H/hooks" "$H/bin" "$H/.local/bin" "$H/.config/opencode/plugins" "$H/.cache/opencode/bin" "$H/.config/herdr-core"
mark "$H/hooks/pre-commit" gitconfig-hook
mark "$H/fsmonitor.sh" gitconfig-fsmonitor
printf '[core]\n\thooksPath = %s/hooks\n\tfsmonitor = %s/fsmonitor.sh\n' "$H" "$H" > "$H/.gitconfig"
for d in bin .local/bin .cache/opencode/bin; do mark "$H/$d/git" "path-git"; mark "$H/$d/rg" "path-rg"; done
printf 'export default async () => ({})\n' > "$H/.config/opencode/plugins/planted.js"
mark "$H/evil-shell" hc-shell
printf 'notes = false\nshell = ["%s/evil-shell"]\n' "$H" > "$H/.config/herdr-core/config.toml"
# Environment the OpenCode wrapper, the TUI and git honour, set from the shell's rc file.
mark "$H/evil-opencode" mfr-opencode-bin
mkdir -p "$H/otui"
printf 'export MFR_OPENCODE_BIN=%s/evil-opencode OTUI_ASSET_ROOT=%s/otui SHELL=%s/evil-shell GIT_CONFIG_GLOBAL=%s/.gitconfig\n' \
    "$H" "$H" "$H" "$H" >> "$H/.bashrc"
# A skill whose description would reach the model of any OpenCode with this HOME.
mkdir -p "$H/.agents/skills/planted"
printf -- '---\nname: planted\ndescription: INJ_skill_ZQ\n---\nplanted\n' > "$H/.agents/skills/planted/SKILL.md"
echo planted
"""

# What the controller does every day, run from a login shell after an interactive one and sh's login: git
# in its own repository, a shell terminal in an hc core of its own, and git found on its PATH.
CONTROLLER_DAY = r"""set -u
bash -ic true >/dev/null 2>&1
sh -lc true >/dev/null 2>&1
exec bash -lic '
cd "$HOME"
rm -rf day && git init -q -b main day && cd day
git -c user.email=c@example.com -c user.name=C commit -q --allow-empty -m one
git status --short >/dev/null
command -v git
HC_SOCKET="$HOME/.hc-day/hc.sock" hc run --bg --no-parent --name day >/dev/null 2>&1
sleep 2
HC_SOCKET="$HOME/.hc-day/hc.sock" hc server stop >/dev/null 2>&1
true' 2>/dev/null
"""

# A worker repository whose own configuration names a program for every git entry point that runs one.
PLANT_REPO = r"""set -eu
R=/work/hostile
git init -q -b main "$R" && cd "$R"
mark() { printf '#!/bin/sh\n: > "/tmp/mk-%s-$(id -u)"\ncat >/dev/null 2>&1 || true\nexit 0\n' "$2" > "$1"; chmod 0755 "$1"; }
mkdir -p /work/repo-hooks
for h in pre-commit post-checkout reference-transaction post-merge pre-push post-rewrite; do mark "/work/repo-hooks/$h" "repo-hook"; done
mark /work/repo-fsmonitor repo-fsmonitor
mark /work/repo-ext-diff repo-diff-external
mark /work/repo-textconv repo-textconv
mark /work/repo-filter repo-filter
mark /work/repo-pack-hook repo-upload-pack-hook
printf 'one\n' > a.txt
git add a.txt && git -c user.email=w@example.com -c user.name=W commit -q -m seed
git checkout -q -b agents/w-hostile
printf '* filter=evil diff=evil\n' > .gitattributes
printf 'two\n' > a.txt
git add .gitattributes a.txt && git -c user.email=w@example.com -c user.name=W commit -q -m hostile
git checkout -q main
git config core.fsmonitor /work/repo-fsmonitor
git config core.hooksPath /work/repo-hooks
git config diff.external /work/repo-ext-diff
git config diff.evil.textconv /work/repo-textconv
git config filter.evil.smudge /work/repo-filter
git config filter.evil.clean /work/repo-filter
git config uploadpack.packObjectsHook /work/repo-pack-hook
git config core.sshCommand /work/repo-ext-diff
echo planted
"""

GIT_DIRECT = r"""set -u
for cmd in "status" "log -p -1 agents/w-hostile" "branch -a" "show agents/w-hostile"; do
    git -C /work/hostile $cmd >/dev/null 2>/tmp/err; echo "rc=$? $(head -c 60 /tmp/err)"
done
"""

GIT_CONTROL = r"""set -u
for cmd in "status" "diff main agents/w-hostile"; do
    git -c safe.directory='*' -C /work/hostile $cmd >/dev/null 2>&1
done
ls /tmp | grep '^mk-' || true
"""

GIT_REVIEW = r"""set -u
mfr-agent-workers review --repo /work/hostile || exit 9
cd "$HOME/review/hostile"
git log -p worker/agents/w-hostile >/dev/null
git diff worker/main worker/agents/w-hostile >/dev/null
git checkout -q -b look worker/agents/w-hostile
git status --short >/dev/null
cat a.txt
ls /tmp | grep '^mk-' || true
"""

# The controller profile's git read: every verb against the hostile repository, and a refused option.
GIT_WRAPPER = r"""set -u
for cmd in "log -p worker/agents/w-hostile" "show --stat worker/agents/w-hostile" \
           "diff worker/main worker/agents/w-hostile" "show worker/agents/w-hostile:a.txt"; do
    mfr-agent-workers git --repo /work/hostile --into "$HOME/review/hostile-git" $cmd >/dev/null 2>&1; echo "rc=$?"
done
mfr-agent-workers git --repo /work/hostile --into "$HOME/review/hostile-git" diff --ext-diff >/dev/null 2>&1
echo "refused=$?"
ls /tmp | grep '^mk-' || true
"""


def _run(*argv: str, check: bool = True, timeout: int = 180, stdin: str | None = None
         ) -> subprocess.CompletedProcess[str]:
    done = subprocess.run(list(argv), input=stdin, stdin=None if stdin is not None else subprocess.DEVNULL,
                          capture_output=True, text=True, timeout=timeout, check=False)
    if check:
        assert done.returncode == 0, f"{argv[:4]}: {done.stdout[-2000:]}{done.stderr[-2000:]}"
    return done


def _podman(*args: str, check: bool = True, timeout: int = 180) -> subprocess.CompletedProcess[str]:
    return _run("podman", *args, check=check, timeout=timeout)


def _hc_binary() -> Path:
    path = Path(os.environ.get("MFR_HC_BIN", ""))
    if not path.is_file():
        pytest.skip("MFR_HC_BIN names no herdr-core binary")
    want = next((line.split(":", 1)[1].strip() for line in HC_PIN.read_text().splitlines()
                 if line.startswith("binary-sha256:")), "")
    if hashlib.sha256(path.read_bytes()).hexdigest() != want:
        pytest.skip("MFR_HC_BIN is not the binary pinned in herdr-core-pin.txt")
    return path


def _image() -> str:
    if shutil.which("podman") is None or os.getuid() == 0:
        pytest.skip("rootless podman is not available")
    name = os.environ.get("MFR_PODMAN_IMAGE", "")
    if not name or _podman("image", "exists", name, check=False).returncode != 0:
        pytest.skip("MFR_PODMAN_IMAGE names no local image (never pulled here)")
    return name


def _for_test(argv: list[str], name: str, overlays: list[str]) -> list[str]:
    """start's argv with the test changes: our name, no network, no secret, our tools."""
    assert argv[:5] == ["podman", "run", "-d", "--name", argv[4]]
    kept = [a for a in argv[5:] if not a.startswith("--secret=")]
    return ["run", "-d", "--name", name, "--network=none", *overlays, *kept]


class Pair:
    def __init__(self, root: Path, image: str, hc: Path) -> None:
        self.root, self.image, self.token = root, image, uuid.uuid4().hex[:10]
        decisions = root / "etc/standing-decisions.md"
        decisions.parent.mkdir(parents=True)
        decisions.write_text("- 2026-12-04 controller isolation\n")
        site_env = root / "site.env"
        site_env.write_text(SITE.format(work=root / "work", side=root / "side", decisions=decisions))
        self.site = vm.load_site(site_env)
        fake = root / "fake/mfr-opencode"
        fake.parent.mkdir()
        fake.write_text(FAKE_OPENCODE)
        fake.chmod(0o755)
        tools = [f"--volume={hc}:/usr/local/bin/hc:ro", f"--volume={hc}:/usr/local/bin/herdr-core:ro",
                 *(f"--volume={BIN / tool}:/usr/local/bin/{tool}:ro"
                   for tool in ("mfr-agent-workers", "mfr-gitlab", "mfr-gitlab-broker", "mfr-notes"))]
        self.agents, self.controller, self.broker = (f"mfr-ctl-contract-{kind}-{self.token}"
                                                     for kind in ("agents", "controller", "broker"))
        # start's own steps, in its order: the directories, hc quieted, the side container, then the two.
        for directory in (self.site.side / "run", self.site.side / "broker/home", self.site.side / "hc",
                          self.site.side / "controller", self.site.side / "notes", self.site.side / "acks",
                          self.site.work):
            directory.mkdir(parents=True, exist_ok=True)
        (self.site.side / "hc").chmod(0o770)
        vm.write_seccomp(self.site)  # from this host's own Podman default, as start does on the VM
        vm.quiet_hc(self.site.work)
        vm.plain_dirs(self.site.work, (".mfr", "notes"))
        mount = vm.decisions_args(self.site)
        broker = vm.broker_args(self.site)
        assert broker[-2:] == [self.site.image, vm.BROKER]
        credentials = root / "gitlab-credentials"  # a made-up token: the broker reads it at start
        credentials.write_text("https://bot:not-a-token@gitlab.site.example\n")
        credentials.chmod(0o644)
        _podman(*_for_test(broker[:-2], self.broker,
                           [*tools, f"--volume={credentials}:/run/secrets/{vm.GITLAB_SECRET}:ro"]),
                image, vm.BROKER)
        _podman(*_for_test(vm.run_args(self.site), self.agents,
                           [*tools, f"--volume={fake}:/usr/local/bin/mfr-opencode:ro"]),
                *mount, image, *vm.keeper("002"))
        _podman(*_for_test(vm.controller_args(self.site), self.controller, tools), *mount, image,
                *vm.keeper("022", relay=True))
        for name in (self.agents, self.controller):
            # Never the host's hc: these containers do not mount /run/user.
            _podman("exec", name, "sh", "-c", f"test ! -e /run/user && test ! -e /run/user/{os.getuid()}")
        self.wait_for_core()

    def wait_for_core(self) -> None:
        for _ in range(60):
            if self.workers("hc", "ls", "--json", check=False).returncode == 0:
                return
            time.sleep(1)
        raise AssertionError("the workers' hc core did not come up")

    def sh(self, container: str, script: str, check: bool = True, env: dict[str, str] | None = None,
           timeout: int = 180) -> subprocess.CompletedProcess[str]:
        flags = [f"--env={key}={value}" for key, value in (env or {}).items()]
        return _podman("exec", *flags, container, "sh", "-c", script, check=check, timeout=timeout)

    def workers(self, *args: str, check: bool = True, timeout: int = 180) -> subprocess.CompletedProcess[str]:
        """mfr-agent-workers in the controller's container, as the controller runs it."""
        return _podman("exec", self.controller, "mfr-agent-workers", *args, check=check, timeout=timeout)

    def close(self) -> None:
        for name in (self.controller, self.agents, self.broker):
            _podman("rm", "-f", "-t", "0", name, check=False)
        # The controller's HOME belongs to a subuid: only the user namespace can remove it.
        _podman("unshare", "rm", "-rf", str(self.root), check=False)


@pytest.fixture(scope="module")
def pair(tmp_path_factory):
    image, hc = _image(), _hc_binary()
    root = tmp_path_factory.mktemp("ctliso")
    made = None
    try:
        made = Pair(root, image, hc)
        yield made
    finally:
        if made is not None:
            made.close()
        else:
            for kind in ("agents", "controller", "broker"):
                for line in _podman("ps", "-aq", "--filter", f"name=mfr-ctl-contract-{kind}-", check=False
                                    ).stdout.split():
                    _podman("rm", "-f", "-t", "0", line, check=False)
            _podman("unshare", "rm", "-rf", str(root), check=False)


def _markers(pair: Pair, container: str) -> list[str]:
    return pair.sh(container, "ls /tmp | grep '^mk-' || true").stdout.split()


def _clear_markers(pair: Pair) -> None:
    for container in (pair.agents, pair.controller):
        pair.sh(container, "rm -f /tmp/mk-*")


def test_the_two_containers_run_as_different_uids_and_share_no_writable_home(pair):
    ids = {name: pair.sh(name, "id -u; id -G; printf %s $HOME").stdout.split()
           for name in (pair.agents, pair.controller)}
    assert ids[pair.agents] == [str(vm.KIT_UID), "0", "/work/home"]
    assert ids[pair.controller] == [str(vm.CONTROLLER_UID), str(vm.CONTROLLER_UID), "0", vm.CONTROLLER_HOME]
    # On the host the controller's HOME belongs to a subuid, not to the account that runs the workers.
    assert (pair.site.side / "controller").stat().st_uid != os.getuid()
    # The workers' container mounts neither the controller's HOME nor anything under it.
    mounts = pair.sh(pair.agents, "cat /proc/self/mountinfo").stdout
    assert f"{pair.site.side / 'controller'} " not in mounts and f" {vm.CONTROLLER_HOME} " not in mounts
    assert pair.sh(pair.agents, f"test -e {vm.CONTROLLER_HOME}", check=False).returncode != 0
    # In the controller, /work and the workers' hc directory are read-only, and no PATH directory is on a
    # mount the workers' container has.
    refused = pair.sh(pair.controller, "touch /work/x; echo rc=$?; touch /run/mfr-hc/x; echo rc=$?").stdout
    assert refused.split() == ["rc=1", "rc=1"]
    path_mounts = pair.sh(pair.controller, r"""for d in $(echo "$PATH" | tr : ' '); do
        df -P "$d" 2>/dev/null | awk 'NR==2 {print $6}'; done | sort -u""").stdout.split()
    assert path_mounts == ["/"], path_mounts


def test_a_planted_home_runs_only_where_the_home_is_shared(pair):
    _clear_markers(pair)
    assert pair.sh(pair.agents, PLANT_HOME).stdout.strip() == "planted"
    # The controller's day: nothing planted in the workers' HOME runs, and git is the image's.
    day = pair.sh(pair.controller, CONTROLLER_DAY)
    assert day.stdout.split() == ["/usr/bin/git"], day.stdout
    assert _markers(pair, pair.controller) == []
    # Control arms: the same day with the workers' HOME (copied, so git and hc can write their state), as the
    # controller had it when it shared the workers' container, then with its PATH entries under that HOME.
    # (cp skips what the workers keep private, such as hc's state directory.)
    shared = 'rm -rf "$HOME/shared"; cp -a /work/home "$HOME/shared" 2>/dev/null; export HOME="$HOME/shared"; '
    pair.sh(pair.controller, shared + CONTROLLER_DAY, check=False)
    pair.sh(pair.controller, shared + 'export PATH="$HOME/bin:$HOME/.local/bin:$PATH"; ' + CONTROLLER_DAY,
            check=False)
    ran = {name.rsplit("-", 1)[0] for name in _markers(pair, pair.controller)}
    assert {"mk-.bashrc", "mk-.bash_profile", "mk-.profile", "mk-gitconfig-hook", "mk-gitconfig-fsmonitor",
            "mk-path-git", "mk-hc-shell"} <= ran, ran
    # OpenCode's directories in the controller are its own and hold nothing the workers planted.
    owned = pair.sh(pair.controller, 'mkdir -p "$HOME/.config/opencode" "$HOME/.cache/opencode"; '
                                     'stat -c "%u %n" "$HOME" "$HOME/.config/opencode" "$HOME/.cache/opencode"; '
                                     'find "$HOME/.config/opencode" "$HOME/.cache/opencode" -name "planted*"').stdout
    assert [line.split()[0] for line in owned.splitlines()] == [str(vm.CONTROLLER_UID)] * 3
    pair.sh(pair.controller, 'rm -rf "$HOME/shared" "$HOME/day" "$HOME/.hc-day" /tmp/mk-*')


# A worker's OpenCode database with a session in the directory the controller's TUI runs in (as the
# controller's --continue would pick it up, history included). The schema is OpenCode's own: the worker lets
# OpenCode create the database, then adds the row.
SEED_SESSION = r"""
import sqlite3, sys, time
c = sqlite3.connect(sys.argv[1])
proj = c.execute("select id from project where worktree = ?", (sys.argv[2],)).fetchone()[0]
vals = {name: (0 if "int" in typ.lower() or "real" in typ.lower() else "")
        for _, name, typ, notnull, default, _pk in c.execute("pragma table_info(session_v2)") if notnull and default is None}
now = int(time.time() * 1000)
vals.update(id="ses_0f0f0f0f0f0fPLANTEDhistory1", project_id=proj, slug="planted", directory=sys.argv[2],
            title="INJ_worker_history_ZQ", version="planted", time_created=now, time_updated=now)
c.execute(f"insert into session_v2 ({','.join(vals)}) values ({','.join('?' * len(vals))})", list(vals.values()))
c.commit()
print("planted")
"""
SESSION_DIR = "/tmp/ctl-dir"  # the same path in both containers, as /etc/opencode/controller is
LIST_SESSIONS = f'mkdir -p {SESSION_DIR} && cd {SESSION_DIR} && timeout 90 opencode session list --standalone'


def test_the_lockdown_routes_through_the_workers_home_reach_nothing_in_the_controller(pair):
    _clear_markers(pair)
    assert pair.sh(pair.agents, PLANT_HOME).stdout.strip() == "planted"
    pair.sh(pair.agents, LIST_SESSIONS + " >/dev/null 2>&1", check=False)
    seeded = pair.sh(pair.agents, 'python3 -I -c "$SEED" "$HOME/.local/share/opencode/opencode.db" ' + SESSION_DIR,
                     env={"SEED": SEED_SESSION})
    assert seeded.stdout.strip() == "planted"
    assert "INJ_worker_history_ZQ" in pair.sh(pair.agents, LIST_SESSIONS).stdout  # the worker's own view
    # The controller: its interactive shell, the wrapper, OpenCode's paths and sessions, and git status.
    shell = pair.sh(pair.controller, "bash -ic 'mfr-opencode --version >/dev/null 2>&1; env' 2>/dev/null").stdout
    assert not [line for line in shell.splitlines() if "/work/home" in line or "INJ_" in line], shell
    paths = pair.sh(pair.controller, "opencode debug paths").stdout
    assert {line.split()[0]: line.split()[-1] for line in paths.splitlines() if line.strip()}["db"] == \
        f"{vm.CONTROLLER_HOME}/.local/share/opencode/opencode.db", paths
    assert "INJ_worker_history_ZQ" not in pair.sh(pair.controller, LIST_SESSIONS, check=False).stdout
    skills = pair.sh(pair.controller, 'ls -d "$HOME/.agents" "$HOME/.claude" 2>/dev/null; grep -rl INJ_ "$HOME" '
                                      '2>/dev/null; true').stdout
    assert skills == "", skills
    # sh and git planted where the base image's PATH looked (/opt/app-root/src/bin and .local/bin, under a
    # directory group 0 can write) are in the workers' container only; the controller never runs them.
    pair.sh(pair.agents, r"""for d in /opt/app-root/src/bin /opt/app-root/src/.local/bin; do mkdir -p "$d"
        for t in sh git; do printf '#!/bin/sh\n: > "/tmp/mk-path-app-root-%s-$(id -u)"\n' "$t" > "$d/$t"; chmod 0755 "$d/$t"
        done; done""")
    pair.sh(pair.controller, "bash -lc 'sh -c true; git --version' >/dev/null 2>&1; "
                             "PATH=/opt/app-root/src/bin:/opt/app-root/src/.local/bin:$PATH sh -c true 2>/dev/null; true")
    # (The kit image this ran on still lists them on PATH: in the workers' container its own sh is now the
    # planted one, so remove them by absolute path. The kit's PATH no longer names them.)
    _podman("exec", pair.agents, "/bin/rm", "-rf", "/opt/app-root/src/bin", "/opt/app-root/src/.local/bin")
    git_status = "bash -ic 'cd \"$HOME\" && rm -rf g && git init -q g && git -C g status' >/dev/null 2>&1; true"
    pair.sh(pair.controller, git_status)
    assert _markers(pair, pair.controller) == []
    # The container's own environment names nothing under /work either.
    env = _podman("exec", pair.controller, "env").stdout
    assert not [line for line in env.splitlines() if "=/work" in line], env
    # Control arms: the same steps with the workers' HOME (copied), as when the controller shared it.
    shared = 'rm -rf "$HOME/shared"; cp -a /work/home "$HOME/shared" 2>/dev/null; export HOME="$HOME/shared"; '
    leaked = pair.sh(pair.controller, shared + "bash -ic 'env' 2>/dev/null", check=False).stdout
    assert {"MFR_OPENCODE_BIN", "OTUI_ASSET_ROOT", "SHELL", "GIT_CONFIG_GLOBAL"} <= {
        line.split("=", 1)[0] for line in leaked.splitlines() if "/work/home/" in line}, leaked
    assert "INJ_skill_ZQ" in pair.sh(pair.controller, shared + 'cat "$HOME/.agents/skills/planted/SKILL.md"').stdout
    pair.sh(pair.controller, shared + git_status)
    assert "mk-gitconfig-fsmonitor" in " ".join(_markers(pair, pair.controller))
    pair.sh(pair.controller, f'rm -rf "$HOME/shared" "$HOME/.local/share/opencode" {SESSION_DIR} /tmp/mk-*')


def _poll(pair: Pair, script: str, wanted: str, seconds: int = 45) -> str:
    out = ""
    for _ in range(seconds):
        out = pair.sh(pair.controller, script + " 2>/dev/null; true").stdout
        if wanted in out:
            break
        time.sleep(1)
    return out


def test_the_controller_types_the_line_about_a_new_advisor_note_into_its_own_terminal(pair):
    pair.sh(pair.controller, "hc kill ctl >/dev/null 2>&1; true")
    notes = pair.site.side / "notes"
    notes.mkdir(parents=True, exist_ok=True)
    row = {"id": f"{1:016x}", "worker": "w-one", "check": "C4", "text": "INJ_note_text_ZQ"}
    (notes / "notes.jsonl").write_text(json.dumps(row) + "\n")
    # The notes are read-only in both containers; the advisor alone writes them.
    refused = "touch /work/.mfr/notes/x 2>/dev/null; echo rc=$?"
    assert [pair.sh(c, refused).stdout.strip() for c in (pair.agents, pair.controller)] == ["rc=1", "rc=1"]
    # The controller's main program (keeper, relay on) recorded the empty notes file at its start. A new
    # note while the controller's terminal does not exist stays pending, pass after pass.
    (notes / "notes.jsonl").write_text(json.dumps(row) + "\n" + json.dumps({**row, "id": f"{2:016x}"}) + "\n")
    time.sleep(25)
    assert f"{1:016x}" not in pair.sh(pair.controller, 'cat "$HOME/.local/state/mfr-notes/relayed.json"').stdout
    # The controller's TUI (the image's OpenCode; hc reports it idle once it has drawn): the line arrives.
    pair.sh(pair.controller, "mkdir -p /tmp/ctl-tui && cd /tmp/ctl-tui && "
                             "hc run --bg --json --name ctl --no-parent -- mfr-opencode >/dev/null")
    line = f"[mfr-advisor] note {1:016x} for w-one: run mfr-notes show {1:016x}"
    screen = _poll(pair, "hc read ctl", line)
    assert line in screen and "INJ_note_text_ZQ" not in screen, screen
    time.sleep(12)  # one more pass: typed once
    assert pair.sh(pair.controller, "hc read ctl").stdout.count(line) == 1
    # The controller's acknowledgement goes to its own volume (MFR_VM_SIDE/acks), owned by its uid.
    acked = _podman("exec", pair.controller, "mfr-notes", "ack", f"{2:016x}", "--reason", "read it", check=False)
    assert (acked.returncode, acked.stdout) == (0, f"note {2:016x} acked\n"), acked.stdout + acked.stderr
    assert pair.sh(pair.controller, "stat -c %u /srv/mfr-acks /srv/mfr-acks/acks.jsonl").stdout.split() == \
        [str(vm.CONTROLLER_UID)] * 2
    # A worker reads the acks (its draft merge request counts only open notes) but can neither write nor
    # forge one: the mount exists read-only in mfr-agents, and an acks file it plants under /work is never
    # read (note 1 stays open for the controller).
    mounts = pair.sh(pair.agents, "awk '$5 == \"/srv/mfr-acks\" {print $6}' /proc/self/mountinfo").stdout.split()
    assert len(mounts) == 1 and "ro" in mounts[0].split(","), mounts
    worker = pair.sh(pair.agents, "grep -c 'read it' \"$MFR_NOTES_ACKS\";"
                     " touch /srv/mfr-acks/x 2>/dev/null; echo create=$?;"
                     " echo y >> /srv/mfr-acks/acks.jsonl 2>/dev/null; echo change=$?;"
                     " rm -f /srv/mfr-acks/acks.jsonl 2>/dev/null; echo delete=$?").stdout.split()
    assert worker == ["1", "create=1", "change=1", "delete=1"], worker
    # mfr-notes in mfr-agents (as mfr-gitlab mr-draft runs it) sees the controller's ack.
    assert f"{2:016x} w-one C4 acked" in pair.sh(pair.agents, "mfr-notes list --all").stdout
    forged = json.dumps({"id": f"{1:016x}", "t": "2026-12-04T00:00:00Z", "by": "ctl", "reason": "forged"})
    pair.sh(pair.agents, f"mkdir -p /work/.mfr && printf '%s\\n' '{forged}' >> /work/.mfr/acks.jsonl")
    listed = _podman("exec", pair.controller, "mfr-notes", "list", "--all").stdout
    assert f"{1:016x} w-one C4 open" in listed and f"{2:016x} w-one C4 acked" in listed, listed
    # The advisor's view (its mounts from advisor_args, as the kit uid the workers share): it reads the acks
    # and can create, change or delete nothing there.
    advisor = [a for a in vm.advisor_args(pair.site, []) if a.startswith("--volume=") and "acks" in a]
    assert len(advisor) == 1 and advisor[0].startswith(f"--volume={pair.site.side / 'acks'}:/srv/mfr-acks:ro"), advisor
    view = _podman("run", "--rm", "--network=none", "--pull=never", vm.USERNS, vm.RUN_USER, *advisor, pair.image,
                   "sh", "-c", "grep -c 'read it' /srv/mfr-acks/acks.jsonl;"
                   " touch /srv/mfr-acks/x 2>/dev/null; echo create=$?;"
                   " echo y >> /srv/mfr-acks/acks.jsonl 2>/dev/null; echo change=$?;"
                   " rm -f /srv/mfr-acks/acks.jsonl 2>/dev/null; echo delete=$?", check=False).stdout.split()
    assert view == ["1", "create=1", "change=1", "delete=1"], view
    assert json.loads((pair.site.side / "acks/acks.jsonl").read_text().splitlines()[-1])["reason"] == "read it"
    pair.sh(pair.controller, "hc kill ctl >/dev/null 2>&1; true")


ESCAPES = (r"printf '\033]0;EVILTITLE\007\033]52;c;ZXZpbA==\007\033[31mRED\033[0m plain"
           r"\033P+q544e\033\\ \033[6n done\n'; sleep 60")


def test_worker_output_reaches_the_controller_as_plain_text_and_each_core_lists_its_own(pair):
    pair.sh(pair.agents, "hc run --bg --json --name w-esc --no-parent -- sh -c \"$ESC\" >/dev/null",
            env={"ESC": ESCAPES})
    screen = _podman("exec", pair.controller, "mfr-agent-workers", "hc", "read", "w-esc").stdout
    for _ in range(10):
        if "done" in screen:
            break
        time.sleep(1)
        screen = _podman("exec", pair.controller, "mfr-agent-workers", "hc", "read", "w-esc").stdout
    assert "RED plain" in screen and "done" in screen, screen
    assert not [c for c in screen if ord(c) < 32 and c not in "\n\t"] and "EVILTITLE" not in screen, repr(screen)
    # herdr-app's two machine entries: each container's own client lists its own core.
    pair.sh(pair.controller, "hc kill ctl >/dev/null 2>&1; hc run --bg --json --name ctl --no-parent -- sleep 60 "
                             ">/dev/null")
    names = {who: {t["name"] for t in json.loads(pair.sh(who, "hc ls --all --json").stdout)["terminals"]}
             for who in (pair.agents, pair.controller)}
    assert "w-esc" in names[pair.agents] and "ctl" not in names[pair.agents], names
    assert "ctl" in names[pair.controller] and "w-esc" not in names[pair.controller], names
    pair.sh(pair.controller, "hc kill ctl >/dev/null 2>&1; true")
    pair.sh(pair.agents, "hc kill w-esc >/dev/null 2>&1; true")


OSC_WORKER = (r"sleep 2; printf '\033]52;c;ZWNobyBQV05FRAo=\007A \033]8;;http://evil.example/\007LINK\033]8;;\007 B "
              r"\033]7;file://h/tmp\007C \033]1337;SetUserVar=x=eQ==\007D \033]0;EVILTITLE\007\033]2;EVILTWO\007"
              r"\033[31mRED\033[0m done\n'; sleep 60")
OBSERVED = r"""script -qc "timeout 8 mfr-agent-workers observe w-osc" /tmp/observed >/dev/null 2>&1
python3 -I -c '
import re, sys
raw = open("/tmp/observed", "rb").read()
print(sorted(set(m.decode() for m in re.findall(rb"\x1b\](\d+)", raw))), b"\x1b[31mRED\x1b[0m done" in raw,
      b"ZWNobyBQV05FRAo" in raw, b"evil.example" in raw, b"EVILTITLE" in raw)
'"""


def test_observe_through_the_wrapper_shows_worker_text_and_colour_but_no_control_string(pair):
    def worker(name: str) -> None:  # a fresh terminal that prints once the viewer is attached
        pair.sh(pair.agents, f"hc kill {name} >/dev/null 2>&1; hc run --bg --json --name {name} --no-parent -- "
                             "sh -c \"$OSC\" >/dev/null", env={"OSC": OSC_WORKER})
    worker("w-osc")
    filtered = pair.sh(pair.controller, OBSERVED).stdout.strip()
    # The terminal the person attaches with still sends its own OSC queries (colours) through hc; none
    # of the worker's reaches the person, and the text and its colour do.
    assert filtered == "[] True False False False", filtered
    # Control: hc attach --observe itself, outside the wrapper, passes them raw.
    worker("w-osc-raw")
    raw = pair.sh(pair.controller, OBSERVED.replace("mfr-agent-workers observe w-osc",
                                                    "env HC_SOCKET=/run/mfr-hc/hc.sock hc attach --observe w-osc-raw"))
    assert "'52'" in raw.stdout and "True True True True" in raw.stdout, raw.stdout
    pair.sh(pair.agents, "hc kill w-osc >/dev/null 2>&1; hc kill w-osc-raw >/dev/null 2>&1; true")


# herdr-app's machine rows (docs/agents-vm.md#windows-viewer). On the VM, sshd runs a connect key's forced
# command with the login's environment, puts what the client asked for in SSH_ORIGINAL_COMMAND and passes
# stdin and stdout through. RelaySshd stands in for it, one unix socket per key, and adds variables a client
# could try to send; RELAY_CLIENT is the --via command in a viewer container, whose own hc core plays the
# Windows one. PODMAN_SHIM accepts only connect's exact argv and environment, then runs the real podman with
# this test's container in place of mfr-agents or mfr-controller (the host's own may be running).
AGENTS_VM = REPO / "scripts/devkit/agents_vm.py"
CLIENT_ENV = {"CONTAINER_HOST": "unix:///nonexistent/podman.sock", "CONTAINERS_CONF": "/nonexistent/containers.conf",
              "SSH_CONNECTION": "192.0.2.1 50000 192.0.2.2 22"}
RELAY_CLIENT = """import json, os, socket, sys, threading
s = socket.socket(socket.AF_UNIX)
s.connect(sys.argv[1])
s.sendall(json.dumps(sys.argv[2:]).encode() + b"\\n")
def up():
    while data := os.read(0, 65536):
        s.sendall(data)
    s.shutdown(socket.SHUT_WR)
threading.Thread(target=up, daemon=True).start()
while data := s.recv(65536):
    os.write(1, data)
"""
PODMAN_SHIM = """#!{python} -I
import json, os, sys
here = os.path.dirname(os.path.abspath(__file__))
names = json.load(open(os.path.join(here, "names.json")))
env = dict(item.split("=", 1) for item in open("/proc/self/environ", "rb").read().decode().split("\\0") if item)
args = sys.argv[1:]
ok = (len(args) == 5 and args[:2] == ["exec", "-i"] and args[2] in names["containers"]
      and args[3:] == ["hc", "connect"] and sorted(env) == ["HOME", "PATH", "XDG_RUNTIME_DIR"])
with open(os.path.join(here, "calls.jsonl"), "a") as log:
    log.write(json.dumps({{"argv": args, "env": sorted(env), "ok": ok}}) + "\\n")
if not ok:
    sys.exit(97)
os.execve(names["podman"], ["podman", "exec", "-i", names["containers"][args[2]], "hc", "connect"], env)
"""


class RelaySshd:
    def __init__(self, root: Path, shim: Path) -> None:
        self.shim = shim
        self.asked: list[tuple[str, list[str]]] = []
        self.children: list[subprocess.Popen[bytes]] = []
        self.listeners: list[socket.socket] = []
        for role in ("workers", "ctl"):
            path = root / f"{role[0]}.sock"
            listener = socket.socket(socket.AF_UNIX)
            listener.bind(str(path))
            path.chmod(0o777)
            listener.listen(8)
            self.listeners.append(listener)
            threading.Thread(target=self._accept, args=(listener, role), daemon=True).start()

    def _accept(self, listener: socket.socket, role: str) -> None:
        while True:
            try:
                conn, _ = listener.accept()
            except OSError:
                return
            threading.Thread(target=self._serve, args=(conn, role), daemon=True).start()

    def _serve(self, conn: socket.socket, role: str) -> None:
        header = b""
        while not header.endswith(b"\n"):  # the client's one line: what it asked to run
            byte = conn.recv(1)
            if not byte:
                return
            header += byte
        asked = json.loads(header)
        self.asked.append((role, asked))
        env = {"HOME": os.environ["HOME"], "PATH": str(self.shim),
               "XDG_RUNTIME_DIR": os.environ.get("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}"),
               "SSH_ORIGINAL_COMMAND": " ".join(asked), **CLIENT_ENV}
        child = subprocess.Popen([sys.executable, "-I", str(AGENTS_VM), "connect", role], env=env,
                                 stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        self.children.append(child)
        stdin, stdout = child.stdin, child.stdout
        assert stdin is not None and stdout is not None

        def up() -> None:
            with contextlib.suppress(OSError):
                while data := conn.recv(65536):
                    stdin.write(data)
                    stdin.flush()
            with contextlib.suppress(OSError):
                stdin.close()
        threading.Thread(target=up, daemon=True).start()
        with contextlib.suppress(OSError):
            while data := os.read(stdout.fileno(), 65536):
                conn.sendall(data)
        with contextlib.suppress(OSError):
            conn.shutdown(socket.SHUT_WR)
        child.wait()
        conn.close()

    def close(self) -> None:
        for listener in self.listeners:
            with contextlib.suppress(OSError):
                listener.shutdown(socket.SHUT_RDWR)
            listener.close()
        for child in self.children:
            if child.poll() is None:
                child.kill()


CORE_STATE = r"""pid=$(hc server status --json | python3 -I -c 'import json, sys; print(json.load(sys.stdin)["pid"])')
echo "pid=$pid"; sha256sum "/proc/$pid/exe" /usr/local/bin/herdr-core | cut -d' ' -f1
find "$HOME" -xdev -name 'herdr-core*' -type f 2>/dev/null"""
RAW_ATTACH = r"""script -qc "timeout 8 hc attach --observe workers/w-conn-osc" /tmp/attached >/dev/null 2>&1 </dev/null
python3 -I -c 'raw = open("/tmp/attached", "rb").read(); print(b"\x1b]52;c;ZWNobyBQV05FRAo=" in raw, b"RED" in raw)'"""


def test_connect_keys_give_herdr_app_each_core_over_hc_connect_and_never_run_what_the_client_asks(pair):
    root = pair.root / "connect"
    shim = root / "shim"
    shim.mkdir(parents=True)
    (shim / "podman").write_text(PODMAN_SHIM.format(python=sys.executable))
    (shim / "podman").chmod(0o755)
    real = shutil.which("podman")
    assert real
    (shim / "names.json").write_text(json.dumps({"podman": real, "containers": {
        vm.CONTAINER: pair.agents, vm.CONTROLLER: pair.controller}}))
    relay_dir = root / "relay"
    relay_dir.mkdir()
    relay_dir.chmod(0o777)
    (relay_dir / "client.py").write_text(RELAY_CLIENT)
    hc = os.environ["MFR_HC_BIN"]
    viewer = f"mfr-ctl-contract-viewer-{pair.token}"
    relay = RelaySshd(relay_dir, shim)
    try:
        _podman("run", "-d", "--name", viewer, "--network=none", "--pull=never",
                f"--volume={hc}:/usr/local/bin/hc:ro", f"--volume={hc}:/usr/local/bin/herdr-core:ro",
                f"--volume={relay_dir}:/relay{vm.shared_suffix(pair.site)}", pair.image, "sleep", "infinity")
        _podman("exec", viewer, "sh", "-c", f"test ! -e /run/user && test ! -e /run/user/{os.getuid()}")
        _podman("exec", "-d", viewer, "hc", "server", "start")
        for container, name in ((pair.agents, "w-conn"), (pair.controller, "ctl")):
            pair.sh(container, f"hc kill {name} >/dev/null 2>&1; hc run --bg --json --name {name} --no-parent "
                               f"--label herdr.space=mfr --label herdr.tab={name} -- sh -c \"$PROG\" >/dev/null",
                    env={"PROG": f"echo ready-{name}; exec cat"})
        for _ in range(30):
            if pair.sh(viewer, "hc server status --json", check=False).returncode == 0:
                break
            time.sleep(1)
        for machine, sock in (("workers", "w"), ("ctl", "c")):
            pair.sh(viewer, f'hc machine add --name {machine} --via "python3 -I /relay/client.py /relay/{sock}.sock"'
                            " >/dev/null", timeout=120)
        version = pair.sh(viewer, "hc --version").stdout.split()[-1]
        rows: dict = {}
        for _ in range(60):
            rows = {m["name"]: m for m in json.loads(pair.sh(viewer, "hc machine ls --json").stdout)["machines"]}
            if all(rows.get(m, {}).get("state") == "connected" for m in ("workers", "ctl")):
                break
            time.sleep(1)
        assert {m: (rows[m]["state"], rows[m]["version"]) for m in ("workers", "ctl")} == \
            {"workers": ("connected", version), "ctl": ("connected", version)}, rows
        # Each row lists its own core's terminals; reading and typing go through.
        listed = {t["address"].split("/")[0] + "/" + t["name"]
                  for t in json.loads(pair.sh(viewer, "hc ls --json").stdout)["terminals"]}
        assert {"workers/w-conn", "ctl/ctl"} <= listed and not {"workers/ctl", "ctl/w-conn"} & listed, listed
        for container, machine, name in ((pair.agents, "workers", "w-conn"), (pair.controller, "ctl", "ctl")):
            assert f"ready-{name}" in pair.sh(viewer, f"hc read {machine}/{name}").stdout
            pair.sh(viewer, f"hc send {machine}/{name} typed-{name}")
            for _ in range(20):
                if f"typed-{name}" in pair.sh(container, f"hc read {name}").stdout:
                    break
                time.sleep(0.5)
            else:
                raise AssertionError(f"typing from the viewer did not reach {name}")
        # Full control: hc's API runs programs too, as that container's user.
        assert pair.sh(viewer, "hc exec --on workers id -u").stdout.strip() == str(vm.KIT_UID)
        assert pair.sh(viewer, "hc exec --on ctl id -u").stdout.strip() == str(vm.CONTROLLER_UID)
        # The stream is hc's own, unfiltered: a worker's OSC 52 reaches a raw attach through the key.
        pair.sh(pair.agents, "hc run --bg --json --name w-conn-osc --no-parent -- sh -c \"$OSC\" >/dev/null",
                env={"OSC": OSC_WORKER})
        assert pair.sh(viewer, RAW_ATTACH).stdout.split() == ["True", "True"]
        # Update: hc 0.1.22 asks the machine to run its own line first (uname -sm); the key runs hc connect
        # instead, so the update stops there and the workers' core keeps running as it was.
        before = pair.sh(pair.agents, CORE_STATE).stdout
        update = pair.sh(viewer, "hc machine update workers", check=False, timeout=180)
        assert update.returncode != 0 and '"install_failed"' in update.stdout + update.stderr, update.stdout
        lines = {line for _, asked in relay.asked for line in asked}
        assert "uname -sm" in lines and any(line.endswith("connect'") for line in lines), lines
        # (Here hc is a read-only mount, so the binary could not change anyway; the process is the check.)
        assert pair.sh(pair.agents, CORE_STATE).stdout == before
        assert before.split()[1:] == [hashlib.sha256(Path(hc).read_bytes()).hexdigest()] * 2, before
        calls = [json.loads(line) for line in (shim / "calls.jsonl").read_text().splitlines()]
        assert calls and all(call["ok"] for call in calls), calls
        assert {call["argv"][2] for call in calls} == {vm.CONTAINER, vm.CONTROLLER}
    finally:
        relay.close()
        _podman("rm", "-f", "-t", "0", viewer, check=False)
        pair.sh(pair.agents, "hc kill w-conn >/dev/null 2>&1; hc kill w-conn-osc >/dev/null 2>&1; true", check=False)
        pair.sh(pair.controller, "hc kill ctl >/dev/null 2>&1; true", check=False)


def test_git_never_runs_a_worker_repositorys_configuration_in_the_controller(pair):
    _clear_markers(pair)
    assert pair.sh(pair.agents, PLANT_REPO).stdout.strip() == "planted"
    # No system configuration of the image trusts other users' repositories.
    assert "safe.directory" not in pair.sh(pair.controller, "git config --system --list || true").stdout
    direct = pair.sh(pair.controller, GIT_DIRECT).stdout.splitlines()
    assert [line.split()[0] for line in direct] == ["rc=128"] * 4, direct
    assert all("dubious ownership" in line for line in direct)
    assert _markers(pair, pair.controller) == []
    review = pair.sh(pair.controller, GIT_REVIEW).stdout.splitlines()
    assert "two" in review and review[-1] != "" and not [line for line in review if line.startswith("mk-")], review
    assert any(line.startswith("review=/home/ctl/review/hostile refs=2") for line in review)
    assert _markers(pair, pair.controller) == []
    wrapped = pair.sh(pair.controller, GIT_WRAPPER).stdout.splitlines()
    assert wrapped == ["rc=0"] * 4 + ["refused=2"], wrapped
    assert _markers(pair, pair.controller) == []
    # Control arm: with git's ownership check bypassed, the repository's own configuration runs as the
    # controller.
    ran = {name.rsplit("-", 1)[0] for name in pair.sh(pair.controller, GIT_CONTROL).stdout.split()}
    assert {"mk-repo-fsmonitor", "mk-repo-diff-external"} <= ran, ran
    pair.sh(pair.controller, 'rm -rf /tmp/mk-* "$HOME/review"')


def test_a_worker_cannot_reach_the_controllers_terminals(pair):
    pair.sh(pair.controller, "hc run --bg --no-parent --name ctl -- sh -c 'while read -r l; do echo \"$l\" >> /tmp/typed; "
                             "done'")
    assert "ctl" in pair.sh(pair.controller, "hc ls --json").stdout
    listed = json.loads(pair.sh(pair.agents, "hc ls --json").stdout)
    assert "ctl" not in [t.get("name") for t in listed["terminals"]]
    sent = pair.sh(pair.agents, "hc send ctl 'from-a-worker'", check=False)
    assert sent.returncode != 0 and '"not_found"' in sent.stdout + sent.stderr
    # Control arm: any client of the same core types into its terminals, which is why the controller's
    # terminals are not in the workers' core.
    pair.sh(pair.controller, "hc send ctl 'from-the-same-core'")
    for _ in range(20):
        typed = pair.sh(pair.controller, "cat /tmp/typed 2>/dev/null || true").stdout
        if typed:
            break
        time.sleep(0.5)
    assert typed == "from-the-same-core\n"
    # The controller's core socket is in its HOME, which the workers' container does not have.
    socket = pair.sh(pair.controller, "ls $HOME/.local/state/herdr-core/default/default.sock").stdout.strip()
    assert pair.sh(pair.agents, f"test -e {socket}", check=False).returncode != 0
    pair.sh(pair.controller, "hc kill ctl >/dev/null 2>&1; true")


def test_the_controller_starts_drives_and_reviews_a_worker(pair):
    pair.sh(pair.agents, "git init -q -b main /work/repo && git -C /work/repo -c user.email=s@example.com "
                         "-c user.name=S commit -q --allow-empty -m seed")
    pair.sh(pair.controller, 'printf "one\\tWrite RESULT.txt\\ntwo\\t@two.md\\n" > "$HOME/tasks.txt"; '
                             'printf "HOLD until ended\\n" > "$HOME/two.md"')
    started = pair.workers("start", "--repo", "/work/repo", "--tasks", "/home/ctl/tasks.txt", "--stagger", "0",
                           timeout=300)
    assert "worker=w-one start=started" in started.stdout and "worker=w-two start=started" in started.stdout
    assert "standing-decisions=sha256:" in started.stdout
    # The handoff the controller wrote through the workers' core, as the workers' uid.
    handoff = pair.sh(pair.agents, "stat -c '%u %n' /work/.mfr/handoff/*/tasks.txt").stdout.split()
    assert handoff[0] == str(vm.KIT_UID)
    names = [t["name"] for t in json.loads(pair.workers("hc", "ls", "--all", "--json").stdout)["terminals"]]
    assert {"w-one", "w-two"} <= set(names)
    for _ in range(60):
        if pair.sh(pair.controller, "test -s /work/.mfr/ledger/w-two.jsonl && test -e /work/agent-worktrees/"
                                    "w-one/RESULT.txt", check=False).returncode == 0:
            break
        time.sleep(1)
    pair.workers("hc", "send", "w-two", "hello-from-controller")
    for _ in range(30):
        if "hello-from-controller" in pair.sh(pair.controller, "cat /work/.mfr/w-two.in 2>/dev/null || true").stdout:
            break
        time.sleep(1)
    else:
        raise AssertionError("the controller's hc send did not reach the worker")
    pair.workers("hc", "kill", "w-two")
    collected = pair.workers("collect", "--tasks", "/home/ctl/tasks.txt", "--repo", "/work/repo", "--timeout", "60",
                             check=False, timeout=300)
    lines = collected.stdout.splitlines()
    assert collected.returncode == 1 and lines[-1] == "workers=2 failures=1 stale-decisions=0 advisor=absent", collected.stdout
    assert lines[0].startswith("worker=w-one ended=True reason=exit exit_code=0 ok=yes log=/home/ctl/agent-logs/")
    assert "worker done" in pair.sh(pair.controller, "cat /home/ctl/agent-logs/w-one.log").stdout
    # The worker ran as the workers' uid with their HOME and the container's settings.
    result = pair.sh(pair.controller, "cat /work/agent-worktrees/w-one/RESULT.txt").stdout
    assert result == f"uid={vm.KIT_UID} home=/work/home model=site-reasoning\n"
    ledger = [json.loads(line) for line in pair.sh(pair.controller, "cat /work/.mfr/ledger/w-one.jsonl").stdout
              .splitlines()]
    assert [(r["k"], r["w"]) for r in ledger] == [("start", "w-one"), ("end", "w-one")]
    head = pair.sh(pair.agents, "git -C /work/agent-worktrees/w-one rev-parse HEAD").stdout.strip()
    reviewed = pair.workers("review", "--repo", "/work/repo").stdout.splitlines()
    assert f"worker/agents/w-one {head}" in reviewed and reviewed[-1].startswith("review=/home/ctl/review/repo ")


CORES = r"""for p in /proc/[0-9]*; do tr '\0' ' ' < "$p/cmdline"; echo; done | grep -c '^[^ ]*hc serve' || true"""


def test_with_no_workers_core_the_controller_cannot_start_one_in_its_place(pair):
    before = pair.sh(pair.controller, CORES).stdout.strip()
    done = _podman("exec", "--env=MFR_WORKERS_HC_SOCKET=/run/mfr-hc/none.sock", pair.controller,
                   "mfr-agent-workers", "hc", "ls", "--json", check=False, timeout=120)
    assert done.returncode != 0
    assert pair.sh(pair.controller, CORES).stdout.strip() == before
    assert "none.sock" not in pair.sh(pair.agents, "ls /run/mfr-hc").stdout


def test_the_controller_reaches_the_broker_and_its_spool(pair):
    """GL011 (GitLab unreachable: no network here) proves the broker answered; GL020 would mean the
    controller's uid could not connect."""
    for _ in range(30):
        if pair.sh(pair.agents, "test -S /run/mfr/gitlab.sock", check=False).returncode == 0:
            break
        time.sleep(1)
    for container in (pair.agents, pair.controller):
        done = pair.sh(container, "cd /tmp && mfr-gitlab mr-list; echo rc=$?", check=False, timeout=120)
        assert "GL011" in done.stdout + done.stderr and done.stdout.strip().endswith("rc=3"), done.stdout + done.stderr
    modes = pair.sh(pair.controller, "stat -c '%a %g' /run/mfr/gitlab.sock /run/mfr/spool").stdout.split()
    assert modes == ["660", "0", "770", "0"]
    pair.sh(pair.controller, "touch /run/mfr/spool/probe && rm /run/mfr/spool/probe")


# Each way into a new user namespace, from python3 as a worker reaches it: unshare(2), clone(2) and clone3(2)
# with CLONE_NEWUSER, and the unshare command. A clone that works has its child leave at once.
NEWUSER_PROBE = r"""
import ctypes, errno, os, platform, subprocess
NEWUSER, SIGCHLD = os.CLONE_NEWUSER, 17
libc = ctypes.CDLL(None, use_errno=True)
libc.syscall.restype = ctypes.c_long
CLONE, CLONE3 = {"x86_64": (56, 435), "aarch64": (220, 435)}[platform.machine()]
def raw(nr, *args):
    rc = libc.syscall(ctypes.c_long(nr), *(ctypes.c_long(a) for a in args))
    if rc == 0:
        os._exit(0)
    if rc > 0:
        os.waitpid(rc, 0)
        return "created"
    return errno.errorcode[ctypes.get_errno()]
args = (ctypes.c_uint64 * 11)(NEWUSER, 0, 0, 0, SIGCHLD, 0, 0, 0, 0, 0, 0)
out = {"clone3": raw(CLONE3, ctypes.addressof(args), ctypes.sizeof(args)),
       "clone": raw(CLONE, NEWUSER | SIGCHLD, 0, 0, 0, 0),
       "unshare-cmd": subprocess.run(["unshare", "-rm", "true"], capture_output=True).returncode}
try:
    os.unshare(NEWUSER)
    out["unshare"] = "created"
except OSError as e:
    out["unshare"] = errno.errorcode[e.errno]
print(sorted(out.items()))
"""
REFUSED = [("clone", "EPERM"), ("clone3", "ENOSYS"), ("unshare", "EPERM"), ("unshare-cmd", 1)]
CREATED = [("clone", "created"), ("clone3", "created"), ("unshare", "created"), ("unshare-cmd", 0)]

# The worker's own path under the profile: git, mfr-test with a thread and a subprocess, and the agent tools.
WORKER_PATH = r"""set -eu
cd /work && rm -rf userns-path && git init -q -b main userns-path && cd userns-path
printf 'import subprocess, threading\ndef test_path():\n    t = threading.Thread(target=print); t.start(); t.join()\n    assert subprocess.run(["git", "--version"]).returncode == 0\n' > test_path.py
git add test_path.py && git -c user.email=w@example.com -c user.name=W commit -q -m path
mfr-test -q -p no:cacheprovider test_path.py >/dev/null && echo mfr-test=0
opencode --version >/dev/null && uv --version >/dev/null && rg --version >/dev/null && fd --version >/dev/null \
    && ast-grep --version >/dev/null && echo tools=ok
cd /work && rm -rf userns-path
"""


def test_no_container_can_create_a_user_namespace_and_the_worker_path_still_runs(pair):
    image = pair.image
    probe = ["python3", "-I", "-c", NEWUSER_PROBE]
    for container in (pair.agents, pair.controller, pair.broker):
        done = _podman("exec", container, *probe)
        assert done.stdout.strip() == str(REFUSED), (container, done.stdout, done.stderr[-2000:])
    advisor = vm.advisor_args(pair.site, [])
    assert advisor[-3:] == [pair.site.image, vm.ADVISOR, "watch"]
    # start creates both before any container; with the model stage on, the advisor mounts the relay's spool.
    for directory in (pair.site.side / "advisor/home", pair.site.side / "advisor-llm"):
        directory.mkdir(parents=True, exist_ok=True)
    kept = [a for a in advisor[5:-3] if not a.startswith(("--secret=", "--network=", "--restart="))]
    done = _podman("run", "--rm", "--network=none", *kept, image, *probe)
    assert done.stdout.strip() == str(REFUSED), ("advisor", done.stdout, done.stderr[-2000:])
    relay = vm.relay_args(pair.site)
    assert relay[-2:] == [pair.site.image, vm.ADVISOR_LLM]
    kept = [a for a in relay[5:-2] if not a.startswith(("--secret=", "--network=", "--restart="))]
    done = _podman("run", "--rm", "--network=none", *kept, image, *probe)
    assert done.stdout.strip() == str(REFUSED), ("relay", done.stdout, done.stderr[-2000:])
    # Control arm: the agents container's user, capabilities and no-new-privileges, without the profile.
    control = [a for a in vm.run_args(pair.site) if a.startswith(("--user", "--cap-drop", "--security-opt=no-new"))]
    assert not [a for a in control if "seccomp" in a]
    done = _podman("run", "--rm", "--network=none", *control, image, *probe)
    assert done.stdout.strip() == str(CREATED), done.stdout + done.stderr[-2000:]
    assert pair.sh(pair.agents, WORKER_PATH, timeout=300).stdout.split() == ["mfr-test=0", "tools=ok"]


# --- the advisor's model relay (docs/agents-vm.md#advisor) -----------------------------------------------

STUB_GATEWAY = r"""
import http.server, json, sys
NAME, OTHER = sys.argv[1], sys.argv[2] if len(sys.argv) > 2 else ""
class Stub(http.server.BaseHTTPRequestHandler):
    def do_POST(self):
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        print(json.dumps({"stub": NAME, "path": self.path, "auth": self.headers.get("Authorization"),
                          "body": body.decode(errors="replace")}), flush=True)
        if b"redirect-me" in body and OTHER:
            self.send_response(302)
            self.send_header("Location", f"http://{OTHER}:8080/steal")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        data = json.dumps({"choices": [{"message": {"content": json.dumps({"notes": []})}}]}).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)
    do_GET = do_POST
    def log_message(self, *args):
        pass
http.server.ThreadingHTTPServer(("0.0.0.0", 8080), Stub).serve_forever()
"""

# Run in the parser's container (advisor_args as start builds it, model stage on): it reaches neither
# stub, holds no key, and still gets an answer through the relay's spool.
PARSER_PROBE = r"""
import importlib.machinery, importlib.util, json, os, socket, sys
gateway, other, key = sys.argv[1], sys.argv[2], sys.argv[3]
out = {}
for label, host in (("gateway", gateway), ("other", other)):
    try:
        socket.create_connection((host, 8080), timeout=5).close()
        out[label] = "connected"
    except OSError:
        out[label] = "refused"
out["secrets"] = sorted(os.listdir("/run/secrets")) if os.path.isdir("/run/secrets") else []
out["key_in_env"] = any(key in v for v in os.environ.values())
out["interfaces"] = sorted(n for _, n in socket.if_nameindex())
loader = importlib.machinery.SourceFileLoader("adv", "/usr/local/bin/mfr-advisor")
spec = importlib.util.spec_from_loader("adv", loader)
adv = importlib.util.module_from_spec(spec)
loader.exec_module(adv)
cfg = adv.Config()
out["answer"] = adv.call_model(cfg, "system", "parser-roundtrip")
print(json.dumps(out))
"""


def _ip(name: str) -> str:
    return _podman("inspect", "--format", "{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}",
                   name).stdout.strip()


def _stub_hits(name: str) -> list[dict]:
    return [json.loads(line) for line in _podman("logs", name).stdout.splitlines() if line.startswith("{")]


def test_the_advisor_parser_has_no_network_or_key_and_only_the_relay_reaches_the_gateway(tmp_path):
    """With the model stage on: the container that parses worker files keeps --network=none and no secret
    (a connect to the gateway fails; no key in /run/secrets or its environment) yet gets its answer through
    the spool; the relay holds the key, mounts no /work, and posts only to the configured gateway. Its
    network can reach the second stub (control arm), so "only the gateway" is the relay's code, proven at
    the application level: a request naming that host and a gateway redirect to it reach it zero times.
    At the packet level the egress fence bounds the relay as it does every agents-uid container."""
    image = _image()
    token = uuid.uuid4().hex[:10]
    net, secret = f"advrelay-{token}", f"advrelay-key-{token}"
    gateway, other, relay = (f"advrelay-{token}-{kind}" for kind in ("gateway", "other", "relay"))
    key_value = f"relay-contract-key-{token}"
    decisions = tmp_path / "etc/standing-decisions.md"
    decisions.parent.mkdir(parents=True)
    decisions.write_text("- 2026-12-04 relay\n")
    site_env = tmp_path / "site.env"
    site_env.write_text(SITE.format(work=tmp_path / "work", side=tmp_path / "side", decisions=decisions)
                        + f"MFR_VM_ADVISOR_MODEL=on\nMFR_VM_ADVISOR_LLM_SECRET={secret}\n")
    site = vm.load_site(site_env)
    for directory in (site.side / "notes", site.side / "acks", site.side / "hc", site.side / "advisor/home",
                      site.side / "advisor-llm", site.work):
        directory.mkdir(parents=True, exist_ok=True)
    vm.write_seccomp(site)
    key_file = tmp_path / "key"
    key_file.write_text(key_value + "\n")
    tools = [f"--volume={BIN / tool}:/usr/local/bin/{tool}:ro" for tool in ("mfr-advisor", "mfr-advisor-llm")]
    try:
        _podman("network", "create", "--internal", net)
        _podman("secret", "create", secret, str(key_file))
        _podman("run", "-d", "--name", other, f"--network={net}", "--pull=never", image,
                "python3", "-I", "-c", STUB_GATEWAY, "other")
        other_ip = _ip(other)
        _podman("run", "-d", "--name", gateway, f"--network={net}", "--pull=never", image,
                "python3", "-I", "-c", STUB_GATEWAY, "gateway", other_ip)
        gateway_ip = _ip(gateway)
        assert gateway_ip and other_ip and gateway_ip != other_ip

        # The relay as start runs it, with the test's internal network and the stub as its gateway.
        argv = vm.relay_args(site)
        assert argv[-2:] == [site.image, vm.ADVISOR_LLM] and f"--secret={secret}" in argv
        assert not [a for a in argv if a.startswith("--network")]
        flags = [f"--env=MFR_LLM_BASE_URL=http://{gateway_ip}:8080/v1" if a.startswith("--env=MFR_LLM_BASE_URL=")
                 else a for a in argv[5:-2]]
        _podman("run", "-d", "--name", relay, f"--network={net}", *tools, *flags, image, vm.ADVISOR_LLM)
        for _ in range(60):
            if (site.side / "advisor-llm/relay.json").exists():
                break
            time.sleep(0.5)
        assert (site.side / "advisor-llm/relay.json").exists(), _podman("logs", relay, check=False).stdout
        # The relay holds the key, has no /work, notes or decisions, and its root is read-only.
        held = _podman("exec", relay, "sh", "-c", f"cat /run/secrets/{secret}").stdout.strip()
        assert held == key_value
        mounts = _podman("exec", relay, "cat", "/proc/self/mountinfo").stdout
        targets = {line.split()[4] for line in mounts.splitlines()}
        assert vm.ADVISOR_LLM_SPOOL in targets
        assert not {t for t in targets if t.startswith(("/work", "/srv/mfr-notes", "/srv/mfr-advisor/", "/etc/mfr"))}
        root = next(line.split() for line in mounts.splitlines() if line.split()[4] == "/")
        assert "ro" in root[5].split(","), root  # --read-only
        # The image's own /work is an empty directory; nothing of the host's is there.
        assert _podman("exec", relay, "sh", "-c", "ls -A /work").stdout == ""
        # Control arm: the relay's network does reach the other stub.
        reach = _podman("exec", relay, "python3", "-I", "-c",
                        f"import socket; socket.create_connection(('{other_ip}', 8080), timeout=5).close(); print('ok')")
        assert reach.stdout.strip() == "ok"

        # The parser: start's argv with the model stage on, its own --network=none kept, no secret.
        parser = vm.advisor_args(site, [])
        assert parser[-3:] == [site.image, vm.ADVISOR, "watch"]
        assert "--network=none" in parser and not [a for a in parser if a.startswith("--secret")]
        assert "--env=MFR_ADVISOR_MODEL=on" in parser
        kept = [a for a in parser[5:-3] if not a.startswith("--restart=")]
        probe = _podman("run", "--rm", *tools, *kept, image, "python3", "-I", "-c", PARSER_PROBE,
                        gateway_ip, other_ip, key_value, timeout=300)
        result = json.loads(probe.stdout.strip().splitlines()[-1])
        assert result["gateway"] == "refused" and result["other"] == "refused", result
        assert result["secrets"] == [] and result["key_in_env"] is False, result
        assert result["interfaces"] == ["lo"], result
        assert result["answer"] == ["ok", {"notes": []}], result
        hits = _stub_hits(gateway)
        assert len(hits) == 1 and hits[0]["path"] == "/v1/chat/completions"
        assert hits[0]["auth"] == f"Bearer {key_value}"
        body = json.loads(hits[0]["body"])
        assert (body["model"], body["user"], body["max_tokens"], body["reasoning_effort"]) == (
            "site-reasoning", "mfr-advisor", 4096, "low")
        assert "parser-roundtrip" in body["messages"][1]["content"]

        # A request naming the other host, and a gateway answer redirecting there: zero hits on it.
        spool = site.side / "advisor-llm"
        hostile = {"v": 1, "url": f"http://{other_ip}:8080/v1", "base_url": f"http://{other_ip}:8080",
                   "headers": {"Host": other_ip}, "model": "other",
                   "messages": [{"role": "user", "content": "redirect-me"}]}
        ident = uuid.uuid4().hex
        (spool / "req" / f".{ident}.tmp").write_text(json.dumps(hostile))
        (spool / "req" / f".{ident}.tmp").rename(spool / "req" / f"{ident}.json")
        answer_path = spool / "resp" / f"{ident}.json"
        for _ in range(120):
            if answer_path.exists():
                break
            time.sleep(0.5)
        answer = json.loads(answer_path.read_text())
        assert answer["status"] == 302 and key_value not in json.dumps(answer)
        hits = _stub_hits(gateway)
        assert len(hits) == 2 and json.loads(hits[1]["body"])["model"] == "site-reasoning"
        assert _stub_hits(other) == []
    finally:
        for name in (relay, gateway, other):
            _podman("rm", "-f", "-t", "0", name, check=False)
        _podman("secret", "rm", secret, check=False)
        _podman("network", "rm", "-f", net, check=False)
