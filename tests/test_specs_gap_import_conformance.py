"""Trace conformance of the real gap release import against its model
(tests/specs/gap_import_conformance.py). The real script runs on the
throwaway repositories of tests/test_gap_import_release.py; every stored
state it leaves must be one the model allows, and every run must end with
the outcome the model predicts. The mutants at the end change one real step
each, in a copy of the script, and must fail on a named event."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

import tests.test_gap_import_release as harness
from tests.helpers_airgap import gen_sign_keypair
from tests.specs.gap_import import APPLIES, CONFLICTS, EMPTY, ON_RELEASE, OWN_CONFLICT, Config
from tests.specs.gap_import_conformance import Conformance, Disagreement, Patch, Projector, Recorder
from tests.test_gap_import_release import World, with_line

PATCHES = (Patch(41, "README.md", "gap 41"), Patch(42, "src/app.py", "gap 42"), Patch(43, "lib/data.txt", "gap 43"))
LINES = {"README.md": 2, "src/app.py": 9, "lib/data.txt": 4}
STRAY = ("README.md", "stray 5")
EDIT = "docs/release-notes.md"  # the file the operator edits
# Writes of a full rebuild that the snapshots see. Step 6 reads each pick's
# changed paths (git diff-tree) right after its `reapplied` append, so that
# append is seen on its own.
CRASH_POINTS = 23


@pytest.fixture(scope="module")
def keys(tmp_path_factory):
    root = tmp_path_factory.mktemp("keys")
    key = gen_sign_keypair(root)
    anchor = root / "anchor.pub"
    subprocess.run(["openssl", "pkey", "-in", str(key), "-pubout", "-out", str(anchor)], check=True,
                   capture_output=True)
    return key, anchor


class Recorded:
    """One world, recorded. Three patches: the release conflicts with GL#41,
    leaves GL#42 to apply and makes GL#43's change itself; or (stray) GL#42
    alone and an unledgered line that the release changes too."""

    def __init__(self, root: Path, keys, *, stray: bool = False):
        self.w = w = World(root, keys)
        w.create_fork(w.r1)
        patches = PATCHES[1:2] if stray else PATCHES
        for patch in patches:
            w.patch(patch.issue, {patch.path: with_line(w.read(patch.path), LINES[patch.path], patch.line)},
                    f"GL#{patch.issue}\n\nGap-Patch: GL#{patch.issue}\n")
        if stray:
            w.stray({STRAY[0]: with_line(w.read(STRAY[0]), 5, STRAY[1])})
        readme = with_line(with_line(w.up_text("README.md"), 2, "upstream 2"), 5, "upstream 5")
        self.sha = w.release({"README.md": readme, "src/app.py": w.up_text("src/app.py") + "app 21\n",
                              "lib/data.txt": with_line(w.up_text("lib/data.txt"), 4, "gap 43")}, "Release 2")
        cfg = Config("conformance", patches=len(patches), strays=(ON_RELEASE,) if stray else (), main_moves=1,
                     edits=True, commits=True, drop_files=True)
        projector = Projector(w.fork, self.sha, (w.r1, self.sha), patches, STRAY if stray else None, EDIT)
        self.c = Conformance(cfg, projector)
        self.rec = Recorder(w.root, w.fork, w.bare, self.sha, w.releases, self.c)
        self.rec.start(((APPLIES,),) if stray else ((CONFLICTS, APPLIES, EMPTY),))

    def run(self, crash_at: int | None = None, crash_on: str = "") -> subprocess.CompletedProcess[str]:
        return self.rec.run(lambda prefix, extra: self.w.run(self.sha, path_prefix=prefix, extra={**extra}),
                            crash_at, crash_on)

    def labels(self) -> str:
        return "\n".join(self.c.trace)


def last(result: subprocess.CompletedProcess[str]) -> str:
    return result.stdout.rstrip("\n").splitlines()[-1]


def test_an_import_with_every_fate_conforms(tmp_path, keys):
    r = Recorded(tmp_path, keys)

    assert last(r.run()) == f"IMPORT READY {r.sha}"
    assert r.c.converged()
    trace = r.labels()
    for label in ("R: cherry-pick patch 0 stops (conflicts)", "R: cherry-pick patch 1",
                  "R: cherry-pick patch 2 stops (empty)", "R: abort the cherry-pick", "R: write the marker"):
        assert label in trace, trace

    again = r.run()  # the no-op
    assert last(again) == f"IMPORT READY {r.sha}" and "unchanged since IMPORT READY" in again.stdout
    assert r.c.trace[-1] == "R ready" and r.c.converged()

    other = r.w.root / "maintainer"
    r.w.git(r.w.root, "clone", "-q", str(r.w.bare), str(other))
    r.w.commit(other, {"gap/records/note.md": "note\n"}, "Record")
    r.w.git(other, "push", "-q", "origin", "main")
    r.rec.environment("an unrelated MR merges to main")
    assert last(r.run()) == f"IMPORT READY {r.sha}"  # rebuilt on the new origin/main
    assert r.c.converged()


def test_a_crash_after_every_write_then_an_ordinary_rerun_conforms(tmp_path, keys):
    """From IMPORT READY with `$R` removed (a full rebuild), run n is killed
    right after its n-th write, then an ordinary rerun must reach IMPORT
    READY; n grows until a run finishes."""
    r = Recorded(tmp_path, keys)
    assert last(r.run()) == f"IMPORT READY {r.sha}"
    n = 1
    while True:
        shutil.rmtree(r.w.releases / r.sha)
        r.rec.environment("the operator removes $R")
        if r.run(crash_at=n).returncode >= 0:
            break
        assert r.c.trace[-1] == "R crash"
        assert last(r.run()) == f"IMPORT READY {r.sha}"
        assert r.c.converged(), r.labels()
        n += 1
    assert n - 1 == CRASH_POINTS, r.labels()
    # The script's own state left by a crash: a conflicted pick and a staged
    # ledger are stashed on the rerun (the stash also ends the pick); an empty
    # pick leaves nothing to stash and is aborted.
    stash, abort = "R: stash the unfinished import's changes", "R: abort the pick"
    assert next_run(r.c.trace, "R: cherry-pick patch 0 stops (conflicts)")[0] == stash
    assert abort not in next_run(r.c.trace, "R: cherry-pick patch 0 stops (conflicts)")
    assert next_run(r.c.trace, "R: cherry-pick patch 2 stops (empty)")[0] == abort
    assert next_run(r.c.trace, "R: stage the ledger cut to its title")[0] == stash
    assert next_run(r.c.trace, "R: stage the re-applied sections")[0] == stash


def next_run(trace: list[str], label: str) -> list[str]:
    """The model steps of the run after the crash that followed label."""
    for i, line in enumerate(trace[:-1]):
        if line.endswith(label) and trace[i + 1] == "R crash":
            rest = trace[i + 2:]
            end = next(j for j, item in enumerate(rest) if item in ("R crash", "R ready", "R stop"))
            return [label for item in rest[:end] for label in item.split(" ~ ", 1)[1].split(" / ")
                    if label != "R: run the import"]
    raise AssertionError(f"no crash right after {label!r}")


def test_the_scripts_own_conflict_is_stashed_on_every_rerun(tmp_path, keys):
    r = Recorded(tmp_path, keys, stray=True)
    for _ in range(3):
        assert last(r.run()).startswith("STOP: conflict in: README.md")
    assert all(OWN_CONFLICT in s.stash for s in r.c.candidates)
    assert r.w.git(r.w.fork, "stash", "list")  # however many entries, one model item
    assert not r.c.converged()


def test_operator_work_on_an_unfinished_import_conforms(tmp_path, keys):
    r = Recorded(tmp_path, keys)
    assert r.run(crash_at=3, crash_on="git cherry-pick").returncode < 0  # right after GL#42's pick
    r.w.commit(r.w.fork, {"docs/operator.md": "operator\n"}, "Operator commit")
    r.rec.environment("operator commits")
    (r.w.fork / EDIT).write_text("operator edit\n")
    r.rec.environment("operator edits")

    result = r.run()

    assert last(result) == f"IMPORT READY {r.sha}"
    assert r.c.converged()
    assert all(s.stash == {"e"} and s.kept == {"c1"} for s in r.c.candidates)


def test_a_crash_inside_the_reset_then_an_ordinary_rerun_conforms(tmp_path, keys):
    r = Recorded(tmp_path, keys)
    assert r.run(crash_at=1, crash_on="git cherry-pick").returncode < 0  # GL#41's conflict
    assert r.run(crash_at=1, crash_on="git stash").returncode < 0  # right after step 0's stash
    assert last(r.run()) == f"IMPORT READY {r.sha}"
    assert r.c.converged()
    assert all(s.stash == {OWN_CONFLICT} for s in r.c.candidates)


def test_an_operator_edit_on_an_empty_pick_is_stashed_and_the_stash_ends_the_pick(tmp_path, keys):
    r = Recorded(tmp_path, keys)
    assert r.run(crash_at=4, crash_on="git cherry-pick").returncode < 0  # GL#43's empty pick
    assert any(s.inprog == "pick-empty" for s in r.c.candidates)
    (r.w.fork / EDIT).write_text("operator edit\n")
    r.rec.environment("operator edits")

    assert last(r.run()) == f"IMPORT READY {r.sha}"

    assert r.c.converged() and all(s.stash == {"e"} for s in r.c.candidates)
    rerun = r.c.trace[r.c.trace.index("ENV operator edits ~ E: operator edits the unfinished import") + 1:]
    assert rerun[0] == "R git stash ~ R: run the import / R: stash the unfinished import's changes"
    assert not any("abort the pick" in line for line in rerun)


# --- teeth: the real script with one step changed must fail on a named event --------

MUTANTS = {
    "reverts oldest first": (False, "for (i = NR; i > 0; i--) print line[i]", "for (i = 1; i <= NR; i++) print line[i]",
                             "git revert"),
    "no cherry-pick abort": (False, "            git cherry-pick --abort\n            echo \"set-aside",
                             "            echo \"set-aside", "git cherry-pick"),
    "no stash of the import's own state": (True, '        git add -u\n        git stash push -q -m "import_release $SHA $KEPT"\n',
                                           "", "git merge"),
    "marker before the step 7 proof": (
        False,
        '    git diff --no-renames -z --name-only "$SHA" HEAD',
        ('    printf \'base %s\\ntip %s\\n\' "$BASE" "$(git rev-parse HEAD)" > "$MARK.tmp"\n    mv -f "$MARK.tmp" "$MARK"\n'
         '    git diff --no-renames -z --name-only "$SHA" HEAD'), "mv"),
}


@pytest.mark.parametrize("name", MUTANTS)
def test_a_changed_step_fails_on_its_event(tmp_path, keys, monkeypatch, name):
    stray, old, new, event = MUTANTS[name]
    text = (harness.REPO / harness.SCRIPT).read_text()
    assert text.count(old) == 1
    copy = tmp_path / "mutant"
    for relative in harness.SHIPPED:
        (copy / relative).parent.mkdir(parents=True, exist_ok=True)
        (copy / relative).write_text((harness.REPO / relative).read_text())
    (copy / harness.SCRIPT).write_text(text.replace(old, new))
    monkeypatch.setattr(harness, "SCRIPT", str(copy / harness.SCRIPT))  # World.run: fork / absolute path
    r = Recorded(tmp_path / "world", keys, stray=stray)

    with pytest.raises(Disagreement, match=f"^{event}: "):
        for _ in range(2):
            r.run()
