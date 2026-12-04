"""Trace conformance of the real gap release import against its model
(tests/specs/gap_import.py; the recorder pattern of tests/specs/conformance.py).

Recording. The test runs the real `scripts/gap/import_release.sh` on the
throwaway repositories of tests/test_gap_import_release.py with wrappers first
on its PATH: `git`, and `rm`, `mv` and `mkdir` when an argument is `$R`
or the marker. Each wrapper runs the real tool, keeps its exit code, then
appends a raw snapshot to a log: the fork's refs, HEAD, the operation in
progress, `git status`, the stash list, the import branch's last reflog
entry, the marker, the `$R` files, and the GitLab stand-in's main (read with
GIT_OPTIONAL_LOCKS=0). The test takes the same snapshot after each of its own
environment actions. A crash is `kill -KILL` of the run's process group right
after the n-th snapshot that differs from the one before. No product code
changes.

Projection (from stored content, never from the script's output): the import
branch's first-parent commits above origin/main, classified by message
(revert, the ledger cut, the merge, a pick, the re-applied sections, an
operator commit); its tree as the newest release it contains, the patches
whose changed line it holds that this release lacks, and the unledgered
line; the exact headings of its ledger; `script_made` read as the script
reads it; HEAD; the operation in progress (a cherry-pick with nothing in
`git status` is the empty pick); a staged ledger; the operator's edit; the
stash as the set of what its entries hold (the operator's edit, the script's
own state; entries are not counted); the operator commits on kept branches; the marker (origin/main
version, whether its tip is the branch tip); `reapplied.txt`,
`issue-notes.txt` and whether both diffs exist; and main's version. Not
projected: the run, the bundle, `all.txt`, untracked files, the printed text.

Matching. An event whose projection is unchanged stutters. Otherwise it is
explained by the acting actor's silent steps, then any number of the three
appends the script makes with shell redirection, which no wrapper sees
(`reapplied`, `set-aside` and the issue note), then one model step whose
target equals the observation and that the event's command makes (`MADE_BY`:
a stash step only on `git stash`, an abort only on its `--abort`); every step
must keep the invariants and step invariants. A run's end needs a model path to an idle state through silent
steps whose last step is the outcome the script printed: IMPORT READY, a
STOP, or for a killed run a crash step (or no write at all).

Not recorded: no world has a wide patch, so step 6's note for a path
upstream absorbed (a fourth append to `issue-notes.txt`, which this
projection would read as a set-aside note) and the dropped path line are
never seen; no world reaches step 3's heading or path-line refusals or the
step-7 content proof's stop.
"""

from __future__ import annotations

import shutil
import subprocess
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from tests.specs import gap_import as model
from tests.specs.checker import STEP, Step
from tests.specs.conformance import Disagreement
from tests.specs.gap_import import OWN_CONFLICT, READY_LABELS, Config, Files, State

Proj = tuple[Any, ...]
GIT_BIN = shutil.which("git") or "git"
UNSEEN = ("R: record patch ", "R: write the issue note of patch ")  # appends by shell redirection
# The wrapped command that makes each model step (by label prefix).
MADE_BY = (
    ("R: stash the", "git stash"), ("R: abort the merge", "git merge"), ("R: abort the revert", "git revert"),
    ("R: abort the pick", "git cherry-pick"), ("R: detach at", "git switch"), ("R: delete the script's", "git branch"),
    ("R: keep the branch", "git branch"), ("R: remove the marker", "rm"), ("R: remove $R", "rm"),
    ("R: verify and unpack", "mkdir"), ("R: parse the ledger", "git switch"), ("R: revert patch", "git revert"),
    ("R: STOP: cannot set aside", "git revert"), ("R: stage the", "git add"), ("R: commit the", "git commit"),
    ("R: merge release", "git merge"), ("R: STOP: merge conflict", "git merge"),
    ("R: cherry-pick patch", "git cherry-pick"), ("R: abort the cherry-pick", "git cherry-pick"),
    ("R: write the two diffs", "git diff"), ("R: write the marker", "mv"),
)


def made_by(label: str) -> str | None:
    return next((event for prefix, event in MADE_BY if label.startswith(prefix)), None)

SNAP = r"""#!/bin/sh
# One raw snapshot of the fork, appended to $CONF_LOG; $1 names the event.
unset GIT_DIR GIT_WORK_TREE GIT_INDEX_FILE GIT_OBJECT_DIRECTORY
export GIT_OPTIONAL_LOCKS=0 LC_ALL=C
g() { "$CONF_GIT" -C "$CONF_FORK" "$@"; }
dir=$(g rev-parse --absolute-git-dir)
block=$(
    g for-each-ref --format='ref %(refname) %(objectname)'
    printf 'head %s %s\n' "$(g symbolic-ref -q HEAD || echo -)" "$(g rev-parse -q --verify HEAD || echo -)"
    printf 'lost %s\n' "$(g rev-list -n 1 HEAD --not --branches --remotes --tags 2>/dev/null)"
    for n in MERGE_HEAD REVERT_HEAD CHERRY_PICK_HEAD; do [ ! -f "$dir/$n" ] || echo "inprog $n"; done
    for d in rebase-merge rebase-apply; do [ ! -d "$dir/$d" ] || echo "inprog REBASE"; done
    g status --porcelain | sed 's/^/status /'
    g log -g --format='stash %H' refs/stash -- 2>/dev/null
    g reflog show -n 1 --format='reflog %H %gs' "refs/heads/import/$CONF_SHA" -- 2>/dev/null
    [ ! -f "$dir/import-release-$CONF_SHA" ] || sed 's/^/mark /' "$dir/import-release-$CONF_SHA"
    if [ -d "$CONF_R" ]; then
        echo files
        for f in reapplied.txt issue-notes.txt; do [ ! -f "$CONF_R/$f" ] || sed "s/^/$f /" "$CONF_R/$f"; done
        for f in env-keys.diff release-notes.diff; do [ ! -f "$CONF_R/$f" ] || echo "file $f"; done
    fi
    printf 'main %s\n' "$("$CONF_GIT" -C "$CONF_BARE" rev-parse -q --verify refs/heads/main)"
)
printf '@@ %s\n%s\n' "$1" "$block" >> "$CONF_LOG"
# A crash right after the n-th snapshot that differs from the one before
# (counting only events named $CONF_CRASH_ON when it is set).
if [ "$block" != "$(cat "$CONF_LAST" 2>/dev/null)" ]; then
    printf '%s\n' "$block" > "$CONF_LAST"
    if [ -z "${CONF_CRASH_ON:-}" ] || [ "$1" = "$CONF_CRASH_ON" ]; then
        n=$(($(cat "$CONF_COUNT" 2>/dev/null || echo 0) + 1))
        echo "$n" > "$CONF_COUNT"
        [ "$n" != "${CONF_CRASH_AT:-0}" ] || kill -KILL 0
    fi
fi
"""

GIT = """#!/bin/sh
"{real}" "$@"
rc=$?
sub=$1
[ "$sub" != -C ] || sub=$3
sh "$CONF_SNAP" "git $sub"
exit $rc
"""

FILE_TOOL = """#!/bin/sh
"{real}" "$@"
rc=$?
for arg in "$@"; do
    case "$arg" in "$CONF_R"|"$CONF_MARK"*) sh "$CONF_SNAP" "{tool}"; break ;; esac
done
exit $rc
"""


@dataclass(frozen=True)
class Patch:
    issue: int  # GL#<issue>; the commit subject is "GL#<issue>"
    path: str
    line: str  # the line the patch writes


@dataclass(frozen=True)
class Raw:
    what: str
    lines: tuple[str, ...]

    def values(self, key: str) -> list[str]:
        return [line[len(key) + 1:] for line in self.lines if line.startswith(key + " ")]


def project(s: State) -> Proj:
    b = s.branch
    view = None if b is None else (b.commits, b.tree.rel, model.content(s, b.tree).eff, b.tree.stray,
                                   tuple(e.patch for e in b.ledger), b.script_tip)
    mark = None if s.mark is None else (s.mark[0], s.mark[1] == b)
    return (view, s.head, s.inprog, s.staged, s.dirty, s.stash, s.kept, mark, s.files, s.main.ver)


@dataclass
class Projector:
    """Reads one raw snapshot as the model's observable state."""

    fork: Path
    sha: str  # the release being imported
    releases: tuple[str, ...]  # release i is the model's release i
    patches: tuple[Patch, ...]  # the model's patch p, in ledger order
    stray: tuple[str, str] | None  # path and line of the unledgered change
    edit: str  # the path the operator edits
    mains: list[str] = field(default_factory=list)

    def git(self, *args: str) -> str:
        return subprocess.run([GIT_BIN, "-C", str(self.fork), *args], check=True, capture_output=True,
                              text=True, env={"GIT_OPTIONAL_LOCKS": "0", "PATH": "/usr/bin:/bin"}).stdout

    def _ancestor(self, a: str, b: str) -> bool:
        return subprocess.run([GIT_BIN, "-C", str(self.fork), "merge-base", "--is-ancestor", a, b],
                              capture_output=True, check=False).returncode == 0

    def _lines(self, rev: str, path: str) -> list[str]:
        shown = subprocess.run([GIT_BIN, "-C", str(self.fork), "show", f"{rev}:{path}"], capture_output=True,
                               text=True, check=False, env={"GIT_OPTIONAL_LOCKS": "0", "PATH": "/usr/bin:/bin"})
        return shown.stdout.splitlines() if shown.returncode == 0 else []

    def _patch(self, issue: str) -> int:
        for p, patch in enumerate(self.patches):
            if f"GL#{patch.issue}" == issue:
                return p
        raise Disagreement(f"unknown ledger issue {issue}")

    def _commit(self, subject: str) -> tuple[str, int]:
        subjects = {f"GL#{patch.issue}": p for p, patch in enumerate(self.patches)}
        if subject.startswith('Revert "') and subject[8:-1] in subjects:
            return ("revert", subjects[subject[8:-1]])
        if subject.startswith("Set aside gap patches before importing "):
            return ("aside", 0)
        if subject.startswith("Import upstream release "):
            return ("merge", self.releases.index(subject.split()[-1]))
        if subject.startswith("Re-apply gap patches after importing "):
            return ("reapply", 0)
        if subject in subjects:
            return ("pick", subjects[subject])
        if subject == "Operator commit":
            return ("op", model.UNFINISHED_COMMIT)
        raise Disagreement(f"a commit the model has no kind for: {subject!r}")

    def _branch(self, raw: Raw, refs: dict[str, str]) -> Proj | None:
        tip = refs.get(f"refs/heads/import/{self.sha}")
        if tip is None:
            return None
        base = refs["refs/remotes/origin/main"]
        log = self.git("log", "--first-parent", "--reverse", "--format=%s", tip, f"^{base}").splitlines()
        commits = tuple(self._commit(subject) for subject in log)
        rel = max(i for i, r in enumerate(self.releases) if self._ancestor(r, tip))
        eff = frozenset(p for p, patch in enumerate(self.patches)
                        if patch.line in self._lines(tip, patch.path)
                        and patch.line not in self._lines(self.releases[rel], patch.path))
        stray = self.stray is not None and self.stray[1] in self._lines(tip, self.stray[0])
        ledger = tuple(self._patch(line.split()[1]) for line in self._lines(tip, "gap/patches.md")
                       if line.startswith("## "))
        reflog = (raw.values("reflog") or [""])[0]
        script_tip = self._ancestor(tip, base) or reflog.startswith(f"{tip} import_release {self.sha}: ")
        return (commits, rel, eff, stray, ledger, script_tip)

    def _version(self, main: str) -> int:
        if main not in self.mains:
            self.mains.append(main)
        return self.mains.index(main)

    def __call__(self, raw: Raw) -> Proj:
        refs = {ref: sha for sha, ref in (line.split(" ", 1)[::-1] for line in raw.values("ref"))}
        symbolic, head_sha = raw.values("head")[0].split()
        if symbolic == f"refs/heads/import/{self.sha}":
            head = "branch"
        elif symbolic != "-":
            head = "other"
        elif raw.values("lost")[0].strip():
            head = "lost"
        else:
            head = "base" if head_sha == refs.get("refs/remotes/origin/main") else "other"
        status = [line[3:] for line in raw.values("status")]
        names = set(raw.values("inprog"))
        inprog = ("merge" if "MERGE_HEAD" in names else "revert" if "REVERT_HEAD" in names
                  else ("pick" if set(status) - {self.edit} else "pick-empty") if "CHERRY_PICK_HEAD" in names
                  else "rebase" if "REBASE" in names else None)
        staged = inprog is None and "gap/patches.md" in status
        dirty = frozenset({"e"}) if self.edit in status else frozenset()
        stash: set[str] = set()
        for entry in raw.values("stash"):
            paths = set(self.git("diff", "--name-only", f"{entry}^1", entry).split())
            stash |= {"e"} if self.edit in paths else set()
            stash |= {OWN_CONFLICT} if paths - {self.edit} else set()
        kept: set[str] = set()
        for ref, tip in refs.items():
            if ref.startswith(f"refs/heads/import/{self.sha}-"):
                base = refs["refs/remotes/origin/main"]
                for subject in self.git("log", "--first-parent", "--format=%s", tip, f"^{base}").splitlines():
                    kind, n = self._commit(subject)
                    if kind == "op":
                        kept.add(f"c{n}")
        branch = self._branch(raw, refs)
        marks = dict(line.split(" ", 1) for line in raw.values("mark"))
        mark = None if not marks else (self._version(marks["base"]),
                                       marks["tip"] == refs.get(f"refs/heads/import/{self.sha}"))
        files = None
        if "files" in raw.lines:
            rows = tuple((kind, self._patch(issue)) for kind, issue, *_ in
                         (line.split() for line in raw.values("reapplied.txt")))
            notes = tuple(self._patch(line.split()[0]) for line in raw.values("issue-notes.txt"))
            files = Files(rows, notes, set(raw.values("file")) == {"env-keys.diff", "release-notes.diff"})
        main = self._version(raw.values("main")[0])
        return (branch, head, inprog, staged, dirty, frozenset(stash), frozenset(kept), mark, files, main)


def parse(text: str) -> list[Raw]:
    blocks: list[tuple[str, list[str]]] = []
    for line in text.splitlines():
        if line.startswith("@@ "):
            blocks.append((line[3:], []))
        else:
            blocks[-1][1].append(line)
    return [Raw(what, tuple(lines)) for what, lines in blocks]


@dataclass
class Conformance:
    cfg: Config
    proj: Projector
    candidates: dict[State, tuple[str, ...]] = field(default_factory=dict)
    last: Proj | None = None
    actor: str = "ENV"
    trace: list[str] = field(default_factory=list)
    events: int = 0

    def start(self, raw: Raw, fates: tuple[tuple[str, ...], ...]) -> None:
        self.last = self.proj(raw)
        self.candidates = {s: () for s in model.initial(self.cfg) if s.fates == fates and project(s) == self.last}
        if not self.candidates:
            raise Disagreement(f"start: stored {self.last} is no initial state of the model")

    def _steps(self, s: State) -> Iterator[Step[State]]:
        if self.actor == "R":
            yield from (st for st in model.run_steps(self.cfg, s) if st.kind == STEP)
        else:
            yield from model.environment(self.cfg, s)

    def _check(self, s: State, step: Step[State]) -> str | None:
        for name, judge in model.TRANSITIONS.items():
            if not judge(s, step):
                return name
        for name, holds in model.INVARIANTS.items():
            if not holds(step.target):
                return name
        return None

    def _fail(self, what: str, obs: Proj | None, why: list[str]) -> None:
        sample = sorted(self.candidates.values(), key=len)[:1]
        raise Disagreement(f"{what} (actor {self.actor}, event {self.events})\n"
                           f"  observed: {obs}\n  before:   {self.last}\n"
                           f"  model path: {' / '.join(sample[0][-6:]) if sample else '-'}\n"
                           f"  rejected: {'; '.join(why[:6]) or 'no step of this actor produces it'}")

    def event(self, raw: Raw) -> None:
        self.events += 1
        obs = self.proj(raw)
        if obs == self.last:
            return
        matched: dict[State, tuple[str, ...]] = {}
        new: dict[State, tuple[str, ...]] = {}  # the steps this event explains
        why: list[str] = []
        todo = [(s, path, len(path)) for s, path in self.candidates.items()]
        seen = set(self.candidates)
        while todo:
            s, path, start = todo.pop()
            for step in self._steps(s):
                target = project(step.target)
                broken = self._check(s, step)
                label = (*path, step.label)
                maker = made_by(step.label) if self.actor == "R" else None
                if target == obs:
                    if broken:
                        why.append(f"{step.label} breaks {broken}")
                    elif maker is not None and maker != raw.what:
                        why.append(f"{step.label} is made by {maker}")
                    elif step.target not in matched:
                        matched[step.target], new[step.target] = label, label[start:]
                elif (target == project(s) or (self.actor == "R" and step.label.startswith(UNSEEN))) \
                        and not broken and step.target not in seen:
                    seen.add(step.target)
                    todo.append((step.target, label, start))
        if not matched:
            self._fail(f"{raw.what}: the model has no step to the observed state", obs, why)
        self.candidates, self.last = matched, obs
        self.trace.append(f"{self.actor} {raw.what} ~ {' / '.join(min((len(v), v) for v in new.values())[1])}")

    def end(self, outcome: str) -> None:
        """outcome: "ready", "stop" or "crash" (the run was killed)."""
        done: dict[State, tuple[str, ...]] = {}
        for s, path in self.candidates.items():
            if outcome == "crash" and not path:
                done.setdefault(s, path)  # killed before anything the model sees changed
            elif s.run is None and path and self._outcome(path[-1]) == outcome:
                done.setdefault(s, path)  # the matched step ended the run
        reach = dict(self.candidates)
        todo = list(reach.items())
        while todo:
            s, path = todo.pop()
            if outcome == "crash":
                for step in model.crash(self.cfg, s):
                    if self._check(s, step) is None:
                        done.setdefault(step.target, (*path, step.label))
            for step in model.run_steps(self.cfg, s):
                if step.kind != STEP or project(step.target) != project(s) or self._check(s, step) is not None:
                    continue
                if step.target.run is None:  # the run ends here (the no-op returns to its own state)
                    if self._outcome(step.label) == outcome:
                        done.setdefault(step.target, (*path, step.label))
                elif step.target not in reach:
                    reach[step.target] = (*path, step.label)
                    todo.append((step.target, reach[step.target]))
        if not done:
            self._fail(f"run ended ({outcome}) where the model cannot", self.last, [])
        self.candidates = done
        self.trace.append(f"R {outcome}")

    @staticmethod
    def _outcome(label: str) -> str:
        return "ready" if label in READY_LABELS else "stop" if label.startswith("R: STOP:") else ""

    def converged(self) -> bool:
        return bool(self.candidates) and all(model.converged(s) for s in self.candidates)


@dataclass
class Recorder:
    """Wrappers, the log and the replay for one world."""

    root: Path
    fork: Path
    bare: Path
    sha: str
    releases_dir: Path
    conformance: Conformance
    offset: int = 0

    def __post_init__(self) -> None:
        self.dir = self.root / "conformance"
        self.bin = self.dir / "bin"
        self.bin.mkdir(parents=True)
        self.log = self.dir / "events.log"
        (self.dir / "snap.sh").write_text(SNAP)
        real = {tool: shutil.which(tool) or tool for tool in ("git", "rm", "mv", "mkdir")}
        (self.bin / "git").write_text(GIT.format(real=real["git"]))
        for tool in ("rm", "mv", "mkdir"):
            (self.bin / tool).write_text(FILE_TOOL.format(real=real[tool], tool=tool))
        for wrapper in self.bin.iterdir():
            wrapper.chmod(0o755)
        self.real_git = GIT_BIN
        self.mark = subprocess.run([self.real_git, "-C", str(self.fork), "rev-parse", "--absolute-git-dir"],
                                   capture_output=True, text=True, check=True).stdout.strip() + f"/import-release-{self.sha}"

    def env(self, crash_at: int | None = None, crash_on: str = "") -> dict[str, str]:
        (self.dir / "count").unlink(missing_ok=True)
        return {"CONF_SNAP": str(self.dir / "snap.sh"), "CONF_LOG": str(self.log), "CONF_GIT": self.real_git,
                "CONF_FORK": str(self.fork), "CONF_BARE": str(self.bare), "CONF_SHA": self.sha,
                "CONF_R": str(self.releases_dir / self.sha), "CONF_MARK": self.mark,
                "CONF_LAST": str(self.dir / "last"), "CONF_COUNT": str(self.dir / "count"),
                "CONF_CRASH_AT": str(crash_at or 0), "CONF_CRASH_ON": crash_on}

    def snapshot(self, what: str) -> None:
        subprocess.run(["sh", str(self.dir / "snap.sh"), what], env={**self.env(), "PATH": "/usr/bin:/bin"},
                       check=True, capture_output=True)

    def _drain(self) -> list[Raw]:
        text = self.log.read_text() if self.log.exists() else ""
        blocks, self.offset = parse(text[self.offset:]), len(text)
        return blocks

    def start(self, fates: tuple[tuple[str, ...], ...]) -> None:
        self.snapshot("start")
        [raw] = self._drain()
        self.conformance.start(raw, fates)

    def environment(self, what: str) -> None:
        self.snapshot(what)
        c = self.conformance
        c.actor = "ENV"
        for raw in self._drain():
            c.event(raw)

    def run(self, launch: Callable[[str, dict[str, str]], subprocess.CompletedProcess[str]],
            crash_at: int | None = None, crash_on: str = "") -> subprocess.CompletedProcess[str]:
        result = launch(str(self.bin), self.env(crash_at, crash_on))
        self.snapshot("end-of-run reread")  # writes after the last wrapped call (the summary has none)
        c = self.conformance
        c.actor = "R"
        c.candidates = dict.fromkeys(c.candidates, ())  # labels of this run only
        try:
            for raw in self._drain():
                c.event(raw)
            last = (result.stdout.rstrip("\n").splitlines() or [""])[-1]
            c.end("crash" if result.returncode < 0 else "ready" if last == f"IMPORT READY {self.sha}" else "stop")
        finally:
            c.actor = "ENV"
        return result
