"""scripts/gap/import_release.sh: the ADR-0009 §4 release import.

Runs the real script from the fork checkout on throwaway repositories (upstream, signed
bundles the real bootstrap.sh accepts, a bare GitLab stand-in, a fork clone). Expected
trees, ledger and commit messages are computed independently and compared exactly.
"""

from __future__ import annotations

import io
import os
import re
import shlex
import shutil
import subprocess
import tarfile
from functools import cache
from pathlib import Path

import pytest
from scripts.gap import release

from tests.helpers_airgap import (
    REPO,
    gen_sign_keypair,
    reference_docs_member,
    sha256_bytes,
    sign_sums,
)
from tests.helpers_task_artifact import copy_task_tools, task_manifest, task_members

SCRIPT = "scripts/gap/import_release.sh"
SHIPPED = (SCRIPT, "scripts/airgap/common.sh", "scripts/airgap/release_facts.py",
           "scripts/airgap/collection-policy.env")
TOOLS = ("git", "openssl", "sha256sum", "tar", "awk", "sed", "sh")
PATH = os.pathsep.join(dict.fromkeys([*(str(Path(shutil.which(t) or "/usr/bin/x").parent) for t in TOOLS),
                                      "/usr/bin", "/bin"]))
RUN_DATE = "1800000000 +0000"
TITLE = "# Gap patches\n\nFree text before the first section stays.\n"


@cache
def _task_members() -> dict[str, bytes]:
    return task_members()


@pytest.fixture(scope="module")
def keys(tmp_path_factory):
    root = tmp_path_factory.mktemp("keys")
    key = gen_sign_keypair(root)
    anchor = root / "anchor.pub"
    subprocess.run(["openssl", "pkey", "-in", str(key), "-pubout", "-out", str(anchor)],
                   check=True, capture_output=True)
    return key, anchor


def lines(prefix: str, count: int) -> str:
    return "".join(f"{prefix} {n}\n" for n in range(1, count + 1))


def with_line(text: str, number: int, new: str) -> str:
    rows = text.splitlines(keepends=True)
    rows[number - 1] = new + "\n"
    return "".join(rows)


class World:
    """Upstream, signed bundles, the GitLab stand-in and the fork clone."""

    def __init__(self, root: Path, keys: tuple[Path, Path]):
        root.mkdir(parents=True, exist_ok=True)
        self.root = root
        self.key, anchor = keys
        self.anchor = root / "trust" / "anchor.pub"
        self.anchor.parent.mkdir(parents=True)
        shutil.copy(anchor, self.anchor)
        self.clock = 1700000000
        (root / "home").mkdir()
        (root / "home" / ".gitconfig").write_text("")
        (root / "tmp").mkdir()
        self.up = root / "upstream"
        self.bare = root / "gitlab.git"
        self.fork = root / "fork clone"
        self.bundles = root / "bundles dir"
        self.releases = root / "releases dir"
        self.bundles.mkdir()
        self.up.mkdir()
        self.git(self.up, "init", "-q", "-b", "main")
        for relative in SHIPPED:
            (self.up / relative).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy(REPO / relative, self.up / relative)
        copy_task_tools(self.up)
        self.r1 = self.release({
            "README.md": lines("readme", 10), "src/app.py": lines("app", 20),
            "lib/data.txt": lines("data", 5), "airgap.env.example": "INTERNAL_REGISTRY=example\n",
            "docs/release-notes.md": "# Release notes\n",
        }, "Release 1")

    # -- plumbing --------------------------------------------------------
    def env(self, date: str | None = None) -> dict[str, str]:
        if date is None:
            self.clock += 60
            date = f"{self.clock} +0000"
        return {"PATH": PATH, "HOME": str(self.root / "home"), "TMPDIR": str(self.root / "tmp"),
                "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": str(self.root / "home" / ".gitconfig"),
                "GIT_AUTHOR_NAME": "Gap Maintainer", "GIT_AUTHOR_EMAIL": "gap@example.invalid",
                "GIT_COMMITTER_NAME": "Gap Maintainer", "GIT_COMMITTER_EMAIL": "gap@example.invalid",
                "GIT_AUTHOR_DATE": date, "GIT_COMMITTER_DATE": date}

    def git(self, cwd: Path, *args: str) -> str:
        return subprocess.run(["git", *args], cwd=cwd, env=self.env(), check=True,
                              capture_output=True, text=True).stdout

    def raw(self, cwd: Path, *args: str) -> bytes:
        return subprocess.run(["git", *args], cwd=cwd, env=self.env(), check=True, capture_output=True).stdout

    def commit(self, repo: Path, edits: dict[str, str | None], message: str) -> str:
        for relative, content in edits.items():
            path = repo / relative
            if content is None:
                path.unlink()
            else:
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(content, encoding="utf-8")
        self.git(repo, "add", "-A")
        subprocess.run(["git", "commit", "-q", "--cleanup=verbatim", "-F", "-"], cwd=repo, env=self.env(),
                       input=message.encode(), check=True, capture_output=True)
        return self.git(repo, "rev-parse", "HEAD").strip()

    # -- upstream releases -------------------------------------------------
    def release(self, edits: dict[str, str | None], message: str, **bundle) -> str:
        sha = self.commit(self.up, edits, message)
        self.bundle(sha, **bundle)
        return sha

    def bundle(self, sha: str, *, name_sha: str | None = None, key: Path | None = None, tamper=None,
               append=None, origin: str = "upstream") -> Path:
        """A signed tarball whose repo.bundle HEAD is upstream HEAD and whose
        MANIFEST and file name say name_sha (default: sha), and whose MANIFEST
        declares `origin` ("" leaves the line out)."""
        name_sha = name_sha or sha
        stage = self.root / "stage" / f"{name_sha}-{len(list(self.bundles.iterdir()))}"
        stage.mkdir(parents=True)
        self.git(self.up, "bundle", "create", "-q", str(stage / "repo.bundle"), "HEAD", "main")
        key = key or self.key
        subprocess.run(["openssl", "pkey", "-in", str(key), "-pubout", "-out", str(stage / "sneakernet-signing.pub")],
                       check=True, capture_output=True)
        files = {
            "bootstrap.sh": (REPO / "scripts/airgap/bootstrap.sh").read_bytes(),
            "repo.bundle": (stage / "repo.bundle").read_bytes(),
            "reference-docs.tar.gz": reference_docs_member(),
            "qdrant-image.tar": b"qdrant", "openobserve-image.tar": b"openobserve", "otelcol-image.tar": b"otelcol",
            f"app-ingest-{name_sha}.tar": b"ingest", f"app-agent-{name_sha}.tar": b"agent",
            "MANIFEST.txt": (f"sha: {name_sha}\n" + task_manifest() + (f"origin: {origin}\n" if origin else "")).encode(),
            **_task_members(),
            "PACKING_RECORD.txt": b"record\n", "sbom.json": b'{"images": []}\n',
            "THIRD-PARTY-NOTICES.txt": b"notices\n",
            "sneakernet-signing.pub": (stage / "sneakernet-signing.pub").read_bytes(),
        }
        for name, content in files.items():
            (stage / name).write_bytes(content)
        (stage / "SHA256SUMS").write_text("".join(f"{sha256_bytes(c)}  {n}\n" for n, c in files.items()))
        sign_sums(stage, key)
        if tamper:
            tamper(stage)
        tarball = self.bundles / f"qdrant-pdf-rag-{name_sha}.tar"
        subprocess.run(["tar", "-cf", str(tarball), "-C", str(stage), *files, "SHA256SUMS", "SHA256SUMS.sig"],
                       check=True, capture_output=True)
        if append:  # Members the signature does not cover.
            with tarfile.open(tarball, "a") as archive:
                for info, data in append(self):
                    archive.addfile(info, data)
        Path(f"{tarball}.sha256").write_text(f"{sha256_bytes(tarball.read_bytes())}  {tarball.name}\n")
        return tarball

    # -- the fork --------------------------------------------------------
    def create_fork(self, release: str) -> None:
        """ADR-0009 §4 fork creation: push the release history, then commit
        the site layer with the Upstream-Release trailer."""
        self.git(self.root, "init", "-q", "--bare", "-b", "main", str(self.bare))
        self.git(self.up, "push", "-q", str(self.bare), f"{release}:refs/heads/main")
        self.git(self.root, "clone", "-q", str(self.bare), str(self.fork))
        self.commit(self.fork, {"gap/README.md": "Gap entry point\n", "gap/patches.md": TITLE},
                    f"Create the gap fork\n\nUpstream-Release: {release}\n")
        self.git(self.fork, "push", "-q", "origin", "main")

    def patch(self, issue: int, edits: dict[str, str | None], message: str, free_text: str = "") -> str:
        """One gap patch commit, then its ledger section in a second commit."""
        sha = self.commit(self.fork, edits, message)
        ledger = self.fork / "gap/patches.md"
        section = f"## GL#{issue} {sha}\n" + "".join(f"- path: {p}\n" for p in edits) + free_text
        ledger.write_text(ledger.read_text(encoding="utf-8") + section, encoding="utf-8")
        self.commit(self.fork, {}, f"Ledger GL#{issue}")
        self.git(self.fork, "push", "-q", "origin", "main")
        return sha

    def stray(self, edits: dict[str, str | None]) -> str:
        sha = self.commit(self.fork, edits, "An unledgered change to an upstream-owned path")
        self.git(self.fork, "push", "-q", "origin", "main")
        return sha

    def read(self, relative: str) -> str:
        return (self.fork / relative).read_text(encoding="utf-8")

    def up_text(self, relative: str) -> str:
        return (self.up / relative).read_text(encoding="utf-8")

    # -- running the script ----------------------------------------------
    def run(self, sha: str, *, path_prefix: str = "", extra: dict[str, str | None] | None = None):
        env = self.env(RUN_DATE)
        env.update(SHA=sha, BUNDLE=str(self.bundles / f"qdrant-pdf-rag-{sha}.tar"),
                   SNEAKERNET_TRUSTED_PUB=str(self.anchor), FORK=str(self.fork), R=str(self.releases / sha))
        if path_prefix:
            env["PATH"] = path_prefix + os.pathsep + env["PATH"]
        for name, value in (extra or {}).items():
            if value is None:
                env.pop(name, None)
            else:
                env[name] = value
        return subprocess.run(["sh", str(self.fork / SCRIPT)], cwd=self.root, env=env, capture_output=True,
                              text=True, check=False, start_new_session=True, timeout=600)

    def refs(self, repo: Path, *, stash: bool = True) -> str:
        listed = self.git(repo, "for-each-ref", "--format=%(refname) %(objectname)")
        return listed if stash else "".join(r for r in listed.splitlines(keepends=True)
                                            if not r.startswith("refs/stash "))

    def tree(self, rev: str) -> dict[bytes, bytes]:
        """Blob ids by path outside the site layer."""
        entries = {}
        for entry in self.raw(self.fork, "ls-tree", "-r", "-z", rev).split(b"\0"):
            if entry:
                meta, path = entry.split(b"\t", 1)
                if not (path.startswith((b"gap/", b".gitlab/"))):
                    entries[path] = meta.split()[2]
        return entries

    def drift(self, release: str, rev: str) -> set[str]:
        before, after = self.tree(release), self.tree(rev)
        return {p.decode() for p in before.keys() | after.keys() if before.get(p) != after.get(p)}

    def ledger_paths(self, rev: str) -> set[str]:
        text = self.git(self.fork, "show", f"{rev}:gap/patches.md")
        return {line[len("- path: "):] for line in text.splitlines() if line.startswith("- path: ")}

    def message(self, rev: str) -> bytes:
        return self.raw(self.fork, "cat-file", "commit", rev).split(b"\n\n", 1)[1]

    def first_parents(self, rev: str, count: int) -> list[str]:
        return self.git(self.fork, "log", "--first-parent", f"-{count}", "--format=%s", rev).splitlines()


@pytest.fixture
def world(tmp_path, keys):
    return World(tmp_path, keys)


def last(result) -> str:
    return result.stdout.rstrip("\n").splitlines()[-1]


def assert_one_stop(result, expected: str) -> None:
    assert result.returncode != 0, result.stdout[-3000:]
    assert last(result) == expected, result.stdout[-3000:]
    assert result.stdout.count("STOP:") == 1, result.stdout[-3000:]


def assert_ready(world: World, result, sha: str) -> str:
    assert result.returncode == 0, result.stdout[-4000:]
    assert last(result) == f"IMPORT READY {sha}"
    assert "STOP:" not in result.stdout
    tip = world.git(world.fork, "rev-parse", f"refs/heads/import/{sha}").strip()
    # Step 7, computed independently: outside the site layer the fork equals
    # the release except exactly the paths the ledger lists.
    assert world.drift(sha, tip) == world.ledger_paths(tip)
    # The gap release proof accepts the READY tip against the same release.
    assert release.verify_ledger_proof(world.fork, sha, tip) == sorted(world.ledger_paths(tip))
    return tip


def reapplied(world: World, sha: str) -> list[str]:
    return (world.releases / sha / "reapplied.txt").read_text().splitlines()


# -- imports -----------------------------------------------------------------

def test_clean_import_without_gap_patches(world):
    world.create_fork(world.r1)
    main = world.git(world.fork, "rev-parse", "origin/main").strip()
    bare = world.refs(world.bare)
    r2 = world.release({"README.md": with_line(world.up_text("README.md"), 1, "readme one"),
                        "docs/new.md": "new\n",
                        "airgap.env.example": "INTERNAL_REGISTRY=example\nNEW_SITE_KEY=\n",
                        "docs/release-notes.md": "# Release notes\n\n- added NEW_SITE_KEY\n"}, "Release 2")

    result = world.run(r2)

    tip = assert_ready(world, result, r2)
    assert world.drift(r2, tip) == set()
    assert world.git(world.fork, "symbolic-ref", "HEAD").strip() == f"refs/heads/import/{r2}"
    assert world.message(tip) == f"Import upstream release {r2}\n\nUpstream-Release: {r2}\n".encode()
    assert world.git(world.fork, "rev-parse", f"{tip}^1", f"{tip}^2").split() == [main, r2]
    assert reapplied(world, r2) == []
    out = world.releases / r2
    assert "+NEW_SITE_KEY=" in (out / "env-keys.diff").read_text()
    assert "+- added NEW_SITE_KEY" in (out / "release-notes.diff").read_text()
    assert world.refs(world.bare) == bare  # The script never pushes.


SERVICES_LINE = ("Job services: .gitlab-ci.yml has a services line the last import's did not; "
                 'do the "Job services" follow-up (ADR-0009 §4, step 1) before the push')
NEXT_LINE = "Next: finish the follow-ups in ADR-0009 §4, then push with:"
QDRANT_A = "${CI_APPROVED_REGISTRY}/qdrant/qdrant@sha256:" + "a" * 64
QDRANT_B = "${CI_APPROVED_REGISTRY}/qdrant/qdrant@sha256:" + "b" * 64
PROBE_STORE = "${CI_APPROVED_REGISTRY}/openobserve/openobserve@sha256:" + "c" * 64
OWN_CI = (REPO / ".gitlab-ci.yml").read_text(encoding="utf-8")


def _job(name: str, *references: str, indent: str = "    ", inline: bool = False) -> str:
    """One job of a .gitlab-ci.yml with its services block."""
    if inline:
        services = f"  services: [{', '.join(references)}]\n"
    else:
        services = "  services:\n" + "".join(
            f"{indent}- name: {reference}\n{indent}  alias: {reference.split('/')[-1].split('@')[0]}\n"
            for reference in references)
    return f"{name}:\n{services}  script:\n    - run {name}\n"


# (what the release does to .gitlab-ci.yml, the file, whether the follow-up line is due)
JOB_SERVICE_RELEASES = [
    ("the file arrives with one job service", _job("sim", QDRANT_A), True),
    ("a comment, a script line and a second job on the same reference",
     "# header\n" + _job("sim", QDRANT_A).replace("    - name", "    # the mirrored service\n    - name")
     + "    - more\n" + _job("load", QDRANT_A), False),
    ("the pin of that service changes", _job("sim", QDRANT_B) + _job("load", QDRANT_B), True),
    ("a second service in a list at the key's own indentation",
     _job("sim", QDRANT_B) + _job("probes", QDRANT_B, PROBE_STORE, indent="  "), True),
    ("a job and its service reference leave", _job("sim", QDRANT_B), False),
    ("an inline list names another reference", _job("sim", QDRANT_A, inline=True), True),
    ("the file leaves", None, False),
    # This repository's own file, so the rule reads the form its services are written in.
    ("this repository's file arrives", OWN_CI, True),
    ("its text changes outside every services block", OWN_CI + "# a note\n", False),
    ("the pin of its last job service moves", "@sha256:".join([*OWN_CI.split("@sha256:")[:-1],
                                                               "d" * 64 + OWN_CI.split("@sha256:")[-1][64:]]), True),
]


def _merge_import(world: World, sha: str) -> None:
    """The maintainer merges the import's MR with a merge commit."""
    world.git(world.fork, "push", "-q", "origin", f"import/{sha}")
    world.git(world.fork, "switch", "-q", "-C", "main", "origin/main")
    world.git(world.fork, "merge", "-q", "--no-ff", "-m", f"Merge branch 'import/{sha}' into 'main'", f"import/{sha}")
    world.git(world.fork, "push", "-q", "origin", "main", f":import/{sha}")


def test_a_job_service_the_last_import_did_not_name_prints_one_follow_up_line(world):
    # ADR-0009 §4 step 1, "Job services": the operator mirrors a job service image before the
    # push. The import says so, in one fixed line that names no image, exactly when a services
    # line of the release's .gitlab-ci.yml is not in the last import's.
    world.create_fork(world.r1)
    for number, (what, ci, due) in enumerate(JOB_SERVICE_RELEASES, start=2):
        sha = world.release({".gitlab-ci.yml": ci, "README.md": world.up_text("README.md") + f"release {number}\n"},
                            f"Release {number}: {what}")
        result = world.run(sha)
        assert_ready(world, result, sha)
        printed = result.stdout.splitlines()
        assert [line for line in printed if "Job services" in line] == ([SERVICES_LINE] if due else []), what
        assert printed[-3:-1] == [NEXT_LINE, f"  git -C '{world.fork}' push origin 'import/{sha}'"], what
        if due:
            assert printed[-4] == SERVICES_LINE, what
        assert "sha256:" not in result.stdout.split("Gap patches (")[-1], what  # the line names no image
        if number in (2, 3):
            # A rerun after success says the same and changes nothing.
            before = _snapshot(world, sha)
            again = world.run(sha)
            assert_ready(world, again, sha)
            assert "nothing changed" in again.stdout
            assert again.stdout.splitlines().count(SERVICES_LINE) == int(due), what
            assert _snapshot(world, sha) == before
        _merge_import(world, sha)


def test_ledgered_patches_reapply_in_ledger_order_and_again_on_the_next_release(world):
    world.create_fork(world.r1)
    app = world.read("src/app.py")
    p11 = world.patch(11, {"src/app.py": with_line(app, 3, "gap 11")}, "GL#11 change\n\nGap-Patch: GL#11\n",
                      "Title: first\n")
    p12 = world.patch(12, {"lib/data.txt": with_line(world.read("lib/data.txt"), 2, "gap 12")},
                      "GL#12 change\n\nGap-Patch: GL#12\n")
    # GL#13 builds on GL#11: re-applied in any other order, it conflicts.
    p13 = world.patch(13, {"src/app.py": with_line(world.read("src/app.py"), 3, "gap 13")},
                      "GL#13 change\n\nGap-Patch: GL#13\n", "Title: third\n")
    r2 = world.release({"src/app.py": with_line(world.up_text("src/app.py"), 18, "upstream 18"),
                        "README.md": world.up_text("README.md") + "more\n"}, "Release 2")

    result = world.run(r2)

    tip = assert_ready(world, result, r2)
    rows = [row.split() for row in reapplied(world, r2)]
    assert [row[:3] for row in rows] == [["reapplied", "GL#11", p11], ["reapplied", "GL#12", p12],
                                         ["reapplied", "GL#13", p13]]
    new = [row[3] for row in rows]
    assert world.first_parents(tip, 9) == [
        f"Re-apply gap patches after importing {r2}", "GL#13 change", "GL#12 change", "GL#11 change",
        f"Import upstream release {r2}", f"Set aside gap patches before importing {r2}",
        'Revert "GL#11 change"', 'Revert "GL#12 change"', 'Revert "GL#13 change"']
    for old, copy in zip((p11, p12, p13), new, strict=True):
        assert world.message(copy) == world.message(old)
    assert world.git(world.fork, "rev-list", "--reverse", f"{tip}~4..{tip}~1").split() == new
    assert world.read("gap/patches.md") == (
        TITLE + f"## GL#11 {new[0]}\n- path: src/app.py\nTitle: first\n"
        f"## GL#12 {new[1]}\n- path: lib/data.txt\n"
        f"## GL#13 {new[2]}\n- path: src/app.py\nTitle: third\n")
    app = world.read("src/app.py").splitlines()
    assert (app[2], app[17]) == ("gap 13", "upstream 18")

    # The next ordinary operation: the maintainer merges the MR, and the next
    # release imports on top of it, re-applying the re-applied copies.
    world.git(world.fork, "push", "-q", "origin", f"import/{r2}")
    world.git(world.fork, "switch", "-q", "-C", "main", "origin/main")
    world.git(world.fork, "merge", "-q", "--no-ff", "-m", f"Merge branch 'import/{r2}' into 'main'", f"import/{r2}")
    world.git(world.fork, "push", "-q", "origin", "main", f":import/{r2}")
    r3 = world.release({"lib/data.txt": with_line(world.up_text("lib/data.txt"), 5, "upstream 5")}, "Release 3")

    result = world.run(r3)

    tip3 = assert_ready(world, result, r3)
    assert [row.split()[:3] for row in reapplied(world, r3)] == [
        ["reapplied", "GL#11", new[0]], ["reapplied", "GL#12", new[1]], ["reapplied", "GL#13", new[2]]]
    assert world.git(world.fork, "rev-parse", f"{tip3}~4^2").strip() == r3
    assert world.read("lib/data.txt").splitlines()[1:] == ["gap 12", "data 3", "data 4", "upstream 5"]


def test_conflicting_or_empty_patch_stays_set_aside_and_the_rest_continue(world):
    world.create_fork(world.r1)
    p21 = world.patch(21, {"README.md": with_line(world.read("README.md"), 2, "gap 2")},
                      "GL#21 conflicts\n\nGap-Patch: GL#21\n")
    p22 = world.patch(22, {"lib/data.txt": with_line(world.read("lib/data.txt"), 1, "same fix")},
                      "GL#22 upstream makes it too\n\nGap-Patch: GL#22\n")
    p23 = world.patch(23, {"src/app.py": with_line(world.read("src/app.py"), 5, "gap 23")},
                      "GL#23 survives\n\nGap-Patch: GL#23\n", "Title: survives\n")
    r2 = world.release({"README.md": with_line(world.up_text("README.md"), 2, "upstream 2"),
                        "lib/data.txt": with_line(world.up_text("lib/data.txt"), 1, "same fix")}, "Release 2")

    result = world.run(r2)

    tip = assert_ready(world, result, r2)
    rows = reapplied(world, r2)
    assert rows[:2] == [f"set-aside GL#21 {p21}", f"set-aside GL#22 {p22}"]
    assert rows[2].split()[:3] == ["reapplied", "GL#23", p23]
    notes = (f"GL#21 {p21}: not re-applied on upstream release {r2}; rework or retire\n"
             f"GL#22 {p22}: not re-applied on upstream release {r2}; rework or retire\n")
    assert (world.releases / r2 / "issue-notes.txt").read_text() == notes
    for note in notes.splitlines():
        assert f"  {note}\n" in result.stdout
    assert world.read("gap/patches.md") == TITLE + f"## GL#23 {rows[2].split()[3]}\n- path: src/app.py\nTitle: survives\n"
    assert world.read("README.md") == world.up_text("README.md")
    assert world.drift(r2, tip) == {"src/app.py"}


# -- stops ---------------------------------------------------------------------

def test_unexpected_merge_conflict_stops_and_a_rerun_resets_to_the_same_stop(world):
    world.create_fork(world.r1)
    world.stray({"README.md": with_line(world.read("README.md"), 4, "gap 4")})
    r2 = world.release({"README.md": with_line(world.up_text("README.md"), 4, "upstream 4")}, "Release 2")
    expected = (f"STOP: conflict in: README.md; an unledgered change on main overlaps the release: rerun resets, "
                f'then open GitLab issue "Release import {r2} stopped" with the last 20 lines of this output')

    first = world.run(r2)
    assert_one_stop(first, expected)
    assert (world.fork / ".git" / "MERGE_HEAD").is_file()

    again = world.run(r2)
    assert_one_stop(again, expected)
    assert "Aborting the unfinished import's merge, revert or cherry-pick" in again.stdout


def test_an_unledgered_change_on_top_of_a_patch_stops_the_set_aside(world):
    world.create_fork(world.r1)
    p71 = world.patch(71, {"README.md": with_line(world.read("README.md"), 6, "gap 71")},
                      "GL#71\n\nGap-Patch: GL#71\n")
    world.stray({"README.md": with_line(world.read("README.md"), 6, "unledgered on top")})
    r2 = world.release({"src/app.py": world.up_text("src/app.py") + "more\n"}, "Release 2")

    result = world.run(r2)

    assert_one_stop(result, f"STOP: cannot set aside gap patch {p71}; an unledgered change overlaps it: rerun resets, "
                            f'then open GitLab issue "Release import {r2} stopped" with the last 20 lines of this output')


def test_a_stray_change_outside_the_site_layer_is_caught_by_step_7(world):
    world.create_fork(world.r1)
    world.patch(31, {"src/app.py": with_line(world.read("src/app.py"), 7, "gap 31")}, "GL#31\n\nGap-Patch: GL#31\n")
    world.stray({"src/stray.py": "unledgered\n"})
    r2 = world.release({"README.md": world.up_text("README.md") + "more\n"}, "Release 2")

    result = world.run(r2)

    assert_one_stop(result, "STOP: upstream-owned paths differ from the ledger (above: < ledgered only, "
                             "> changed only); ledger the change or revert it on main through an MR, then rerun")
    assert "> src/stray.py\n" in result.stdout
    assert "\n< " not in result.stdout


REFUSALS = {
    "bad-signature": "STOP: the bundle is not signed by SNEAKERNET_TRUSTED_PUB (FAIL line above); do not import it: "
                     "ask for a correctly signed bundle",
    "other-key": "STOP: the bundle is not signed by SNEAKERNET_TRUSTED_PUB (FAIL line above); do not import it: "
                 "ask for a correctly signed bundle",
    "corrupt-member": "STOP: a bundle member does not match the signed SHA256SUMS; do not import it: copy the "
                      "tarball again or ask for a new bundle",
    "list-member-twice": "STOP: a bundle member does not match the signed SHA256SUMS; do not import it: copy the "
                         "tarball again or ask for a new bundle",
    "list-one-space": "STOP: a bundle member does not match the signed SHA256SUMS; do not import it: copy the "
                      "tarball again or ask for a new bundle",
    "manifest-sha-two-spaces": "STOP: MANIFEST sha is not {sha}; check SHA against the tarball name and rerun",
    "manifest-line-without-separator": "STOP: the bundle is not an upstream release (its MANIFEST origin is not "
                                       "upstream; FAIL line above); do not import it: only signed upstream "
                                       "releases are imported",
    "manifest-value-carriage-return": "STOP: the bundle is not an upstream release (its MANIFEST origin is not "
                                      "upstream; FAIL line above); do not import it: only signed upstream "
                                      "releases are imported",
    "no-anchor": "STOP: no trust anchor: SNEAKERNET_TRUSTED_PUB must name the release public key received out of "
                 "band (there is no trust on first use); ask the gap maintainer for it, then rerun",
    "missing-anchor-file": "STOP: no trust anchor: SNEAKERNET_TRUSTED_PUB must name the release public key "
                           "received out of band (there is no trust on first use); ask the gap maintainer for it, "
                           "then rerun",
    "head-differs": "STOP: repo.bundle HEAD is not the MANIFEST sha {sha}; do not import it: ask for a new bundle",
    "equal": "STOP: {sha} is already imported (origin/main contains it: it is the last import or older); "
             "there is nothing to import",
    "older": "STOP: {sha} is already imported (origin/main contains it: it is the last import or older); "
             "there is nothing to import",
    "not-descendant": "STOP: {sha} does not descend from the last import {prev}; import the releases in order, "
                      "or ask the gap maintainer",
    "tracks-gap": "STOP: the release tracks gap/ or .gitlab/; do not import it: report it upstream",
    "ledger-duplicate": "STOP: gap/patches.md lists gap patch {dup} twice; fix the ledger on main through an MR, "
                        "then rerun",
    "ledger-merge": "STOP: gap/patches.md names {dup}, which is a merge commit, not a gap patch commit; fix the ledger on "
                    "main through an MR, then rerun",
    "ledger-unknown": "STOP: gap/patches.md names {dup}, which is not a commit on origin/main; fix the ledger on main "
                      "through an MR, then rerun",
    "in-progress": "STOP: a merge, revert, cherry-pick or rebase is in progress in FORK outside an unfinished import; "
                   "finish or abort it (git status shows which), then rerun",
    "backslash": "STOP: R must not contain a backslash (the release bootstrap cannot handle one); use another path "
                 "and rerun",
    "r-inside-fork": "STOP: R must be outside FORK; choose R outside the clone and rerun",
    "ledger-heading": 'STOP: gap/patches.md line 4 is not a ledger heading "## GL#NNN <full commit sha>"; '
                      "fix the ledger on main through an MR, then rerun",
    "dirty": "STOP: {fork} has local changes (listed above); commit or remove them, or ask the gap maintainer, "
             "then rerun",
    "r-not-sha": "STOP: R must end in /{sha} (R=/abs/path/releases/{sha}), because the reset deletes R; "
                 "fix R and rerun",
    "r-holds-fork": "STOP: FORK, BUNDLE and SNEAKERNET_TRUSTED_PUB must be outside R, because the reset deletes R; "
                    "move them or choose another R, then rerun",
}


def _signed_change(world, case):
    """A change the release key signs, so the signature and every checksum hold and only the
    release reader refuses the bundle."""
    def change(stage):
        manifest, listed = stage / "MANIFEST.txt", stage / "SHA256SUMS"
        if case == "manifest-sha-two-spaces":
            manifest.write_text(manifest.read_text().replace("sha: ", "sha:  ", 1))
        elif case == "manifest-line-without-separator":
            manifest.write_text(manifest.read_text() + "note\n")
        elif case == "manifest-value-carriage-return":
            manifest.write_bytes(manifest.read_bytes() + b"note: a\rjunk\n")
        entries = [f"{sha256_bytes((stage / name).read_bytes())}  {name}\n"
                   for name in (entry.split()[1] for entry in listed.read_text().splitlines())]
        if case == "list-member-twice":
            entries.append(entries[0])
        elif case == "list-one-space":
            entries[0] = entries[0].replace("  ", " ")
        listed.write_text("".join(entries))
        sign_sums(stage, world.key)
    return change


@pytest.mark.parametrize("case", sorted(REFUSALS))
def test_refusals_change_nothing(world, case, tmp_path):
    extra: dict[str, str | None] = {}
    prev, dup = world.r1, ""
    if case == "older":
        r2 = world.release({"README.md": "two\n"}, "Release 2")
        world.create_fork(r2)
        prev, sha = r2, world.r1
    else:
        world.create_fork(world.r1)
        sha = world.r1
    if case == "bad-signature":
        sha = world.release({"README.md": "two\n"}, "Release 2", tamper=lambda stage: (stage / "SHA256SUMS").write_text(
            (stage / "SHA256SUMS").read_text() + "0" * 64 + "  injected\n"))
    elif case == "other-key":
        sha = world.release({"README.md": "two\n"}, "Release 2", key=gen_sign_keypair(tmp_path / "home", "other.key"))
    elif case == "corrupt-member":
        sha = world.release({"README.md": "two\n"}, "Release 2",
                            tamper=lambda stage: (stage / "sbom.json").write_bytes(b"{}\n"))
    elif case in ("list-member-twice", "list-one-space", "manifest-sha-two-spaces",
                  "manifest-line-without-separator", "manifest-value-carriage-return"):
        sha = world.release({"README.md": "two\n"}, "Release 2", tamper=_signed_change(world, case))
    elif case in ("no-anchor", "missing-anchor-file"):
        sha = world.release({"README.md": "two\n"}, "Release 2")
        extra["SNEAKERNET_TRUSTED_PUB"] = None if case == "no-anchor" else str(world.root / "trust" / "absent.pub")
    elif case == "head-differs":
        world.release({"README.md": "two\n"}, "Release 2")
        sha = world.commit(world.up, {"README.md": "three\n"}, "Release 3")
        world.git(world.up, "reset", "-q", "--hard", "HEAD~1")  # repo.bundle HEAD: Release 2.
        world.bundle(world.git(world.up, "rev-parse", "HEAD").strip(), name_sha=sha)
    elif case == "not-descendant":
        world.git(world.up, "switch", "-q", "--orphan", "side")
        shipped = {relative: (REPO / relative).read_text() for relative in SHIPPED}
        copy_task_tools(world.up)
        sha = world.release({**shipped, "README.md": "side\n"}, "Unrelated release")
    elif case == "tracks-gap":
        sha = world.release({"gap/README.md": "upstream must not\n"}, "Release 2")
    elif case == "ledger-heading":
        world.commit(world.fork, {"gap/patches.md": TITLE + "## Notes\n"}, "A section the ledger format lacks")
        world.git(world.fork, "push", "-q", "origin", "main")
        sha = world.release({"README.md": "two\n"}, "Release 2")
    elif case in ("ledger-duplicate", "ledger-unknown"):
        dup = world.patch(61, {"src/app.py": "gap\n"}, "GL#61\n\nGap-Patch: GL#61\n")
        if case == "ledger-unknown":
            dup = "1" * 40
        world.commit(world.fork, {"gap/patches.md": world.read("gap/patches.md") + f"## GL#62 {dup}\n"}, "Ledger")
        world.git(world.fork, "push", "-q", "origin", "main")
        sha = world.release({"README.md": "two\n"}, "Release 2")
    elif case == "ledger-merge":
        world.git(world.fork, "switch", "-q", "-c", "feat")
        world.commit(world.fork, {"src/app.py": "gap\n"}, "GL#63\n\nGap-Patch: GL#63\n")
        world.git(world.fork, "switch", "-q", "main")
        world.git(world.fork, "merge", "-q", "--no-ff", "-m", "Merge GL#63", "feat")
        dup = world.git(world.fork, "rev-parse", "HEAD").strip()
        world.commit(world.fork, {"gap/patches.md": world.read("gap/patches.md") + f"## GL#63 {dup}\n- path: src/app.py\n"},
                     "Ledger")
        world.git(world.fork, "push", "-q", "origin", "main")
        with pytest.raises(release.ReleaseStop) as refused:
            release.verify_ledger_proof(world.fork, world.r1, "origin/main")
        assert str(refused.value) == f"STOP: gap/patches.md names {dup}, which is a merge commit, not a gap patch commit"
        sha = world.release({"README.md": "two\n"}, "Release 2")
    elif case == "in-progress":
        sha = world.release({"README.md": "two\n"}, "Release 2")
        world.git(world.fork, "switch", "-q", "-c", "topic")
        world.commit(world.fork, {"README.md": "topic\n"}, "Topic")
        world.git(world.fork, "switch", "-q", "main")
        world.commit(world.fork, {"README.md": "main\n"}, "Main")
        subprocess.run(["git", "merge", "topic"], cwd=world.fork, env=world.env(), capture_output=True, check=False)
        assert (world.fork / ".git" / "MERGE_HEAD").is_file()
    elif case == "backslash":
        sha = world.release({"README.md": "two\n"}, "Release 2")
        extra["R"] = str(world.root / "back\\slash" / sha)
    elif case == "r-inside-fork":
        sha = world.release({"README.md": "two\n"}, "Release 2")
        extra["R"] = str(world.fork / "releases" / sha)
    elif case == "dirty":
        sha = world.release({"README.md": "two\n"}, "Release 2")
        (world.fork / "README.md").write_text("operator edit\n")
    elif case == "r-not-sha":
        sha = world.release({"README.md": "two\n"}, "Release 2")
        extra["R"] = str(world.releases / "current")
    elif case == "r-holds-fork":
        sha = world.release({"README.md": "two\n"}, "Release 2")
        world.git(world.root, "clone", "-q", str(world.bare), str(world.releases / sha / "fork"))
        extra["FORK"] = str(world.releases / sha / "fork")
    fork_refs, bare_refs = world.refs(world.fork), world.refs(world.bare)
    status = world.git(world.fork, "status", "--porcelain")

    result = world.run(sha, extra=extra)

    assert_one_stop(result, REFUSALS[case].format(sha=sha, prev=prev, fork=world.fork, dup=dup))
    if case != "r-holds-fork":  # That case runs on a second clone.
        assert world.refs(world.fork) == fork_refs
        assert world.git(world.fork, "status", "--porcelain") == status
    assert world.refs(world.bare) == bare_refs


NO_PYTHON = ("STOP: python3 is required by the release reader and this host has none on PATH; nothing was "
             "changed: install python3, then rerun")


def test_a_host_without_python3_is_told_so_before_anything_changes_and_imports_once_it_has_one(world, tmp_path):
    """Step 1 asks the release reader, which needs python3. Without one a valid release stops at
    the input check with that cause and no line about the bundle; the same command imports it
    once python3 is on PATH."""
    world.create_fork(world.r1)
    sha = world.release({"README.md": "two\n"}, "Release 2")
    tools = tmp_path / "tools"
    tools.mkdir()
    names = {tool.name: tool for directory in reversed(PATH.split(os.pathsep)) for tool in Path(directory).iterdir()}
    for name, tool in names.items():
        if not name.startswith("python"):
            (tools / name).symlink_to(tool)
    assert shutil.which("python3", path=str(tools)) is None
    assert all(shutil.which(tool, path=str(tools)) for tool in TOOLS)
    fork_refs, bare_refs = world.refs(world.fork), world.refs(world.bare)
    status = world.git(world.fork, "status", "--porcelain")

    result = world.run(sha, extra={"PATH": str(tools)})

    assert_one_stop(result, NO_PYTHON)
    assert "FAIL" not in result.stdout and "not found" not in result.stdout
    assert (world.refs(world.fork), world.refs(world.bare)) == (fork_refs, bare_refs)
    assert world.git(world.fork, "status", "--porcelain") == status
    assert not (world.releases / sha).exists()
    assert_ready(world, world.run(sha), sha)


# -- members the signature does not cover ---------------------------------------

def _member(name: str, kind: bytes = tarfile.REGTYPE, link: str = "", data: bytes = b"planted\n"):
    info = tarfile.TarInfo(name)
    info.type, info.linkname = kind, link
    if kind == tarfile.REGTYPE:
        info.size = len(data)
        return info, io.BytesIO(data)
    return info, None


NOT_REGULAR = ("STOP: the tarball holds a member that is not a regular file (a link, directory or device); "
               "do not import it: ask for a new bundle")
NOT_PLAIN = ("STOP: the tarball holds a member that is not a plain file name (a path, .. or an unusual character) "
             "or holds one name twice; do not import it: ask for a new bundle")
UNLISTED = ("STOP: the tarball holds a member that the signed SHA256SUMS does not list; do not import it: "
            "ask for a new bundle")
HOSTILE = {
    # A wrongly signed bundle aims a scratch name at a file outside R.
    "symlink-wrong-key": (True, lambda w: [_member("empty.env", tarfile.SYMTYPE, str(w.root / "victim.txt"))],
                          NOT_REGULAR),
    # A correctly signed bundle aims another scratch name at it.
    "symlink-signed": (False, lambda w: [_member("patches.before", tarfile.SYMTYPE, str(w.root / "victim.txt"))],
                       NOT_REGULAR),
    "hardlink": (False, lambda w: [_member("reapplied.txt", tarfile.LNKTYPE, str(w.root / "victim.txt"))],
                 NOT_REGULAR),
    "directory": (False, lambda w: [_member("release", tarfile.DIRTYPE)], NOT_REGULAR),
    "dotdot": (False, lambda w: [_member("../../escaped.txt")], NOT_PLAIN),
    "absolute": (False, lambda w: [_member(str(w.root / "escaped.txt"))], NOT_PLAIN),
    "repeated-name": (False, lambda w: [_member("sbom.json", data=b"{}\n")], NOT_PLAIN),
    "unlisted": (False, lambda w: [_member("notes.txt")], UNLISTED),
}


def _outside(world: World, sha: str) -> dict[str, tuple[bytes, int]]:
    """Every file under the world root except the run's own: R, the fork's
    git directory (step 0 fetches) and TMPDIR."""
    skip = (world.releases / sha, world.fork / ".git", world.root / "tmp")
    return {str(p): (p.read_bytes(), p.stat().st_mtime_ns) for p in sorted(world.root.rglob("*"))
            if p.is_file() and not p.is_symlink() and not any(p.is_relative_to(s) for s in skip)}


@pytest.mark.parametrize("case", sorted(HOSTILE))
def test_unsigned_members_are_refused_before_use_and_the_next_signed_import_passes(world, case):
    world.create_fork(world.r1)
    world.patch(81, {"src/app.py": with_line(world.read("src/app.py"), 4, "gap 81")}, "GL#81\n\nGap-Patch: GL#81\n")
    (world.root / "victim.txt").write_text("keep\n")
    wrong_key, members, expected = HOSTILE[case]
    key = gen_sign_keypair(world.root / "home", "other.key") if wrong_key else None
    r2 = world.release({"README.md": world.up_text("README.md") + "more\n"}, "Release 2", key=key, append=members)
    before = _outside(world, r2)
    fork_refs = world.refs(world.fork)

    result = world.run(r2)

    assert_one_stop(result, expected)
    assert (world.root / "victim.txt").read_text() == "keep\n"
    assert not (world.releases / "escaped.txt").exists() and not (world.root / "escaped.txt").exists()
    assert _outside(world, r2) == before
    assert world.refs(world.fork) == fork_refs

    world.bundle(r2)  # The same release, packed and signed as pack.sh does.
    assert_ready(world, world.run(r2), r2)
    assert (world.root / "victim.txt").read_text() == "keep\n"


# -- idempotence -----------------------------------------------------------------

def _snapshot(world: World, sha: str) -> dict[str, object]:
    out = world.releases / sha
    files = {str(p.relative_to(out)): (p.read_bytes(), p.stat().st_mtime_ns)
             for p in sorted(out.rglob("*")) if p.is_file() and not p.is_symlink()}
    return {"fork": world.refs(world.fork), "bare": world.refs(world.bare),
            "head": world.git(world.fork, "symbolic-ref", "HEAD"),
            "status": world.git(world.fork, "status", "--porcelain", "--ignored"), "files": files}


def _patched_world(world: World) -> str:
    world.create_fork(world.r1)
    world.patch(41, {"README.md": with_line(world.read("README.md"), 2, "gap 41")}, "GL#41\n\nGap-Patch: GL#41\n")
    world.patch(42, {"src/app.py": with_line(world.read("src/app.py"), 9, "gap 42")}, "GL#42\n\nGap-Patch: GL#42\n")
    world.patch(43, {"lib/data.txt": with_line(world.read("lib/data.txt"), 4, "gap 43")}, "GL#43\n\nGap-Patch: GL#43\n")
    return world.release({"README.md": with_line(world.up_text("README.md"), 2, "upstream 2"),
                          "src/app.py": world.up_text("src/app.py") + "app 21\n"}, "Release 2")


def test_a_rerun_after_success_changes_nothing(world):
    r2 = _patched_world(world)
    assert_ready(world, world.run(r2), r2)
    before = _snapshot(world, r2)

    again = world.run(r2)

    assert_ready(world, again, r2)
    assert f"import/{r2} is already imported and unchanged since IMPORT READY; nothing changed" in again.stdout
    assert _snapshot(world, r2) == before

    # origin/main moved after IMPORT READY: the untouched branch is rebuilt on it.
    other = world.root / "maintainer"
    world.git(world.root, "clone", "-q", str(world.bare), str(other))
    moved = world.commit(other, {"gap/records/2026-10-30-note.md": "note\n"}, "Record")
    world.git(other, "push", "-q", "origin", "main")
    rebuilt = world.run(r2)
    tip = assert_ready(world, rebuilt, r2)
    assert world.git(world.fork, "merge-base", tip, moved).strip() == moved

    # A follow-up commit after IMPORT READY (§4: keys in gap/config/) is never
    # reset away: a rerun stops and keeps it.
    keys = world.commit(world.fork, {"gap/config/airgap.env": "NEW_SITE_KEY=x\n"}, "Apply key changes")
    after_follow_up = world.run(r2)
    assert_one_stop(after_follow_up, (
        f"STOP: import/{r2} changed after IMPORT READY; push it as it is with: "
        f"git -C '{world.fork}' push origin 'import/{r2}', and fix forward on its MR, or ask the gap maintainer"))
    assert world.git(world.fork, "rev-parse", f"import/{r2}").strip() == keys


CRASH = """#!/bin/sh
sub=$1
[ "$sub" != -C ] || sub=$3
if [ "$sub" = "$CRASH_SUB" ]; then
    n=$(cat "$CRASH_COUNT" 2>/dev/null || echo 0)
    n=$((n + 1))
    echo "$n" > "$CRASH_COUNT"
    if [ "$n" = "$CRASH_AT" ]; then
        case "$CRASH_MODE" in
            before) kill -KILL 0 ;;
            fail) exit 1 ;;
            after) "$REAL_GIT" "$@"; kill -KILL 0 ;;
        esac
    fi
fi
exec "$REAL_GIT" "$@"
"""


def _crash(world: World, sha: str, sub: str, at: int, mode: str):
    """Run the import with git interrupted at the at-th call of sub."""
    wrap = world.root / "wrap"
    wrap.mkdir(exist_ok=True)
    (wrap / "git").write_text(CRASH)
    (wrap / "git").chmod(0o755)
    (wrap / "count").unlink(missing_ok=True)
    crashed = world.run(sha, path_prefix=str(wrap), extra={
        "CRASH_SUB": sub, "CRASH_AT": str(at), "CRASH_MODE": mode, "CRASH_COUNT": str(wrap / "count"),
        "REAL_GIT": shutil.which("git")})
    assert crashed.returncode != 0
    assert "IMPORT READY" not in crashed.stdout
    return crashed


def _straight(tmp_path: Path, keys) -> tuple[World, str, str]:
    """The uninterrupted reference run of _patched_world: world, release, tip."""
    straight = World(tmp_path / "straight", keys)
    r2 = _patched_world(straight)
    return straight, r2, assert_ready(straight, straight.run(r2), r2)


STASHED = re.compile(r'^Stashed the unfinished import\'s uncommitted changes as "import_release ([0-9a-f]{40}) '
                     r'(\d{8}T\d{6}Z)"; restore them with: git -C (.+) stash apply ([0-9a-f]{40})$', re.MULTILINE)


@pytest.mark.parametrize(("sub", "at", "mode"), [
    ("clone", 1, "after"),        # step 1: the bootstrap's workspace clone
    ("revert", 2, "after"),       # step 4: between two reverts
    ("commit", 1, "before"),      # step 4: the emptied ledger is not committed
    ("merge", 1, "after"),        # step 5: merged, not committed
    ("cherry-pick", 2, "after"),  # step 6: between two re-applies
    ("commit", 3, "before"),      # step 6: the re-applied ledger is not committed
    ("commit", 3, "fail"),        # step 6: a failing command, which STOPs
], ids=lambda value: str(value))
def test_resume_after_an_interruption_converges_to_the_uninterrupted_result(tmp_path, keys, sub, at, mode):
    straight, r2, _ = _straight(tmp_path, keys)

    world = World(tmp_path / "interrupted", keys)
    assert _patched_world(world) == r2  # Same content and dates: same commits.
    crashed = _crash(world, r2, sub, at, mode)
    if mode == "fail":
        assert_one_stop(crashed, f"STOP: step 6 (re-apply the gap patches) failed (exit 1); rerun the same command "
                                 f"to reset and resume; if it stops here again, open GitLab issue "
                                 f'"Release import {r2} stopped" with the last 20 lines of this output')

    left = world.git(world.fork, "status", "--porcelain")

    resumed = world.run(r2)

    tip = assert_ready(world, resumed, r2)
    assert tip == straight.git(straight.fork, "rev-parse", f"import/{r2}").strip()
    # The script's own commits are rebuilt, never kept under a second name.
    assert world.refs(world.fork, stash=False) == straight.refs(straight.fork)
    assert reapplied(world, r2) == reapplied(straight, r2)
    assert world.git(world.fork, "status", "--porcelain") == ""
    # Uncommitted state left on the import branch is stashed, never discarded.
    stashed = STASHED.findall(resumed.stdout)
    assert len(stashed) == (1 if left else 0), resumed.stdout[-3000:]
    if stashed:
        assert world.git(world.fork, "stash", "list", "--format=%gs") == (
            f"On import/{r2}: import_release {r2} {stashed[0][1]}\n")


# -- step 0 never loses work -----------------------------------------------------

DIRTY = "STOP: {fork} has local changes (listed above); commit or remove them, or ask the gap maintainer, then rerun"


@pytest.mark.parametrize("where", ["import-branch", "other-branch"])
def test_step_0_stops_before_setting_anything_aside_then_stashes_and_converges(tmp_path, keys, where):
    """The edit is stashed under a printed name, never discarded; on another branch any
    change stops the run and nothing is set aside."""
    straight, r2, straight_tip = _straight(tmp_path, keys)
    world = World(tmp_path / "interrupted", keys)
    assert _patched_world(world) == r2
    _crash(world, r2, "cherry-pick", 2, "after")  # An unfinished import/<SHA> with the script's commits.
    if where == "other-branch":
        world.git(world.fork, "switch", "-q", "main")
    edit = "operator edit\n"
    (world.fork / "README.md").write_text(edit)
    (world.fork / "notes.txt").write_text("untracked\n")
    refs, status = world.refs(world.fork), world.git(world.fork, "status", "--porcelain")

    stopped = world.run(r2)

    assert_one_stop(stopped, DIRTY.format(fork=world.fork))
    assert world.refs(world.fork) == refs  # No stash, no deleted or renamed branch.
    assert world.git(world.fork, "status", "--porcelain") == status
    assert world.read("README.md") == edit
    assert "Stashed" not in stopped.stdout and "Discarding" not in stopped.stdout

    (world.fork / "notes.txt").unlink()
    if where == "other-branch":
        again = world.run(r2)
        assert_one_stop(again, DIRTY.format(fork=world.fork))
        assert world.read("README.md") == edit and world.refs(world.fork) == refs
        world.git(world.fork, "checkout", "--", "README.md")  # The operator's own call.

    resumed = world.run(r2)

    tip = assert_ready(world, resumed, r2)
    assert tip == straight_tip
    assert world.refs(world.fork, stash=False) == straight.refs(straight.fork)
    stashed = STASHED.findall(resumed.stdout)
    if where == "other-branch":
        assert stashed == [] and world.git(world.fork, "stash", "list") == ""
        return
    [(name_sha, stamp, fork, commit)] = stashed
    assert name_sha == r2 and shlex.split(fork) == [str(world.fork)]
    assert world.git(world.fork, "stash", "list", "--format=%gs") == f"On import/{r2}: import_release {r2} {stamp}\n"
    assert world.git(world.fork, "rev-parse", "refs/stash").strip() == commit
    world.git(world.fork, "stash", "apply", "-q", commit)
    assert world.read("README.md") == edit


@pytest.mark.parametrize("where", ["import-branch", "other-branch"])
def test_commits_added_to_an_unfinished_import_are_kept_under_a_printed_name(tmp_path, keys, where):
    """A commit someone added to an unfinished import/<SHA>
    is kept as import/<SHA>-<UTC timestamp>, and the import still ends as the
    uninterrupted run did."""
    straight, r2, straight_tip = _straight(tmp_path, keys)
    world = World(tmp_path / "interrupted", keys)
    assert _patched_world(world) == r2
    _crash(world, r2, "cherry-pick", 2, "after")
    added = world.commit(world.fork, {"src/app.py": world.read("src/app.py") + "operator fix\n"}, "Operator fix")
    if where == "other-branch":
        world.git(world.fork, "switch", "-q", "main")

    resumed = world.run(r2)

    tip = assert_ready(world, resumed, r2)
    assert tip == straight_tip
    kept = re.findall(rf"^Kept the unfinished import's commits as branch (import/{r2}-\d{{8}}T\d{{6}}Z)$",
                      resumed.stdout, re.MULTILINE)
    assert len(kept) == 1, resumed.stdout[-3000:]
    assert world.git(world.fork, "rev-parse", f"refs/heads/{kept[0]}").strip() == added
    refs = world.refs(world.fork).replace(f"refs/heads/{kept[0]} {added}\n", "")
    assert refs == straight.refs(straight.fork)


def test_a_rerun_that_makes_no_stash_prints_no_stash_line(tmp_path, keys):
    """A conflict resolved to HEAD leaves status non-empty
    but nothing to stash. The run must not print a stash line, least of all
    one naming an older stash."""
    world = World(tmp_path / "w", keys)
    world.create_fork(world.r1)
    world.patch(71, {"README.md": with_line(world.read("README.md"), 6, "gap 71")}, "GL#71\n\nGap-Patch: GL#71\n")
    world.stray({"README.md": with_line(world.read("README.md"), 6, "unledgered on top")})
    r2 = world.release({"src/app.py": world.up_text("src/app.py") + "more\n"}, "Release 2")
    world.run(r2)  # Stops in step 4 with a revert conflict.
    first = world.run(r2)  # Stashes the conflict state and stops there again.
    assert len(STASHED.findall(first.stdout)) == 1, first.stdout[-3000:]
    older = world.git(world.fork, "rev-parse", "refs/stash").strip()
    world.git(world.fork, "checkout", "--ours", "--", "README.md")  # Resolved to HEAD, not staged.
    assert world.git(world.fork, "status", "--porcelain") != ""

    again = world.run(r2)

    assert "Stashed" not in again.stdout, again.stdout[-3000:]
    assert older not in again.stdout
    assert world.git(world.fork, "stash", "list", "--format=%H") == f"{older}\n"


def _operator_commit_on_main(world: World) -> str:
    world.git(world.fork, "switch", "-q", "-c", "side", "origin/main")
    side = world.commit(world.fork, {"src/app.py": world.read("src/app.py") + "side tail\n"}, "Side")
    world.git(world.fork, "switch", "-q", "-")
    return side


def test_a_rebase_or_am_in_progress_stops_before_anything_is_set_aside(tmp_path, keys):
    """The script never starts a rebase or git am, so one in
    progress on the unfinished import stops step 0 with nothing set aside."""
    world = World(tmp_path / "w", keys)
    r2 = _patched_world(world)
    _crash(world, r2, "cherry-pick", 2, "after")
    world.git(world.fork, "switch", "-q", f"import/{r2}")
    side = _operator_commit_on_main(world)
    (world.root / "side.patch").write_text(world.git(world.fork, "format-patch", "-1", "--stdout", side))
    am = subprocess.run(["git", "am", "-3", str(world.root / "side.patch")], cwd=world.fork, env=world.env(),
                        capture_output=True, text=True, check=False)
    assert am.returncode != 0  # A conflict leaves the am in progress.
    gitdir = Path(world.git(world.fork, "rev-parse", "--absolute-git-dir").strip())
    refs, status = world.refs(world.fork), world.git(world.fork, "status", "--porcelain")

    stopped = world.run(r2)

    assert_one_stop(stopped, "STOP: a rebase or git am is in progress in FORK; finish or abort it "
                             "(git status shows which), then rerun")
    assert world.refs(world.fork) == refs  # No stash, no deleted or renamed branch.
    assert world.git(world.fork, "status", "--porcelain") == status
    assert (gitdir / "rebase-apply").is_dir()


FAKE_DATE = """#!/bin/sh
for a in "$@"; do case "$a" in +%Y%m%dT%H%M%SZ) echo 20261031T000000Z; exit 0 ;; esac; done
exec date "$@"
"""


def test_a_kept_branch_name_clash_stops_before_anything_is_set_aside(tmp_path, keys):
    """A kept-branch name that already exists stops step 0 before the stash;
    the next run (a new second) keeps the commits and converges."""
    _, r2, straight_tip = _straight(tmp_path, keys)
    world = World(tmp_path / "w", keys)
    assert _patched_world(world) == r2
    _crash(world, r2, "cherry-pick", 2, "after")
    added = world.commit(world.fork, {"src/app.py": world.read("src/app.py") + "operator fix\n"}, "Operator fix")
    (world.fork / "README.md").write_text("operator edit\n")
    world.git(world.fork, "branch", f"import/{r2}-20261031T000000Z", "origin/main")
    wrap = world.root / "fakedate"
    wrap.mkdir()
    (wrap / "date").write_text(FAKE_DATE.replace("exec date", f"exec {shutil.which('date')}"))
    (wrap / "date").chmod(0o755)
    refs, status = world.refs(world.fork), world.git(world.fork, "status", "--porcelain")

    stopped = world.run(r2, path_prefix=str(wrap))

    assert_one_stop(stopped, f"STOP: cannot keep import/{r2} as import/{r2}-20261031T000000Z, which exists; "
                             "rerun in a second, or ask the gap maintainer")
    assert world.refs(world.fork) == refs
    assert world.git(world.fork, "status", "--porcelain") == status
    assert world.git(world.fork, "symbolic-ref", "HEAD").strip() == f"refs/heads/import/{r2}"

    assert assert_ready(world, world.run(r2), r2) == straight_tip
    assert world.git(world.fork, "branch", "--contains", added, "--format=%(refname:short)").startswith(f"import/{r2}-")
    assert world.git(world.fork, "stash", "list", "--format=%gs").startswith(f"On import/{r2}: import_release {r2} ")


DETACHED = ("STOP: HEAD in FORK is detached at commit {sha}, which no branch, tag or remote branch contains; "
            "keep it with: git -C {fork} branch <name> HEAD, then rerun")


def test_a_detached_head_on_an_unreferenced_commit_stops_until_a_branch_keeps_it(tmp_path, keys):
    """Step 0 switches away from HEAD. A detached
    HEAD on a commit no ref contains would then be reachable only from the
    HEAD reflog, so step 0 stops first, changing nothing. Once a branch keeps
    the commit, the rerun converges to the uninterrupted result."""
    _, r2, straight_tip = _straight(tmp_path, keys)
    world = World(tmp_path / "w", keys)
    assert _patched_world(world) == r2
    world.git(world.fork, "switch", "-q", "--detach", "origin/main")
    orphan = world.commit(world.fork, {"src/app.py": world.read("src/app.py") + "detached work\n"}, "Detached")
    refs, status = world.refs(world.fork), world.git(world.fork, "status", "--porcelain")

    stopped = world.run(r2)

    assert_one_stop(stopped, DETACHED.format(sha=orphan, fork="'" + str(world.fork).replace("'", "'\\''") + "'"))
    assert world.refs(world.fork) == refs
    assert world.git(world.fork, "status", "--porcelain") == status
    assert world.git(world.fork, "rev-parse", "HEAD").strip() == orphan

    world.git(world.fork, "branch", "keep", "HEAD")  # The fix the STOP names.
    assert assert_ready(world, world.run(r2), r2) == straight_tip
    assert world.git(world.fork, "rev-parse", "refs/heads/keep").strip() == orphan


def test_a_detached_head_on_a_referenced_commit_proceeds(tmp_path, keys):
    _, r2, straight_tip = _straight(tmp_path, keys)
    world = World(tmp_path / "w", keys)
    assert _patched_world(world) == r2
    world.git(world.fork, "switch", "-q", "--detach", "origin/main")

    assert assert_ready(world, world.run(r2), r2) == straight_tip


# The documented heading is "## GL#NNN <full commit sha>"; each of these only
# looks like one: a `#` comes before the line's first ASCII letter or digit.
# Values: the ledger line replaced, its new text ({sha}: that line's patch) and
# the reason both readers give.
NOT_A_HEADING = 'gap/patches.md line {line} is not a ledger heading "## GL#NNN <full commit sha>"'
PATH_FIRST = "gap/patches.md line {line} lists a path before the first ledger heading"
NEAR_MISS = {
    "no-space": (4, "##GL#41 {sha}", NOT_A_HEADING),
    "leading-space": (4, " ## GL#41 {sha}", NOT_A_HEADING),
    "tab": (4, "##\tGL#41 {sha}", NOT_A_HEADING),
    "leading-tab": (4, "\t## GL#41 {sha}", NOT_A_HEADING),
    "three-hashes": (4, "### GL#41 {sha}", NOT_A_HEADING),
    "lowercase": (4, "## gl#41 {sha}", NOT_A_HEADING),
    "crlf": (4, "## GL#41 {sha}\r", NOT_A_HEADING),
    "file-separator": (4, "\x1c## GL#41 {sha}", NOT_A_HEADING),
    "no-break-space": (4, "\u00a0## GL#41 {sha}", NOT_A_HEADING),
    # One `#`: before the first exact heading, under a re-applied section and
    # under a set-aside one (the release conflicts with GL#41).
    "single-hash-before-first-heading": (4, "# GL#41 {sha}", NOT_A_HEADING),
    "single-hash-under-reapplied": (8, "# GL#43 {sha}", NOT_A_HEADING),
    "single-hash-under-set-aside": (6, "# GL#42 {sha}", NOT_A_HEADING),
    "path-before-first-heading": (3, "- path: README.md", PATH_FIRST),
}


@pytest.mark.parametrize("case", sorted(NEAR_MISS))
def test_a_near_miss_ledger_heading_stops_and_the_fixed_ledger_converges(tmp_path, keys, case):
    """A near-miss heading would hide its gap patch from the
    set-aside. It stops the import before the branch exists, and the gap
    release proof refuses the same ledger for the same reason; after the
    ledger is fixed on main, the import matches the uninterrupted run."""
    straight, r2, straight_tip = _straight(tmp_path, keys)
    world = World(tmp_path / "near miss", keys)
    assert _patched_world(world) == r2
    good = world.read("gap/patches.md")
    line, form, reason = NEAR_MISS[case]
    words = good.splitlines()[line - 1].split()
    near = world.commit(world.fork, {"gap/patches.md": with_line(good, line, form.format(sha=words[-1]))},
                        "Near miss")
    world.git(world.fork, "push", "-q", "origin", "main")
    refs = world.refs(world.fork)

    stopped = world.run(r2)

    assert_one_stop(stopped, f"STOP: {reason.format(line=line)}; fix the ledger on main through an MR, then rerun")
    assert world.refs(world.fork) == refs
    assert world.git(world.fork, "status", "--porcelain") == ""
    with pytest.raises(release.ReleaseStop) as refused:
        release.verify_ledger_proof(world.fork, world.r1, near)
    assert str(refused.value) == f"STOP: {reason.format(line=line)}"

    world.git(world.fork, "switch", "-q", "main")  # Step 0 left FORK detached at origin/main.
    world.commit(world.fork, {"gap/patches.md": good}, "Fix the ledger heading")
    world.git(world.fork, "push", "-q", "origin", "main")
    tip = assert_ready(world, world.run(r2), r2)
    # main gained two commits, so the commit ids differ; the content does not.
    assert world.tree(tip) == straight.tree(straight_tip)
    sha = re.compile(r"[0-9a-f]{40}")
    assert sha.sub("<sha>", world.git(world.fork, "show", f"{tip}:gap/patches.md")) == sha.sub(
        "<sha>", straight.git(straight.fork, "show", f"{straight_tip}:gap/patches.md"))
    assert [row.split()[:2] for row in reapplied(world, r2)] == [row.split()[:2] for row in reapplied(straight, r2)]


# -- content, not only paths -----------------------------------------------------

CONTENT_STOP = ("STOP: upstream-owned content differs from the release plus the ledgered gap patches in: {paths}; "
                "ledger the change or revert it on main through an MR, then rerun")
CONTENT_REFUSAL = ("upstream-owned content differs from gap_base plus the ledgered patches in: {paths} "
                   "— ledger every upstream-owned change or revert it on main")


@pytest.mark.parametrize("line", [15, 6], ids=["apart", "in-the-patch-context"])
def test_an_unledgered_change_on_a_reapplied_patch_path_stops_step_7_until_main_reverts_it(world, line):
    """The path lists match, so only the content proof sees the unledgered
    line. Both readers refuse it; after main reverts it, the import is READY
    with exactly the release plus the patch."""
    world.create_fork(world.r1)
    world.patch(31, {"src/app.py": with_line(world.read("src/app.py"), 3, "gap 31")}, "GL#31\n\nGap-Patch: GL#31\n")
    stray = world.stray({"src/app.py": with_line(world.read("src/app.py"), line, "unledgered")})
    with pytest.raises(release.ReleaseStop) as refused:
        release.verify_ledger_proof(world.fork, world.r1, stray)
    assert str(refused.value) == "STOP: " + CONTENT_REFUSAL.format(paths="src/app.py")
    r2 = world.release({"README.md": world.up_text("README.md") + "more\n"}, "Release 2")

    stopped = world.run(r2)

    assert_one_stop(stopped, CONTENT_STOP.format(paths="src/app.py"))
    assert_one_stop(world.run(r2), CONTENT_STOP.format(paths="src/app.py"))

    # The remedy the STOP names, then the next ordinary run.
    world.git(world.fork, "switch", "-q", "main")
    world.git(world.fork, "revert", "--no-edit", stray)
    world.git(world.fork, "push", "-q", "origin", "main")
    assert release.verify_ledger_proof(world.fork, world.r1, "origin/main") == ["src/app.py"]
    tip = assert_ready(world, world.run(r2), r2)
    assert world.git(world.fork, "show", f"{tip}:src/app.py") == with_line(world.up_text("src/app.py"), 3, "gap 31")
    assert world.git(world.fork, "show", f"{tip}:README.md") == world.up_text("README.md")


def test_a_patch_on_top_of_an_unledgered_change_stops_step_7_until_main_ledgers_it(world):
    """A ledgered patch edits a line an unledgered commit changed first. The
    path lists match and the set-aside, merge and re-apply succeed; replayed
    on the release the patch does not apply, and both readers refuse it. Once
    main ledgers the earlier change as its own patch, in application order,
    the import is READY."""
    world.create_fork(world.r1)
    first = world.stray({"src/app.py": with_line(world.read("src/app.py"), 5, "unledgered 5")})
    p91 = world.patch(91, {"src/app.py": with_line(world.read("src/app.py"), 5, "gap 91")}, "GL#91\n\nGap-Patch: GL#91\n")
    with pytest.raises(release.ReleaseStop) as refused:
        release.verify_ledger_proof(world.fork, world.r1, "origin/main")
    assert str(refused.value) == (f"STOP: gap patch {p91} does not apply to gap_base plus the ledgered patches before "
                                  "it — an unledgered change on main touches its paths: src/app.py")
    r2 = world.release({"README.md": world.up_text("README.md") + "more\n"}, "Release 2")

    stopped = world.run(r2)

    [row] = reapplied(world, r2)
    assert_one_stop(stopped, f"STOP: gap patch {row.split()[3]} does not apply to the release plus the ledgered gap "
                             "patches before it (output above), so an unledgered change on main touches its paths: "
                             "src/app.py; ledger the change or revert it on main through an MR, then rerun")

    world.git(world.fork, "switch", "-q", "main")
    world.commit(world.fork, {"gap/patches.md": TITLE + f"## GL#90 {first}\n- path: src/app.py\n"
                                                        f"## GL#91 {p91}\n- path: src/app.py\n"}, "Ledger GL#90")
    world.git(world.fork, "push", "-q", "origin", "main")
    assert release.verify_ledger_proof(world.fork, world.r1, "origin/main") == ["src/app.py"]
    tip = assert_ready(world, world.run(r2), r2)
    assert [row.split()[:3] for row in reapplied(world, r2)] == [["reapplied", "GL#90", first],
                                                                 ["reapplied", "GL#91", p91]]
    assert world.git(world.fork, "show", f"{tip}:src/app.py") == with_line(world.up_text("src/app.py"), 5, "gap 91")


STANZA = "- name: x\n  a: 1\n  b: 2\n  c: 3\n"


def test_patches_from_one_base_on_repeated_stanzas_pass_both_readers(world):
    """Two gap patches branched from one commit, merged cleanly: one adds a
    stanza at the top, the other edits stanza 2. The gap release proof accepts
    main as git merged it, and the import of the next release agrees."""
    r2 = world.release({"s.yaml": "title: base\n" + STANZA * 3}, "Release 2")
    world.create_fork(r2)
    fork = world.git(world.fork, "rev-parse", "HEAD").strip()
    top, edited = STANZA.replace("name: x", "name: y"), STANZA.replace("b: 2", "b: 20")
    world.git(world.fork, "switch", "-q", "-c", "one", fork)
    p61 = world.commit(world.fork, {"s.yaml": "title: gap\n" + top + STANZA * 3}, "GL#61\n\nGap-Patch: GL#61\n")
    world.git(world.fork, "switch", "-q", "-c", "two", fork)
    p62 = world.commit(world.fork, {"s.yaml": "title: base\n" + STANZA + edited + STANZA}, "GL#62\n\nGap-Patch: GL#62\n")
    world.git(world.fork, "switch", "-q", "main")
    world.git(world.fork, "merge", "-q", "--no-ff", "-m", "Merge GL#61", "one")
    world.git(world.fork, "merge", "-q", "--no-ff", "-m", "Merge GL#62", "two")
    merged = "title: gap\n" + top + STANZA + edited + STANZA
    assert world.read("s.yaml") == merged
    world.commit(world.fork, {"gap/patches.md": TITLE + f"## GL#61 {p61}\n- path: s.yaml\n## GL#62 {p62}\n- path: s.yaml\n"},
                 "Ledger GL#61 and GL#62")
    world.git(world.fork, "push", "-q", "origin", "main")

    assert release.verify_ledger_proof(world.fork, r2, "origin/main") == ["s.yaml"]
    r3 = world.release({"README.md": world.up_text("README.md") + "more\n"}, "Release 3")
    tip = assert_ready(world, world.run(r3), r3)
    assert world.git(world.fork, "show", f"{tip}:s.yaml") == merged


def test_a_patch_upstream_absorbed_on_one_of_its_paths_converges_and_main_keeps_its_proof(world):
    """A release makes the same change as a two-path patch on one path. The
    re-applied copy changes only the other path, so its ledger section lists
    only that path, the issue note names the absorbed one, and main passes its
    own proof after the merge and imports the next release."""
    world.create_fork(world.r1)
    p81 = world.patch(81, {"README.md": with_line(world.read("README.md"), 7, "gap 81"),
                           "lib/data.txt": with_line(world.read("lib/data.txt"), 3, "gap 81")},
                      "GL#81 two paths\n\nGap-Patch: GL#81\n", "Title: two paths\n")
    r2 = world.release({"lib/data.txt": with_line(world.up_text("lib/data.txt"), 3, "gap 81")}, "Release 2")

    result = world.run(r2)

    tip = assert_ready(world, result, r2)
    [row] = reapplied(world, r2)
    assert row.split()[:3] == ["reapplied", "GL#81", p81]
    copy = row.split()[3]
    assert world.read("gap/patches.md") == TITLE + f"## GL#81 {copy}\n- path: README.md\nTitle: two paths\n"
    note = f"GL#81 {p81}: upstream release {r2} made its change to lib/data.txt; the ledger no longer lists that path\n"
    assert (world.releases / r2 / "issue-notes.txt").read_text() == note
    assert f"  {note}" in result.stdout
    assert world.drift(r2, tip) == {"README.md"}
    assert world.read("lib/data.txt") == world.up_text("lib/data.txt")
    again = world.run(r2)
    assert_ready(world, again, r2)
    assert "already imported and unchanged since IMPORT READY" in again.stdout

    # The next ordinary operations: the MR merges, main passes its own proof
    # against the release, and the next release imports.
    world.git(world.fork, "push", "-q", "origin", f"import/{r2}")
    world.git(world.fork, "switch", "-q", "-C", "main", "origin/main")
    world.git(world.fork, "merge", "-q", "--no-ff", "-m", f"Merge branch 'import/{r2}' into 'main'", f"import/{r2}")
    world.git(world.fork, "push", "-q", "origin", "main", f":import/{r2}")
    assert release.verify_ledger_proof(world.fork, r2, "origin/main") == ["README.md"]
    r3 = world.release({"src/app.py": world.up_text("src/app.py") + "more\n"}, "Release 3")

    tip3 = assert_ready(world, world.run(r3), r3)
    assert [row.split()[:3] for row in reapplied(world, r3)] == [["reapplied", "GL#81", copy]]
    assert (world.releases / r3 / "issue-notes.txt").read_text() == ""
    assert world.drift(r3, tip3) == {"README.md"}


# -- round trips -----------------------------------------------------------------

def test_names_ledger_text_and_messages_round_trip_exactly(tmp_path, keys):
    world = World(tmp_path / "it's $HOME & more", keys)
    world.create_fork(world.r1)
    odd = "Fix \"quoted\" & $HOME \\ back\\\\slash 'single' — ünïcödé  two  spaces"
    message = f"{odd}\n\n#not a comment\ntrailing spaces   \n\tindented\n\nGap-Patch: GL#51\n"
    free = f"Title: {odd}  \nNotes: *star* [x](y) ~tilde $(echo never) `run`\n\n"
    p51 = world.patch(51, {"docs/with space.md": "gap\n", "src/ünï.py": "gap\n"}, message, free)
    p52 = world.patch(52, {"README.md": with_line(world.read("README.md"), 3, "gap 52")},
                      "GL#52 set aside\n\nGap-Patch: GL#52\n")
    r2 = world.release({"README.md": with_line(world.up_text("README.md"), 3, "upstream 3")}, "Release 2")

    result = world.run(r2)

    tip = assert_ready(world, result, r2)
    [row, aside] = reapplied(world, r2)
    assert row.split()[:3] == ["reapplied", "GL#51", p51] and aside == f"set-aside GL#52 {p52}"
    copy = row.split()[3]
    assert world.message(copy) == world.message(p51) == message.encode()
    assert world.read("gap/patches.md") == (
        TITLE + f"## GL#51 {copy}\n- path: docs/with space.md\n- path: src/ünï.py\n{free}")
    assert world.drift(r2, tip) == {"docs/with space.md", "src/ünï.py"}

    push = result.stdout.splitlines()[-2].strip()
    assert shlex.split(push) == ["git", "-C", str(world.fork), "push", "origin", f"import/{r2}"]
    subprocess.run(["sh", "-c", push], env=world.env(), check=True, capture_output=True)
    assert world.git(world.bare, "rev-parse", f"refs/heads/import/{r2}").strip() == tip

    after_push = world.run(r2)
    assert_one_stop(after_push, f"STOP: import/{r2} is already pushed to origin; never rerun after the push: "
                                "fix forward with new commits on its MR branch")
    assert world.git(world.fork, "rev-parse", f"import/{r2}").strip() == tip


# -- only an upstream release is imported --------------------------------------

NOT_UPSTREAM = ("STOP: the bundle is not an upstream release (its MANIFEST origin is not upstream; FAIL line "
                "above); do not import it: only signed upstream releases are imported")


def _gap_anchor(world: World, tmp_path: Path) -> tuple[Path, Path]:
    """The gap release key and its operator anchor, outside FORK, R and BUNDLE."""
    gap_key = gen_sign_keypair(tmp_path / "home", "gap-release.key")
    anchor = world.root / "trust" / "gap.pub"
    subprocess.run(["openssl", "pkey", "-in", str(gap_key), "-pubout", "-out", str(anchor)],
                   check=True, capture_output=True)
    return gap_key, anchor


@pytest.mark.parametrize(("origin", "stop"), [
    ("gap", NOT_UPSTREAM),
    ("upstream", REFUSALS["other-key"]),
], ids=["gap-release", "gap-key-signs-upstream"])
def test_a_gap_signed_bundle_is_never_imported_and_the_upstream_rerun_imports(world, tmp_path, origin, stop):
    """With both anchors exported, a gap release and a gap-signed bundle claiming
    origin: upstream each stop at step 1 and change nothing."""
    world.create_fork(world.r1)
    gap_key, gap_anchor = _gap_anchor(world, tmp_path)
    extra = {"SNEAKERNET_GAP_TRUSTED_PUB": str(gap_anchor)}
    r2 = world.release({"README.md": "two\n"}, "Release 2", key=gap_key, origin=origin)
    fork_refs, bare_refs = world.refs(world.fork), world.refs(world.bare)

    stopped = world.run(r2, extra=extra)

    assert_one_stop(stopped, stop)
    if origin == "gap":
        assert ("FAIL: the bundle's release origin (gap) is not accepted here (accepted: upstream)"
                in stopped.stdout)
    else:
        assert ("FAIL: bundle pubkey does not match SNEAKERNET_TRUSTED_PUB, the release trust anchor for the "
                "bundle's origin (upstream)") in stopped.stdout
    assert world.refs(world.fork) == fork_refs
    assert world.refs(world.bare) == bare_refs
    world.bundle(r2)  # The same release, signed by the upstream key.
    assert_ready(world, world.run(r2, extra=extra), r2)


def _live_guard(world: World, tarball: Path, anchors: dict[str, str], where: Path):
    """The live stages' guard (check_manifest_chain, every origin accepted) on
    the same bundle and anchors, from the fork's own common.sh, exactly as the
    import's step 1 sources it."""
    unpacked = where / "guard bundle"
    unpacked.mkdir(parents=True)
    subprocess.run(["tar", "-xf", str(tarball)], cwd=unpacked, check=True, capture_output=True)
    (where / "empty.env").write_text("")
    env = {**world.env(RUN_DATE), "AIRGAP_ENV": str(where / "empty.env"), "AIRGAP_DRYRUN": "0", **anchors}
    return subprocess.run(["sh", "-c", '. "$1" && cd "$2" && check_manifest_chain MANIFEST.txt verified',
                           str(world.fork / SCRIPT), str(world.fork / SHIPPED[1]), str(unpacked)],
                          env=env, capture_output=True, text=True, check=False, timeout=120)


SAME_KEY = "release trust anchors SNEAKERNET_TRUSTED_PUB and SNEAKERNET_GAP_TRUSTED_PUB hold the same key"
GAP_NOT_A_FILE = "release trust anchor SNEAKERNET_GAP_TRUSTED_PUB is not a readable file"


AGREEMENT = [
    ("gap-key-in-both-roles", SAME_KEY),
    ("gap-key-in-both-roles-copy", SAME_KEY),
    ("gap-key-in-both-roles-der", SAME_KEY),
    ("upstream-key-in-both-roles-der", SAME_KEY),
    ("swapped-anchors", ("bundle pubkey does not match SNEAKERNET_TRUSTED_PUB, the release trust anchor for the "
                         "bundle's origin (upstream)")),
    ("gap-anchor-is-a-link", "release trust anchor SNEAKERNET_GAP_TRUSTED_PUB is a link"),
    ("gap-anchor-is-a-directory", GAP_NOT_A_FILE),
    ("gap-anchor-missing", GAP_NOT_A_FILE),
]


@pytest.mark.parametrize(("case", "fail"), AGREEMENT, ids=[case for case, _ in AGREEMENT])
def test_import_step_1_and_the_live_guard_agree_with_both_anchors_set(world, tmp_path, case, fail):
    """Step 1 keeps SNEAKERNET_GAP_TRUSTED_PUB set, so it applies every anchor rule of the
    live guard: an `origin: upstream` bundle stops at step 1 exactly when the guard refuses
    it. Counterexample: both variables at the gap key and a gap-signed bundle."""
    world.create_fork(world.r1)
    gap_key, gap_anchor = _gap_anchor(world, tmp_path)
    trust = world.root / "trust"

    def der(pub: Path) -> str:
        out = trust / f"{pub.stem}.der"
        subprocess.run(["openssl", "pkey", "-pubin", "-in", str(pub), "-outform", "DER", "-out", str(out)],
                       check=True, capture_output=True)
        return str(out)

    up, gap = str(world.anchor), str(gap_anchor)
    signer = gap_key if case.startswith("gap-key-") else None
    anchors = {
        "gap-key-in-both-roles": lambda: (gap, gap),
        "gap-key-in-both-roles-copy": lambda: (str(shutil.copy(gap_anchor, trust / "gap-copy.pub")), gap),
        "gap-key-in-both-roles-der": lambda: (gap, der(gap_anchor)),
        "upstream-key-in-both-roles-der": lambda: (up, der(world.anchor)),
        "swapped-anchors": lambda: (gap, up),
        "gap-anchor-is-a-link": lambda: (up, str(_symlink(trust / "gap-link.pub", gap_anchor))),
        "gap-anchor-is-a-directory": lambda: (up, str(trust)),
        "gap-anchor-missing": lambda: (up, str(trust / "absent.pub")),
    }[case]()
    env = {"SNEAKERNET_TRUSTED_PUB": anchors[0], "SNEAKERNET_GAP_TRUSTED_PUB": anchors[1]}
    r2 = world.release({"README.md": "two\n"}, "Release 2", key=signer)
    tarball = world.bundles / f"qdrant-pdf-rag-{r2}.tar"
    fork_refs, bare_refs = world.refs(world.fork), world.refs(world.bare)

    guard = _live_guard(world, tarball, env, tmp_path / "refused")
    stopped = world.run(r2, extra=env)

    assert guard.returncode != 0
    assert f"FAIL: {fail}" in guard.stdout + guard.stderr
    assert_one_stop(stopped, REFUSALS["other-key"])
    assert f"FAIL: {fail}" in stopped.stdout
    assert world.refs(world.fork) == fork_refs
    assert world.refs(world.bare) == bare_refs

    world.bundle(r2)  # The same release, signed by the upstream key.
    ordinary = {"SNEAKERNET_TRUSTED_PUB": up, "SNEAKERNET_GAP_TRUSTED_PUB": gap}
    accepted = _live_guard(world, tarball, ordinary, tmp_path / "accepted")
    assert accepted.returncode == 0, accepted.stderr
    assert_ready(world, world.run(r2, extra=ordinary), r2)


def _symlink(link: Path, target: Path) -> Path:
    link.symlink_to(target)
    return link
