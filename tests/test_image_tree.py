"""tests/helpers_image_tree.py: the installed file trees of two image archives, compared
without a container runtime.

The archives are original. The baseline is built as the app images were, with the wheels
copied into a layer of their own; the candidate mounts them for the install step, so it has one
layer fewer. The two builds record different bytecode source times and a different shadow day,
as any two builds of unchanged inputs do. The expected differences are listed by hand.
"""
from __future__ import annotations

import gzip
import hashlib
import io
import json
import subprocess
import sys
import tarfile
from collections.abc import Callable
from pathlib import Path

import pytest

from tests import helpers_image_tree as it
from tests.helpers_image_inventory import OCI_MANIFEST, oci_archive

HELPER = Path(it.__file__).resolve()
SITE = "opt/app-root/lib/python3.14/site-packages"
PACKAGE = f"{SITE}/pkg"
MODULE = f"{PACKAGE}/__init__.py"
CACHE = f"{PACKAGE}/__pycache__"
BYTECODE = f"{CACHE}/__init__.cpython-314.pyc"
RECORD = f"{SITE}/pkg-1.0.dist-info/RECORD"
RECEIPT = "opt/rag-locks/installed-inventory.json"
PYTHON = "usr/bin/python3.14"
ONLY_OLD = "only in the baseline"
ONLY_NEW = "only in the candidate"
Member = tuple[bytes, bytes | str, int, int, int, dict[str, str]]
Layers = list[dict[str, Member]]


def f(data: bytes, mode: int = 0o644, uid: int = 0, gid: int = 0, pax: dict[str, str] | None = None) -> Member:
    return (tarfile.REGTYPE, data, mode, uid, gid, pax or {})


def d(mode: int = 0o755, uid: int = 0) -> Member:
    return (tarfile.DIRTYPE, "", mode, uid, 0, {})


def link(target: str, kind: bytes = tarfile.SYMTYPE) -> Member:
    return (kind, target, 0o777 if kind == tarfile.SYMTYPE else 0o644, 0, 0, {})


def pyc(source_time: int, *, flags: int = 0, source_size: int = 10, code: bytes = b"code-object") -> bytes:
    """A bytecode file: magic, flag word, source time, source size, then the code."""
    return (b"\x2b\x0e\r\n" + flags.to_bytes(4, "little") + source_time.to_bytes(4, "little")
            + source_size.to_bytes(4, "little") + code)


def shadow(day: str, *, password: str = "!!", more: str = "") -> bytes:
    return f"root:!locked::0:99999:7:::\nrag:{password}:{day}:0:99999:7:::\n{more}".encode()


def layer(members: dict[str, Member]) -> bytes:
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode="w", format=tarfile.PAX_FORMAT) as tar:
        for name, (kind, payload, mode, uid, gid, pax) in members.items():
            info = tarfile.TarInfo(name)
            info.type, info.mode, info.uid, info.gid, info.pax_headers = kind, mode, uid, gid, pax
            if isinstance(payload, bytes):
                info.size = len(payload)
                tar.addfile(info, io.BytesIO(payload))
            else:
                info.linkname = payload
                tar.addfile(info)
    return out.getvalue()


def image(path: Path, layers: Layers, *, compressed: bool = True, diff_ids: list[str] | None = None) -> Path:
    tars = [layer(members) for members in layers]
    config = json.dumps({
        "os": "linux", "architecture": "amd64",
        "history": [{"created_by": f"step {k}"} for k in range(len(tars))],
        "rootfs": {"type": "layers", "diff_ids": diff_ids or [
            "sha256:" + hashlib.sha256(data).hexdigest() for data in tars]}}).encode()
    oci_archive(path, config, [gzip.compress(data, mtime=0) for data in tars] if compressed else tars,
                manifest_type=OCI_MANIFEST, compressed=compressed)
    return path


INSTALL, CODE, USER = -3, -2, -1  # the same build step in either image


def steps(*, wheels: bool, source_time: int, day: str) -> Layers:
    """An app image's layers in build order: base, lock, (copied wheels), install, code, user."""
    copied: Layers = [{"wheelhouse": d(), "wheelhouse/.task-complete": f(b""),
                       "wheelhouse/pkg-1.0-py3-none-any.whl": f(b"PK wheel")}] if wheels else []
    return [
        {"etc": d(), "etc/shadow": f(b"root:!locked::0:99999:7:::\n", 0), "usr": d(), "usr/bin": d(),
         PYTHON: f(b"\x7fELF", 0o755), "usr/bin/python3": link("python3.14")},
        {"opt": d(), "opt/rag-locks": d(), "opt/rag-locks/requirements.lock.txt": f(b"pkg==1.0\n")},
        *copied,
        {PACKAGE: d(), MODULE: f(b"VALUE = 1\n"), CACHE: d(), BYTECODE: f(pyc(source_time)),
         RECORD: f(b"pkg/__init__.py,sha256=x,10\n"), RECEIPT: f(b'{"packages": {"pkg": "1.0"}}')},
        {"app": d(), "app/src": d(), "app/src/main.py": f(b"import pkg\n")},
        {"etc/shadow": f(shadow("20785" if day == "old" else day), 0), "work": d(0o775, 1000)},
    ]


def old_steps() -> Layers:
    return steps(wheels=True, source_time=1_796_000_000, day="old")


def new_steps() -> Layers:
    return steps(wheels=False, source_time=1_796_700_000, day="20793")


def compare(tmp_path: Path, capsys: pytest.CaptureFixture[str], old: Layers, new: Layers,
            *args: str) -> tuple[int, dict]:
    code = it.main([str(image(tmp_path / "baseline.tar", old)), str(image(tmp_path / "candidate.tar", new)),
                    *args])
    return code, json.loads(capsys.readouterr().out)


def test_the_same_files_in_one_layer_fewer_are_equal_once_the_wheel_copy_is_named_removed(tmp_path, capsys):
    code, result = compare(tmp_path, capsys, old_steps(), new_steps(), "--removed", "wheelhouse")
    assert code == 0
    assert (result["differing"], result["differences"]) == (0, [])
    # 19 names outside the wheel copy; all equal but the bytecode file and etc/shadow.
    assert (result["compared"], result["equal"]) == (19, 17)
    assert result["accepted"] == {"bytecode source time": 1, "shadow day of last change": 1}
    assert result["removed"] == {"wheelhouse": 3}
    assert [len(result[side]["layers"]) for side in ("baseline", "candidate")] == [6, 5]
    assert [result[side]["entries"] for side in ("baseline", "candidate")] == [22, 19]
    assert result["candidate"]["layers"][0] == {
        "bytes": len(gzip.compress(layer(new_steps()[0]), mtime=0)), "step": "step 0"}
    # Not named removed, the wheel copy is a difference like any other.
    code, result = compare(tmp_path, capsys, old_steps(), new_steps())
    assert code == 1
    assert result["differences"] == [[name, ONLY_OLD] for name in (
        "wheelhouse", "wheelhouse/.task-complete", "wheelhouse/pkg-1.0-py3-none-any.whl")]


def _put(step: int, name: str, member: Member) -> Callable[[Layers, Layers], None]:
    return lambda old, new: new[step].__setitem__(name, member)


def _hash_checked(old: Layers, new: Layers) -> None:
    old[INSTALL][BYTECODE] = f(pyc(1, flags=1))
    new[INSTALL][BYTECODE] = f(pyc(2, flags=1))


NEW_TIME = 1_796_700_000
INSTALLED = (PACKAGE, MODULE, CACHE, BYTECODE, RECORD, RECEIPT)
DISALLOWED: dict[str, tuple[Callable[[Layers, Layers], None], list[tuple[str, str]]]] = {
    "content": (_put(INSTALL, MODULE, f(b"VALUE = 2\n")), [(MODULE, "content")]),
    "mode": (_put(INSTALL, MODULE, f(b"VALUE = 1\n", 0o755)), [(MODULE, "mode")]),
    "owner": (_put(INSTALL, MODULE, f(b"VALUE = 1\n", uid=1000)), [(MODULE, "owner")]),
    "group": (_put(INSTALL, MODULE, f(b"VALUE = 1\n", gid=1000)), [(MODULE, "owner")]),
    "directory-mode": (_put(USER, "work", d(0o777, 1000)), [("work", "mode")]),
    "type": (_put(INSTALL, MODULE, link("other.py")), [(MODULE, "type")]),
    "link-target": (_put(0, "usr/bin/python3", link("python3.13")), [("usr/bin/python3", "link target")]),
    "extended-attribute": (
        _put(0, PYTHON, f(b"\x7fELF", 0o755, pax={"SCHILY.xattr.security.capability": "AQAAAg=="})),
        [(PYTHON, "extended attributes")]),
    "missing-file": (lambda old, new: new[INSTALL].pop(RECORD) and None, [(RECORD, ONLY_OLD)]),
    "extra-file": (_put(INSTALL, f"{SITE}/extra.pth", f(b"import os\n")), [(f"{SITE}/extra.pth", ONLY_NEW)]),
    "whiteout-in-a-later-layer": (
        _put(USER, f"{SITE}/pkg-1.0.dist-info/.wh.RECORD", f(b"")), [(RECORD, ONLY_OLD)]),
    "opaque-directory-in-a-later-layer": (
        _put(USER, f"{PACKAGE}/.wh..wh..opq", f(b"")),
        [(MODULE, ONLY_OLD), (CACHE, ONLY_OLD), (BYTECODE, ONLY_OLD)]),
    "bytecode-code": (_put(INSTALL, BYTECODE, f(pyc(NEW_TIME, code=b"code-objecT"))), [(BYTECODE, "content")]),
    "bytecode-source-size": (
        _put(INSTALL, BYTECODE, f(pyc(NEW_TIME, source_size=11))), [(BYTECODE, "content")]),
    "bytecode-flag-word": (_put(INSTALL, BYTECODE, f(pyc(NEW_TIME, flags=2))), [(BYTECODE, "content")]),
    "bytecode-checked-by-hash": (_hash_checked, [(BYTECODE, "content")]),
    "bytecode-time-and-mode": (
        _put(INSTALL, BYTECODE, f(pyc(NEW_TIME), 0o600)), [(BYTECODE, "mode, content")]),
    "source-time-in-a-file-not-named-pyc": (
        lambda old, new: (old[INSTALL].__setitem__(f"{SITE}/data.bin", f(pyc(1))),
                          new[INSTALL].__setitem__(f"{SITE}/data.bin", f(pyc(2))))[0],
        [(f"{SITE}/data.bin", "content")]),
    "shadow-password": (_put(USER, "etc/shadow", f(shadow("20793", password="xx"), 0)), [("etc/shadow", "content")]),
    "shadow-another-user": (
        _put(USER, "etc/shadow", f(shadow("20793", more="extra:!!:20793:0:99999:7:::\n"), 0)),
        [("etc/shadow", "content")]),
    "shadow-day-not-a-number": (_put(USER, "etc/shadow", f(shadow("2079x"), 0)), [("etc/shadow", "content")]),
    "shadow-day-and-mode": (_put(USER, "etc/shadow", f(shadow("20793"), 0o644)), [("etc/shadow", "mode, content")]),
    "day-in-a-file-not-etc-shadow": (
        lambda old, new: (old[USER].__setitem__("etc/gshadow", f(shadow("20785"), 0)),
                          new[USER].__setitem__("etc/gshadow", f(shadow("20793"), 0)))[0],
        [("etc/gshadow", "content")]),
    "wheel-directory-left-empty": (lambda old, new: new.insert(2, {"wheelhouse": d()}), [("wheelhouse", ONLY_NEW)]),
    "wheels-left": (
        lambda old, new: new.insert(2, {"wheelhouse": d(), "wheelhouse/pkg-1.0-py3-none-any.whl": f(b"PK wheel")}),
        [("wheelhouse", ONLY_NEW), ("wheelhouse/pkg-1.0-py3-none-any.whl", ONLY_NEW)]),
    "lookalike-of-the-removed-tree": (
        lambda old, new: old.append({"wheelhouse2": d(), "wheelhouse2/kept": f(b"k")}),
        [("wheelhouse2", ONLY_OLD), ("wheelhouse2/kept", ONLY_OLD)]),
    # The build that succeeds for the wrong reason: smaller because nothing was installed.
    "nothing-installed": (lambda old, new: new[INSTALL].clear(), [(name, ONLY_OLD) for name in INSTALLED]),
}


@pytest.mark.parametrize("case", DISALLOWED)
def test_any_other_difference_is_reported_by_name_and_fails(tmp_path, capsys, case):
    change, expected = DISALLOWED[case]
    old, new = old_steps(), new_steps()
    change(old, new)
    code, result = compare(tmp_path, capsys, old, new, "--removed", "wheelhouse")
    assert code == 1
    assert [tuple(pair) for pair in result["differences"]] == sorted(expected)
    assert result["differing"] == len(expected)


def test_layers_add_up_to_the_tree_a_container_sees(tmp_path):
    """Whiteouts, opaque directories, replacements and hard links, plain or gzip layers."""
    stacked: Layers = [
        {"a": d(), "a/x": f(b"1"), "a/y": f(b"2"), "b": f(b"file"), "c": d(), "c/old": f(b"o"),
         "e": d(), "e/sub": d(), "e/sub/f": f(b"x"), "k": d(), "k/kept": f(b"k"), "t": d(), "t/u": f(b"u")},
        {"a/.wh.x": f(b""), "b": d(), "b/z": f(b"3"), "c/.wh..wh..opq": f(b""), "c/new": f(b"n"),
         ".wh.e": f(b""), "k": d(0o700), "t": f(b"now a file"), "g": link("a/y", tarfile.LNKTYPE)},
        {"./a/y": f(b"2", 0o600), "h": link("g", tarfile.LNKTYPE)},
    ]
    flat: Layers = [{"a": d(), "a/y": f(b"2", 0o600), "b": d(), "b/z": f(b"3"), "c": d(), "c/new": f(b"n"),
                     "k": d(0o700), "k/kept": f(b"k"), "t": f(b"now a file"), "g": f(b"2"), "h": f(b"2")}]
    seen = it.read_image(image(tmp_path / "stacked.tar", stacked, compressed=False))
    expected = it.read_image(image(tmp_path / "flat.tar", flat))
    assert sorted(seen.tree) == ["a", "a/y", "b", "b/z", "c", "c/new", "g", "h", "k", "k/kept", "t"]
    assert seen.tree == expected.tree
    assert it.compare(seen.tree, expected.tree)["differing"] == 0
    assert seen.tree["g"].sha256 == hashlib.sha256(b"2").hexdigest() and seen.tree["k"].mode == 0o700


def test_a_skipped_tree_is_left_out_of_both_sides_and_counted(tmp_path, capsys):
    new = new_steps()
    new[CODE]["app/src/main.py"] = f(b"import pkg\nimport json\n")
    new[CODE]["app/src/new.py"] = f(b"")
    assert compare(tmp_path, capsys, old_steps(), new, "--removed", "wheelhouse")[1]["differences"] == [
        ["app/src/main.py", "content"], ["app/src/new.py", ONLY_NEW]]
    code, result = compare(tmp_path, capsys, old_steps(), new, "--removed", "wheelhouse", "--skip", "/app/src/")
    assert code == 0
    assert (result["skipped"], result["compared"]) == ({"app/src": [2, 3]}, 17)
    # A path that would leave out the whole image is refused.
    for whole in ("", "/", "."):
        assert it.main([str(tmp_path / "baseline.tar"), str(tmp_path / "candidate.tar"), "--skip", whole]) == 2
        assert capsys.readouterr().err == "image-tree: an empty path would leave out the whole image\n"


def test_an_archive_that_is_not_one_consistent_image_is_refused(tmp_path, capsys):
    good = image(tmp_path / "good.tar", new_steps())
    wrong = ["sha256:" + "0" * 64] * len(new_steps())
    cases = {
        "a layer differs from the diff_id of the image configuration":
            image(tmp_path / "tampered.tar", new_steps(), diff_ids=wrong),
        "the image configuration and its layers disagree":
            image(tmp_path / "short.tar", new_steps(), diff_ids=wrong[:-1]),
        "a layer entry leaves the image root": image(tmp_path / "escape.tar", [{"a/../../b": f(b"")}]),
        "a hard link names no file in the image":
            image(tmp_path / "dangling.tar", [{"g": link("absent", tarfile.LNKTYPE)}]),
        "not a readable single-image OCI archive": tmp_path / "noise.tar",
    }
    (tmp_path / "noise.tar").write_bytes(b"not an archive")
    for message, bad in cases.items():
        for pair in ((bad, good), (good, bad)):
            assert it.main([str(pair[0]), str(pair[1])]) == 2
            captured = capsys.readouterr()
            assert (captured.out, captured.err) == ("", f"image-tree: {message}\n")


def test_the_comparison_runs_isolated_on_the_standard_library_alone(tmp_path):
    old = image(tmp_path / "baseline.tar", old_steps())
    new = image(tmp_path / "candidate.tar", new_steps())
    command = [sys.executable, "-I", "-S", str(HELPER), str(old), str(new)]
    (tmp_path / "json.py").write_text("raise SystemExit('a module beside the archives was imported')\n")
    equal = subprocess.run([*command, "--removed", "wheelhouse"], cwd=tmp_path, capture_output=True, text=True,
                           timeout=120, check=False)
    assert (equal.returncode, equal.stderr) == (0, "")
    assert json.loads(equal.stdout)["differing"] == 0
    differing = subprocess.run([*command, "--show", "1"], cwd=tmp_path, capture_output=True, text=True, timeout=120,
                               check=False)
    assert differing.returncode == 1
    shown = json.loads(differing.stdout)
    assert (shown["differing"], shown["differences"]) == (3, [["wheelhouse", ONLY_OLD]])
