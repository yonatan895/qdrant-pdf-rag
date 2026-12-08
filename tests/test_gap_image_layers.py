"""scripts/gap/image_layers.py: uncompressed replacement of the app images' src/ and
scripts/ layers for gap releases.

The expected layer entries are listed by hand (the oracle, not the tool's own tree
reader); factory equivalence of the tar form rests on test_header_writers_match_factory_bytes.
"""
from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from scripts.gap import image_layers as il
from scripts.gap import release

from tests import helpers_gap_images as gi

REPO = Path(__file__).resolve().parents[1]
GIT_ENV = {
    **{k: v for k, v in os.environ.items() if not k.startswith("GIT_")},
    "GIT_AUTHOR_NAME": "Layer Tester",
    "GIT_AUTHOR_EMAIL": "layers@example.invalid",
    "GIT_COMMITTER_NAME": "Layer Tester",
    "GIT_COMMITTER_EMAIL": "layers@example.invalid",
    "GIT_AUTHOR_DATE": "2026-12-01T10:00:00Z",
    "GIT_COMMITTER_DATE": "2026-12-01T10:00:00Z",
}
DOCKERIGNORE = (
    "# Keep build contexts small.\n.git\n__pycache__\n*.py[cod]\n**/__pycache__\n**/*.py[cod]\n"
    ".task/\ntests\ndocs\nscripts/mock_vllm.py\nscripts/ci\n"
)
BASE_TREE: dict[str, tuple[int, bytes]] = {
    ".dockerignore": (0o644, DOCKERIGNORE.encode()),
    "src/pkg/__init__.py": (0o644, b""),
    "src/pkg/agent/core.py": (0o644, b"CORE = 1\n"),
    "src/pkg/agent.py": (0o644, b"AGENT = 1\n"),
    "src/pkg/mod.py": (0o644, b"X = 1\n"),
    "src/pkg/run.sh": (0o755, b"#!/bin/sh\necho run\n"),
    "src/pkg/stale.pyc": (0o644, b"\x00tracked bytecode\n"),
    "src/pkg/__pycache__/mod.cpython-314.pyc": (0o644, b"\x00tracked bytecode\n"),
    "src/onlybytes/x.pyc": (0o644, b"\x00tracked bytecode\n"),
    "scripts/__init__.py": (0o644, b""),
    "scripts/tool.py": (0o644, b"print('tool')\n"),
    "scripts/airgap/thing.sh": (0o755, b"#!/bin/sh\ntrue\n"),
    "scripts/ci/lane.sh": (0o755, b"#!/bin/sh\necho ci\n"),
    "scripts/mock_vllm.py": (0o644, b"MOCK = 1\n"),
    "tests/test_x.py": (0o644, b"def test_x(): pass\n"),
    "docs/readme.md": (0o644, b"# docs\n"),
}
# What the factory's COPY steps copy from BASE_TREE, by hand: no bytecode, no
# __pycache__, nothing under scripts/ci, no mock_vllm.py; src/onlybytes/ stays
# as an empty directory. That last rule and the per-directory entry order for
# agent/ beside agent.py are the tool's model of the factory (read from BuildKit's
# context walker, not observed on a factory build: no upstream tree has such a
# case yet); a base whose layers disagree fails the self-check.
EXPECTED_SRC_NAMES = [
    "app", "app/src", "app/src/onlybytes", "app/src/pkg", "app/src/pkg/__init__.py",
    "app/src/pkg/agent", "app/src/pkg/agent/core.py", "app/src/pkg/agent.py",
    "app/src/pkg/mod.py", "app/src/pkg/run.sh",
]
EXPECTED_SCRIPTS_NAMES = [
    "app", "app/scripts", "app/scripts/__init__.py", "app/scripts/airgap",
    "app/scripts/airgap/thing.sh", "app/scripts/tool.py",
]


def _excluded(path: str) -> bool:
    return (path.endswith(".pyc") or "/__pycache__/" in path or path.startswith("scripts/ci/")
            or path == "scripts/mock_vllm.py")


def _git(repo: Path, *args: str, stdin: bytes | None = None) -> str:
    return subprocess.run(["git", "-C", str(repo), *args], env=GIT_ENV, input=stdin,
                          capture_output=True, check=True).stdout.decode()


def _write(repo: Path, files: dict[str, tuple[int, bytes] | None]) -> None:
    for rel, spec in files.items():
        target = repo / rel
        if spec is None:
            _git(repo, "rm", "-q", "--", rel)
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(spec[1])
        target.chmod(spec[0])
        _git(repo, "add", "--", rel)


def _commit(repo: Path, files: dict[str, tuple[int, bytes] | None], message: str = "change") -> str:
    _write(repo, files)
    _git(repo, "commit", "-q", "--allow-empty", "-m", message)
    return _git(repo, "rev-parse", "HEAD").strip()


def _ts(repo: Path, sha: str) -> int:
    return int(_git(repo, "show", "-s", "--format=%ct", sha))


def oracle_layers(repo: Path, commit: str, mtime: int | None = None) -> tuple[bytes, bytes]:
    """The two tree layers the factory would write for commit, from the hand-written rules."""
    src = gi.tracked_files(repo, commit, "src", _excluded)
    scripts = gi.tracked_files(repo, commit, "scripts", _excluded)
    when = (lambda _name: mtime) if mtime is not None else None
    return (gi.tree_layer(gi.layer_entries("app/src", src, ("onlybytes",), when)),
            gi.tree_layer(gi.layer_entries("app/scripts", scripts, (), when)))


@pytest.fixture
def repo(tmp_path: Path) -> tuple[Path, str]:
    root = tmp_path / "repo"
    root.mkdir()
    _git(root, "init", "-q", "-b", "main")
    return root, _commit(root, BASE_TREE, "base release")


def _base_archive(tmp_path: Path, repo: Path, base_sha: str, name: str = "base.tar", **kwargs) -> Path:
    src_layer, scripts_layer = oracle_layers(repo, base_sha)
    kwargs.setdefault("src_layer", src_layer)
    kwargs.setdefault("scripts_layer", scripts_layer)
    path = tmp_path / name
    gi.make_app_image(path, **kwargs)
    return path


def _plan(archive: Path, repo: Path, base_sha: str, target: str) -> il.ImagePlan | None:
    return il.plan_image(archive, repo=repo, base_sha=base_sha, target_sha=target, mtime=_ts(repo, target))


# --- tar form and .dockerignore ------------------------------------------------------------


# Header blocks of a factory-built app image (upstream release 1335a9f7, layers
# COPY src/ and COPY scripts/): (name, kind, mode, size, mtime) -> sha256 of the
# 512-byte header the factory's builder wrote.
FACTORY_HEADERS = [
    (("app", "dir", 0o755, 0, 1795891336), "dbece30bc8cc118cfbcbe4c680d15896d3b4b919774055af9dce15ea44c1053b"),
    (("app/src", "dir", 0o755, 0, 1795891302), "67e8ab2d7c448fca03675c3a2295108305913688906dafa95191034f685376d8"),
    (("app/src/mainframe_rag", "dir", 0o755, 0, 1795891302),
     "307f8bc31401c56c45de3f6e8ffc25feaff83f5019b5a86e6548781a453733db"),
    (("app/src/mainframe_rag/agent/admission.py", "file", 0o644, 7952, 1795891302),
     "47535f887875a997c8247fc304909422de4e0ab8f6083d123355fb3eec7c5c14"),
    (("app/scripts/__init__.py", "file", 0o644, 0, 1795891301),
     "f2a147563a7ce5916a470cccbda69f7a2cfa9bd55a0bb119dd70b6406c6d4873"),
    (("app/scripts/airgap/bootstrap.sh", "file", 0o755, 17057, 1795891301),
     "c63cf4322be57db23dd0d183b2111099b21287f9afdf1113a6ff06768ad36c92"),
]


@pytest.mark.parametrize(("entry", "expected"), FACTORY_HEADERS)
def test_header_writers_match_factory_bytes(entry: tuple[str, str, int, int, int], expected: str) -> None:
    name, kind, mode, size, mtime = entry
    assert hashlib.sha256(il.ustar_header(name, kind, mode, size, mtime)).hexdigest() == expected
    assert hashlib.sha256(gi.go_header(name, mode, size, mtime, directory=kind == "dir")).hexdigest() == expected


def test_header_writer_refuses_names_the_factory_writes_with_pax() -> None:
    assert len(il.ustar_header("app/src/" + "d" * 92, "file", 0o644, 0, 0)) == 512  # exactly 100 bytes
    with pytest.raises(il.LayerStop, match="over 100 bytes"):
        il.ustar_header("app/src/" + "d" * 93, "file", 0o644, 0, 0)
    assert len(il.ustar_header("app/src/" + "d" * 91, "dir", 0o755, 0, 0)) == 512  # 100 bytes with the "/"
    with pytest.raises(il.LayerStop, match="over 100 bytes"):
        il.ustar_header("app/src/" + "d" * 92, "dir", 0o755, 0, 0)


def test_dockerignore_matcher_follows_docker_semantics() -> None:
    patterns = il.parse_dockerignore((REPO / ".dockerignore").read_text(encoding="utf-8"))
    ignored = {
        "scripts/ci": True, "scripts/ci/observability_lane.sh": True, "scripts/mock_vllm.py": True,
        "scripts/gateway/strict_finish.py": True, "src/pkg/__pycache__": True,
        "src/pkg/__pycache__/m.cpython-314.pyc": True, "src/pkg/m.pyc": True, "src/pkg/m.pyo": True,
        "tests": True, "tests/test_x.py": True, "docs/x.md": True, ".task/x": True,
        "src/pkg/m.py": False, "src/tests/x.py": False, "src/docs/x.py": False, "scripts/cid.py": False,
        "scripts/ci.py": False, "src/pkg/m.pyx": False, "src": False, "scripts": False,
    }
    assert {path: il.is_ignored(path, patterns) for path in ignored} == ignored


@pytest.mark.parametrize("text", ["!src/keep.py\n", "src/[!a]x\n", "src/a b\n", "../x\n", "src/[]\n"])
def test_dockerignore_forms_the_tool_does_not_model_are_refused(text: str) -> None:
    with pytest.raises(il.LayerStop, match="pattern form"):
        il.parse_dockerignore(text)


def test_dockerignore_comments_bom_slashes_and_double_star() -> None:
    patterns = il.parse_dockerignore("\N{ZERO WIDTH NO-BREAK SPACE}# c\n  /out/  \n./build\na/**\n")
    assert il.is_ignored("out/x", patterns) and il.is_ignored("build", patterns)
    assert il.is_ignored("a/b/c", patterns) and not il.is_ignored("b/a/c", patterns)
    assert not il.is_ignored("# c", patterns)


def test_tree_entries_follow_walk_order_and_ignore_rules(repo: tuple[Path, str]) -> None:
    root, base = repo
    patterns = il.parse_dockerignore(DOCKERIGNORE)
    src, scripts = (il.tree_layer_entries(root, base, spec, patterns) for spec in il.LAYER_SPECS)
    assert [e.name for e in src] == EXPECTED_SRC_NAMES
    assert [e.name for e in scripts] == EXPECTED_SCRIPTS_NAMES
    assert {e.name: oct(e.mode) for e in src if e.kind == "file"}["app/src/pkg/run.sh"] == "0o755"


def test_code_tree_entries_are_both_selections_by_the_commits_own_dockerignore(repo: tuple[Path, str]) -> None:
    root, base = repo
    entries = il.code_tree_entries(root, base)
    assert [e.name for e in entries] == EXPECTED_SRC_NAMES[1:] + EXPECTED_SCRIPTS_NAMES[1:]
    assert {e.name: (e.kind, e.mode) for e in entries}["app/src/pkg/run.sh"] == ("file", 0o755)
    narrower = _commit(root, {".dockerignore": (0o644, (DOCKERIGNORE + "scripts/tool.py\n").encode())})
    assert [e.name for e in il.code_tree_entries(root, narrower)] == [
        name for name in EXPECTED_SRC_NAMES[1:] + EXPECTED_SCRIPTS_NAMES[1:] if name != "app/scripts/tool.py"]


# --- class A, self-check, replacement ------------------------------------------------------


def test_unchanged_trees_reuse_the_base_archive_without_reading_it(tmp_path: Path, repo: tuple[Path, str]) -> None:
    root, base = repo
    missing = tmp_path / "never-read.tar"
    assert _plan(missing, root, base, base) is None
    docs_only = _commit(root, {"docs/readme.md": (0o644, b"# changed\n"), "tests/test_x.py": None})
    assert _plan(missing, root, base, docs_only) is None


def test_excluded_paths_and_tracked_bytecode_keep_the_base_after_the_self_check(
    tmp_path: Path, repo: tuple[Path, str]
) -> None:
    root, base = repo
    archive = _base_archive(tmp_path, root, base)
    target = _commit(root, {
        "scripts/ci/lane.sh": (0o755, b"#!/bin/sh\necho changed\n"),
        "scripts/mock_vllm.py": None,
        "src/pkg/stale.pyc": (0o644, b"\x00other bytecode\n"),
        "src/pkg/__pycache__/new.cpython-314.pyc": (0o644, b"\x00new\n"),
    })
    assert not il.trees_unchanged(root, base, target)
    assert _plan(archive, root, base, target) is None
    # The self-check ran: a base whose layers do not reproduce is refused for the same target.
    bad = _base_archive(tmp_path, root, base, "bad.tar",
                        src_layer=oracle_layers(root, base, mtime=7)[0][:-1024] + gi.go_header(
                            "app/src/extra.py", 0o644, 0, 7, directory=False) + b"\0" * 1024)
    with pytest.raises(il.LayerStop) as exc:
        _plan(bad, root, base, target)
    assert str(exc.value) == il.SELF_CHECK_FAILED


def test_src_change_replaces_exactly_the_src_layer_uncompressed_and_deterministically(
    tmp_path: Path, repo: tuple[Path, str]
) -> None:
    root, base = repo
    archive = _base_archive(tmp_path, root, base)
    base_manifest, base_manifest_raw, base_config_raw, _ = gi.read_image(archive)
    target = _commit(root, {"src/pkg/mod.py": (0o644, b"X = 2\n"), "src/pkg/new.py": (0o644, b"NEW = 1\n")})
    plan = _plan(archive, root, base, target)
    assert plan is not None
    assert [(layer.index, layer.source) for layer in plan.replaced] == [(2, "src")]

    # The new layer is the hand-written oracle's for the tagged tree, every entry at
    # the commit time, and it is its own diff_id (uncompressed).
    want_src, want_scripts = oracle_layers(root, target, mtime=_ts(root, target))
    layer = plan.replaced[0]
    assert layer.blob == want_src and layer.diff_id == gi.sha(want_src) == layer.digest
    assert layer.base_diff_id == gi.sha(oracle_layers(root, base)[0])
    assert want_scripts != oracle_layers(root, base)[1]  # mtimes differ, so keeping it is a decision

    # Config: the one diff_id substituted in place; every other byte (Go escapes) kept.
    assert plan.config_raw == base_config_raw.replace(
        f'"{layer.base_diff_id}"'.encode(), f'"{layer.diff_id}"'.encode())
    assert plan.config_raw.count(gi.GO_AMP.encode()) == base_config_raw.count(gi.GO_AMP.encode()) > 0

    # Manifest: only the replaced descriptor and the config descriptor change.
    manifest = json.loads(plan.manifest_raw)
    for k, desc in enumerate(manifest["layers"]):
        if k == 2:
            assert desc == {"mediaType": "application/vnd.oci.image.layer.v1.tar",
                            "digest": layer.diff_id, "size": len(want_src)}
        else:
            assert desc == base_manifest["layers"][k]
    assert manifest["config"] == {**base_manifest["config"], "digest": gi.sha(plan.config_raw),
                                  "size": len(plan.config_raw)}
    assert plan.base_manifest_digest == gi.sha(base_manifest_raw)
    assert plan.stale_timestamps == ("config created 2026-11-28T18:42:16.370661111Z",
                                     "layer 2 history created 2026-11-28T18:42:02Z")

    # Determinism: a second plan and two writes give identical bytes; both pass the checks.
    again = _plan(archive, root, base, target)
    assert again is not None and again.manifest_raw == plan.manifest_raw
    first, second = tmp_path / "one.tar", tmp_path / "two.tar"
    il.write_archive(archive, plan, first)
    il.write_archive(archive, again, second)
    assert first.read_bytes() == second.read_bytes()
    il.check_candidate(first, plan)
    digest, cfg_digest, count = release.verify_oci_archive_consistency(first)
    assert (digest, cfg_digest, count) == (plan.manifest_digest, plan.config_digest, 6)
    _, _, _, blobs = gi.read_image(first)
    assert set(blobs) == {plan.manifest_digest, plan.config_digest, *plan.layers}


def test_scripts_change_replaces_only_the_scripts_layer(tmp_path: Path, repo: tuple[Path, str]) -> None:
    root, base = repo
    archive = _base_archive(tmp_path, root, base)
    target = _commit(root, {"scripts/tool.py": (0o755, b"print('tool')\n")})  # mode change only
    plan = _plan(archive, root, base, target)
    assert plan is not None and [(r.index, r.source) for r in plan.replaced] == [(3, "scripts")]
    both = _commit(root, {"src/pkg/agent.py": None})
    plan = _plan(archive, root, base, both)
    assert plan is not None and [r.index for r in plan.replaced] == [2, 3]
    assert plan.replaced[0].blob == oracle_layers(root, both, mtime=_ts(root, both))[0]


def test_docker_schema2_family_gets_the_docker_uncompressed_layer_type(
    tmp_path: Path, repo: tuple[Path, str]
) -> None:
    root, base = repo
    archive = _base_archive(tmp_path, root, base, manifest_type=gi.DOCKER_MANIFEST)
    plan = _plan(archive, root, base, _commit(root, {"src/pkg/mod.py": (0o644, b"X = 3\n")}))
    assert plan is not None
    assert json.loads(plan.manifest_raw)["layers"][2]["mediaType"] == "application/vnd.docker.image.rootfs.diff.tar"
    out = tmp_path / "docker.tar"
    il.write_archive(archive, plan, out)
    release.verify_oci_archive_consistency(out)


# --- refusals ------------------------------------------------------------------------------


@pytest.mark.parametrize("variant", ["extra-entry", "python-tarfile", "wrong-mode", "missing-dir"])
def test_self_check_refuses_a_base_that_does_not_reproduce(
    tmp_path: Path, repo: tuple[Path, str], variant: str
) -> None:
    root, base = repo
    src = gi.tracked_files(root, base, "src", _excluded)
    if variant == "extra-entry":  # the factory copied a file the model excludes
        src["pkg/stale.pyc"] = (0o644, b"\x00tracked bytecode\n")
        layer = gi.tree_layer(gi.layer_entries("app/src", src, ("onlybytes",)))
    elif variant == "wrong-mode":
        src["pkg/run.sh"] = (0o644, src["pkg/run.sh"][1])
        layer = gi.tree_layer(gi.layer_entries("app/src", src, ("onlybytes",)))
    elif variant == "missing-dir":
        layer = gi.tree_layer(gi.layer_entries("app/src", src, ()))
    else:
        import io
        import tarfile
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w", format=tarfile.USTAR_FORMAT) as tf:
            for name, mode, data, mtime in gi.layer_entries("app/src", src, ("onlybytes",)):
                info = tarfile.TarInfo(name)
                info.mode, info.mtime = mode, mtime
                if data is None:
                    info.type = tarfile.DIRTYPE
                    tf.addfile(info)
                else:
                    info.size = len(data)
                    tf.addfile(info, io.BytesIO(data))
        layer = buf.getvalue()
    archive = _base_archive(tmp_path, root, base, src_layer=layer)
    target = _commit(root, {"src/pkg/mod.py": (0o644, b"X = 2\n")})
    with pytest.raises(il.LayerStop) as exc:
        _plan(archive, root, base, target)
    assert str(exc.value) == il.SELF_CHECK_FAILED


@pytest.mark.parametrize("kwargs", [
    {"corrupt_diff_id": 2}, {"corrupt_diff_id": 0}, {"corrupt_diff_id": 5}, {"extra_history": True},
])
def test_inconsistent_base_archive_is_refused(tmp_path: Path, repo: tuple[Path, str], kwargs: dict) -> None:
    root, base = repo
    archive = _base_archive(tmp_path, root, base, **kwargs)
    target = _commit(root, {"src/pkg/mod.py": (0o644, b"X = 2\n")})
    with pytest.raises(il.LayerStop, match="inconsistent"):
        _plan(archive, root, base, target)


@pytest.mark.parametrize(("kwargs", "match"), [
    ({"steps": (gi.SRC_STEP, gi.SRC_STEP)}, "exactly one layer"),
    ({"steps": ("COPY src/ /srv/src/ # buildkit", gi.SCRIPTS_STEP)}, "exactly one layer"),
    # Both steps present, one of them twice: refused by the count itself, not by a missing step.
    ({"extra_steps": (gi.SRC_STEP,)}, "exactly one layer"),
    ({"extra_steps": (gi.SCRIPTS_STEP,)}, "exactly one layer"),
    ({"run_extra": [("app/src/late.py", b"X = 9\n")]}, "touches /app/src"),
    ({"run_extra": [("app/scripts", None)]}, "touches /app/src"),
    ({"run_extra": [("app/.wh.scripts", b"")]}, "touches /app/src"),
    ({"run_extra": [("app/.wh..wh..opq", b"")]}, "touches /app/src"),
])
def test_base_shape_and_shadowing_layers_are_refused(
    tmp_path: Path, repo: tuple[Path, str], kwargs: dict, match: str
) -> None:
    root, base = repo
    archive = _base_archive(tmp_path, root, base, **kwargs)
    target = _commit(root, {"src/pkg/mod.py": (0o644, b"X = 2\n")})
    with pytest.raises(il.LayerStop, match=match):
        _plan(archive, root, base, target)


def test_a_later_layer_touching_only_the_app_directory_itself_is_accepted(
    tmp_path: Path, repo: tuple[Path, str]
) -> None:
    root, base = repo
    archive = _base_archive(tmp_path, root, base, run_extra=[("app", None)])
    assert _plan(archive, root, base, _commit(root, {"src/pkg/mod.py": (0o644, b"X = 2\n")})) is not None


def _gitlink(root: Path, path: str) -> str:
    _git(root, "update-index", "--add", "--cacheinfo", f"160000,{'1' * 40},{path}")
    _git(root, "commit", "-q", "-m", "gitlink")
    return _git(root, "rev-parse", "HEAD").strip()


def _symlink(root: Path, path: str) -> str:
    oid = _git(root, "hash-object", "-w", "--stdin", stdin=b"../tool.py").strip()
    _git(root, "update-index", "--add", "--cacheinfo", f"120000,{oid},{path}")
    _git(root, "commit", "-q", "-m", "symlink")
    return _git(root, "rev-parse", "HEAD").strip()


@pytest.mark.parametrize(("change", "match"), [
    (lambda root: _symlink(root, "src/pkg/link.py"), "symbolic link"),
    (lambda root: _gitlink(root, "scripts/vendored"), "symbolic link, submodule"),
    (lambda root: _commit(root, {"src/pkg/" + "n" * 90 + ".py": (0o644, b"")}), "over 100 bytes"),
    (lambda root: _commit(root, {"src/pkg/café.py": (0o644, b"")}), "not plain ASCII"),
    (lambda root: _commit(root, {".dockerignore": (0o644, (DOCKERIGNORE + "!src/keep\n").encode())}),
     "differs from the base"),
])
def test_tree_entries_the_tool_does_not_model_are_refused(
    tmp_path: Path, repo: tuple[Path, str], change, match: str
) -> None:
    root, base = repo
    archive = _base_archive(tmp_path, root, base)
    target = change(root)
    with pytest.raises(il.LayerStop, match=match):
        _plan(archive, root, base, target)


def test_an_excluded_symlink_is_not_copied_and_not_refused(tmp_path: Path, repo: tuple[Path, str]) -> None:
    root, base = repo
    archive = _base_archive(tmp_path, root, base)
    assert _plan(archive, root, base, _symlink(root, "scripts/ci/link.sh")) is None


def test_check_candidate_refuses_anything_but_the_planned_image(tmp_path: Path, repo: tuple[Path, str]) -> None:
    root, base = repo
    archive = _base_archive(tmp_path, root, base)
    target = _commit(root, {"src/pkg/mod.py": (0o644, b"X = 2\n")})
    plan = _plan(archive, root, base, target)
    assert plan is not None
    with pytest.raises(il.LayerStop, match="does not hold the layers rebuilt"):
        il.check_candidate(archive, plan)  # the unchanged base
    other = il.plan_image(archive, repo=root, base_sha=base, target_sha=target, mtime=_ts(root, target) + 1)
    assert other is not None
    wrong_time = tmp_path / "wrong-time.tar"
    il.write_archive(archive, other, wrong_time)
    with pytest.raises(il.LayerStop, match="does not hold the layers rebuilt"):
        il.check_candidate(wrong_time, plan)
    # An extra member beside the planned blobs is refused too.
    import io
    import shutil
    import tarfile
    good = tmp_path / "good.tar"
    il.write_archive(archive, plan, good)
    extra = tmp_path / "extra.tar"
    shutil.copy(good, extra)
    with tarfile.open(extra, "a") as tf:
        info = tarfile.TarInfo("blobs/sha256/" + "0" * 64)
        info.size = 1
        tf.addfile(info, io.BytesIO(b"x"))
    with pytest.raises(il.LayerStop, match="does not hold the layers rebuilt"):
        il.check_candidate(extra, plan)
    # The same image in other archive bytes is refused too: the archive is bound byte for
    # byte, not only its manifest, config and blob names.
    variants_dir = tmp_path / "variants"
    variants_dir.mkdir()
    for name, variant in gi.archive_variants(good, variants_dir).items():
        assert gi.read_image(variant)[1:3] == (plan.manifest_raw, plan.config_raw), name
        with pytest.raises(il.LayerStop, match="does not hold the layers rebuilt"):
            il.check_candidate(variant, plan)
    il.check_candidate(good, plan)
    assert il.archive_sha256(plan) == hashlib.sha256(good.read_bytes()).hexdigest()


def test_cli_plans_and_writes_under_python_dash_i(tmp_path: Path, repo: tuple[Path, str]) -> None:
    root, base = repo
    archive = _base_archive(tmp_path, root, base)
    target = _commit(root, {"scripts/tool.py": (0o644, b"print('changed')\n")})
    out = tmp_path / "cli.tar"
    args = [sys.executable, "-I", str(REPO / "scripts/gap/image_layers.py"), "--base-archive", str(archive),
            "--repo", str(root), "--base-sha", base, "--target-sha", target, "--mtime", str(_ts(root, target))]
    proc = subprocess.run([*args, "--out", str(out)], capture_output=True, text=True, check=False, env=GIT_ENV)
    assert proc.returncode == 0, proc.stderr
    assert "layer 3 replaced" in proc.stdout and out.is_file()
    again = subprocess.run([*args, "--out", str(out)], capture_output=True, text=True, check=False, env=GIT_ENV)
    assert again.returncode == 1 and again.stderr.startswith("STOP:")


# --- the Kind rehearsal lane's factory differential (scripts/ci/gap_rehearsal_checks.py) -----
# The lane compares the layer-replaced archive with the factory's build of the same commit,
# read by its own reader; here the factory build is the hand-written oracle's image.


def _replaced_and_factory(tmp_path: Path, repo: tuple[Path, str]) -> tuple[Path, Path, str]:
    """(the layer-replaced archive of a src/ change, the factory image of that commit, the commit)."""
    root, base = repo
    archive = _base_archive(tmp_path, root, base)
    target = _commit(root, {"src/pkg/mod.py": (0o644, b"X = 2\n"), "src/pkg/new.py": (0o644, b"NEW = 1\n")})
    plan = _plan(archive, root, base, target)
    assert plan is not None
    replaced = tmp_path / "replaced.tar"
    il.write_archive(archive, plan, replaced)
    return replaced, _base_archive(tmp_path, root, target, name="factory.tar"), target


def test_differential_holds_a_replaced_image_equal_to_the_factory_build_of_its_commit(
    tmp_path: Path, repo: tuple[Path, str]
) -> None:
    checks = gi.rehearsal_checks()
    replaced, factory, _ = _replaced_and_factory(tmp_path, repo)
    # Not the same bytes: the replaced layer is uncompressed with commit-time entries, the
    # factory's is gzip with build-time entries. Equal is about what a container sees.
    assert gi.read_image(replaced)[0]["layers"][2] != gi.read_image(factory)[0]["layers"][2]
    expect = {"app/src/pkg/mod.py": hashlib.sha256(b"X = 2\n").hexdigest()}

    result = checks.compare_images(replaced, factory, expect)

    assert result.differences == [] and result.to_dict()["equal"] is True
    assert [(layer["index"], layer["tree_layer"]) for layer in result.layers] == [
        (0, False), (1, False), (2, True), (3, True), (4, False), (5, False)]
    assert result.layers[2]["entries_replaced"] == result.layers[2]["entries_factory"] == len(EXPECTED_SRC_NAMES) + 1
    out = tmp_path / "differential.json"
    cli = [sys.executable, "-I", str(REPO / "scripts/ci/gap_rehearsal_checks.py"), "diff-images",
           "--replaced", str(replaced), "--factory", str(factory), "--out", str(out)]
    proc = subprocess.run([*cli, "--expect-file", f"app/src/pkg/mod.py={expect['app/src/pkg/mod.py']}"],
                          capture_output=True, text=True, check=False)
    assert proc.returncode == 0 and proc.stdout.startswith("differential: equal over 6 layers"), proc.stderr
    assert json.loads(out.read_text())["equal"] is True

    # The archive must hold the tagged commit's file, not only agree with the other build.
    stale = subprocess.run([*cli, "--expect-file", f"app/src/pkg/mod.py={hashlib.sha256(b'X = 1' + b'\n').hexdigest()}",
                            "--expect-file", "app/src/pkg/absent.py=" + "0" * 64],
                           capture_output=True, text=True, check=False)
    assert stale.returncode == 1 and json.loads(out.read_text())["equal"] is False
    assert "app/src/pkg/mod.py: not the tagged commit's content" in stale.stderr
    assert "app/src/pkg/absent.py: missing from the layer-replaced image" in stale.stderr
    assert "X = " not in stale.stderr + stale.stdout


def test_differential_names_every_difference_from_the_factory_build(
    tmp_path: Path, repo: tuple[Path, str]
) -> None:
    checks = gi.rehearsal_checks()
    root, base = repo
    replaced, _, target = _replaced_and_factory(tmp_path, repo)
    mode_only = _commit(root, {"src/pkg/run.sh": (0o644, BASE_TREE["src/pkg/run.sh"][1])})
    cases: dict[str, tuple[str, dict, list[str]]] = {
        "another-tree": (base, {}, ["layer 2: app/src/pkg/mod.py: sha256 differ",
                                    "layer 2: app/src/pkg/new.py: only in the layer-replaced image"]),
        "another-mode": (mode_only, {}, ["layer 2: app/src/pkg/run.sh: mode differ"]),
        "another-file": (target, {"run_extra": [("etc/extra.conf", b"x")]},
                         ["layer 4: etc/extra.conf: only in the factory image"]),
        "another-config": (target, {"workdir": "/work"}, ["config: config differs", "config: history differs"]),
    }
    for name, (commit, build, expected) in cases.items():
        other = _base_archive(tmp_path, root, commit, name=f"{name}.tar", **build)
        result = checks.compare_images(replaced, other, {})
        assert result.differences == expected, name
        assert result.to_dict()["equal"] is False, name


def _pyc(code: bytes, *, source_time: int = 1, flags: int = 0, source_size: int = 5) -> bytes:
    """A .pyc as CPython writes it: magic, flags, then source time and size (or, for a
    hash-validated file, the source hash in those eight bytes), then the code."""
    return (b"\x2b\x0e\r\n" + flags.to_bytes(4, "little") + source_time.to_bytes(4, "little")
            + source_size.to_bytes(4, "little") + code)


def test_differential_leaves_out_only_the_source_time_of_bytecode_outside_the_tree_layers(
    tmp_path: Path, repo: tuple[Path, str]
) -> None:
    checks = gi.rehearsal_checks()
    root, base = repo
    pyc = "opt/lib/__pycache__/dep.cpython-314.pyc"

    def extra(compiled: bytes, note: bytes = b"same\n") -> list[tuple[str, bytes | None]]:
        return [("opt", None), ("opt/lib", None), ("opt/lib/__pycache__", None), (pyc, compiled),
                ("opt/lib/dep.py", note)]

    archive = _base_archive(tmp_path, root, base, run_extra=extra(_pyc(b"code")))
    target = _commit(root, {"src/pkg/mod.py": (0o644, b"X = 2\n")})
    plan = _plan(archive, root, base, target)
    assert plan is not None
    replaced = tmp_path / "replaced.tar"
    il.write_archive(archive, plan, replaced)

    def against(name: str, compiled: bytes, note: bytes = b"same\n"):
        return checks.compare_images(
            replaced, _base_archive(tmp_path, root, target, name=name, run_extra=extra(compiled, note)), {})

    # Two runs of one install step record different source times in otherwise equal bytecode.
    same = against("f1.tar", _pyc(b"code", source_time=2))
    assert same.differences == [] and same.bytecode_excepted == 1
    assert same.layers[4]["bytecode_equal_apart_from_source_time"] == 1
    assert same.to_dict()["bytecode_equal_apart_from_source_time"] == 1
    assert against("f0.tar", _pyc(b"code")).bytecode_excepted == 0  # identical needs no exception

    # Compiled code, any other header field, a hash-validated file and a file too short to have
    # a header are compared whole; so is every other file.
    for name, compiled in (
        ("code.tar", _pyc(b"edoc", source_time=2)),
        ("size.tar", _pyc(b"code", source_time=2, source_size=6)),
        ("magic.tar", b"\x2c" + _pyc(b"code", source_time=2)[1:]),
        ("hashed.tar", _pyc(b"code", source_time=2, flags=1)),
    ):
        assert against(name, compiled).differences == [f"layer 4: {pyc}: sha256 differ"], name
    hashed = _base_archive(tmp_path, root, base, name="hashed-base.tar", run_extra=extra(_pyc(b"code", flags=1)))
    hashed_plan = _plan(hashed, root, base, target)
    assert hashed_plan is not None
    il.write_archive(hashed, hashed_plan, tmp_path / "hashed-replaced.tar")
    other = checks.compare_images(
        tmp_path / "hashed-replaced.tar",
        _base_archive(tmp_path, root, target, name="hashed-2.tar", run_extra=extra(_pyc(b"code", source_time=2, flags=1))),
        {})
    assert other.differences == [f"layer 4: {pyc}: sha256 differ"]
    assert against("long.tar", _pyc(b"longer", source_time=2)).differences == [f"layer 4: {pyc}: size, sha256 differ"]
    assert against("source.tar", _pyc(b"code"), b"diff\n").differences == ["layer 4: opt/lib/dep.py: sha256 differ"]
    assert checks.timestamp_bytecode_hash(b"\x2b\x0e\r\n" + bytes(11)) == ""

    # Inside a tree layer there is no exception (the build context excludes bytecode).
    entry = ("0", 0o644, 0, 0, "", "", 4, "", (0, 0), ())
    out = checks.Differential()
    checks.compare_layer(2, True, {"app/src/__pycache__/m.pyc": (*entry, "a" * 64, "c" * 64)},
                         {"app/src/__pycache__/m.pyc": (*entry, "b" * 64, "c" * 64)}, out)
    assert out.differences == ["layer 2: app/src/__pycache__/m.pyc: sha256 differ"] and out.bytecode_excepted == 0


def test_differential_refuses_to_compare_an_image_whose_src_layer_was_not_replaced(
    tmp_path: Path, repo: tuple[Path, str]
) -> None:
    checks = gi.rehearsal_checks()
    root, base = repo
    archive = _base_archive(tmp_path, root, base)
    with pytest.raises(checks.CheckFailed, match="its src/ layer was not replaced"):
        checks.compare_images(archive, _base_archive(tmp_path, root, base, name="again.tar"), {})
    with pytest.raises(checks.CheckFailed, match="nothing to tamper with"):
        checks.tamper_layer(archive, tmp_path / "tampered.tar")


def test_tampered_replaced_layer_is_the_only_defect_and_the_release_tool_refuses_it(
    tmp_path: Path, repo: tuple[Path, str]
) -> None:
    """The lane's control changes one content byte of the replaced layer. A copy without the
    change passes the release tool's archive check, so the refusal is the digest's."""
    checks = gi.rehearsal_checks()
    replaced, _, _ = _replaced_and_factory(tmp_path, repo)
    manifest_digest = release.verify_oci_archive_consistency(replaced)[0]
    src_digest = gi.read_image(replaced)[0]["layers"][2]["digest"]

    plain = tmp_path / "plain-copy.tar"
    assert checks.tamper_layer(replaced, plain, flip=False) == src_digest
    assert release.verify_oci_archive_consistency(plain)[0] == manifest_digest

    tampered = tmp_path / "tampered.tar"
    assert checks.tamper_layer(replaced, tampered) == src_digest
    assert checks.mismatched_blobs(tampered) == [src_digest] and checks.mismatched_blobs(replaced) == []
    with pytest.raises(release.ReleaseStop) as refused:
        release.verify_oci_archive_consistency(tampered)
    assert checks.LAYER_DIGEST_REFUSAL in str(refused.value)
    assert str(refused.value) == f"STOP: OCI image archive {tampered.name} failed structural or digest verification"
