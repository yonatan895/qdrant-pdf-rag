"""Executable model of the gap release import and its patch ledger (the third specs model;
the contract is docs/adr/0009-gap-fork.md §4).

What is modelled is main's `scripts/gap/import_release.sh`: one import of a
signed upstream release into the fork clone, the `gap/patches.md` ledger it
reads and rewrites, the files it leaves in `$R` and its marker in the git
directory. A step is one durable write (a ref, the index or worktree, a file
in `$R`, the marker) or one decision that reads only; every write of a run
can be followed by a crash, which leaves whatever git state that write left
(a conflict in progress, a staged merge). tests/specs/gap_import_conformance.py
replays the real script against this model.

Actors and the code each step stands for
----------------------------------------
Importer run `R` (`main` in the script; the step names are its `STEP`):
  s0        step 0's stop checks, all before any write: the release already
            on origin/main; `import/<SHA>` already pushed; the marker
            `import-release-<SHA>` naming another tip ("changed after IMPORT
            READY"); a detached HEAD on a commit no ref contains; an operation
            in progress or a local change outside the unfinished import; a
            rebase or `git am`. Then the no-op: finished (the marker's tip is
            the branch), the marker's base is origin/main and the four `$R`
            files exist: `summary` prints IMPORT READY and nothing changes.
  s0.stash  `git add -u` + `git stash push` when `git status` lists anything
            on the unfinished import: operator changes, or the script's own
            conflict, staged merge or staged ledger. Its `reset --hard` ends
            any merge, revert or cherry-pick in progress (an empty pick too,
            when an operator edit makes the stash).
  s0.abort  `git merge|revert|cherry-pick --abort`; still in progress: STOP.
  s0.detach `git switch --detach "$BASE"`.
  s0.branch `git branch -D` when `script_made` (the branch's last reflog
            entry carries the reflog action `import_release <SHA>`), else
            `git branch -m` to `import/<SHA>-<UTC>` (kept).
  s0.mark, s0.files   `rm -f "$MARK"`; `rm -rf "$R"`.
  s1        step 1 (verify the bundle, unpack it into `$R/bundle`) and
            step 2 (find the last import), one write: `$R` exists again.
  s3        step 3: the ledger line rule (the `bad=$(awk ...)` program; the
            same bytes rule as `_ledger_line_refusal` in
            `scripts/gap/release.py`): a line in which a `#` comes before
            the first ASCII letter or digit must be exactly
            `## GL#NNN <sha>`, or the title on line 1; a `- path:` line
            before the first heading is refused. `all.txt` = the exact
            headings in ledger order, then `git switch -c`.
  s4        step 4: `git revert` of each parsed patch, newest first; a
            conflict is a STOP with the revert in progress.
  s4.ledger the ledger cut to the text before its first heading, staged
            (`git add`); s4.commit commits it.
  s5        step 5: `git merge --no-ff --no-commit "$SHA"`; a conflict is a
            STOP with the merge in progress; else the merge is staged.
  s5.commit the merge commit with `Upstream-Release: <SHA>`.
  s6        step 6: `git cherry-pick` of each parsed patch in ledger order.
  s6.rec    `reapplied <GL#> <old> <new>` appended to `reapplied.txt`; then a
            path the section lists that the patch changed and its copy no
            longer changes goes to `$WORK/absorbed.txt` with a note to
            `issue-notes.txt` (that note: not modelled, no property reads it).
  s6.abort  a conflicted or empty pick: `git cherry-pick --abort`.
  s6.aside, s6.note   `set-aside <GL#> <old>` to `reapplied.txt`, then the
            note to `issue-notes.txt` (two appends: a crash between them
            leaves a set-aside line without its note).
  s6.ledger the sections of the re-applied patches appended, without the
            path lines in `absorbed.txt`, and staged; s6.commit commits them.
  s7        step 7: the paths that differ from the release outside `gap/`
            and `.gitlab/` must equal the `- path:` lines of the ledger,
            else STOP; then by content (the `PROOF` index and `replay`; the
            same rule as `_replay_ledger` in `release.py`): the release with
            each patch under an exact heading of the ledger replayed in ledger
            order as a three-way merge must equal the tree outside the site
            layer, else STOP; then `env-keys.diff` and `release-notes.diff`.
  s7.mark   `MARK.tmp` then `mv -f` (atomic): base and tip.
  s7.ready  `summary`: IMPORT READY.
Environment (not code): an operator who edits or commits on the unfinished
import, commits after IMPORT READY, leaves HEAD detached on a new commit,
starts (and aborts) a rebase, switches away, removes `$R`, or pushes after
IMPORT READY; the maintainer who merges the MR; an unrelated merge that moves
origin/main; an MR that fixes a ledger heading or reverts an unledgered
change; a reworked patch (a new ledgered patch for a set-aside one); a
retired patch (its section and change removed through an MR, the decision
recorded); the next upstream release.

Abstractions (what the model cannot express)
- Content is abstract: a tree is (the release merged, the gap patches whose
  change it holds, the unledgered change). A patch touches its own path,
  and a wide patch a second one; the unledgered change touches its own
  path, a ledgered patch's path on other lines, that patch's lines, or lines
  the release changes. A patch's fate on a release is one of applies,
  conflicts (upstream changed its lines), empty (upstream made the same
  change) and half-absorbed (a wide patch whose second path upstream
  changed the same way: the pick applies, and step 6 drops that path's line
  from the re-applied section); patches do not depend on each other, so the
  step-7 "does not apply" stop is never reached. An unledgered change that
  undoes part of a ledgered patch (step 4's revert takes it away) has no
  kind.
- Ledger heading forms are three: exact; a near miss with `##`
  (`##GL#`, a blank or any other byte first, `###`, CRLF); and a hidden
  `# GL#N <sha>` line with one `#`. A text line `GL#N <sha>` with no `#`
  before its first letter, and any other non-blank line that is not a
  `- path:` entry, is refused too. Step 3 refuses the near miss, the hidden
  line and every bare line; no reader reads them as headings. A non-exact
  heading's `- path:` lines belong to the section above it (the ledger rewrite
  copies section text).
- Duplicate, unknown and merge-commit ledger shas, bundle verification,
  member and path refusals, untracked files, the kept-name clash and the printed stash line
  are refusals or output with no state the properties read: not modelled.
  Releases are linear and offered in order: the ancestry refusals of steps
  0 and 3 are not modelled.
- The upstream-after-gap rule (ADR-0009 §5, D8: an upstream release is
  promoted over an installed gap release only if each ledgered patch is in
  it or recorded as dropped) is a promotion check; the import reads no
  gap-release state, and the guard is not built. Ordering here is the
  import's own: every re-applied patch is set aside before the upstream
  merge and picked after it, in ledger order.
- Operators act only between runs; the operator edits, commits, rebases or
  detaches only on the unfinished import, once each. The MR is pushed only
  after IMPORT READY and merged while it is up to date with main; its body
  carries `reapplied.txt`, the record of a set-aside patch once merged.
- Not explored or not read: no environment step reaches step 0's "operation
  in progress outside the unfinished import" or "local changes" stops; no
  property reads the "already pushed" or "changed after IMPORT READY" stops
  (an operator commit has no tree); the stop when renaming the kept branch
  fails is not modelled. The stash holds the script's own conflict state as one
  item, however many reruns stash it. A set-aside patch's change left in
  the tree is caught by step 7 before SetAsideNeverReportedApplied reads the
  tree. The configs of an unledgered change on a patch's path, of a hidden
  heading and of a half-absorbed patch hold their fates fixed: the step-7
  stop when the patch on a shared path is set aside is not explored, and a
  dropped path line never meets a later release (a wide patch appears only
  with one release).

A change to the modelled script updates this model, its Broken flags and
their tests in the same PR (docs/testing.md, executable specs).
"""

from __future__ import annotations

import itertools
from collections.abc import Iterator
from dataclasses import dataclass, field, replace
from typing import Any, NamedTuple

from tests.specs.checker import CRASH, ENV, STEP, Spec, Step

APPLIES, CONFLICTS, EMPTY, HALF = "applies", "conflicts", "empty", "half-absorbed"
EXACT, NEAR, HIDDEN, TEXT = "exact", "near-miss", "hidden", "text"
# Where the unledgered change on main sits: its own path (step 7 stops), a
# ledgered patch's path on other lines, that patch's lines (the revert
# conflicts), or lines the release changes (the merge conflicts).
OWN_PATH, PATCH_PATH, ON_PATCH, ON_RELEASE = "own-path", "patch-path", "on-patch", "on-release"
STRAY_PATH = {OWN_PATH: 90, PATCH_PATH: 0, ON_PATCH: 0, ON_RELEASE: 91}
UNFINISHED_COMMIT, LATE_COMMIT = 1, 2  # operator commit tokens
WIDE = 100  # a wide patch p's second path is WIDE + p
OWN_CONFLICT = "script"  # the stash entry that holds the script's own conflict state


class Entry(NamedTuple):
    patch: int
    form: str = EXACT
    absorbed: bool = False  # step 6 dropped the line of the wide patch's second path


class Tree(NamedTuple):
    rel: int  # the upstream release merged
    eff: frozenset[int]  # gap patches whose change the tree holds
    stray: bool  # the unledgered change


Commit = tuple[str, int]  # (revert, p) (aside, 0) (merge, rel) (pick, p) (reapply, 0) (op, token)


class Branch(NamedTuple):
    commits: tuple[Commit, ...]  # on top of origin/main, oldest first
    tree: Tree
    ledger: tuple[Entry, ...]
    script_tip: bool  # the branch's last reflog entry is the script's


class Files(NamedTuple):
    """`$R`: `reapplied.txt` rows, `issue-notes.txt` rows, and whether
    the two diffs (the last files step 7 writes) exist."""

    lines: tuple[tuple[str, int], ...] = ()
    notes: tuple[int, ...] = ()
    done: bool = False


class Main(NamedTuple):
    rel: int  # the newest Upstream-Release trailer
    ledger: tuple[Entry, ...]
    tree: Tree
    ver: int  # moves with every merge to origin/main


class Run(NamedTuple):
    pc: str
    todo: tuple[int, ...] = ()
    parsed: tuple[int, ...] = ()  # all.txt
    unfinished: bool = False
    keep: bool = False
    wrote: bool = False


class State(NamedTuple):
    fates: tuple[tuple[str, ...], ...]  # fates[rel - 1][patch]
    stray: str | None  # the kind of the unledgered change (main.tree.stray: whether it is there)
    wide: frozenset[int]  # patches that touch a second path
    main: Main
    sha: int  # the release being imported (SHA)
    branch: Branch | None  # import/<SHA>
    head: str  # branch | base (detached at origin/main) | other (another clean branch) | lost
    inprog: str | None  # revert | merge | pick (a conflict) | pick-empty (nothing to commit) | rebase
    dirty: frozenset[str]  # operator work uncommitted in the checkout
    stash: frozenset[str]
    kept: frozenset[str]  # operator work on a kept branch, a branch the operator made, or origin
    mark: tuple[int, Branch] | None  # (origin/main version, tip) of IMPORT READY
    files: Files | None  # $R
    pushed: bool
    accounted: frozenset[int]  # set aside with a note by a merged import
    retired: frozenset[int]
    ever: frozenset[int]  # every patch origin/main's ledger ever listed
    work: frozenset[str]  # every operator work item made
    used: frozenset[str]  # operator actions taken (each at most once)
    moves: int
    run: Run | None
    staged: bool = False  # a ledger rewrite staged, not committed


@dataclass(frozen=True)
class Config:
    name: str
    patches: int = 2
    fates: tuple[str, ...] = (APPLIES, CONFLICTS, EMPTY)  # a patch's possible fates on each release
    forms: tuple[str, ...] = ()  # heading form per patch (default: all exact)
    strays: tuple[str, ...] = ()  # kinds of an unledgered change on main (initial states)
    wide: frozenset[int] = frozenset()  # patches that touch a second path
    max_rel: int = 1
    crashes: bool = True
    main_moves: int = 0
    edits: bool = False  # the operator edits the unfinished import's checkout
    commits: bool = False  # the operator commits on the unfinished import
    after_ready: bool = False  # the operator commits on import/<SHA> after IMPORT READY
    detached: bool = False  # the operator leaves HEAD on a commit no ref holds
    rebase: bool = False  # the operator starts a rebase on the unfinished import
    drop_files: bool = False  # the operator removes $R after IMPORT READY
    leave: bool = False  # the operator switches to another branch after IMPORT READY
    merge: bool = False  # push after IMPORT READY; the maintainer merges
    fix: bool = False  # an MR fixes a ledger heading or reverts the unledgered change
    rework: bool = False
    retire: bool = False
    broken: frozenset[str] = frozenset()
    skip: frozenset[str] = frozenset()
    # Known violations on main: property -> what the model shows.
    expected: tuple[tuple[str, str], ...] = ()
    witnesses: tuple[str, ...] = ()
    max_states: int = 200_000


def _fate(s: State, rel: int, p: int) -> str:
    if rel == 0 or rel > len(s.fates) or p >= len(s.fates[rel - 1]):
        return APPLIES  # the base release, and a reworked patch
    return s.fates[rel - 1][p]


def initial(cfg: Config) -> tuple[State, ...]:
    """Release 0 is imported; the patches are ledgered on main in id order."""
    forms = cfg.forms or (EXACT,) * cfg.patches
    ledger = tuple(Entry(p, forms[p]) for p in range(cfg.patches))
    states = []
    for kind in cfg.strays or (None,):
        tree = Tree(0, frozenset(range(cfg.patches)), kind is not None)
        for row in itertools.product(cfg.fates, repeat=cfg.patches * cfg.max_rel):
            fates = tuple(row[r * cfg.patches:(r + 1) * cfg.patches] for r in range(cfg.max_rel))
            states.append(State(fates, kind, cfg.wide, Main(0, ledger, tree, 0), 1, None, "other", None, frozenset(),
                                frozenset(), frozenset(), None, None, False, frozenset(), frozenset(),
                                frozenset(range(cfg.patches)), frozenset(), frozenset(), 0, None))
    return tuple(states)


# --- what the code reads -----------------------------------------------------------


def content(s: State, t: Tree) -> Tree:
    """The tree's content: a patch whose change the release already made adds nothing."""
    return t._replace(eff=frozenset(p for p in t.eff if _fate(s, t.rel, p) != EMPTY))


def drift(s: State, t: Tree) -> frozenset[int]:
    """Step 7's `git diff --name-only "$SHA" HEAD` outside the site layer."""
    paths = set(content(s, t).eff)
    paths |= {WIDE + p for p in paths if p in s.wide and _fate(s, t.rel, p) != HALF}
    if t.stray and s.stray is not None:
        paths.add(STRAY_PATH[s.stray])
    return frozenset(paths)


def ledger_paths(s: State, ledger: tuple[Entry, ...]) -> frozenset[int]:
    """Step 7's `sed -n 's/^- path: //p'`: every section's path lines, whatever its heading."""
    return frozenset(e.patch for e in ledger) | frozenset(
        WIDE + e.patch for e in ledger if e.patch in s.wide and not e.absorbed)


def replays_to_tree(s: State, b: Branch) -> bool:
    """Step 7's content proof (`replay` into the `PROOF` index): the release
    with each patch under an exact heading of the branch's ledger replayed
    equals the tree."""
    ledgered = frozenset(e.patch for e in b.ledger if e.form == EXACT)
    return content(s, b.tree) == content(s, Tree(s.sha, ledgered, False))


def sections(ledger: tuple[Entry, ...]) -> tuple[tuple[Entry, ...], dict[int, tuple[Entry, ...]]]:
    """The text before the first exact heading, and each exact heading's
    section (a non-exact heading is text inside the section above it)."""
    pre: list[Entry] = []
    out: dict[int, list[Entry]] = {}
    current = pre
    for e in ledger:
        if e.form == EXACT:
            current = out.setdefault(e.patch, [])
        current.append(e)
    return tuple(pre), {p: tuple(v) for p, v in out.items()}


def ops(b: Branch | None) -> frozenset[str]:
    return frozenset() if b is None else frozenset(f"c{n}" for kind, n in b.commits if kind == "op")


def unchanged_since_ready(s: State) -> bool:
    """Step 0's no-op test once finished: the marker's base is origin/main
    and the four `$R` files exist."""
    return s.mark is not None and s.mark[0] == s.main.ver and s.files is not None and s.files.done


def ready_valid(s: State) -> bool:
    """IMPORT READY stands: the marker names the branch tip and today's
    origin/main, and the `$R` files are complete."""
    return (s.branch is not None and s.mark is not None and s.mark == (s.main.ver, s.branch)
            and s.files is not None and s.files.done)


# --- the importer ---------------------------------------------------------------------


def run_steps(cfg: Config, s: State) -> Iterator[Step[State]]:
    run = s.run
    if run is None:
        yield Step("R: run the import", s._replace(run=Run("s0")))
        return
    m = s.main

    def go(state: State, pc: str, **change: Any) -> State:
        assert state.run is not None
        return state._replace(run=state.run._replace(pc=pc, wrote=True, **change))

    def stop(why: str, state: State | None = None) -> Step[State]:
        return Step(f"R: STOP: {why}", (state or s)._replace(run=None))

    def br(**change: Any) -> Branch:
        assert s.branch is not None
        return s.branch._replace(script_tip=True, **change)

    def then(pc: str, **change: Any) -> Iterator[Step[State]]:
        # Nothing to write here: the next write is the step.
        assert run is not None
        yield from run_steps(cfg, s._replace(run=run._replace(pc=pc, **change)))

    pc = run.pc
    if pc == "s0":
        if s.sha <= m.rel:
            yield stop("already imported")
            return
        if s.pushed:
            yield stop("already pushed")
            return
        finished = False
        if s.mark is not None and s.branch is not None:
            if s.mark[1] != s.branch:
                yield stop("changed after IMPORT READY")
                return
            finished = True
        if s.head == "lost" and "detached_head_left_behind" not in cfg.broken:
            yield stop("detached HEAD on an unreferenced commit")
            return
        unfinished = s.head == "branch" and not finished
        if s.inprog is not None and not unfinished:
            yield stop("an operation in progress outside the unfinished import")
            return
        if s.dirty and not unfinished:
            yield stop("local changes")
            return
        if s.inprog == "rebase" and "stash_before_rebase_stop" not in cfg.broken:
            yield stop("a rebase in progress")
            return
        keep = s.branch is not None and not s.branch.script_tip and "reset_deletes_added_commits" not in cfg.broken
        if finished and unchanged_since_ready(s):
            yield Step("R: unchanged since IMPORT READY: IMPORT READY", s._replace(run=None))
            return
        yield from then("s0.stash", unfinished=unfinished, keep=keep)
    elif pc == "s0.stash":
        # `git status --porcelain` on the unfinished import: operator changes,
        # or the script's own conflict or staged merge (an empty pick leaves
        # nothing to stash).
        own = s.inprog in ("merge", "revert", "pick") or s.staged
        if run.unfinished and (s.dirty or own):
            if "reset_discards_uncommitted" in cfg.broken:
                yield Step("R: reset --hard discards the uncommitted changes",
                           go(s._replace(dirty=frozenset()), "s0.abort"))
            else:
                inprog = s.inprog if s.inprog == "rebase" else None  # only a Broken flag gets a rebase here
                yield Step("R: stash the unfinished import's changes",
                           go(s._replace(stash=s.stash | s.dirty | ({OWN_CONFLICT} if own else frozenset()),
                                         dirty=frozenset(), inprog=inprog, staged=False), "s0.abort"))
        else:
            yield from then("s0.abort")
    elif pc == "s0.abort":
        if s.inprog in ("merge", "revert", "pick", "pick-empty"):
            what = {"pick-empty": "pick"}.get(s.inprog, s.inprog)
            yield Step(f"R: abort the {what}", go(s._replace(inprog=None), "s0.detach"))
        elif s.inprog is not None:
            yield stop("an operation in progress outside the unfinished import")
        else:
            yield from then("s0.detach")
    elif pc == "s0.detach":
        if s.head != "base":
            yield Step("R: detach at origin/main", go(s._replace(head="base"), "s0.branch"))
        else:
            yield from then("s0.branch")
    elif pc == "s0.branch":
        if s.branch is None:
            yield from then("s0.mark")
        elif run.keep:
            yield Step("R: keep the branch as import/<SHA>-<UTC>",
                       go(s._replace(branch=None, kept=s.kept | ops(s.branch)), "s0.mark"))
        else:
            yield Step("R: delete the script's branch", go(s._replace(branch=None), "s0.mark"))
    elif pc == "s0.mark":
        if s.mark is not None:
            yield Step("R: remove the marker", go(s._replace(mark=None), "s0.files"))
        else:
            yield from then("s0.files")
    elif pc == "s0.files":
        if s.files is not None:
            yield Step("R: remove $R", go(s._replace(files=None), "s1"))
        else:
            yield from then("s1")
    elif pc == "s1":
        yield Step("R: verify and unpack the bundle into $R", go(s._replace(files=Files()), "s3"))
    elif pc == "s3":
        refused = {form for form, flag in ((NEAR, "lax_ledger_heading"), (HIDDEN, "single_hash_heading_unchecked"),
                                           (TEXT, "bare_line_unchecked"))
                   if flag not in cfg.broken}
        first = next((e for e in m.ledger if e.form in refused), None)
        if first is not None:
            yield stop("a ledger line is neither a heading, a path line nor blank" if first.form == TEXT
                       else "a ledger line is not a ledger heading")
            return
        if sections(m.ledger)[0]:  # every entry carries a path line
            yield stop("a ledger path line before the first heading")
            return
        parsed = tuple(e.patch for e in m.ledger if e.form == EXACT)
        b = Branch((), m.tree, m.ledger, True)
        yield Step(f"R: parse the ledger {list(parsed)}; branch import/<SHA>",
                   go(s._replace(branch=b, head="branch"), "s4", todo=tuple(reversed(parsed)), parsed=parsed))
    elif pc == "s4":
        assert s.branch is not None
        if not run.todo:
            yield from then("s4.ledger" if run.parsed else "s5")
            return
        p = run.todo[0]
        t = s.branch.tree
        if p == 0 and s.stray == ON_PATCH and t.stray:
            yield stop(f"cannot set aside gap patch {p}", s._replace(inprog="revert"))
            return
        yield Step(f"R: revert patch {p}",
                   go(s._replace(branch=br(commits=s.branch.commits + (("revert", p),),
                                           tree=t._replace(eff=t.eff - {p}))), "s4", todo=run.todo[1:]))
    elif pc == "s4.ledger":
        assert s.branch is not None
        yield Step("R: stage the ledger cut to its title", go(s._replace(staged=True), "s4.commit"))
    elif pc == "s4.commit":
        assert s.branch is not None
        yield Step("R: commit the ledger cut",
                   go(s._replace(staged=False, branch=br(commits=s.branch.commits + (("aside", 0),),
                                                         ledger=sections(s.branch.ledger)[0])), "s5"))
    elif pc == "s5":
        assert s.branch is not None
        t = s.branch.tree
        if (t.stray and s.stray == ON_RELEASE) or any(_fate(s, s.sha, p) == CONFLICTS for p in t.eff):
            yield stop("merge conflict", s._replace(inprog="merge"))
            return
        yield Step(f"R: merge release {s.sha} (staged)", go(s._replace(inprog="merge"), "s5.commit"))
    elif pc == "s5.commit":
        assert s.branch is not None
        yield Step("R: commit the merge",
                   go(s._replace(inprog=None, branch=br(commits=s.branch.commits + (("merge", s.sha),),
                                                        tree=s.branch.tree._replace(rel=s.sha))),
                      "s6", todo=run.parsed))
    elif pc == "s6":
        assert s.branch is not None and s.files is not None
        if not run.todo:
            yield from then("s6.ledger" if any(k == "reapplied" for k, _ in s.files.lines) else "s7")
            return
        p = run.todo[0]
        if _fate(s, s.sha, p) in (APPLIES, HALF):
            t = s.branch.tree
            yield Step(f"R: cherry-pick patch {p}",
                       go(s._replace(branch=br(commits=s.branch.commits + (("pick", p),),
                                               tree=t._replace(eff=t.eff | {p}))), "s6.rec"))
        else:
            yield Step(f"R: cherry-pick patch {p} stops ({_fate(s, s.sha, p)})",
                       go(s._replace(inprog="pick" if _fate(s, s.sha, p) == CONFLICTS else "pick-empty"),
                          "s6.abort"))
    elif pc == "s6.rec":
        assert s.files is not None
        p = run.todo[0]
        yield Step(f"R: record patch {p} re-applied",
                   go(s._replace(files=s.files._replace(lines=s.files.lines + (("reapplied", p),))), "s6",
                      todo=run.todo[1:]))
    elif pc == "s6.abort":
        yield Step("R: abort the cherry-pick", go(s._replace(inprog=None), "s6.aside"))
    elif pc == "s6.aside":
        assert s.files is not None
        p = run.todo[0]
        yield Step(f"R: record patch {p} set aside",
                   go(s._replace(files=s.files._replace(lines=s.files.lines + (("set-aside", p),))), "s6.note"))
    elif pc == "s6.note":
        assert s.files is not None
        p = run.todo[0]
        yield Step(f"R: write the issue note of patch {p}",
                   go(s._replace(files=s.files._replace(notes=s.files.notes + (p,))), "s6", todo=run.todo[1:]))
    elif pc == "s6.ledger":
        yield Step("R: stage the re-applied sections", go(s._replace(staged=True), "s6.commit"))
    elif pc == "s6.commit":
        assert s.branch is not None and s.files is not None
        again = {p for k, p in s.files.lines if k == "reapplied"}
        owned = sections(m.ledger)[1]
        appended = tuple(e._replace(absorbed=True) if e.patch == p and e.patch in s.wide
                         and _fate(s, s.sha, p) == HALF and "absorbed_path_line_kept" not in cfg.broken else e
                         for p in run.parsed if p in again for e in owned[p])
        yield Step("R: commit the re-applied sections",
                   go(s._replace(staged=False, branch=br(commits=s.branch.commits + (("reapply", 0),),
                                                         ledger=s.branch.ledger + appended)), "s7"))
    elif pc == "s7":
        assert s.branch is not None and s.files is not None
        if drift(s, s.branch.tree) != ledger_paths(s, s.branch.ledger):
            yield stop("upstream-owned paths differ from the ledger")
            return
        if "path_only_step_7" not in cfg.broken and not replays_to_tree(s, s.branch):
            yield stop("upstream-owned content differs from the release plus the ledgered gap patches")
            return
        yield Step("R: write the two diffs", go(s._replace(files=s.files._replace(done=True)), "s7.mark"))
    elif pc == "s7.mark":
        assert s.branch is not None
        yield Step("R: write the marker", go(s._replace(mark=(m.ver, s.branch)), "s7.ready"))
    elif pc == "s7.ready":
        yield Step("R: summary: IMPORT READY", s._replace(run=None))
    else:  # pragma: no cover
        raise AssertionError(pc)


def crash(cfg: Config, s: State) -> Iterator[Step[State]]:
    if cfg.crashes and s.run is not None and s.run.pc != "s0":
        yield Step(f"R: crash at {s.run.pc}", s._replace(run=None), CRASH)


# --- environment -------------------------------------------------------------------------


def environment(cfg: Config, s: State) -> Iterator[Step[State]]:
    if s.run is not None:
        return
    m, b = s.main, s.branch
    unfinished = s.head == "branch" and s.mark is None and b is not None
    clean = s.inprog is None and not s.dirty and not s.staged
    if cfg.edits and unfinished and "edit" not in s.used:
        yield Step("E: operator edits the unfinished import",
                   s._replace(dirty=s.dirty | {"e"}, work=s.work | {"e"}, used=s.used | {"edit"}), ENV)
    if cfg.commits and unfinished and clean and "commit" not in s.used:
        assert b is not None
        nb = b._replace(commits=b.commits + (("op", UNFINISHED_COMMIT),), script_tip=False)
        yield Step("E: operator commits on the unfinished import",
                   s._replace(branch=nb, work=s.work | ops(nb), used=s.used | {"commit"}), ENV)
    if cfg.after_ready and ready_valid(s) and s.head == "branch" and "late" not in s.used:
        assert b is not None
        nb = b._replace(commits=b.commits + (("op", LATE_COMMIT),), script_tip=False)
        yield Step("E: operator commits after IMPORT READY",
                   s._replace(branch=nb, work=s.work | ops(nb), used=s.used | {"late"}), ENV)
    if cfg.rebase and unfinished and clean and "rebase" not in s.used:
        yield Step("E: operator starts a rebase", s._replace(inprog="rebase", used=s.used | {"rebase"}), ENV)
    if s.inprog == "rebase":
        yield Step("E: operator aborts the rebase", s._replace(inprog=None), ENV)
    if cfg.detached and unfinished and clean and "detach" not in s.used:
        yield Step("E: operator commits on a detached HEAD",
                   s._replace(head="lost", work=s.work | {"d"}, used=s.used | {"detach"}), ENV)
    if s.head == "lost":
        yield Step("E: operator keeps the detached commit on a branch",
                   s._replace(head="other", kept=s.kept | {"d"}), ENV)
    if cfg.leave and s.head == "branch" and clean and s.mark is not None:
        yield Step("E: operator switches to another branch", s._replace(head="other"), ENV)
    if cfg.drop_files and s.files is not None and s.mark is not None:
        yield Step("E: operator removes $R", s._replace(files=None), ENV)
    if s.moves < cfg.main_moves:
        yield Step("E: an unrelated MR merges to main",
                   s._replace(main=m._replace(ver=m.ver + 1), moves=s.moves + 1), ENV)
    if cfg.merge and not s.pushed and b is not None and s.mark is not None and s.mark[0] == m.ver \
            and s.files is not None and s.files.done:
        yield Step("E: operator pushes import/<SHA>", s._replace(pushed=True, kept=s.kept | ops(b)), ENV)
    if s.pushed and m.rel < s.sha and b is not None and s.files is not None and s.mark is not None \
            and s.mark[0] == m.ver:
        noted = frozenset(p for k, p in s.files.lines if k == "set-aside" and p in s.files.notes)
        yield Step("E: maintainer merges the import MR",
                   s._replace(main=Main(s.sha, b.ledger, b.tree, m.ver + 1), accounted=s.accounted | noted,
                              ever=s.ever | {e.patch for e in b.ledger}), ENV)
    if m.rel == s.sha and s.sha < cfg.max_rel:
        yield Step(f"E: release {s.sha + 1} arrives",
                   s._replace(sha=s.sha + 1, branch=None, head="other", mark=None, files=None, pushed=False), ENV)
    if cfg.fix:
        for i, e in enumerate(m.ledger):
            if e.form != EXACT:
                fixed = m.ledger[:i] + (e._replace(form=EXACT),) + m.ledger[i + 1:]
                yield Step(f"E: an MR fixes the heading of patch {e.patch}",
                           s._replace(main=m._replace(ledger=fixed, ver=m.ver + 1)), ENV)
        if m.tree.stray:
            yield Step("E: an MR reverts the unledgered change",
                       s._replace(main=m._replace(tree=m.tree._replace(stray=False), ver=m.ver + 1)), ENV)
    if cfg.rework and max(s.ever) + 1 == cfg.patches:  # one rework
        new = cfg.patches
        for p in sorted(s.accounted - {e.patch for e in m.ledger}):
            yield Step(f"E: patch {p} reworked as patch {new}",
                       s._replace(main=m._replace(ledger=m.ledger + (Entry(new),),
                                                  tree=m.tree._replace(eff=m.tree.eff | {new}), ver=m.ver + 1),
                                  ever=s.ever | {new}), ENV)
    if cfg.retire and not s.retired:
        for e in m.ledger:
            if e.form == EXACT:
                yield Step(f"E: patch {e.patch} retired by a recorded decision",
                           s._replace(main=m._replace(ledger=tuple(x for x in m.ledger if x != e),
                                                      tree=m.tree._replace(eff=m.tree.eff - {e.patch}),
                                                      ver=m.ver + 1), retired=s.retired | {e.patch}), ENV)


def successors(cfg: Config, s: State) -> Iterator[Step[State]]:
    yield from run_steps(cfg, s)
    yield from crash(cfg, s)
    yield from environment(cfg, s)


# --- properties ----------------------------------------------------------------------------


def quiescent(s: State) -> bool:
    return s.run is None


READY_LABELS = frozenset({"R: summary: IMPORT READY", "R: unchanged since IMPORT READY: IMPORT READY"})


def _ready(st: Step[State]) -> bool:
    return st.label in READY_LABELS


def expected_tree(s: State) -> Tree:
    """The release plus the re-applied patches, nothing else."""
    again = frozenset() if s.files is None else frozenset(p for k, p in s.files.lines if k == "reapplied")
    return content(s, Tree(s.sha, again, False))


def _accounted(s: State) -> bool:
    """Every patch the base ledger lists, under any heading, is re-applied
    (and under an exact heading again) or set aside with its note."""
    if s.files is None or s.branch is None:
        return False
    lines, exact = set(s.files.lines), {e.patch for e in s.branch.ledger if e.form == EXACT}
    return all((("reapplied", e.patch) in lines and e.patch in exact)
               or (("set-aside", e.patch) in lines and e.patch in s.files.notes) for e in s.main.ledger)


def _set_aside_not_applied(s: State) -> bool:
    if s.files is None:
        return True
    aside = {p for k, p in s.files.lines if k == "set-aside"}
    again = {p for k, p in s.files.lines if k == "reapplied"}
    if aside & again:
        return False
    if s.branch is None:
        return True
    if not again <= {p for k, p in s.branch.commits if k == "pick"}:
        return False
    if s.mark is None:
        return True
    return not aside & ({e.patch for e in s.branch.ledger if e.form == EXACT} | content(s, s.branch.tree).eff)


def _work_kept(s: State) -> bool:
    held = s.dirty | s.stash | s.kept | ops(s.branch) | ({"d"} if s.head == "lost" else frozenset())
    return s.work <= held


def _gap_after_upstream(s: State) -> bool:
    b = s.branch
    if b is None:
        return True
    kinds = [k for k, _ in b.commits if k != "op"]
    at = kinds.index("merge") if "merge" in kinds else len(kinds)
    reverts = [p for k, p in b.commits if k == "revert"]
    picks = [p for k, p in b.commits if k == "pick"]
    return (all(k in ("revert", "aside") for k in kinds[:at])
            and all(k in ("pick", "reapply") for k in kinds[at + 1:])
            and reverts == sorted(set(reverts), reverse=True) and picks == sorted(set(picks))
            and set(picks) <= set(reverts))


INVARIANTS = {
    # Step 0 never discards operator work: an uncommitted change is
    # stashed, a commit on the unfinished import is kept under a new name,
    # a commit no ref holds stops the run.
    "OperatorWorkKept": _work_kept,
    # reapplied.txt calls a patch re-applied only when the branch picked it,
    # never both ways; once IMPORT READY is recorded a set-aside patch is
    # neither under an exact heading nor in the tree.
    "SetAsideNeverReportedApplied": _set_aside_not_applied,
    # On import/<SHA> every gap patch sits on top of the upstream merge:
    # set aside before it (newest first), re-applied after it (ledger
    # order), and only a set-aside patch is re-applied.
    "GapPatchesFollowTheMerge": _gap_after_upstream,
    # Every patch origin/main's ledger ever listed is still listed, was set
    # aside with its note by a merged import, or was retired by a decision.
    "MainAccountsForEveryPatch": lambda s: all(
        p in {e.patch for e in s.main.ledger} or p in s.accounted or p in s.retired for p in s.ever),
}

TRANSITIONS = {
    # IMPORT READY accounts for every ledgered patch: re-applied, or set
    # aside with its issue note. None rides through unrecorded.
    "NoPatchSilentlyLost": lambda s, st: not _ready(st) or _accounted(st.target),
    # IMPORT READY only when the tree is the release plus exactly the
    # re-applied patches.
    "ReadyTreeIsUpstreamPlusReapplied": lambda s, st: not _ready(st) or (
        st.target.branch is not None and content(st.target, st.target.branch.tree) == expected_tree(st.target)),
    # A step-0 stop changes nothing.
    "Step0StopChangesNothing": lambda s, st: not st.label.startswith("R: STOP") or s.run is None
    or not s.run.pc.startswith("s0") or not s.run.wrote,
    # A rerun on an IMPORT READY that still stands changes nothing.
    "RerunAfterReadyChangesNothing": lambda s, st: not (
        s.run is not None and s.run.pc == "s0" and ready_valid(s) and not s.pushed and s.main.rel < s.sha
        and st.kind == STEP) or st.target == s._replace(run=None),
}


def converged(s: State) -> bool:
    """Nothing running, and IMPORT READY stands for today's origin/main (or
    the import is pushed or merged)."""
    return quiescent(s) and (ready_valid(s) or s.pushed or s.main.rel >= s.sha)


# After any crash, ordinary reruns reach IMPORT READY.
RECOVERABLE = {"ImportConverges": converged}


def _at(s: State, pc: str) -> bool:
    return s.run is not None and s.run.pc == pc


WITNESSES = {
    "ready": ready_valid,
    "reapplied-and-set-aside": lambda s: ready_valid(s) and s.files is not None
    and {k for k, _ in s.files.lines} == {"reapplied", "set-aside"},
    "empty-pick": lambda s: _at(s, "s6.abort") and s.run is not None and _fate(s, s.sha, s.run.todo[0]) == EMPTY,
    "crash-in-pick": lambda s: s.run is None and s.inprog == "pick",
    "conflict-stashed": lambda s: OWN_CONFLICT in s.stash,
    "half-absorbed-reapplied": lambda s: s.files is not None and any(
        k == "reapplied" and _fate(s, s.sha, p) == HALF for k, p in s.files.lines),
    "crash-in-merge": lambda s: s.run is None and s.inprog == "merge",
    "aside-without-note": lambda s: s.run is None and s.files is not None and any(
        k == "set-aside" and p not in s.files.notes for k, p in s.files.lines),
    "rebuilt-after-main-moved": lambda s: ready_valid(s) and s.moves > 0,
    "rerun-after-removed-files": lambda s: _at(s, "s0.branch") and s.mark is not None,
    "stashed": lambda s: bool(s.stash),
    "kept-branch": lambda s: any(w.startswith("c") for w in s.kept),
    "ready-after-operator-work": lambda s: ready_valid(s) and bool(s.stash) and bool(s.kept),
    "changed-after-ready": lambda s: "late" in s.used and s.run is None and not s.pushed,
    "lost-head-kept": lambda s: "d" in s.kept,
    "rebase": lambda s: s.inprog == "rebase",
    "ready-after-fix": lambda s: ready_valid(s) and s.main.ver > 0,
    "merged": lambda s: s.main.rel >= 1,
    "reworked-imported": lambda s: s.main.rel == 2 and any(e.patch >= 1 for e in s.main.ledger),
    "retired": lambda s: bool(s.retired) and s.main.rel >= 1,
    "set-aside-merged": lambda s: bool(s.accounted),
    "half-absorbed-ready": lambda s: ready_valid(s) and s.branch is not None and any(
        e.absorbed for e in s.branch.ledger),
}


CONFIGS = {
    # Every fate of two patches, a crash after every write, origin/main
    # moving, $R removed, the operator on another branch.
    "crash": Config("crash", main_moves=1, drop_files=True, leave=True,
                    witnesses=("ready", "reapplied-and-set-aside", "empty-pick", "crash-in-pick", "crash-in-merge",
                               "conflict-stashed",
                               "aside-without-note", "rebuilt-after-main-moved", "rerun-after-removed-files")),
    # The operator edits and commits on an unfinished import; reruns keep both.
    "operator": Config("operator", patches=1, edits=True, commits=True,
                       witnesses=("stashed", "kept-branch", "ready-after-operator-work")),
    # What step 0 refuses until the operator acts: a commit after IMPORT
    # READY, a detached HEAD on a new commit, a rebase in progress.
    "operator-stops": Config("operator-stops", patches=1, fates=(APPLIES, CONFLICTS), edits=True,
                             after_ready=True, detached=True, rebase=True, merge=True, drop_files=True,
                             skip=frozenset({"ImportConverges"}),
                             witnesses=("changed-after-ready", "lost-head-kept", "rebase", "stashed")),
    # A near-miss heading: step 3 stops until an MR fixes it.
    "near-miss": Config("near-miss", forms=(EXACT, NEAR), fix=True, skip=frozenset({"ImportConverges"}),
                        witnesses=("ready-after-fix",)),
    # Unledgered changes the import stops on, until an MR reverts them.
    "stray": Config("stray", patches=1, strays=(OWN_PATH, ON_PATCH, ON_RELEASE), fix=True,
                    skip=frozenset({"ImportConverges"}), witnesses=("ready-after-fix",)),
    # Two imports in a row, merged, with a reworked and a retired patch.
    "rework": Config("rework", patches=1, max_rel=2, merge=True, rework=True, retire=True,
                     witnesses=("merged", "set-aside-merged", "reworked-imported", "retired")),
    # With every patch applying: an unledgered change on a ledgered patch's
    # path, on other lines, survives the revert, the merge and the re-apply;
    # step 7's content proof stops on it until an MR reverts it.
    "stray-on-patch-path": Config("stray-on-patch-path", patches=1, fates=(APPLIES,), strays=(PATCH_PATH,), fix=True,
                                  skip=frozenset({"ImportConverges"}), witnesses=("ready-after-fix",)),
    # A wide patch that upstream absorbed on its second path: re-applied,
    # that path's line dropped, IMPORT READY.
    "half-absorbed": Config("half-absorbed", patches=1, wide=frozenset({0}), fates=(HALF,),
                            witnesses=("half-absorbed-reapplied", "half-absorbed-ready")),
    # A hidden `# GL#N <sha>` heading: step 3 stops until an MR fixes it.
    "hidden-heading": Config("hidden-heading", fates=(APPLIES,), forms=(EXACT, HIDDEN), fix=True,
                             skip=frozenset({"ImportConverges"}), witnesses=("ready-after-fix",)),
    # A text line `GL#N <sha>` after an exact heading: unlike a heading, it
    # is a bare line that step 3 refuses until an MR fixes it, so no patch
    # can hide in text.
    "text-heading": Config(
        "text-heading", forms=(EXACT, TEXT), fix=True, skip=frozenset({"ImportConverges"}),
        witnesses=("ready-after-fix",)),
}


@dataclass(frozen=True)
class Broken:
    """A reproduction of a real past defect: the change it undoes, the
    configuration that reaches it, the property that must catch it, where it
    was found and how it was fixed. A consequence is a step invariant the
    defect violates on the same edge as the named property."""

    config: str
    catches: str
    source: str
    fixed_in: str
    consequences: tuple[str, ...] = ()
    extra: frozenset[str] = field(default_factory=frozenset)


BROKEN = {
    "lax_ledger_heading": Broken(
        "near-miss", "NoPatchSilentlyLost",
        "escaped to main: only lines that start with `## ` were checked as headings, so a near miss "
        "(`##GL#`, a leading blank, `###`) hid its patch from the set-aside and the re-apply. The hidden "
        "patch's change stays under the upstream merge, so the READY tree breaks at the same step",
        "step 3 refuses every line in which a `#` comes before the first letter or digit unless it is an "
        "exact heading or the line-1 title; step 7 also proves the tree by content, which stops on the hidden "
        "patch's change by itself",
        consequences=("ReadyTreeIsUpstreamPlusReapplied",), extra=frozenset({"path_only_step_7"})),
    "single_hash_heading_unchecked": Broken(
        "hidden-heading", "NoPatchSilentlyLost",
        "escaped to main, found by this model: step 3 checked only lines that start with blanks, then `##`, "
        "so a `# GL#N <sha>` line was no heading to the check or to all.txt: its patch was never set aside, "
        "re-applied or noted, its path lines rode in the section above, and its change stayed under the "
        "upstream merge into IMPORT READY",
        "step 3 refuses every line in which a `#` comes before the first letter or digit unless it is an "
        "exact heading or the line-1 title; step 7's content proof also stops on the hidden patch's change by "
        "itself",
        consequences=("ReadyTreeIsUpstreamPlusReapplied",), extra=frozenset({"path_only_step_7"})),
    "bare_line_unchecked": Broken(
        "text-heading", "NoPatchSilentlyLost",
        "escaped to main, found by this model: step 3 checked only heading-like lines and path lines before "
        "the first heading, so a text line `GL#N <sha>` after an exact heading passed as free text. When the "
        "exact patch above it was set aside and upstream made the text patch's change, its path lines left "
        "with that section, the tree equalled the release, both step-7 proofs passed and IMPORT READY "
        "carried no record of the text patch",
        "step 3, and the gap release ledger proof, refuse every non-blank line that is not an exact heading, "
        "the line-1 title or a `- path: ` line"),
    "path_only_step_7": Broken(
        "stray-on-patch-path", "ReadyTreeIsUpstreamPlusReapplied",
        "escaped to main, found by this model: step 7 compared path names only, so an unledgered change on a "
        "ledgered patch's path, on other lines, survived the revert, the merge and the re-apply into IMPORT READY",
        "step 7 also replays each ledgered patch in ledger order onto the release in a scratch index and "
        "requires the result to equal the tree outside the site layer"),
    "absorbed_path_line_kept": Broken(
        "half-absorbed", "ImportConverges",
        "escaped to main, found by this model: a wide patch that upstream absorbed on its second path was "
        "re-applied with its section copied whole, so step 7 stopped on the stale path line on every rerun",
        "step 6 drops a listed path that the patch changed and its copy no longer changes, with an issue note"),
    "reset_discards_uncommitted": Broken(
        "operator", "OperatorWorkKept",
        "escaped to main: step 0 ran `git reset --hard` on the unfinished import, discarding the "
        "operator's uncommitted changes",
        "step 0 stashes them under a printed name, after every stop check"),
    "reset_deletes_added_commits": Broken(
        "operator", "OperatorWorkKept",
        "escaped to main: step 0 deleted import/<SHA> whatever its tip, losing commits the operator "
        "added to an unfinished import",
        "step 0 deletes the branch only when its last reflog entry is the script's, else renames it"),
    "detached_head_left_behind": Broken(
        "operator-stops", "OperatorWorkKept",
        "escaped to main: with HEAD detached on a commit no ref contains, step 0 switched away and the "
        "commit was reachable only from the HEAD reflog",
        "step 0 stops first and names `git branch <name> HEAD`"),
    "stash_before_rebase_stop": Broken(
        "operator-stops", "Step0StopChangesNothing",
        "found before merge: with a rebase in progress on the unfinished import, step 0 stashed the "
        "changes and only then stopped, with the message for an operation outside the import",
        "step 0 checks for a rebase or `git am` before anything is set aside"),
}


def spec(cfg: Config) -> Spec[State]:
    return Spec(
        name=cfg.name + ("" if not cfg.broken else " +" + ",".join(sorted(cfg.broken))),
        initial=initial(cfg),
        successors=lambda s: successors(cfg, s),
        invariants={k: v for k, v in INVARIANTS.items() if k not in cfg.skip},
        quiescent=quiescent,
        transition_invariants={k: v for k, v in TRANSITIONS.items() if k not in cfg.skip},
        recoverable={k: v for k, v in RECOVERABLE.items() if k not in cfg.skip},
        witnesses={k: WITNESSES[k] for k in cfg.witnesses},
        max_states=cfg.max_states,
    )


def broken_config(flag: str) -> Config:
    b = BROKEN[flag]
    return replace(CONFIGS[b.config], broken=frozenset({flag}) | b.extra)
