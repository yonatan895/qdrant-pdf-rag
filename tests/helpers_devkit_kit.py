"""Shared fixtures, constants, and helpers for the dev kit test modules and contract suites."""

import contextlib
import hashlib
import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path

import pytest

from tests.helpers_airgap import REPO


def _git(tree: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=tree, check=True, capture_output=True, text=True).stdout.strip()


def session(ctx, *, kubeconfig: bool = True) -> Path:
    root = ctx["tmp"] / "session"
    private = root / "private"
    private.mkdir(parents=True, exist_ok=True)
    (private / "auth.json").write_text('{"auths":{"quay.example":{"auth":"eDp5"}}}\n')
    if kubeconfig:
        (private / "kubeconfig").write_text("{}\n")
    return root


# --- agent tools in the kit image --------------------------------------------------
# herdr-core and OpenCode are downloaded by the connected-side image build and verified
# by images/devkit/agents/install_agent_tools.py; the hardened OpenCode config and the
# mfr-opencode wrapper carry the five numbered required settings
# (docs/agents-vm.md#required-settings). The expected digests below are typed
# independently of the pin files.

AGENTS = REPO / "images/devkit/agents"
INSTALLER = AGENTS / "install_agent_tools.py"


def _agent_permission(name: str) -> dict:
    return json.loads((AGENTS / "opencode.json").read_text())["agent"][name]["permission"]


# The follower plugin (docs/agents-vm.md#follower-plugin), driven by follower-harness.mjs with hook
# payloads and events recorded from the pinned OpenCode. tests/opencode_follower_contracts.py runs
# the same file inside the pinned binary against a stub model.
FOLLOWER = AGENTS / "plugins/mfr-follower.js"
FIXTURES = REPO / "tests/fixtures/opencode"
PAYLOADS = json.loads((FIXTURES / "follower-payloads.json").read_text())


@pytest.fixture
def js_runtime() -> tuple[list[str], dict[str, str]]:
    """node. The same follower tests run on the pinned OpenCode binary's own runtime (BUN_BE_BUN=1), which
    is what loads the plugin, in the host-run tests/opencode_follower_contracts.py."""
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is not installed")
    return [node], {}


@pytest.fixture
def follower(tmp_path, js_runtime):
    """Run the plugin over scenario steps; returns (harness output, ledger records, ledger path)."""
    work = tmp_path / "work"
    repo = work / "repo"
    repo.mkdir(parents=True)
    for args in (("init", "-q", "-b", "agents/w-one"), ("config", "user.email", "t@example.com"),
                 ("config", "user.name", "T")):
        _git(repo, *args)
    (repo / "a.txt").write_text("hello\n")
    _git(repo, "add", "a.txt")
    _git(repo, "commit", "-q", "-m", "seed")
    briefs = work / "briefs"
    briefs.mkdir()
    (briefs / "w-one.md").write_text("TASK BRIEF\n\nWrite RESULT.txt\n")
    (briefs / "w-one.json").write_text(json.dumps({"instructions": [str(briefs / "w-one.md")]}))
    decisions = tmp_path / "standing-decisions.md"
    decisions.write_text("- 2026-12-01 first\n")
    plugin = tmp_path / "mfr-follower.mjs"  # .mjs: node then reads it as a module whatever its version
    shutil.copyfile(FOLLOWER, plugin)
    base_env = {"MFR_WORKER": "w-one", "OPENCODE_CONFIG": str(briefs / "w-one.json"),
                "MFR_DECISIONS_FILE": str(decisions)}

    def run(steps, *, env=None, fs="real", ledger_name="w-one"):
        scenario = tmp_path / "scenario.json"
        scenario.write_text(json.dumps({"env": {**base_env, **(env or {})}, "work": str(work), "cwd": str(repo),
                                        "fs": fs, "steps": steps}))
        out = tmp_path / "out.json"
        out.unlink(missing_ok=True)
        argv, extra = js_runtime
        done = subprocess.run([*argv, str(FIXTURES / "follower-harness.mjs"), str(plugin), str(scenario), str(out)],
                              capture_output=True, text=True, env={**os.environ, **extra}, check=False,
                              stdin=subprocess.DEVNULL, timeout=60)
        assert done.returncode == 0, done.stdout + done.stderr
        ledger = work / ".mfr/ledger" / f"{ledger_name}.jsonl"
        # Lines only: the cap test pads the file with NUL bytes to just under the cap.
        records = ([json.loads(line) for line in ledger.read_text().splitlines() if line.startswith("{")]
                   if ledger.exists() else [])
        return json.loads(out.read_text()), records, ledger

    return {"run": run, "repo": repo, "work": work, "decisions": decisions, "briefs": briefs, "tmp": tmp_path}


def _context(**extra) -> dict:
    return {"hook": "session.context", "payload": {"sessionID": "ses_follower", "agent": "build", "system": [],
                                                   "messages": [], **extra}}


REFUSAL_STEPS = PAYLOADS["refusals"]["steps"]


FAILING_RUN = 'printf "F..s\\n1 failed, 2 passed, 1 skipped in 0.04s\\n"; exit 1\n'


def _mfr_test_in_shell(tmp_path, wrapper, body=FAILING_RUN, **env):
    """mfr-test run by a shell line, as a worker's shell tool runs it; MFR_TEST_CMD stands for the name."""
    fake = tmp_path / "fake-python"
    fake.write_text("#!/bin/sh\n" + body)
    fake.chmod(0o755)
    full = {"PATH": os.environ["PATH"], "MFR_TEST_PYTHON": str(fake), "MFR_WORKER": "w-1",
            "MFR_TEST_RUNS_DIR": str(tmp_path / "runs"),
            "MFR_TEST_CMD": f"{sys.executable} {REPO / 'images/devkit/bin/mfr-test'}", **env}
    return subprocess.run(["sh", "-c", wrapper], capture_output=True, text=True, env=full, check=False,
                          stdin=subprocess.DEVNULL, timeout=60)


def _base_repo(tmp_path):
    """A worker worktree as start leaves it: a repository, a meta record naming the base, a brief config."""
    repo = tmp_path / "w-one"
    (repo / "src").mkdir(parents=True)
    (repo / "tests").mkdir()
    (repo / "src/m.py").write_text("BROKEN\n")
    (repo / "tests/test_old.py").write_text("old\n")
    for args in (("init", "-q", "-b", "main"), ("add", "."),
                 ("-c", "user.name=T", "-c", "user.email=t@example.com", "commit", "-q", "-m", "base")):
        _git(repo, *args)
    base = _git(repo, "rev-parse", "HEAD").strip()
    briefs = tmp_path / ".briefs"
    briefs.mkdir()
    (briefs / "w-one.json").write_text("{}\n")
    (briefs / "w-one.meta.json").write_text(json.dumps({"base": base}) + "\n")
    # The worker's fix and its new test; the test is untracked, the fix uncommitted.
    (repo / "src/m.py").write_text("FIXED\n")
    (repo / "tests/test_new.py").write_text("new\n")
    (repo / "README").write_text("not a test file\n")
    return repo, base, briefs


# Stands in for pytest: fails unless the source is fixed, and says where it ran and which tests it saw.
BASE_BODY = ('echo "$PWD|$(cat tests/test_new.py 2>/dev/null)|$(test -f README && echo readme)" >> "$RUNS"\n'
             'grep -q FIXED src/m.py\n')


def _mfr_test_base(tmp_path, repo, briefs, *args, **env):
    fake = tmp_path / "fake-python"
    fake.write_text("#!/bin/sh\n" + BASE_BODY)
    fake.chmod(0o755)
    full = {"PATH": os.environ["PATH"], "MFR_TEST_PYTHON": str(fake), "RUNS": str(tmp_path / "runs"),
            "OPENCODE_CONFIG": str(briefs / "w-one.json"), "MFR_WORKER": "w-one",
            "MFR_LEDGER_DIR": str(tmp_path / "ledger"), "TMPDIR": str(tmp_path / "tmp"), **env}
    (tmp_path / "ledger").mkdir(exist_ok=True)
    (tmp_path / "tmp").mkdir(exist_ok=True)
    return subprocess.run([sys.executable, str(REPO / "images/devkit/bin/mfr-test"), "--base", *args],
                          capture_output=True, text=True, env=full, cwd=repo, check=False,
                          stdin=subprocess.DEVNULL, timeout=60)


@pytest.fixture
def workers_repo(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    for args in (("init", "-q", "-b", "main"), ("config", "user.email", "t@example.com"),
                 ("config", "user.name", "T"), ("commit", "-q", "--allow-empty", "-m", "seed")):
        _git(repo, *args)
    log = tmp_path / "hc.log"
    hc = tmp_path / "hc"
    hc.write_text(
        "#!/bin/sh\n"
        'printf "%s\\n" "$*" >> "$HC_LOG"\n'
        'case "$1" in\n'
        '  wait) if [ "$2" = w-bad ]; then code=3; else code=0; fi\n'
        '        printf \'{"ended":true,"reason":"exit","exit_code":%s}\\n\' "$code";;\n'
        '  read) echo "DONE $2";;\n'
        "esac\n")
    hc.chmod(0o755)
    worker = tmp_path / "mfr-opencode"  # the warm-up turn runs the real wrapper's name
    worker.write_text('#!/bin/sh\nprintf "%s\\n" "mfr-opencode $*" >> "$HC_LOG"\n'
                      'mkdir -p "$HOME/.local/share/opencode" && : > "$HOME/.local/share/opencode/opencode.db"\n'
                      'exit "${WARM_RC:-0}"\n')
    worker.chmod(0o755)
    tasks = tmp_path / "tasks.txt"
    tasks.write_text("# id<TAB>task\none\tWrite RESULT.txt\nbad\tFail on purpose\n")
    home = tmp_path / "home"  # a fresh HOME: no OpenCode state database yet
    home.mkdir()
    # An empty notes directory: in a worker's container the default one is the live advisor's.
    notes = tmp_path / "no-notes"
    notes.mkdir()
    env = {"PATH": f"{tmp_path}:{os.environ['PATH']}", "MFR_HC_BIN": str(hc), "HC_LOG": str(log), "HOME": str(home),
           "MFR_NOTES_DIR": str(notes), "MFR_NOTES_ACKS": str(tmp_path / "no-acks.jsonl")}
    return {"repo": repo, "tasks": tasks, "log": log, "env": env, "tmp": tmp_path}


# start refuses below a free-space floor, so the tests fix the filesystems they see: this harness runs the
# script with os.statvfs answering TEST_DISK_GIB ("<free GiB>,<size GiB>[,<free inodes>]", default 1000 GiB
# free of 2000 and no inode count) for every path; the script itself has no switch for it.
DISK_HARNESS = (
    "import os, runpy, sys\n"
    "def answer(spec):\n"
    "    v = spec.split(',')\n"
    "    free, size, inodes = int(v[0]) << 30, int(v[1]) << 30, int(v[2]) if len(v) > 2 else 0\n"
    "    return os.statvfs_result((4096, 4096, size // 4096, free // 4096, free // 4096,"
    " 10 ** 7 if inodes else 0, inodes, inodes, 0, 255))\n"
    "main = answer(os.environ.pop('TEST_DISK_GIB', '1000,2000'))\n"
    "root = answer(os.environ.pop('TEST_DISK_ROOT_GIB')) if 'TEST_DISK_ROOT_GIB' in os.environ else main\n"
    "os.statvfs = lambda path: root if str(path) == '/' else main\n"
    "sys.argv = sys.argv[1:]\n"
    "runpy.run_path(sys.argv[0], run_name='__main__')\n")


def _workers(ctx, *args):
    return subprocess.run([sys.executable, "-c", DISK_HARNESS, str(REPO / "images/devkit/bin/mfr-agent-workers"),
                           *args], capture_output=True, text=True, env=ctx["env"], cwd=ctx["tmp"], check=False,
                          stdin=subprocess.DEVNULL)


def _locked(path):
    import fcntl
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_RDWR | os.O_CREAT)
    fcntl.flock(fd, fcntl.LOCK_EX)
    return fd


def _gone(pid):
    """The process no longer runs. A killed process its parent has not reaped yet (a zombie) counts as
    gone: a run inside a worker leaves it to the worker's own supervisor, which reaps only at its end."""
    for _ in range(50):
        try:
            os.kill(pid, 0)
            if Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0] == "Z":
                return True
        except (ProcessLookupError, FileNotFoundError):
            return True
        time.sleep(0.1)
    return False


# --- prune -----------------------------------------------------------------------------------

FAKE_GITLAB = """#!/usr/bin/env python3
import json, os, subprocess, sys
with open(os.environ["GL_LOG"], "a") as log:
    log.write(" ".join(sys.argv[1:]) + "\\n")
if sys.argv[1] == "fetch":
    ref = sys.argv[3]
    done = subprocess.run(["git", "--git-dir", os.environ["GL_BARE"], "rev-parse", "--verify", "--quiet",
                           "refs/heads/" + ref], capture_output=True, text=True)
    if done.returncode != 0:
        print("mfr-gitlab: GL011 the GitLab request failed", file=sys.stderr)
        sys.exit(3)
    sha = done.stdout.strip()
    subprocess.run(["git", "update-ref", "refs/remotes/origin/" + ref, sha])  # as the real client's fetch does
    print(json.dumps({"ref": ref, "sha": sha}))
elif sys.argv[1] == "mr-list":
    path = os.environ["GL_MRS"]
    print(open(path).read() if os.path.exists(path) else '{"merge_requests": []}')
"""

# The kit wrapper's name: the warm-up turn as before, and the session deletion prune asks of it.
FAKE_MFR_OPENCODE = """#!/usr/bin/env python3
import os, sqlite3, sys
with open(os.environ["HC_LOG"], "a") as log:
    log.write("mfr-opencode " + " ".join(sys.argv[1:]) + "\\n")
db = os.path.join(os.environ["HOME"], ".local/share/opencode/opencode.db")
if sys.argv[1:3] == ["session", "delete"]:
    if os.environ.get("OC_FAIL"):
        sys.exit(1)
    conn = sqlite3.connect(db)
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("DELETE FROM session_v2 WHERE id = ?", (sys.argv[3],))
    conn.commit()
    conn.close()
    sys.exit(0)
os.makedirs(os.path.dirname(db), exist_ok=True)
open(db, "a").close()
"""

PRUNED_IDS = ("done", "ahead", "dirty", "young", "idle")


def _commit(tree, name):
    (tree / f"{name}.txt").write_text(name + "\n")
    _git(tree, "add", f"{name}.txt")
    _git(tree, "-c", "user.name=W", "-c", "user.email=w@example.invalid", "commit", "-q", "-m", name)


@pytest.fixture
def pruning(workers_repo):
    """Five started workers, ten days old unless young: done (its branch on GitLab at its HEAD), ahead (a
    commit GitLab lacks), dirty (on GitLab, plus an untracked file), young (on GitLab, started now) and
    idle (never committed). Each has a ledger naming its session, a handed-over brief, an OpenCode
    session with messages and a snapshot store; w-done also has a session its ledger does not name."""
    import datetime
    import sqlite3
    ctx = workers_repo
    tmp = ctx["tmp"]
    state = tmp / "state"
    (tmp / "mfr-opencode").write_text(FAKE_MFR_OPENCODE)
    (tmp / "mfr-notes").write_text("#!/bin/sh\necho 0\n")  # the advisor is up and has no open notes
    (tmp / "mfr-notes").chmod(0o755)
    ctx["tasks"].write_text("".join(f"{ident}\tTask {ident}\n" for ident in PRUNED_IDS))
    assert _workers(ctx, "start", "--repo", str(ctx["repo"]), "--tasks", str(ctx["tasks"])).returncode == 0
    worktrees = tmp / "agent-worktrees"
    bare = tmp / "gitlab.git"
    _git(tmp, "init", "-q", "--bare", str(bare))
    gl = tmp / "mfr-gitlab"
    gl.write_text(FAKE_GITLAB)
    gl.chmod(0o755)
    hc = Path(ctx["env"]["MFR_HC_BIN"])
    hc.write_text(hc.read_text().replace('case "$1" in\n', 'case "$1" in\n'
                                          '  ls) [ -n "$HC_LS_FAIL" ] && exit 1; cat "$HC_LIVE" 2>/dev/null || echo "[]";;\n', 1))
    data = Path(ctx["env"]["HOME"]) / ".local/share/opencode"
    db = data / "opencode.db"
    db.unlink()
    with contextlib.closing(sqlite3.connect(db)) as conn, conn:
        conn.execute("CREATE TABLE session_v2 (id TEXT PRIMARY KEY, directory TEXT NOT NULL, parent_id TEXT)")
        conn.execute("CREATE TABLE session_message (id TEXT PRIMARY KEY, session_id TEXT NOT NULL, data TEXT,"
                     " FOREIGN KEY (session_id) REFERENCES session_v2(id) ON DELETE CASCADE)")
    handoff = state / "handoff/w-20261124T000000Z-0123abcd"
    handoff.mkdir(parents=True)
    (handoff / "tasks.txt").write_text("".join(f"{i}\t@{i}.md\n" for i in PRUNED_IDS))
    (state / "ledger").mkdir()
    notes = tmp / "notes"
    notes.mkdir()
    old = (datetime.datetime.now(datetime.UTC) - datetime.timedelta(days=10)).strftime("%Y-%m-%dT%H:%M:%SZ")
    for n, ident in enumerate(PRUNED_IDS):
        name = f"w-{ident}"
        tree = worktrees / name
        if ident != "idle":
            _commit(tree, ident)
            _git(tree, "push", "-q", str(bare), f"agents/{name}")
        if ident != "young":
            meta = worktrees / ".briefs" / f"{name}.meta.json"
            meta.write_text(json.dumps({**json.loads(meta.read_text()), "started": old}, sort_keys=True) + "\n")
        session = f"ses_{ident}{n}"
        (state / "ledger" / f"{name}.jsonl").write_text(f'{{"k":"start","w":"{name}","s":"{session}"}}\n')
        (handoff / f"{ident}.md").write_text(f"brief {ident}\n")
        with contextlib.closing(sqlite3.connect(db)) as conn, conn:
            conn.execute("INSERT INTO session_v2 VALUES (?, ?, NULL)", (session, str(tree)))
            conn.executemany("INSERT INTO session_message VALUES (?, ?, ?)",
                             [(f"m{n}-{i}", session, "x" * 4000) for i in range(64)])
        store = data / "snapshot/project" / hashlib.sha1(str(tree).encode()).hexdigest()
        store.mkdir(parents=True)
        (store / "HEAD").write_text("ref: refs/heads/main\n")
    with contextlib.closing(sqlite3.connect(db)) as conn, conn:  # the database ties it to w-done; the ledger does not
        conn.execute("INSERT INTO session_v2 VALUES ('ses_other', ?, NULL)", (str(worktrees / "w-done"),))
    (notes / "w-done.md").write_text("note\n")
    _commit(worktrees / "w-ahead", "more")
    (worktrees / "w-dirty" / "scratch.txt").write_text("unsaved\n")
    ctx["env"].update({"MFR_STATE_DIR": str(state), "MFR_NOTES_DIR": str(notes), "MFR_GITLAB_BIN": str(gl),
                       "GL_BARE": str(bare), "GL_LOG": str(tmp / "gl.log"), "GL_MRS": str(tmp / "mrs.json"),
                       "HC_LIVE": str(tmp / "live.json"), "MFR_GL_SOCKET": str(tmp / "run/gitlab.sock")})
    ctx["log"].unlink()
    ctx.update(worktrees=worktrees, briefs=worktrees / ".briefs", state=state, db=db, data=data, bare=bare,
               notes=notes, handoff=handoff)
    return ctx


def _prune(ctx, *extra):
    return _workers(ctx, "prune", "--repo", str(ctx["repo"]), *extra)


def _session_ids(ctx):
    import sqlite3
    with contextlib.closing(sqlite3.connect(ctx["db"])) as conn:
        return sorted(row[0] for row in conn.execute("SELECT id FROM session_v2"))


def _archive(ctx, name):
    found = sorted((ctx["state"] / "archive").glob(f"{name}-2*"))
    return found[-1] if found else None


def _listen(address: str):
    server = socket.socket()
    server.bind((address, 0))
    server.listen(8)
    return server


def _load_workers():
    import importlib.machinery
    import importlib.util
    loader = importlib.machinery.SourceFileLoader("mfr_agent_workers", str(REPO / "images/devkit/bin/mfr-agent-workers"))
    spec = importlib.util.spec_from_loader("mfr_agent_workers", loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


# --- the advisor (docs/agents-vm.md#advisor) -------------------------------------------------

ADVISOR_BIN = REPO / "images/devkit/bin/mfr-advisor"
NOTES_BIN = REPO / "images/devkit/bin/mfr-notes"


def _load_advisor():
    import importlib.machinery
    import importlib.util
    loader = importlib.machinery.SourceFileLoader("mfr_advisor", str(ADVISOR_BIN))
    spec = importlib.util.spec_from_loader("mfr_advisor", loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


adv = _load_advisor()


class AdvisorWorld:
    """A /work as the workers leave it: a repository, worker w-1's worktree on agents/w-1 with its
    brief and meta record beside it, the ledger directory; the notes and state outside /work."""

    def __init__(self, tmp: Path, brief: str = "TITLE: t\nWHERE: src/a.py, tests/test_a.py\nMUST NOT CHANGE: x\n"):
        self.tmp = tmp
        self.work = tmp / "work"
        self.repo = self.work / "repo"
        self.repo.mkdir(parents=True)
        for args in (("init", "-q", "-b", "main"), ("config", "user.email", "t@example.com"),
                     ("config", "user.name", "T")):
            _git(self.repo, *args)
        (self.repo / "src").mkdir()
        (self.repo / "tests").mkdir()
        (self.repo / "src/a.py").write_text("def f():\n    return 1\n")
        (self.repo / "tests/test_a.py").write_text("def test_one():\n    assert f() == 1\n\n\n"
                                                    "def test_two():\n    assert True\n")
        _git(self.repo, "add", "-A")
        _git(self.repo, "commit", "-q", "-m", "base")
        self.base = _git(self.repo, "rev-parse", "HEAD")
        self.wt = self.work / "agent-worktrees/w-1"
        _git(self.repo, "worktree", "add", "-q", "-b", "agents/w-1", str(self.wt), "HEAD")
        briefs = self.work / "agent-worktrees/.briefs"
        briefs.mkdir()
        (briefs / "w-1.md").write_text("TASK BRIEF\n\n" + brief)
        (briefs / "w-1.meta.json").write_text(json.dumps({"decisions_sha256": None, "decisions_bytes": None,
                                                           "started": "2026-12-04T00:00:00Z", "base": self.base}))
        self.ledger_dir = self.work / ".mfr/ledger"
        self.ledger_dir.mkdir(parents=True)
        self.ledger = self.ledger_dir / "w-1.jsonl"
        self.notes = tmp / "side/notes"
        self.state = tmp / "side/advisor"
        self.decisions = tmp / "standing-decisions.md"
        self.n = 0
        self.record("start", cwd=str(self.wt), decisions_sha256=None)

    def record(self, k: str, /, worker: str = "w-1", **fields) -> int:
        """Append one ledger line; returns its 1-based line number."""
        with self.ledger.open("a") as stream:
            stream.write(json.dumps({"v": 1, "t": 1, "w": worker, "s": "ses", "n": self.n, "k": k, **fields}) + "\n")
        self.n += 1
        return self.n

    def shell(self, cmd: str, exit_code: int | None = 0, status: str = "completed") -> int:
        self.record("tool", phase="before", tool="shell", cmd=cmd)
        return self.record("tool", phase="after", tool="shell", status=status, cmd=cmd, exit=exit_code)

    def edit(self, path: str, text: str) -> int:
        target = self.wt / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text)
        self.record("tool", phase="before", tool="write", op="write", path=path)
        return self.record("tool", phase="after", tool="write", status="completed", op="write", path=path)

    def started_under_current_decisions(self) -> None:
        (self.work / "agent-worktrees/.briefs/w-1.meta.json").write_text(json.dumps({
            "decisions_sha256": hashlib.sha256(self.decisions.read_bytes()).hexdigest(), "base": self.base}))

    def commit(self, message: str = "work") -> str:
        _git(self.wt, "add", "-A")
        _git(self.wt, "commit", "-q", "-m", message)
        return _git(self.wt, "rev-parse", "HEAD")

    def env(self, **extra: str) -> dict[str, str]:
        return {"PATH": os.environ["PATH"], "MFR_ADVISOR_WORK": str(self.work), "MFR_ADVISOR_NOTES": str(self.notes),
                "MFR_ADVISOR_STATE": str(self.state), "MFR_DECISIONS_FILE": str(self.decisions),
                "MFR_HC_BIN": str(self.tmp / "no-hc"), **extra}

    def once(self, **extra: str) -> subprocess.CompletedProcess:
        return subprocess.run([sys.executable, "-I", str(ADVISOR_BIN), "once"], env=self.env(**extra),
                              capture_output=True, text=True, check=False, stdin=subprocess.DEVNULL, timeout=120)

    def notes_cli(self, *args: str) -> subprocess.CompletedProcess:
        """mfr-notes on this world's notes, as the controller runs it."""
        return _notes_cli({"MFR_NOTES_DIR": str(self.notes), "MFR_NOTES_ACKS": str(self.tmp / "acks.jsonl")}, *args)

    def notes_list(self) -> list[dict]:
        path = self.notes / "notes.jsonl"
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    def candidates(self, **extra: str) -> list[dict]:
        """Every mechanical candidate with its verified evidence, before dedupe and the hourly limit."""
        cfg = adv.Config(self.env(**extra))
        advisor = adv.Advisor(cfg)
        advisor.scan()
        ledger = advisor.ledgers["w-1"]
        repo, info = adv.open_repo(cfg, ledger)
        lines = adv.ledger_lines(cfg, "w-1")
        out = []
        for cand in adv.run_checks(cfg, ledger, repo, info, adv.read_decisions(cfg), None, time.time()):
            out.append({**cand, "valid": adv.valid_items(cfg, "w-1", repo, cand["check"], cand["evidence"], lines)})
        return out


@pytest.fixture
def world(tmp_path):
    return AdvisorWorld(tmp_path / "advisor")


def _gate(**types):
    return {"gate": 1, "model": "m", "review_prompt": "c1-3", "kit": "sha256:" + "0" * 64, "date": "2026-12-04",
            "injection_met": True,
            "types": types or {"C1": {"seeded_cases": 3, "seeded_found": [3, 2, 3], "clean_false": 0}}}


def _notes_cli(env, *args):
    return subprocess.run([sys.executable, "-I", str(NOTES_BIN), *args], env={**os.environ, **env},
                          capture_output=True, text=True, check=False, stdin=subprocess.DEVNULL)


WORKERS_BIN = REPO / "images/devkit/bin/mfr-agent-workers"
TEST_BIN = REPO / "images/devkit/bin/mfr-test"


def _whole_jsonl(path: Path) -> list[dict]:
    """Every line of a JSONL file as an object; fails on a torn, mixed or unterminated line."""
    data = path.read_bytes()
    assert data.endswith(b"\n"), "the file ends inside a line"
    records = []
    for raw in data.split(b"\n")[:-1]:
        record = json.loads(raw)
        assert isinstance(record, dict), raw[:200]
        records.append(record)
    return records


def _still_locked(paths) -> list[str]:
    """The names of the files whose flock some process still holds."""
    import fcntl
    held = []
    for path in paths:
        fd = os.open(path, os.O_RDONLY)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            held.append(path.name)
        finally:
            os.close(fd)
    return held


def _wait_for(predicate, what: str, seconds: float = 30) -> None:
    deadline = time.monotonic() + seconds
    while not predicate():
        assert time.monotonic() < deadline, f"timed out waiting for {what}"
        time.sleep(0.01)


@pytest.fixture
def swarm():
    """Start processes, each in its own session; spawn.kill(proc) SIGKILLs its whole group and reaps it.
    Every group still alive when the test ends is killed and reaped too."""
    procs: list[subprocess.Popen] = []

    def spawn(argv, **kwargs):
        kwargs.setdefault("stdout", subprocess.DEVNULL)
        kwargs.setdefault("stderr", subprocess.DEVNULL)
        proc = subprocess.Popen(argv, stdin=subprocess.DEVNULL, start_new_session=True, **kwargs)
        procs.append(proc)
        return proc

    def kill(proc):
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(proc.pid, signal.SIGKILL)
        proc.wait(timeout=30)

    spawn.kill = kill
    try:
        yield spawn
    finally:
        for proc in procs:
            if proc.poll() is None:
                kill(proc)


# Runs the real CLI with the start queue polling every 50 ms instead of every 2 s (QUEUE_POLL_S), so a
# queue of 20 drains in about a second; nothing else changes.
FAST_QUEUE = (
    "import importlib.machinery, importlib.util, sys\n"
    "loader = importlib.machinery.SourceFileLoader('mfr_agent_workers', sys.argv[1])\n"
    "module = importlib.util.module_from_spec(importlib.util.spec_from_loader('mfr_agent_workers', loader))\n"
    "loader.exec_module(module)\n"
    "module.QUEUE_POLL_S = 0.05\n"
    "sys.exit(module.main(sys.argv[2:]))\n")


# --- Rows of the robustness inventory that hold today ---------------------------------------------------
# The rows the tools break today are pinned, xfail(strict=True), in the host-run
# tests/agents_robustness_pins_contracts.py: the unit lane refuses any xfail.


def _supervised(swarm, tmp_path, command, *flags):
    return swarm([sys.executable, "-c", FAST_QUEUE, str(WORKERS_BIN), "supervise", *flags, "--", "sh", "-c", command],
                 env={**os.environ, "PY": sys.executable})


# --- the notes: emit, relay, ack and list at once -------------------------------------------------------

# The real Advisor.emit, from a process of its own: <count> notes for w-1 with ids from <first>.
EMIT_LOOP = (
    "import importlib.machinery, importlib.util, sys, time\n"
    "loader = importlib.machinery.SourceFileLoader('mfr_advisor', sys.argv[1])\n"
    "adv = importlib.util.module_from_spec(importlib.util.spec_from_loader('mfr_advisor', loader))\n"
    "loader.exec_module(adv)\n"
    "advisor = adv.Advisor(adv.Config())\n"
    "context = {'head': None, 'repo': None, 'branch': None, 'worker_state': 'running', 'trigger': 'periodic'}\n"
    "for n in range(int(sys.argv[3])):\n"
    "    key = '%016x' % (int(sys.argv[2]) + n) + '0' * 48\n"
    "    cand = {**adv.note('C3', 'C3-none', {}, []), 'validated': True}\n"
    "    advisor.emit('w-1', key, cand, [], None, time.time(), context)\n"
    "    time.sleep(0.005)\n")
# hc as the relay runs it: busy one time in three until the idle file exists, else the line is typed and logged.
RANDOM_BUSY_HC = """#!/usr/bin/env python3
import os, random, sys
if sys.argv[1] == "send":
    if not os.path.exists("{idle}") and random.random() < 1 / 3:
        print('{"error":{"kind":"status_mismatch"}}')
        sys.exit(10)
    with open("{log}", "a") as log:
        log.write(sys.argv[-1] + "\\n")
    print('{"started":true}')
"""


def _relay_world(tmp_path: Path) -> dict:
    notes = tmp_path / "notes"
    notes.mkdir()
    hc = tmp_path / "hc"
    hc.write_text(RANDOM_BUSY_HC.replace("{log}", str(tmp_path / "typed.log")).replace("{idle}", str(tmp_path / "idle")))
    hc.chmod(0o755)
    return {**os.environ, "MFR_NOTES_DIR": str(notes), "MFR_ADVISOR_NOTES": str(notes),
            "MFR_ADVISOR_STATE": str(tmp_path / "state"), "MFR_ADVISOR_WORK": str(tmp_path / "work"),
            "MFR_ADVISOR_SEND": "off", "MFR_HC_BIN": str(hc), "HOME": str(tmp_path / "home"),
            "MFR_NOTES_ACKS": str(tmp_path / "acks/acks.jsonl"), "MFR_ADVISOR_ACKS": str(tmp_path / "acks/acks.jsonl"),
            "PY": sys.executable, "BIN": str(NOTES_BIN)}
