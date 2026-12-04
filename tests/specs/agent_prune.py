"""Executable model of prune beside live workers and start's free-space guard (the agents VM's
retention; the contract is docs/agents-vm.md#retention-and-disk).

What is modelled is one or two worker names under one worktrees directory: `mfr-agent-workers
prune` (`prune`, `Pruner`), `mfr-agent-workers start` (`start`), the worker a start launches,
and what the operator, GitLab, the advisor, hc and the disk do around them.

Actors and the code each step stands for
----------------------------------------
Prune `P` (one run; the operator starts a run, with or without `--force` for one name):
  prune     `work_lock(shared=False)` taken (a start holding it shared: no run), then
            `live_terminals` (`hc ls`): failing, the whole run refuses and removes nothing.
  verdict   `Pruner.verdict`: a `removing` record found by `Pruner.unfinished` (the last one in
            name order; it is dropped when the name's meta record names another start) resumes after
            the liveness check (`self.live`, `processes_in(worktrees/<name>)`); else the gates in
            order: meta record, advisor notes (`open_notes`: anything but "0" keeps), worktree,
            `--force`, clean tree (`git status`), base, `GitLab.holds` (`mfr-gitlab fetch`, which
            also moves `refs/remotes/origin/agents/<name>`). The age gate is not modelled.
  begin     `Pruner.begin`: the hidden staging directory `.<name>-<started>.<hex>`; for `--force`
            `forced.diff` and `untracked.tar.gz` (the uncommitted edits), then `git bundle` of the
            commits since the base (its exit code is not read); `write_record` (state removing);
            `os.rename` into place.
  remove    `Pruner.remove`: recheck (HEAD at the record's, and, unless forced, a clean tree: else
            the record is marked `abandoned-<reason>`); `delete_sessions`; the snapshot store;
            `git worktree remove` (without --force a dirty tree is refused: `abandoned-git-refused`);
            `update-ref -d` only at the recorded HEAD; `hc read` and `hc rm`; the evidence copied,
            then unlinked (the meta record last); the record `done`. remove() acts on the record's
            `worktree` and `branch`, not on worktrees/<name>.
  failure   `Refused` or `OSError` in begin or remove: `reason=failed`, the next name goes on.
  sweep     `Pruner.sweep` (handoff, controller ledgers, spool: nothing modelled), the lock released.
Start `S` (one name): `disk_guard` (`statvfs` of the worktrees and /: low or unreadable refuses
  before any write), `work_lock(shared=True)`, the name check (a worktree, brief or meta record;
  the remote-tracking branch holding commits the base lacks), `write_brief` (brief, then meta),
  `git worktree add` (the warm-up's and the worktree step's failure alike leave the brief and meta),
  `hc run` (the worker is live).
Worker `W<k>` (while its terminal is live; only a name's first start commits): commit and push,
  end (the terminal is finished, still listed by hc until `hc rm`).
Operator and platform `O` (ordinary): hc lists again, the advisor is back or a note is acknowledged,
  space is freed, a process in a tree ends.
Environment `E`: a person edits or commits in a tree (between prune runs, or by a process in the
  tree), a process starts in a tree, GitLab no longer answers the head, the advisor goes down or a
  note opens, hc cannot list, the disk fills or statvfs fails, `git bundle` fails (ENOSPC),
  OpenCode cannot delete a name's sessions (sticky), start's worktree step fails, worker code plants
  a `removing` record under /work/.mfr/archive naming another tree.
A crash (`kill -9`, an OOM kill) stops prune or start between two calls: what was written stays,
the fcntl lock is released, `begin`'s `except BaseException` cleanup does not run.

The contract's properties and the names that state them
- never remove a live worker's worktree or sessions (a live hc terminal or any process in the tree):
  `LiveWorkerKept`; and only a tree whose own verdict ran every gate: `GatesCheckedForTheRemovedTree`;
- never lose committed work: a deleted branch's head is the base, on GitLab (now or at the proof), or
  in the archive's bundle: `NoCommitsLost`;
- never lose uncommitted work: a removed tree's edits are none, or (forced) exactly what the archive
  holds: `NoEditsLost`; and without --force a dirty tree is never removed:
  `NoDirtyRemovalWithoutForce`; the sessions go only from the recorded HEAD and a clean (forced:
  archived) tree: `SessionsGoWithTheirTree`;
- unknown advisor notes are not none: `NotesKnownNone`;
- start and prune never run beside each other: `StartAndPruneExclusive`;
- start's disk guard is fail-closed and writes nothing when it refuses: `StartGuardFailClosed`;
- a prune stopped midway converges: `Converges` (recoverable), with its archive renamed into place:
  `ArchivesPlaced` (recoverable);
- a name can start again or is pruned (unless GitLab blocks it): `NameReusable` (recoverable);
- one worker's failure never stops the others: `OthersGoOn` (recoverable).

Abstractions (what the model cannot express)
- the age gate (every worker is old enough), the merge-request proof (only the branch fetch), the
  dry run, --compact, the sweep and the controller's forwarded prune are not modelled; heads are
  base, one commit and a second one; only a name's first start commits;
- the evidence (brief, config, ledger, notes, handoff) is the brief and the meta record; the archive's
  copies are one flag; `hc rm` removes a finished terminal only;
- a restart onto a local branch a kept removal left (`git worktree add -b` then fails) is not modelled:
  the model's restart creates the branch;
- `Pruner.unfinished` runs before the lock: a second prune refuses at the lock, so one run at a time;
- the in-run disk stop of `supervise` (it suppresses OSError: an unreadable filesystem keeps the
  worker running; the contract promises the stop on a reading under 2 GiB only) is not modelled.

Violations on main (pinned per configuration in `Config.expected`; the descriptions are there).
A change to a modelled step updates this model, its Broken flags and their tests in the same PR
(docs/testing.md, executable specs).
"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass, field, replace
from typing import NamedTuple

from tests.specs.checker import CRASH, ENV, Spec, Step


class W(NamedTuple):
    gen: int  # the start the brief and meta record belong to (0: never started)
    brief: bool  # .briefs/<name>.md (and its config)
    meta: bool  # .briefs/<name>.meta.json
    tree: bool  # worktrees/<name>
    head: int  # the tree's HEAD: 0 the base, 1 and 2 commits on it
    edits: int  # untracked or modified files in the tree (capped at 2)
    branch: int | None  # refs/heads/agents/<name>
    track: int | None  # refs/remotes/origin/agents/<name>, as the last fetch left it
    gl: int | None  # what GitLab's agents/<name> answers
    sessions: bool  # OpenCode sessions the ledger and the database tie to the tree
    snap: bool  # the tree's snapshot store
    term: str  # hc terminal: none | live | ended
    proc: bool  # a process (not the terminal's) has its cwd in the tree
    notes: str  # mfr-notes list --count: 0 | open | unknown


class Rec(NamedTuple):
    name: int
    gen: int  # the record's "started"
    hidden: bool  # still the staging directory .<name>-<started>.<hex>
    state: str  # staging (no prune.json) | removing | abandoned | done
    proof: str  # base | branch | forced
    head: int  # the recorded HEAD
    tree_of: int  # whose tree and branch the record's "worktree" and "branch" name
    edits: int | None  # forced: the edits forced.diff and untracked.tar.gz hold
    bundle: int | None  # forced: the head commits.bundle holds
    copied: bool  # the evidence copied into the archive
    held: int | None  # ghost: the head GitLab answered when the proof was read
    gated: bool  # ghost: written by a prune whose verdict ran every gate for this tree


class Pr(NamedTuple):
    phase: str
    names: tuple[int, ...]
    i: int
    live: frozenset[int]
    forced: int | None  # the --force name of this run
    rec: int | None  # the archive this removal acts on
    proof: str  # a fresh verdict's proof, until its record exists
    head: int
    held: int | None


class St(NamedTuple):
    name: int
    phase: str
    read: str  # what the disk guard read: ok | low | unreadable


class State(NamedTuple):
    ws: tuple[W, ...]
    arch: tuple[Rec, ...]
    pr: Pr | None
    st: St | None
    disk: str  # ok | low | unreadable
    hc_down: bool
    faults: frozenset[str]  # bundle | sessions<k> | worktree
    gens: int  # starts so far
    env: int
    kills: int


@dataclass(frozen=True)
class Config:
    name: str
    workers: int = 1
    initial: str = "pushed"  # pushed | ahead-dirty | fresh | live-base | two-pushed
    crashes: bool = True
    crash_budget: int = 1
    env_budget: int = 2
    force: bool = False  # the operator may run prune --force <name>
    starts: int = 2  # starts of a name the model allows in all
    edits_between: bool = False  # a person edits or commits in a tree between prune runs
    intruder: bool = False  # a process starts in a tree, and writes there, at any time
    gitlab_moves: bool = False
    notes_moves: bool = False
    hc_moves: bool = False
    disk_moves: bool = False
    bundle_fault: bool = False
    sessions_fault: bool = False  # sticky, on the first name only
    start_fault: bool = False
    planted: bool = False
    broken: frozenset[str] = frozenset()
    skip: frozenset[str] = frozenset()
    expected: tuple[tuple[str, str], ...] = ()
    witnesses: tuple[str, ...] = ()
    max_states: int = 200_000


LOCKED = ("check", "brief", "meta", "worktree", "hc")


def _w(**kw) -> W:
    base = W(1, True, True, True, 0, 0, 0, None, None, True, True, "ended", False, "0")
    return base._replace(**kw)


def initial(cfg: Config) -> State:
    """A worker started once and ended (pushed: one commit GitLab's branch holds; ahead-dirty: one
    commit GitLab lacks and an untracked file); fresh: a name never started; live-base: a live worker
    at its base beside a name never started (the planted record's)."""
    pushed = _w(head=1, branch=1, gl=1)
    ws = {
        "pushed": (pushed,),
        "ahead-dirty": (_w(head=1, branch=1, edits=1),),
        "fresh": (W(0, False, False, False, 0, 0, None, None, None, False, False, "none", False, "0"),),
        "live-base": (_w(term="live", snap=False), W(0, False, False, False, 0, 0, None, None, None, False, False,
                                                     "none", False, "0")),
        "two-pushed": (pushed, pushed),
    }[cfg.initial]
    gens = max(w.gen for w in ws)
    return State(ws, (), None, None, "ok", False, frozenset(), gens, 0, 0)


def _set(s: State, k: int, **kw) -> State:
    return s._replace(ws=s.ws[:k] + (s.ws[k]._replace(**kw),) + s.ws[k + 1:])


def _rec(s: State, i: int, **kw) -> State:
    return s._replace(arch=s.arch[:i] + (s.arch[i]._replace(**kw),) + s.arch[i + 1:])


def _pr(s: State, **kw) -> State:
    return s._replace(pr=s.pr._replace(**kw))


# --- the code's decisions (functions, so that a sensitivity probe can replace one) ----


def _pending(s: State, k: int) -> int | None:
    """`Pruner.unfinished`: every archive entry, hidden staging directories included, sorted by name
    (a hidden one first); the last `removing` record of the name wins."""
    found = [i for i, r in enumerate(s.arch) if r.name == k and r.state == "removing"]
    found.sort(key=lambda i: (not s.arch[i].hidden, i))
    return found[-1] if found else None


def _pending_seen(cfg: Config, s: State, k: int) -> int | None:
    return _pending(s, k)


def _live(cfg: Config, s: State, k: int, pr: Pr) -> bool:
    w = s.ws[k]
    return k in pr.live or (w.tree and w.proc)


def _notes_keep(cfg: Config, notes: str) -> bool:
    if "unknown_notes_as_none" in cfg.broken:
        return notes == "open"
    return notes != "0"


def _recheck_keeps(cfg: Config, s: State, r: Rec) -> str | None:
    t = s.ws[r.tree_of]
    if not t.tree:
        return None
    if t.head != r.head:
        return "head-moved"
    if r.proof != "forced" and t.edits and "no_clean_recheck" not in cfg.broken:
        return "uncommitted-changes"
    return None


def _git_removes(cfg: Config, s: State, r: Rec) -> bool:
    """`git worktree remove`: without --force it refuses modified and untracked files."""
    return r.proof == "forced" or not s.ws[r.tree_of].edits


def _guard_passes(cfg: Config, read: str) -> bool:
    return read == "ok"


def _lock_free_for_start(cfg: Config, s: State) -> bool:
    return s.pr is None


def verdict(cfg: Config, s: State, k: int) -> tuple[State, str | None, Pr | None]:
    """(state after the verdict's own writes, the keep reason or None, the prune's next pc)."""
    pr, w = s.pr, s.ws[k]
    p = _pending_seen(cfg, s, k)
    if p is not None and w.meta and s.arch[p].gen != w.gen:
        p = None  # the name was started again after that prune: another worker
    if _live(cfg, s, k, pr):
        return s, "running", None
    if p is not None:
        r = s.arch[p]
        return s, None, pr._replace(phase="recheck", rec=p, proof=r.proof, head=r.head, held=r.held)
    if not w.meta:
        return s, "age-unknown", None
    if _notes_keep(cfg, w.notes) and pr.forced != k:
        return s, "advisor-notes-unknown" if w.notes == "unknown" else "open-advisor-notes", None
    if not w.tree:
        return s, "not-on-its-branch", None
    if pr.forced == k:
        return s, None, pr._replace(phase="staging", rec=None, proof="forced", head=w.head, held=None)
    if w.edits:
        return s, "uncommitted-changes", None
    if w.head == 0:
        return s, None, pr._replace(phase="staging", rec=None, proof="base", head=0, held=None)
    if w.gl is not None:
        s = _set(s, k, track=w.gl)  # mfr-gitlab fetch moves the remote-tracking ref
    if w.gl == w.head:
        return s, None, s.pr._replace(phase="staging", rec=None, proof="branch", head=w.head, held=w.head)
    return s, "not-on-gitlab", None


# --- actors -------------------------------------------------------------------------


def _next(s: State) -> State:
    pr = s.pr
    if pr.i + 1 < len(pr.names):
        return _pr(s, phase="verdict", i=pr.i + 1, rec=None)
    return _pr(s, phase="sweep", rec=None)


def _names(s: State, forced: int | None) -> tuple[int, ...]:
    pending = {r.name for r in s.arch if r.state == "removing"}
    started = {k for k, w in enumerate(s.ws) if w.meta}
    return tuple(sorted(started | pending | ({forced} if forced is not None else set())))


def prune(cfg: Config, s: State) -> Iterator[Step[State]]:
    pr = s.pr
    if pr is None:
        if s.st is not None and s.st.phase in LOCKED:
            return  # work_lock refuses: a start holds it shared
        yield Step("P: prune", s._replace(pr=Pr("ls", (), 0, frozenset(), None, None, "", 0, None)))
        if cfg.force:
            for k in range(len(s.ws)):
                yield Step(f"P: prune --force w{k}", s._replace(pr=Pr("ls", (), 0, frozenset(), k, None, "", 0, None)))
        return
    if cfg.crashes and s.kills < cfg.crash_budget:
        yield Step("P: killed", s._replace(pr=None, kills=s.kills + 1), CRASH)
    ph = pr.phase
    if ph == "ls":
        if s.hc_down:
            yield Step("P: hc cannot list the terminals; nothing removed", s._replace(pr=None))
            return
        names = _names(s, pr.forced)
        live = frozenset(k for k, w in enumerate(s.ws) if w.term == "live")
        yield Step("P: hc ls", _pr(s, phase="verdict" if names else "sweep", names=names, live=live))
        return
    if ph == "sweep":
        yield Step("P: sweep; the lock released", s._replace(pr=None))
        return
    k = pr.names[pr.i]
    if ph == "verdict":
        s2, keep, nxt = verdict(cfg, s, k)
        if keep is not None:
            yield Step(f"P: keep w{k} ({keep})", _next(s2))
        elif nxt.phase == "recheck":
            yield Step(f"P: resume the removal of w{k}", s2._replace(pr=nxt))
        else:
            yield Step(f"P: remove w{k} (proof {nxt.proof})", s2._replace(pr=nxt))
        return
    if ph == "staging":
        w = s.ws[k]
        rec = Rec(k, w.gen, True, "staging", pr.proof, pr.head, k, None, None, False, pr.held, True)
        yield Step(f"P: staging directory for w{k}", _pr(s._replace(arch=(*s.arch, rec)), rec=len(s.arch),
                                                         phase="diff" if pr.proof == "forced" else "record"))
        return
    r = s.arch[pr.rec]
    t = r.tree_of
    if ph == "diff":
        yield Step(f"P: forced.diff and untracked.tar.gz of w{k}",
                   _pr(_rec(s, pr.rec, edits=s.ws[t].edits), phase="bundle"))
        return
    if ph == "bundle":
        if r.head == 0:
            yield Step(f"P: no commits since the base of w{k}", _pr(s, phase="record"))
        elif "bundle" in s.faults:
            yield Step(f"P: git bundle of w{k} fails; its exit code is not read", _pr(s, phase="record"))
        else:
            yield Step(f"P: commits.bundle of w{k}", _pr(_rec(s, pr.rec, bundle=r.head), phase="record"))
        return
    if ph == "record":
        yield Step(f"P: prune.json (removing) of w{k}", _pr(_rec(s, pr.rec, state="removing"), phase="rename"))
        return
    if ph == "rename":
        yield Step(f"P: the archive of w{k} renamed into place", _pr(_rec(s, pr.rec, hidden=False), phase="recheck"))
        return
    if ph == "recheck":
        reason = _recheck_keeps(cfg, s, r)
        if reason:
            yield Step(f"P: keep w{k} ({reason}); record abandoned", _next(_rec(s, pr.rec, state=f"abandoned-{reason}")))
        else:
            yield Step(f"P: recheck w{k}", _pr(s, phase="sessions"))
        return
    if ph == "sessions":
        if s.ws[k].sessions and f"sessions{k}" in s.faults:
            if "one_failure_stops_the_others" in cfg.broken:
                yield Step(f"P: OpenCode cannot delete the sessions of w{k}; the run stops", s._replace(pr=None))
            else:
                yield Step(f"P: OpenCode cannot delete the sessions of w{k}; failed", _next(s))
        else:
            yield Step(f"P: delete the sessions of w{k}", _pr(_set(s, k, sessions=False), phase="snapshot"))
        return
    if ph == "snapshot":
        yield Step(f"P: the snapshot store of w{t}'s tree", _pr(_set(s, t, snap=False), phase="worktree"))
        return
    if ph == "worktree":
        if not s.ws[t].tree:
            yield Step(f"P: w{t}'s tree already gone", _pr(s, phase="branch"))
        elif _git_removes(cfg, s, r):
            yield Step(f"P: git worktree remove w{t}'s tree", _pr(_set(s, t, tree=False, edits=0), phase="branch"))
        else:
            yield Step(f"P: git refuses to remove w{t}'s tree; record abandoned",
                       _next(_rec(s, pr.rec, state="abandoned-git-refused")))
        return
    if ph == "branch":
        if s.ws[t].branch == r.head:
            yield Step(f"P: delete agents/w{t} at the recorded head", _pr(_set(s, t, branch=None), phase="terminal"))
        else:
            yield Step(f"P: agents/w{t} not at the recorded head; kept", _pr(s, phase="terminal"))
        return
    if ph == "terminal":
        term = "none" if s.ws[k].term == "ended" else s.ws[k].term
        yield Step(f"P: hc read and hc rm w{k}", _pr(_set(s, k, term=term), phase="copy"))
        return
    if ph == "copy":
        copied = r.copied or s.ws[k].brief or s.ws[k].meta
        yield Step(f"P: copy the evidence of w{k}", _pr(_rec(s, pr.rec, copied=copied), phase="unlink"))
        return
    if ph == "unlink":
        yield Step(f"P: unlink the evidence of w{k} but its meta record", _pr(_set(s, k, brief=False), phase="unmeta"))
        return
    if ph == "unmeta":
        yield Step(f"P: unlink the meta record of w{k}", _pr(_set(s, k, meta=False), phase="done"))
        return
    if ph == "done":
        yield Step(f"P: prune.json (done) of w{k}", _next(_rec(s, pr.rec, state="done")))
        return
    raise AssertionError(ph)


def start(cfg: Config, s: State) -> Iterator[Step[State]]:
    st = s.st
    if st is None:
        if s.gens < cfg.starts:
            for k, w in enumerate(s.ws):
                if w.term != "live":
                    yield Step(f"S: start w{k}", s._replace(st=St(k, "guard", "")))
        return
    if cfg.crashes and s.kills < cfg.crash_budget:
        yield Step("S: killed", s._replace(st=None, kills=s.kills + 1), CRASH)
    k, w = st.name, s.ws[st.name]
    if st.phase == "guard":
        if _guard_passes(cfg, s.disk):
            yield Step("S: disk guard", s._replace(st=st._replace(phase="lock", read=s.disk)))
        else:
            yield Step(f"S: refused: free space {s.disk}; nothing written", s._replace(st=None))
    elif st.phase == "lock":
        if _lock_free_for_start(cfg, s):
            yield Step("S: lock (shared)", s._replace(st=st._replace(phase="check")))
        else:
            yield Step("S: refused: a prune holds the lock", s._replace(st=None))
    elif st.phase == "check":
        if w.brief or w.meta or w.tree:
            yield Step(f"S: refused: w{k} was already started here", s._replace(st=None))
        elif w.track not in (None, 0):
            yield Step(f"S: refused: agents/w{k} on GitLab holds commits the base lacks", s._replace(st=None))
        else:
            yield Step(f"S: brief of w{k}", _set(s, k, brief=True, gen=s.gens + 1)._replace(
                gens=s.gens + 1, st=st._replace(phase="meta")))
    elif st.phase == "meta":
        yield Step(f"S: meta record of w{k}", _set(s, k, meta=True, notes="0")._replace(st=st._replace(phase="worktree")))
    elif st.phase == "worktree":
        if "worktree" in s.faults:
            yield Step(f"S: the warm-up or worktree step of w{k} fails", s._replace(st=None))
        else:
            yield Step(f"S: git worktree add w{k}", _set(s, k, tree=True, head=0, edits=0, branch=0, proc=False)
                       ._replace(st=st._replace(phase="hc")))
    elif st.phase == "hc":
        yield Step(f"S: hc run w{k}", _set(s, k, term="live", sessions=True)._replace(st=None))


def workers(cfg: Config, s: State) -> Iterator[Step[State]]:
    for k, w in enumerate(s.ws):
        if w.term != "live" or not w.tree:
            continue
        if w.gen == 1 and w.head == 0:
            yield Step(f"W{k}: commit and push", _set(s, k, head=1, branch=1, gl=1))
        yield Step(f"W{k}: ends", _set(s, k, term="ended"))


def operator(cfg: Config, s: State) -> Iterator[Step[State]]:
    if s.hc_down:
        yield Step("O: hc lists again", s._replace(hc_down=False))
    if s.disk != "ok":
        yield Step("O: space freed", s._replace(disk="ok"))
    for k, w in enumerate(s.ws):
        if w.notes != "0":
            yield Step(f"O: the advisor is back for w{k}; its notes acknowledged", _set(s, k, notes="0"))
        if w.proc:
            yield Step(f"O: the process in w{k}'s tree ends", _set(s, k, proc=False))


def environment(cfg: Config, s: State) -> Iterator[Step[State]]:
    if s.env >= cfg.env_budget:
        return
    e = s.env + 1
    for k, w in enumerate(s.ws):
        writer = w.proc or (cfg.edits_between and s.pr is None) or (cfg.intruder and w.term == "live")
        if w.tree and writer:
            if w.edits < 2:
                yield Step(f"E: a file is written in w{k}'s tree", _set(s, k, edits=w.edits + 1)._replace(env=e), ENV)
            if w.head < 2 and w.branch == w.head:
                yield Step(f"E: a commit in w{k}'s tree", _set(s, k, head=w.head + 1, branch=w.head + 1,
                                                                  edits=0)._replace(env=e), ENV)
        if cfg.intruder and w.tree and not w.proc:
            yield Step(f"E: a process starts in w{k}'s tree", _set(s, k, proc=True)._replace(env=e), ENV)
        if cfg.gitlab_moves and w.gl is not None:
            yield Step(f"E: GitLab no longer answers agents/w{k}", _set(s, k, gl=None)._replace(env=e), ENV)
        if cfg.notes_moves and w.notes == "0" and w.meta:
            yield Step(f"E: the advisor goes down (w{k}'s notes unknown)", _set(s, k, notes="unknown")._replace(env=e), ENV)
            yield Step(f"E: a note on w{k} opens", _set(s, k, notes="open")._replace(env=e), ENV)
    if cfg.hc_moves and not s.hc_down:
        yield Step("E: hc cannot list the terminals", s._replace(hc_down=True, env=e), ENV)
    if cfg.disk_moves and s.disk == "ok":
        yield Step("E: the disk falls under the floor", s._replace(disk="low", env=e), ENV)
        yield Step("E: statvfs fails", s._replace(disk="unreadable", env=e), ENV)
    for fault, on in (("bundle", cfg.bundle_fault), ("sessions0", cfg.sessions_fault), ("worktree", cfg.start_fault)):
        if on and fault not in s.faults:
            yield Step(f"E: fault: {fault}", s._replace(faults=s.faults | {fault}, env=e), ENV)
    if cfg.planted and len(s.ws) > 1 and not any(not r.gated for r in s.arch):
        live = s.ws[0]
        rec = Rec(1, 1, False, "removing", "branch", live.head, 0, None, None, False, None, False)
        yield Step("E: worker code plants a removing record for w1 naming w0's tree",
                   s._replace(arch=(*s.arch, rec), env=e), ENV)


def successors(cfg: Config, s: State) -> Iterator[Step[State]]:
    yield from prune(cfg, s)
    yield from start(cfg, s)
    yield from workers(cfg, s)
    yield from operator(cfg, s)
    yield from environment(cfg, s)


def quiescent(s: State) -> bool:
    return s.pr is None and s.st is None


def stored(s: State) -> tuple:
    """What the stored state holds (the conformance's projection): no pc, ghosts or budgets."""
    return (s.ws, tuple(r[:10] for r in s.arch), s.disk, s.hc_down, s.faults)


# --- properties ------------------------------------------------------------------------


def _gone(s: State, t: State, attr: str) -> list[int]:
    return [k for k, (a, b) in enumerate(zip(s.ws, t.ws, strict=True)) if getattr(a, attr) and not getattr(b, attr)]


def _acting(s: State) -> Rec | None:
    return s.arch[s.pr.rec] if s.pr is not None and s.pr.rec is not None else None


def _live_kept(s: State, step: Step[State]) -> bool:
    for k in _gone(s, step.target, "tree") + _gone(s, step.target, "sessions"):
        if s.ws[k].term == "live" or s.ws[k].proc:
            return False
    return True


def _gates(s: State, step: Step[State]) -> bool:
    r = _acting(s)
    return all(r is not None and r.gated and r.tree_of == r.name == k for k in _gone(s, step.target, "tree"))


def _no_commits_lost(s: State, step: Step[State]) -> bool:
    r = _acting(s)
    for a, b in zip(s.ws, step.target.ws, strict=True):
        if a.branch is not None and b.branch is None:
            h = a.branch
            if h != 0 and a.gl != h and not (r is not None and h in (r.held, r.bundle)):
                return False
    return True


def _no_edits_lost(s: State, step: Step[State]) -> bool:
    r = _acting(s)
    for k in _gone(s, step.target, "tree"):
        e = s.ws[k].edits
        if e and not (r is not None and r.proof == "forced" and r.edits == e):
            return False
    return True


def _no_dirty_without_force(s: State, step: Step[State]) -> bool:
    r = _acting(s)
    return all(not s.ws[k].edits or (r is not None and r.proof == "forced" and r.gated)
               for k in _gone(s, step.target, "tree"))


def _sessions_with_tree(s: State, step: Step[State]) -> bool:
    r = _acting(s)
    for _k in _gone(s, step.target, "sessions"):
        if r is None:
            return False
        t = s.ws[r.tree_of]
        if t.tree and (t.head != r.head or (t.edits and not (r.proof == "forced" and r.edits == t.edits))):
            return False
    return True


def _notes_known(s: State, step: Step[State]) -> bool:
    pr, nxt = s.pr, step.target.pr
    if pr is None or pr.phase != "verdict" or nxt is None or nxt.phase != "staging":
        return True
    k = pr.names[pr.i]
    return s.ws[k].notes == "0" or pr.forced == k


def _guard_closed(s: State, step: Step[State]) -> bool:
    if not step.label.startswith("S:") or stored(s) == stored(step.target):
        return True
    return s.st is not None and s.st.read == "ok"


def _converged(s: State) -> bool:
    return quiescent(s) and not any(r.state in ("removing", "staging") and not r.hidden for r in s.arch)


def make_properties(cfg: Config):
    invariants = {
        "StartAndPruneExclusive": lambda s: not (s.pr is not None and s.st is not None and s.st.phase in LOCKED),
    }
    transitions = {
        "LiveWorkerKept": _live_kept,
        "GatesCheckedForTheRemovedTree": _gates,
        "NoCommitsLost": _no_commits_lost,
        "NoEditsLost": _no_edits_lost,
        "NoDirtyRemovalWithoutForce": _no_dirty_without_force,
        "SessionsGoWithTheirTree": _sessions_with_tree,
        "NotesKnownNone": _notes_known,
        "StartGuardFailClosed": _guard_closed,
    }
    recoverable = {
        "Converges": _converged,
        "ArchivesPlaced": lambda s: quiescent(s) and not any(r.hidden for r in s.arch),
        "NameReusable": lambda s: quiescent(s) and all(
            (w.meta and w.tree) or not (w.brief or w.meta or w.tree) for w in s.ws),
        "OthersGoOn": lambda s: quiescent(s) and any(r.name == len(s.ws) - 1 and r.state == "done" for r in s.arch),
    }
    return invariants, transitions, recoverable


INVARIANTS, TRANSITIONS, RECOVERABLE = make_properties(Config("names"))

WITNESSES = {
    "pruned": lambda s: any(r.state == "done" and not r.hidden for r in s.arch),
    "resumed-after-a-kill": lambda s: s.kills > 0 and any(r.state == "done" for r in s.arch),
    "abandoned": lambda s: any(r.state.startswith("abandoned") for r in s.arch),
    "restarted": lambda s: s.gens >= 2 and any(w.term == "live" for w in s.ws),
    "kept-dirty-by-git": lambda s: any(r.state == "abandoned-git-refused" for r in s.arch),
    "forced-done": lambda s: any(r.proof == "forced" and r.state == "done" for r in s.arch),
    "start-refused-by-the-guard": lambda s: s.disk != "ok" and s.gens == 0 and s.st is None,
    "started": lambda s: any(w.term == "live" for w in s.ws),
    "done-in-hidden": lambda s: any(r.hidden and r.state == "done" for r in s.arch),
}

HIDDEN = ("a prune killed inside begin() leaves its hidden staging directory: without a record it is never removed; "
          "with its prune.json (removing) unfinished() resumes the removal into it, so the finished archive stays "
          ".<name>-<started>.<hex> and is never renamed into place")
BURNT = ("a start killed or failing after write_brief (the warm-up or the worktree step) leaves the brief, and the meta "
         "record, without a worktree: start refuses the name for good, prune never lists a brief without a meta record "
         "and keeps one with it as not-on-its-branch, even under --force")
LATE_PROCESS = ("remove() does not check liveness again: a process that starts in the tree after the verdict "
                "still has its sessions deleted and its tree removed")
LATE_WRITE = ("the clean-tree recheck is not atomic with the deletion: a file written after it loses the sessions, "
              "and git then refuses to remove the tree")
BUNDLE = ("begin() does not read git bundle's exit code: under --force a failed bundle (ENOSPC) still lets remove() "
          "delete the branch, and the commits since the base are lost")
FORCED_RESUME = ("a forced removal resumed after a kill skips the clean-tree recheck and removes with --force --force: "
                 "edits made after forced.diff and untracked.tar.gz were written are lost, also by a later prune run "
                 "without --force")
FORCED_SESSIONS = ("the same resumed forced removal deletes the sessions of a tree whose edits are not the archived "
                   "ones")
BURNT_RECORD = ("a consequence of the burnt name: a prune killed after it unlinked the meta record, then a start of the "
                "name that fails after write_brief, leaves the old record removing for good (the new meta record names "
                "another start, and the new name is never pruned)")
PLANTED_NAME = ("a consequence of the planted record: the live worker's meta record is left without its tree, a name "
                "neither start nor prune clears")
FOREIGN = ("worker code can write /work/.mfr/archive: a planted prune.json in state removing names any worktree and "
           "branch; prune resumes it after checking liveness for worktrees/<name> only, and removes the tree the "
           "record names (here a live worker's) without its age, notes or proof gates")

CONFIGS = {
    # One pushed worker: prune killed at any step, a person editing or committing between runs, GitLab,
    # the advisor and hc changing their answers, the name started again.
    "core": Config("core", env_budget=2, edits_between=True, gitlab_moves=True, notes_moves=True, hc_moves=True,
                   expected=(("ArchivesPlaced", HIDDEN),),
                   witnesses=("pruned", "resumed-after-a-kill", "abandoned", "done-in-hidden")),
    # A process starts, and writes, in the tree after the verdict.
    "intruder": Config("intruder", crashes=False, env_budget=2, intruder=True, starts=1,
                       expected=(("LiveWorkerKept", LATE_PROCESS), ("SessionsGoWithTheirTree", LATE_WRITE)),
                       witnesses=("pruned", "kept-dirty-by-git")),
    # prune --force on a worker with a commit GitLab lacks and an edit; killed at any step; a person
    # edits between runs; git bundle fails.
    "forced": Config("forced", initial="ahead-dirty", env_budget=1, force=True, starts=1, edits_between=True,
                     bundle_fault=True,
                     expected=(("NoCommitsLost", BUNDLE), ("NoEditsLost", FORCED_RESUME), ("SessionsGoWithTheirTree", FORCED_SESSIONS),
                               ("ArchivesPlaced", HIDDEN)),
                     witnesses=("forced-done", "resumed-after-a-kill")),
    # A name never started: start's disk guard and the lock beside prune, start killed or its worktree
    # step failing.
    "start": Config("start", initial="fresh", env_budget=1, disk_moves=True, start_fault=True, starts=2,
                    expected=(("NameReusable", BURNT),
                              ("Converges", BURNT_RECORD),
                              ("ArchivesPlaced", HIDDEN)),
                    witnesses=("start-refused-by-the-guard", "started", "pruned", "restarted")),
    # Two pushed workers; OpenCode can never delete the first one's sessions.
    "two": Config("two", initial="two-pushed", workers=2, crashes=False, env_budget=1, sessions_fault=True, starts=2,
                  skip=frozenset({"Converges"}), witnesses=("pruned",)),
    # Worker code plants a removing record naming a live worker's tree.
    "planted": Config("planted", initial="live-base", workers=2, crashes=False, env_budget=1, planted=True, starts=1,
                      skip=frozenset({"OthersGoOn"}),
                      expected=(("LiveWorkerKept", FOREIGN), ("GatesCheckedForTheRemovedTree", FOREIGN),
                                ("NameReusable", PLANTED_NAME)),
                      witnesses=("pruned",)),
}


@dataclass(frozen=True)
class Broken:
    """A reproduction of a real past defect: the change it undoes, the
    configuration that reaches it, the property that must catch it, how it
    was found and what fixed it."""

    config: str
    catches: str
    source: str
    fix: str
    consequences: tuple[str, ...] = ()
    extra: frozenset[str] = field(default_factory=frozenset)


BROKEN = {
    "unknown_notes_as_none": Broken(
        "core", "NotesKnownNone",
        "on the prune feature branch before its fix: prune kept a worker only for a counted open note and read mfr-notes' unknown (the advisor "
        "off or down) as none, so a worker whose notes nobody could count was removed",
        "unknown is not none: anything but a count of 0 keeps the worker (advisor-notes-unknown) unless a person "
        "forces it"),
    "no_clean_recheck": Broken(
        "core", "SessionsGoWithTheirTree",
        "on the prune feature branch before its fix: right before the sessions went only HEAD was checked again, so a worker whose tree "
        "changed after the verdict, or after a prune that a crash stopped, lost its sessions before git refused "
        "to remove the tree",
        "HEAD and a clean tree are checked again right before the sessions go; a changed worker is kept and its "
        "record marked abandoned, so the next prune decides afresh"),
    "one_failure_stops_the_others": Broken(
        "two", "OthersGoOn",
        "on the prune feature branch before its fix: a failed step of one worker's removal (OpenCode unable to delete a session) ended the "
        "whole prune, so every worker after it in name order was never pruned",
        "each worker's begin and remove run in their own try: a failure prints reason=failed, the others go on, "
        "and prune exits 1"),
}


def spec(cfg: Config) -> Spec[State]:
    invariants, transitions, recoverable = make_properties(cfg)
    skip = set(cfg.skip)
    if cfg.workers < 2:
        skip.add("OthersGoOn")
    return Spec(
        name=cfg.name + ("" if not cfg.broken else " +" + ",".join(sorted(cfg.broken))),
        initial=(initial(cfg),),
        successors=lambda s: successors(cfg, s),
        invariants={k: v for k, v in invariants.items() if k not in skip},
        quiescent=quiescent,
        transition_invariants={k: v for k, v in transitions.items() if k not in skip},
        recoverable={k: v for k, v in recoverable.items() if k not in skip},
        witnesses={k: WITNESSES[k] for k in cfg.witnesses},
        max_states=cfg.max_states,
    )


def broken_config(flag: str) -> Config:
    b = BROKEN[flag]
    return replace(CONFIGS[b.config], broken=frozenset({flag}) | b.extra)
