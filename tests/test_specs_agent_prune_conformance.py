"""Trace conformance of the real prune and start against the prune model (tests/specs/agent_prune.py;
recorder: tests/specs/agents_conformance.py).

The real `mfr-agent-workers` runs as a child process on a world built like the pruning fixture of
tests/helpers_devkit_kit.py: a repository with worker worktrees, a bare repository standing in for GitLab
behind a fake `mfr-gitlab`, a stateful fake hc (terminals live, ended or removed), a fake
`mfr-opencode` deleting sessions from a real SQLite database, a fake `mfr-notes`, and `os.statvfs`
answering what the test set. The child's prelude reads the script's source (optionally with one
mutant, an exact text replacement), wraps every call that can write (`subprocess.run`, `os.rename`,
`os.replace`, `os.link`, `shutil.rmtree`, `shutil.copyfile`, `Path.mkdir`, `unlink`, `write_text`,
`write_bytes`, `TarFile.close`), and after each one snapshots the stored state; each changed snapshot
is logged and, at the n-th, the child SIGKILLs itself: a real kill, so `begin`'s cleanup never runs.
The test replays the log through the recorder (projection: the meta and brief, the tree and its
HEAD and untracked files, the branch, remote-tracking and GitLab refs, the sessions, the snapshot
store, the terminal, a process in the tree, the advisor's count, every archive entry with its record,
archived edits, bundle and meta copy, and the fault flags) and then requires its own read to equal
the last logged snapshot. Faults the test injects (a failing `git bundle`, a failing worktree step, a
low or unreadable filesystem) are answered by the prelude, never by a switch in the script.

A defect the model pins (`Config.expected`) is not enforced here; the scenarios that reach one require
that the real code takes the model's path to it, so a fix changes the model and these scenarios in its PR.
"""

from __future__ import annotations

import contextlib
import datetime
import hashlib
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import time
from dataclasses import replace
from pathlib import Path

import pytest

from tests.helpers_devkit_kit import FAKE_GITLAB, REPO
from tests.specs import agent_prune as model
from tests.specs.agents_conformance import Conformance, Disagreement

SCRIPT = REPO / "images/devkit/bin/mfr-agent-workers"
OLD = "2026-11-24T00:00:00Z"  # the started stamp of every built worker (older than the age)
GIT_ID = {"GIT_AUTHOR_NAME": "W", "GIT_AUTHOR_EMAIL": "w@example.invalid", "GIT_COMMITTER_NAME": "W",
          "GIT_COMMITTER_EMAIL": "w@example.invalid", "GIT_AUTHOR_DATE": "2026-11-24T00:00:00Z",
          "GIT_COMMITTER_DATE": "2026-11-24T00:00:00Z"}

# The stored state, read the same way by the child (after each wrapped call) and by the test.
SNAP = r'''
import contextlib as _cl, hashlib as _hl, json as _js, os as _os, sqlite3 as _sq, tarfile as _tf

def _read(path):
    try:
        with open(path, encoding="utf-8") as f:
            return f.read()
    except (OSError, UnicodeDecodeError):
        return None

def _ref(common, ref):
    text = _read(_os.path.join(common, ref))
    if text is not None:
        return text.strip()
    for line in (_read(_os.path.join(common, "packed-refs")) or "").splitlines():
        if line.endswith(" " + ref):
            return line.split()[0]
    return None

def _alive(pid):
    stat = _read("/proc/%s/stat" % pid) if pid else None
    return bool(stat) and stat.rsplit(")", 1)[1].split()[0] != "Z"

def _files(top):
    out = []
    for base, dirs, files in _os.walk(top):
        out += [_os.path.relpath(_os.path.join(base, f), top) for f in files]
    return sorted(out)

def snap(root, names):
    wt = _os.path.join(root, "worktrees")
    briefs = _os.path.join(wt, ".briefs")
    common = _os.path.join(root, "repo", ".git")
    data = _os.path.join(root, "home", ".local", "share", "opencode")
    with _cl.closing(_sq.connect("file:%s?mode=ro" % _os.path.join(data, "opencode.db"), uri=True)) as conn:
        dirs = [row[0] for row in conn.execute("SELECT directory FROM session_v2")]
    out = {"workers": {}, "archive": [], "flags": sorted(_os.listdir(_os.path.join(root, "flags"))),
           "evidence": sorted(e for e in _os.listdir(briefs)) if _os.path.isdir(briefs) else [],
           "ledgers": sorted(_os.listdir(_os.path.join(root, "state", "ledger")))}
    for n in names:
        tree = _os.path.join(wt, n)
        meta = _read(_os.path.join(briefs, n + ".meta.json"))
        w = {"brief": _os.path.isfile(_os.path.join(briefs, n + ".md")),
             "started": _js.loads(meta).get("started") if meta else None,
             "tree": _os.path.isdir(tree), "head": None, "edits": 0,
             "branch": _ref(common, "refs/heads/agents/" + n),
             "track": _ref(common, "refs/remotes/origin/agents/" + n),
             "gl": _ref(_os.path.join(root, "gitlab.git"), "refs/heads/agents/" + n),
             "sessions": tree in dirs,
             "snap": _os.path.isdir(_os.path.join(data, "snapshot", "project", _hl.sha1(tree.encode()).hexdigest())),
             "term": _read(_os.path.join(root, "hc", n)) or "none",
             "proc": _alive(_read(_os.path.join(root, "procs", n))),
             "notes": _read(_os.path.join(root, "notes-state", n)) or "0"}
        if w["tree"]:
            gitdir = (_read(_os.path.join(tree, ".git")) or "").split("gitdir:")[-1].strip()
            head = (_read(_os.path.join(gitdir, "HEAD")) or "").strip()
            w["head"] = _ref(common, head[5:]) if head.startswith("ref: ") else head
            w["edits"] = sum(1 for e in _os.listdir(tree) if e.startswith("edit"))
        out["workers"][n] = w
    arch = _os.path.join(root, "state", "archive")
    for entry in sorted(_os.listdir(arch)) if _os.path.isdir(arch) else []:
        top = _os.path.join(arch, entry)
        record = _read(_os.path.join(top, "prune.json"))
        record = _js.loads(record) if record else None
        edits = bundle = None
        tar = _os.path.join(top, "untracked.tar.gz")
        if _os.path.isfile(tar):
            with _tf.open(tar) as t:
                edits = len(t.getmembers())
        if _os.path.isfile(_os.path.join(top, "commits.bundle")):
            with open(_os.path.join(top, "commits.bundle"), "rb") as f:
                lines = f.read(400).split(b"\n")[1:]
            bundle = next(line for line in lines if not line.startswith(b"-")).split(b" ")[0].decode()
        out["archive"].append({"entry": entry, "record": record and {k: record.get(k) for k in (
            "name", "state", "proof", "head", "worktree", "started")}, "edits": edits, "bundle": bundle,
            "files": _files(top)})
    return out
'''

CHILD = SNAP + r'''
import json, os, pathlib, shutil, signal, subprocess, sys, tarfile, types
root, log, kill_at, script, actor = sys.argv[1:6]
cfg = json.loads(sys.argv[6])
kill_at = int(kill_at)
names = cfg["names"]
flags = os.path.join(root, "flags")
src = open(script, encoding="utf-8").read()
for old, new in cfg["mutants"]:
    assert src.count(old) == 1, old
    src = src.replace(old, new)
state = {"busy": False, "count": 0, "last": snap(root, names), "seen": {}}

def record(who, what):
    now = snap(root, names)
    if now == state["last"]:
        return
    state["last"] = now
    state["count"] += 1
    with open(log, "a", encoding="utf-8") as f:
        f.write(json.dumps({"actor": who, "what": what, "snap": now}) + "\n")
    if who == actor and state["count"] == kill_at:
        os.kill(os.getpid(), signal.SIGKILL)
    if who == actor and cfg["kill_on"] and cfg["kill_on"][0] in what:
        state["seen"]["kill"] = state["seen"].get("kill", 0) + 1
        if state["seen"]["kill"] == cfg["kill_on"][1]:
            os.kill(os.getpid(), signal.SIGKILL)

def inject(what):
    for trigger in {i[0] for i in cfg["inject"]}:
        if trigger in what:
            state["seen"][trigger] = state["seen"].get(trigger, 0) + 1
    for trigger, nth, action, name in cfg["inject"]:
        if trigger in what and state["seen"][trigger] == nth:
            if True:
                tree = os.path.join(root, "worktrees", name)
                if action == "process":
                    p = subprocess.Popen(["sleep", "60"], cwd=tree, start_new_session=True,
                                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                         stderr=subprocess.DEVNULL)
                    open(os.path.join(root, "procs", name), "w").write(str(p.pid))
                    record("E", "a process starts in the tree of " + name)
                elif action == "commit":
                    open(os.path.join(tree, "c-late.txt"), "w").write("late\n")
                    for argv in (["add", "c-late.txt"], ["commit", "-q", "-m", "late"]):
                        subprocess.run(["git", "-C", tree, *argv], check=True, capture_output=True)
                    sha = subprocess.run(["git", "-C", tree, "rev-parse", "HEAD"], check=True, capture_output=True,
                                         text=True).stdout.strip()
                    open(os.path.join(root, "injected-commits"), "a").write(sha + "\n")
                    record("E", "a commit in the tree of " + name)
                else:
                    open(os.path.join(tree, "edit-late.txt"), "w").write("late\n")
                    record("E", "a file is written in the tree of " + name)

def label(owner, attr, a):
    if attr == "run":
        argv = a[0]
        words = [os.path.basename(argv[0])] + [w for w in argv[1:] if not w.startswith("/") and w != "-C"][:3]
        return " ".join(words)
    path = a[0] if a else ""
    return "%s %s" % (attr, os.path.basename(str(getattr(path, "name", path))))

def wrap(owner, attr):
    orig = getattr(owner, attr)
    def wrapped(*a, **k):
        if state["busy"]:
            return orig(*a, **k)
        state["busy"] = True
        try:
            return orig(*a, **k)
        finally:
            what = label(owner, attr, a)
            try:
                record(actor, what)
                inject(what)
            finally:
                state["busy"] = False
    setattr(owner, attr, wrapped)

real_run = subprocess.run
def faulty_run(argv, *a, **k):
    words = list(argv)
    if "bundle" in words and "create" in words and os.path.exists(os.path.join(flags, "bundle")):
        return subprocess.CompletedProcess(argv, 128, "" if k.get("text") else b"", "")  # ENOSPC
    if "worktree" in words and "add" in words and os.path.exists(os.path.join(flags, "worktree")):
        return subprocess.CompletedProcess(argv, 128, "", "")
    return real_run(argv, *a, **k)
subprocess.run = faulty_run

def statvfs(path):
    if os.path.exists(os.path.join(flags, "disk-unreadable")):
        raise OSError(5, "unreadable")
    free = (1 if os.path.exists(os.path.join(flags, "disk-low")) else 1000) << 30
    return os.statvfs_result((4096, 4096, (2000 << 30) // 4096, free // 4096, free // 4096, 0, 0, 0, 0, 255))
os.statvfs = statvfs

for owner, attr in ((subprocess, "run"), (os, "rename"), (os, "replace"), (os, "link"), (shutil, "rmtree"), (shutil, "copyfile"),
                    (pathlib.Path, "mkdir"), (pathlib.Path, "unlink"), (pathlib.Path, "write_text"),
                    (pathlib.Path, "write_bytes"), (tarfile.TarFile, "close")):
    wrap(owner, attr)
module = types.ModuleType("mfr_agent_workers")
module.__file__ = script
sys.modules["mfr_agent_workers"] = module
exec(compile(src, script, "exec"), module.__dict__)
sys.exit(module.main(sys.argv[7:]))
'''

FAKE_HC = r'''#!/usr/bin/env python3
import contextlib, json, os, sqlite3, sys, time
root = os.environ["PRUNE_ROOT"]
state = os.path.join(root, "hc")
a = sys.argv[1:]
if a[0] == "ls":
    if os.path.exists(os.path.join(root, "flags", "hcdown")):
        sys.exit(1)
    names = sorted(n for n in os.listdir(state) if open(os.path.join(state, n)).read() == "live")
    print(json.dumps([{"name": n} for n in names]))
elif a[0] == "read":
    print("DONE " + a[1])
elif a[0] == "rm":
    path = os.path.join(state, a[1])
    if not os.path.exists(path) or open(path).read() != "ended":
        sys.exit(1)
    os.unlink(path)
elif a[0] == "run":
    name, cwd = a[a.index("--name") + 1], a[a.index("--cwd") + 1]
    session = "ses_" + name.replace("-", "") + str(time.time_ns())
    with open(os.path.join(root, "state", "ledger", name + ".jsonl"), "a") as f:
        f.write(json.dumps({"k": "start", "w": name, "s": session}) + "\n")
    db = os.path.join(os.environ["HOME"], ".local/share/opencode/opencode.db")
    with contextlib.closing(sqlite3.connect(db)) as conn, conn:
        conn.execute("INSERT INTO session_v2 VALUES (?, ?, NULL)", (session, cwd))
    open(os.path.join(state, name), "w").write("live")
'''

FAKE_OPENCODE = r'''#!/usr/bin/env python3
import contextlib, os, sqlite3, sys
if sys.argv[1:3] == ["session", "delete"]:
    if os.path.exists(os.path.join(os.environ["PRUNE_ROOT"], "flags", "sessions0")) and sys.argv[3].startswith("ses_wa"):
        sys.exit(1)  # the fault is on the first worker's sessions only
    db = os.path.join(os.environ["HOME"], ".local/share/opencode/opencode.db")
    with contextlib.closing(sqlite3.connect(db)) as conn, conn:
        conn.execute("DELETE FROM session_v2 WHERE id = ?", (sys.argv[3],))
'''

FAKE_NOTES = r'''#!/bin/sh
state=$(cat "$PRUNE_ROOT/notes-state/$3" 2>/dev/null || echo 0)
case "$state" in unknown) echo unknown; exit 3;; open) echo 1;; *) echo 0;; esac
'''


def _git(cwd: Path, *args: str) -> str:
    done = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, check=True,
                          env={**os.environ, **GIT_ID})
    return done.stdout.strip()


class World:
    """One world per test, built once at <base>/w and restored from a copy at the same path (worktree
    git directories and snapshot keys are path-bound) before each run of a kill loop."""

    def __init__(self, base: Path, cfg: model.Config, names: tuple[str, ...] = ("w-a",)):
        self.base, self.cfg, self.names = base, cfg, names
        self.root = (base / "w").resolve()
        self.logs = 0
        self.commits: dict[str, int] = {}
        self.gens: dict[str, int] = {} if cfg.initial == "fresh" else {OLD: 1}
        self._build()
        shutil.copytree(self.root, base / "pristine", symlinks=True)
        self.reset()

    # --- the world -----------------------------------------------------------------

    def _build(self) -> None:
        r = self.root
        for d in ("repo", "worktrees/.briefs", "state/ledger", "notes", "notes-state", "hc", "flags", "procs", "bin",
                  "home/.local/share/opencode", "run"):
            (r / d).mkdir(parents=True)
        _git(r / "repo", "init", "-q", "-b", "main")
        _git(r / "repo", "commit", "-q", "--allow-empty", "-m", "seed")
        self.base_sha = _git(r / "repo", "rev-parse", "HEAD")
        self.commits[self.base_sha] = 0
        _git(r, "init", "-q", "--bare", "gitlab.git")
        for name, text in (("hc", FAKE_HC), ("mfr-opencode", FAKE_OPENCODE), ("mfr-notes", FAKE_NOTES),
                           ("mfr-gitlab", FAKE_GITLAB)):
            (r / "bin" / name).write_text(text)
            (r / "bin" / name).chmod(0o755)
        db = r / "home/.local/share/opencode/opencode.db"
        with contextlib.closing(sqlite3.connect(db)) as conn, conn:
            conn.execute("CREATE TABLE session_v2 (id TEXT PRIMARY KEY, directory TEXT NOT NULL, parent_id TEXT)")
        (r / "tasks.txt").write_text("a\tTask a\n")
        kind = self.cfg.initial
        if kind == "fresh":
            return
        specs = {"pushed": [("w-a", 1, True, 0, "ended", True)],
                 "ahead-dirty": [("w-a", 1, False, 1, "ended", True)],
                 "two-pushed": [("w-a", 1, True, 0, "ended", True), ("w-b", 1, True, 0, "ended", True)],
                 "live-base": [("w-a", 0, False, 0, "live", False)],
                 "lone-branch": [("w-a", 1, False, 0, "ended", True)]}[kind]
        for name, commits, push, edits, term, snapshot in specs:
            self.add_worker(name, commits, push, edits, term, snapshot)
        if kind == "lone-branch":  # a person removed the tree; the branch stays
            shutil.rmtree(r / "worktrees/w-a")
            _git(r / "repo", "worktree", "prune")

    def add_worker(self, name: str, commits: int, push: bool, edits: int, term: str, snapshot: bool) -> None:
        r = self.root
        tree = r / "worktrees" / name
        _git(r / "repo", "worktree", "add", "-q", "-b", f"agents/{name}", str(tree), "main")
        for n in range(1, commits + 1):
            self.commit(name, n)
        if push:
            _git(tree, "push", "-q", str(r / "gitlab.git"), f"agents/{name}")
        for n in range(edits):
            (tree / f"edit-{n}.txt").write_text("unsaved\n")
        briefs = r / "worktrees/.briefs"
        (briefs / f"{name}.md").write_text(f"TASK BRIEF\n\n{name}\n")
        (briefs / f"{name}.json").write_text("{}\n")
        (briefs / f"{name}.meta.json").write_text(json.dumps({"started": OLD, "base": self.base_sha}) + "\n")
        session = "ses_" + name.replace("-", "")
        (r / "state/ledger" / f"{name}.jsonl").write_text(json.dumps({"k": "start", "w": name, "s": session}) + "\n")
        with contextlib.closing(sqlite3.connect(r / "home/.local/share/opencode/opencode.db")) as conn, conn:
            conn.execute("INSERT INTO session_v2 VALUES (?, ?, NULL)", (session, str(tree)))
        if snapshot:
            key = hashlib.sha1(str(tree).encode()).hexdigest()
            (r / "home/.local/share/opencode/snapshot/project" / key).mkdir(parents=True)
        (r / "hc" / name).write_text(term)

    def commit(self, name: str, n: int) -> None:
        tree = self.root / "worktrees" / name
        (tree / f"c{n}.txt").write_text(f"{n}\n")
        _git(tree, "add", f"c{n}.txt")
        _git(tree, "commit", "-q", "-m", f"c{n}")
        self.commits[_git(tree, "rev-parse", "HEAD")] = n

    def reset(self) -> None:
        """The pristine world at the same path, and a fresh recorder on it."""
        self.stop_processes()
        self.gens = {} if self.cfg.initial == "fresh" else {OLD: 1}
        if self.root.exists():
            shutil.rmtree(self.root)
        shutil.copytree(self.base / "pristine", self.root, symlinks=True)
        self.current: dict | None = None
        invariants, transitions, _ = model.make_properties(self.cfg)
        pinned = {name for name, _ in self.cfg.expected}
        self.c = Conformance(
            successors=lambda s: model.successors(self.cfg, s), project=self.project, read=self.read,
            initial=(model.initial(self.cfg),),
            invariants={k: v for k, v in invariants.items() if k not in pinned},
            transitions={k: v for k, v in transitions.items() if k not in pinned},
            idle=lambda actor, s: (s.pr is None) if actor == "P" else (s.st is None) if actor == "S" else True)
        self.c.start()

    def stop_processes(self) -> None:
        procs = self.root / "procs"
        for pid_file in procs.iterdir() if procs.is_dir() else ():
            with contextlib.suppress(OSError, ValueError):
                os.kill(int(pid_file.read_text()), 9)

    def env(self) -> dict[str, str]:
        r = self.root
        keep = {k: v for k, v in os.environ.items() if not k.startswith(("MFR_", "HC_", "GL_", "OPENCODE", "XDG_"))}
        return {**keep, **GIT_ID, "PATH": f"{r / 'bin'}:{os.environ['PATH']}", "HOME": str(r / "home"),
                "PRUNE_ROOT": str(r), "MFR_HC_BIN": str(r / "bin/hc"), "MFR_STATE_DIR": str(r / "state"),
                "MFR_NOTES_DIR": str(r / "notes"), "MFR_GITLAB_BIN": str(r / "bin/mfr-gitlab"),
                "GL_BARE": str(r / "gitlab.git"), "GL_LOG": str(r / "gl.log"), "GL_MRS": str(r / "mrs.json"),
                "MFR_GL_SOCKET": str(r / "run/gitlab.sock"), "MFR_LEDGER_DIR": str(r / "state/ledger")}

    # --- projection ----------------------------------------------------------------

    def _commit(self, sha: str | None) -> int | None:
        return None if sha is None else self.commits[sha]

    def _gen(self, stamp: str | None) -> int | None:
        if stamp is None:
            return None
        return self.gens.setdefault(stamp, len(self.gens) + 1)

    def _rec(self, a: dict) -> tuple:
        entry, rec = a["entry"], a["record"]
        hidden = entry.startswith(".")
        if rec is None:
            found = re.fullmatch(r"\.(.+)-(\d{8})T(\d{6})Z(?:-\d+)?\.[0-9a-f]{8}", entry)
            name, d, t = found.groups()
            stamp = f"{d[:4]}-{d[4:6]}-{d[6:]}T{t[:2]}:{t[2:4]}:{t[4:]}Z"
            return (self.names.index(name), self._gen(stamp), hidden, "staging", None, None, None, a["edits"],
                    self._commit(a["bundle"]), any(f.endswith(".meta.json") for f in a["files"]))
        tree_of = self.names.index(Path(rec["worktree"]).name) \
            if Path(rec["worktree"]).parent == self.root / "worktrees" else -1
        return (self.names.index(rec["name"]), self._gen(rec["started"]), hidden, rec["state"], rec["proof"],
                self._commit(rec["head"]), tree_of, a["edits"], self._commit(a["bundle"]),
                any(f.endswith(".meta.json") for f in a["files"]))

    def project_raw(self, raw: dict) -> tuple:
        ws = []
        for n in self.names:
            w = raw["workers"][n]
            ws.append((self._gen(w["started"]), w["brief"], w["started"] is not None, w["tree"],
                       self._commit(w["head"]) if w["tree"] else None, w["edits"], self._commit(w["branch"]),
                       self._commit(w["track"]), self._commit(w["gl"]), w["sessions"], w["snap"], w["term"],
                       w["proc"], w["notes"]))
        flags = raw["flags"]
        disk = "unreadable" if "disk-unreadable" in flags else "low" if "disk-low" in flags else "ok"
        return (tuple(ws), tuple(sorted((self._rec(a) for a in raw["archive"]), key=repr)), disk, "hcdown" in flags,
                frozenset(f for f in flags if f in ("bundle", "sessions0", "worktree")))

    @staticmethod
    def project(s: model.State) -> tuple:
        ws = tuple((w.gen if w.meta else None, w.brief, w.meta, w.tree, w.head if w.tree else None,
                    w.edits if w.tree else 0, w.branch, w.track, w.gl, w.sessions, w.snap, w.term, w.proc, w.notes)
                   for w in s.ws)
        recs = tuple(sorted(((r.name, r.gen, r.hidden, r.state) + ((None, None, None) if r.state == "staging" else
                             (r.proof, r.head, r.tree_of)) + (r.edits, r.bundle, r.copied) for r in s.arch), key=repr))
        return (ws, recs, s.disk, s.hc_down, s.faults)

    def raw(self) -> dict:
        scope: dict = {}
        exec(SNAP, scope)  # noqa: S102 - the same reader the child runs
        return scope["snap"](str(self.root), list(self.names))

    def read(self) -> tuple:
        return self.project_raw(self.current if self.current is not None else self.raw())

    # --- actors ----------------------------------------------------------------------

    def run(self, actor: str, *argv: str, kill_at: int = 0, kill_on: tuple[str, int] | None = None,
            mutants: tuple[tuple[str, str], ...] = (),
            inject: tuple[tuple[str, int, str, str], ...] = ()) -> subprocess.CompletedProcess[str]:
        """One real command as a child process; its writes are replayed through the recorder."""
        self.logs += 1
        log = self.base / f"log-{self.logs}.jsonl"
        cfg = {"names": list(self.names), "mutants": [list(m) for m in mutants], "inject": [list(i) for i in inject],
               "kill_on": list(kill_on) if kill_on else None}
        done = subprocess.run([sys.executable, "-c", CHILD, str(self.root), str(log), str(kill_at), str(SCRIPT), actor,
                               json.dumps(cfg), *argv], capture_output=True, text=True, env=self.env(),
                              cwd=self.root, timeout=120, check=False, stdin=subprocess.DEVNULL)
        last = None
        injected = self.root / "injected-commits"
        if injected.exists():  # a commit the child made in a tree (inject "commit"): the second commit
            for sha in injected.read_text().split():
                self.commits.setdefault(sha, 2)
        try:
            for line in log.read_text().splitlines() if log.exists() else ():
                entry = json.loads(line)
                self.current = last = entry["snap"]
                if entry["actor"] == "E":
                    # Injected between two calls of the child: the child's reads before it (silent steps,
                    # such as the recheck) ran first.
                    self.c.environment(entry["what"], during=actor)
                else:
                    self.c.event(actor, entry["what"])
        finally:
            self.current = None
        if last is not None:
            # Nothing was written after the last logged call; after a kill, no cleanup ran.
            assert self.raw() == last, "a write the prelude did not see"
        if done.returncode == -9:
            self.c.crash(actor)
        else:
            assert done.returncode in (0, 1, 2), done.stderr
            self.c.end(actor)
        return done

    def prune(self, *extra: str, **kw) -> subprocess.CompletedProcess[str]:
        return self.run("P", "prune", "--repo", str(self.root / "repo"), "--worktrees", str(self.root / "worktrees"),
                        "--older-than", "0", *extra, **kw)

    def start(self, **kw) -> subprocess.CompletedProcess[str]:
        return self.run("S", "start", "--repo", str(self.root / "repo"), "--tasks", str(self.root / "tasks.txt"),
                        "--worktrees", str(self.root / "worktrees"), **kw)

    def flag(self, name: str, on: bool = True, what: str | None = None) -> None:
        path = self.root / "flags" / name
        if on:
            path.touch()
        else:
            path.unlink()
        self._observe("E" if on else "O", what or f"{name} {'on' if on else 'off'}")

    def _observe(self, actor: str, what: str) -> None:
        if actor == "E":
            self.c.environment(what)
        else:
            self.c.event(actor, what)

    def edit(self, name: str = "w-a") -> None:
        (self.root / "worktrees" / name / f"edit-p{self.logs}.txt").write_text("a person's edit\n")
        self._observe("E", "a file is written in the tree")

    def person_commits(self, name: str = "w-a") -> None:
        self.commit(name, 2)
        self._observe("E", "a commit in the tree")

    def notes(self, name: str, value: str) -> None:
        (self.root / "notes-state" / name).write_text(value)
        self._observe("E" if value != "0" else "O", f"notes of {name}: {value}")

    def worker_ends(self, name: str = "w-a") -> None:
        (self.root / "hc" / name).write_text("ended")
        self._observe(f"W{self.names.index(name)}", "ends")

    def plant(self, name: str, tree_of: str) -> None:
        tree = self.root / "worktrees" / tree_of
        entry = self.root / "state/archive" / f"{name}-20261124T000000Z"
        entry.mkdir(parents=True)
        head = _git(tree, "rev-parse", "HEAD")
        (entry / "prune.json").write_text(json.dumps({
            "name": name, "branch": f"agents/{tree_of}", "head": head, "base": self.base_sha, "proof": "branch",
            "state": "removing", "started": OLD, "worktree": str(tree), "pruned": OLD}) + "\n")
        self._observe("E", "worker code plants a removing record")

    def converged(self) -> bool:
        return all(model.RECOVERABLE["Converges"](s) for s in self.c.candidates)

    def archives(self) -> list[dict]:
        return self.raw()["archive"]


@pytest.fixture
def worlds(tmp_path):
    made: list[World] = []

    def make(cfg: model.Config, names: tuple[str, ...] = ("w-a",), tag: str = "") -> World:
        made.append(World(tmp_path / f"{cfg.name}{tag}", cfg, names))
        return made[-1]
    yield make
    for world in made:
        world.stop_processes()


CORE = replace(model.CONFIGS["core"], name="conformance-core", env_budget=4, crash_budget=1, witnesses=())
FORCED = replace(model.CONFIGS["forced"], name="conformance-forced", env_budget=3, witnesses=())
LONE = replace(model.CONFIGS["lone"], name="conformance-lone", witnesses=())
START = replace(model.CONFIGS["start"], name="conformance-start", env_budget=4, crash_budget=1, witnesses=())
INTRUDER = replace(model.CONFIGS["intruder"], name="conformance-intruder", witnesses=())
TWO = replace(model.CONFIGS["two"], name="conformance-two", witnesses=())
PLANTED = replace(model.CONFIGS["planted"], name="conformance-planted", witnesses=())


def _lines(done: subprocess.CompletedProcess[str]) -> list[str]:
    return done.stdout.splitlines()


# --- conformance ---------------------------------------------------------------------------


def test_a_prune_killed_after_every_write_then_an_ordinary_prune_conforms_and_converges(worlds):
    """A prune of one pushed worker killed right after its n-th write, then an ordinary prune; n
    grows until a run finishes."""
    w = worlds(CORE)
    n = 1
    while True:
        w.reset()
        done = w.prune(kill_at=n)
        if done.returncode != -9:
            break
        rerun = w.prune()
        assert rerun.returncode == 0, rerun.stderr
        assert w.converged(), "\n".join(w.c.trace)
        assert not w.raw()["workers"]["w-a"]["tree"] and not w.raw()["workers"]["w-a"]["branch"]
        n += 1
    assert any(line.startswith("worker=w-a pruned=yes proof=branch ") for line in _lines(done)), done.stdout
    # The fetch's remote-tracking ref; begin: the staging directory, prune.json staged and replaced, the
    # rename; remove: the sessions, the snapshot store, the worktree, the branch, terminal.log, hc rm, four
    # copies and four unlinks of the evidence (brief, config, ledger, meta record), prune.json staged and
    # replaced (done).
    assert n - 1 == 21, "\n".join(w.c.trace)


def test_a_worker_changed_after_a_stopped_prune_is_kept_then_decided_afresh(worlds):
    w = worlds(CORE)
    # Killed once the archive is in place (the fetch, the staging directory, its record, the rename).
    assert w.prune(kill_on=("rename .w-a-", 1)).returncode == -9
    w.edit()
    assert "worker=w-a pruned=no reason=uncommitted-changes" in _lines(w.prune())
    w.reset()
    assert w.prune(kill_on=("rename .w-a-", 1)).returncode == -9
    w.person_commits()
    assert "worker=w-a pruned=no reason=head-moved" in _lines(w.prune())
    assert "worker=w-a pruned=no reason=not-on-gitlab" in _lines(w.prune())
    print("\n".join(w.c.trace))


def test_unknown_notes_hc_down_and_gitlab_gone_keep_the_worker(worlds):
    w = worlds(CORE)
    w.notes("w-a", "unknown")
    assert "worker=w-a pruned=no reason=advisor-notes-unknown" in _lines(w.prune())
    w.notes("w-a", "0")
    w.flag("hcdown", what="hc cannot list")
    assert w.prune().returncode == 2
    w.flag("hcdown", on=False, what="hc lists again")
    shutil.rmtree(w.root / "gitlab.git/refs/heads/agents")
    w._observe("E", "GitLab no longer answers")
    assert "worker=w-a pruned=no reason=not-on-gitlab" in _lines(w.prune())


def test_start_refuses_without_writing_then_a_pruned_name_starts_again(worlds):
    w = worlds(START)
    before = w.raw()
    for flag in ("disk-low", "disk-unreadable"):
        w.flag(flag)
        done = w.start()
        assert done.returncode == 2 and done.stderr.endswith("no worker was started\n"), done.stderr
        assert {**w.raw(), "flags": []} == before and not (w.root / "worktrees/.lock").exists()
        w.flag(flag, on=False, what="space freed")
    assert w.start().returncode == 0
    w.worker_ends()
    pruned = w.prune()
    assert any(line.startswith("worker=w-a pruned=yes proof=base ") for line in _lines(pruned)), pruned.stdout
    _next_second(w.archives()[0]["record"]["started"])
    assert w.start().returncode == 0  # the name starts again: no remote branch blocks it
    assert w.raw()["workers"]["w-a"]["term"] == "live"
    print("\n".join(w.c.trace))


@pytest.mark.parametrize("kill_on", ["link .w-a.", "write_text w-a.md", "write_text w-a.json", "git worktree add"])
def test_a_killed_start_conforms_and_an_ordinary_prune_clears_its_name(worlds, kill_on):
    """start killed right after its claim (the meta record linked into place), its brief, its config or its
    worktree; the next ordinary prune clears what it left (no worktree: at any age; a worktree at the base:
    proof base) and the same start runs again."""
    w = worlds(START, tag=kill_on.split()[-1].strip("."))
    assert w.start(kill_on=(kill_on, 1)).returncode == -9
    pruned = w.prune()
    proof = "base" if kill_on == "git worktree add" else "no-worktree"
    assert any(line.startswith(f"worker=w-a pruned=yes proof={proof} ") for line in _lines(pruned)), pruned.stdout
    assert w.converged(), "\n".join(w.c.trace)
    _next_second(w.archives()[-1]["record"]["started"])
    assert w.start().returncode == 0
    assert w.raw()["workers"]["w-a"]["term"] == "live"


def _next_second(stamp: str) -> None:
    """A started stamp has whole seconds: the next start is in a later one, as every real restart is."""
    while datetime.datetime.now(datetime.UTC).strftime("%Y-%m-%dT%H:%M:%SZ") == stamp:
        time.sleep(0.05)


def test_a_forced_prune_killed_after_every_write_of_begin_conforms(worlds):
    """prune --force killed after each write of begin() (the staging directory, forced.diff,
    untracked.tar.gz, commits.bundle, prune.json staged and replaced, the rename), then an ordinary
    prune, which keeps the dirty worker (a stopped forced removal is proven again, and without --force
    an edited tree stays), then prune --force again, which archives and removes it; remove()'s kill
    points are the ordinary prune's, above."""
    w = worlds(FORCED)
    for n in range(1, 8):
        w.reset()
        assert w.prune("--force", "w-a", kill_at=n).returncode == -9
        kept = w.prune()
        assert "worker=w-a pruned=no reason=uncommitted-changes" in _lines(kept), kept.stdout
        assert w.raw()["workers"]["w-a"]["tree"]
        assert w.prune("--force", "w-a").returncode == 0
        assert w.converged(), "\n".join(w.c.trace)
        done = [a for a in w.archives() if a["record"] and a["record"]["state"] == "done"]
        assert len(done) == 1 and done[0]["edits"] == 1 and done[0]["bundle"], w.archives()


def test_one_workers_failure_stops_no_other(worlds):
    w = worlds(TWO, names=("w-a", "w-b"))
    w.flag("sessions0", what="OpenCode cannot delete the sessions of w-a")
    done = w.prune()
    assert done.returncode == 1
    assert "worker=w-a pruned=no reason=failed" in _lines(done)
    assert any(line.startswith("worker=w-b pruned=yes ") for line in _lines(done))


# --- teeth: the real code with one step changed must fail on a named event ---------------------

HEAD_RECHECK = 'if git_out("-C", str(tree), "rev-parse", "--verify", "--quiet", "HEAD^{commit}") != record["head"]:'
CLEAN_RECHECK = 'if verdict.proof != "forced" and (status.returncode != 0 or status.stdout.strip()):'
NOTES_GATE = 'if notes != "0" and name not in self.forced:'
LIVE_GATE = 'if name in self.live or (tree.is_dir() and processes_in(tree)):'


def test_a_change_after_the_verdict_is_caught_by_removes_recheck(worlds):
    """An edit or a commit in the tree after the verdict, before remove() (injected right after begin's
    staging directory): remove's recheck keeps the worker and marks its record abandoned."""
    w = worlds(CORE)
    for action, reason in (("write", "uncommitted-changes"), ("commit", "head-moved")):
        w.reset()
        done = w.prune(inject=(("mkdir .w-a-", 1, action, "w-a"),))
        assert f"worker=w-a pruned=no reason={reason}" in _lines(done), done.stdout
        assert [a["record"]["state"] for a in w.archives()] == [f"abandoned-{reason}"]
        assert w.raw()["workers"]["w-a"]["sessions"] and w.raw()["workers"]["w-a"]["tree"]


def test_a_remove_without_its_head_recheck_does_not_conform(worlds):
    w = worlds(CORE)
    with pytest.raises(Disagreement, match="^mfr-opencode session delete ses_wa: "):
        w.prune(inject=(("mkdir .w-a-", 1, "commit", "w-a"),), mutants=((HEAD_RECHECK, "if False:"),))


def test_a_remove_without_its_clean_tree_recheck_does_not_conform(worlds):
    w = worlds(CORE)
    with pytest.raises(Disagreement, match="^mfr-opencode session delete ses_wa: "):
        w.prune(inject=(("mkdir .w-a-", 1, "write", "w-a"),), mutants=((CLEAN_RECHECK, "if False:"),))


def test_a_prune_reading_unknown_notes_as_none_does_not_conform(worlds):
    w = worlds(CORE)
    w.notes("w-a", "unknown")
    with pytest.raises(Disagreement, match="^mfr-gitlab fetch --ref agents/w-a: "):
        w.prune(mutants=((NOTES_GATE, 'if notes not in ("0", "unknown") and name not in self.forced:'),))


def test_a_prune_ignoring_live_terminals_does_not_conform(worlds):
    w = worlds(START)
    assert w.start().returncode == 0
    with pytest.raises(Disagreement, match="^mkdir "):
        w.prune(mutants=((LIVE_GATE, "if tree.is_dir() and processes_in(tree):"),))


# --- paths the model pins as violations: the real code takes them, step by step as the model ----------
# (Config.expected); the real-code pins of these defects live outside the unit lane.


def _reached(w: World, label: str) -> bool:
    """Some model path the recorder kept (silent steps included) took this step."""
    return any(label in path for path in w.c.candidates.values())


def test_a_prune_killed_in_begin_resumes_into_its_staging_directory_as_the_model_does(worlds):
    w = worlds(CORE)
    assert w.prune(kill_on=("mkdir .w-a-", 1)).returncode == -9  # right after the staging directory
    assert w.prune().returncode == 0 and w.converged()
    w.reset()
    assert w.prune(kill_on=("replace .prune.json", 1)).returncode == -9  # ... and after its prune.json (removing)
    assert w.prune().returncode == 0 and w.converged()
    assert any(s.arch and s.arch[0].hidden and s.arch[0].state == "done" for s in w.c.candidates)


def test_a_resumed_forced_prune_keeps_or_archives_a_late_edit(worlds):
    """A forced removal killed once its archive is in place, then an edit in the tree: an ordinary prune
    proves the worker again and keeps it; a forced one supersedes the stopped removal and archives both
    edits before it removes the tree."""
    w = worlds(FORCED)
    assert w.prune("--force", "w-a", kill_on=("rename .w-a-", 1)).returncode == -9  # the archive is in place
    w.edit()
    assert "worker=w-a pruned=no reason=uncommitted-changes" in _lines(w.prune())
    assert w.raw()["workers"]["w-a"]["edits"] == 2 and w.raw()["workers"]["w-a"]["sessions"]
    assert [a["record"]["state"] for a in w.archives()] == ["abandoned-uncommitted-changes"]
    w.reset()
    assert w.prune("--force", "w-a", kill_on=("rename .w-a-", 1)).returncode == -9
    w.edit()
    assert w.prune("--force", "w-a").returncode == 0
    states = sorted((a["record"]["state"], a["edits"]) for a in w.archives())
    assert states == [("abandoned-superseded", 1), ("done", 2)], w.archives()
    assert _reached(w, "P: w0's stopped removal superseded; remove w0 (proof forced)"), "\n".join(w.c.trace)


def test_a_forced_prune_with_a_failing_bundle_removes_nothing(worlds):
    w = worlds(FORCED)
    w.flag("bundle", what="git bundle fails")
    failed = w.prune("--force", "w-a")
    assert failed.returncode == 1 and "worker=w-a pruned=no reason=failed" in _lines(failed)
    assert _reached(w, "P: git bundle of w0 fails; the staging directory goes; failed"), "\n".join(w.c.trace)
    raw = w.raw()
    assert raw["archive"] == [] and raw["workers"]["w-a"]["tree"] and raw["workers"]["w-a"]["branch"]
    assert w.converged()


def test_a_failing_or_killed_start_leaves_a_name_that_starts_again(worlds):
    w = worlds(START)
    w.flag("worktree", what="the worktree step fails")
    assert w.start().returncode == 1
    assert w.raw()["workers"]["w-a"]["started"] is None and not w.raw()["workers"]["w-a"]["brief"]
    _next_second(datetime.datetime.now(datetime.UTC).strftime("%Y-%m-%dT%H:%M:%SZ"))
    assert w.start().returncode == 1  # not refused as already started: the same step fails again
    w.reset()
    assert w.start(kill_on=("write_text w-a.md", 1)).returncode == -9  # after the claim and the brief
    w.prune()
    _next_second(w.archives()[-1]["record"]["started"])
    assert w.start().returncode == 0


@pytest.mark.parametrize("late", ["process", "process and file"])
def test_a_process_entering_the_tree_after_the_recheck_conforms(worlds, late):
    w = worlds(INTRUDER, tag=late[-4:])
    inject = [("git status", 2, "process", "w-a")] + ([("git status", 2, "write", "w-a")] if "file" in late else [])
    w.prune(inject=tuple(inject))  # the verdict's git status, then the recheck's
    assert _reached(w, "P: delete the sessions of w0")
    assert _reached(w, "P: git refuses to remove w0's tree; record abandoned" if "file" in late
                    else "P: git worktree remove w0's tree"), "\n".join(w.c.trace)


def test_a_planted_record_touches_only_its_own_name(worlds):
    w = worlds(PLANTED, names=("w-a", "w-b"))
    w.plant("w-b", "w-a")
    w.prune()
    assert _reached(w, "P: keep w0 (running)") and _reached(w, "P: resume the removal of w1 (proof branch)")
    raw = w.raw()
    assert raw["workers"]["w-a"]["tree"] and raw["workers"]["w-a"]["branch"] and raw["workers"]["w-a"]["sessions"]
    assert w.converged(), "\n".join(w.c.trace)


# --- a stopped removal with only its branch left, and a name started again after a stopped removal -------


def test_a_restart_after_gitlab_deleted_the_branch_supersedes_the_old_removal(worlds):
    """A prune killed after it unlinked the meta record; GitLab deletes the branch, so start removes the
    stale tracking ref and the name starts again; the next prune, which keeps the new worker, marks the old
    record superseded, so no removal stays unfinished."""
    w = worlds(CORE)
    assert w.prune(kill_on=("unlink w-a.meta.json", 1)).returncode == -9
    _git(w.root / "repo", "push", "-q", str(w.root / "gitlab.git"), "main")  # GitLab answers for main
    shutil.rmtree(w.root / "gitlab.git/refs/heads/agents")
    w._observe("E", "GitLab no longer answers")
    assert w.raw()["workers"]["w-a"]["track"] is not None
    assert w.start().returncode == 0
    raw = w.raw()["workers"]["w-a"]
    assert raw["track"] is None and raw["term"] == "live"
    assert _reached(w, "S: GitLab no longer holds agents/w0: its stale tracking ref goes"), "\n".join(w.c.trace)
    w.worker_ends()
    w.edit()
    assert "worker=w-a pruned=no reason=uncommitted-changes" in _lines(w.prune())
    assert [a["record"]["state"] for a in w.archives()] == ["abandoned-superseded"]
    assert _reached(w, "P: w0's stopped removal of an earlier start abandoned (superseded)"), "\n".join(w.c.trace)
    assert w.converged(), "\n".join(w.c.trace)
    assert w.raw()["workers"]["w-a"]["tree"] and w.raw()["workers"]["w-a"]["sessions"]


def test_a_prune_killed_between_the_tree_and_the_branch_bundles_a_branch_gitlab_deleted(worlds):
    """A prune killed after git worktree remove, then GitLab deletes the branch: the resumed removal
    bundles the branch into its archive before it deletes it, killed after each of its writes too, and
    the name starts again."""
    w = worlds(replace(CORE, name="conformance-core-2", crash_budget=2))
    n = 1
    while True:
        w.reset()
        assert w.prune(kill_on=("git worktree remove", 1)).returncode == -9
        _git(w.root / "repo", "push", "-q", str(w.root / "gitlab.git"), "main")  # GitLab answers for main
        shutil.rmtree(w.root / "gitlab.git/refs/heads/agents")
        w._observe("E", "GitLab no longer answers")
        done = w.prune(kill_at=n)
        if done.returncode != -9:
            break
        assert w.prune().returncode == 0
        assert w.converged(), "\n".join(w.c.trace)
        assert not w.raw()["workers"]["w-a"]["branch"]
        n += 1
    assert any(line.startswith("worker=w-a pruned=yes proof=branch ") for line in _lines(done)), done.stdout
    assert _reached(w, "P: commits.bundle of w0 into its archive"), "\n".join(w.c.trace)
    assert w.converged(), "\n".join(w.c.trace)
    (archive,) = w.archives()
    assert archive["record"]["state"] == "done" and w.commits[archive["bundle"]] == 1, archive
    assert not any(".commits.bundle." in f for f in archive["files"]), archive["files"]
    raw = w.raw()["workers"]["w-a"]
    assert not raw["tree"] and not raw["branch"] and raw["started"] is None
    assert w.start().returncode == 0
    assert w.raw()["workers"]["w-a"]["term"] == "live"


def test_a_forced_prune_of_a_branch_without_its_worktree_conforms_and_frees_the_name(worlds):
    """A name whose worktree went and whose branch holds a commit GitLab lacks: an ordinary prune keeps
    it; prune --force, killed after each of its writes, archives the branch alone and removes it, and
    the name starts again."""
    w = worlds(LONE)
    assert "worker=w-a pruned=no reason=not-on-its-branch" in _lines(w.prune())
    n = 1
    while True:
        w.reset()
        done = w.prune("--force", "w-a", kill_at=n)
        if done.returncode != -9:
            break
        assert w.prune("--force", "w-a").returncode == 0
        assert w.converged(), "\n".join(w.c.trace)
        assert not w.raw()["workers"]["w-a"]["branch"]
        n += 1
    assert any(line.startswith("worker=w-a pruned=yes proof=forced ") for line in _lines(done)), done.stdout
    (archive,) = w.archives()
    assert archive["record"]["state"] == "done" and w.commits[archive["bundle"]] == 1, archive
    assert archive["edits"] is None and "forced.diff" not in archive["files"], archive
    assert w.start().returncode == 0
    assert w.raw()["workers"]["w-a"]["term"] == "live"
