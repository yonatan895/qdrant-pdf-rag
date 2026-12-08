#!/usr/bin/env python3
"""The code tree a release serves, as a listing, and its comparison with a commit (prove.sh, check c).

  python3 -I - list < code_tree.py           in an agent pod: ["process", <working directory>,
                                             <PYTHONPATH>], then one JSON line [path, kind, exec,
                                             sha256] for /app and each entry under it, then
                                             ["end", <entries>]
  python3 -I code_tree.py compare REPO COMMIT
                                             on the bastion: stdin is that listing. The reference is
                                             /app holding exactly COMMIT's git objects after the code
                                             layers' own file selection (scripts/gap/image_layers.py).
                                             Prints "<tree hash> <files>" when the two are equal.

The agent starts as "python3 -m" in /app with PYTHONPATH=/app/src (images/Containerfile.agent), so
its import path begins with those two directories: the listing is the whole of /app, and the
process line must name them. kind is dir, file, link or other; exec is "x" for a file whose
owner-execute bit is set. No times, no owners, no directory modes. The tree hash is the sha256 of
the lines "path<TAB>kind<TAB>exec<TAB>sha256<LF>" sorted by path. Exit 1: the trees differ. Exit 2:
the listing or the reference could not be read, so nothing was compared. The messages are fixed
but for counts and the first few differing paths, which are escaped and cut: never file content,
never a traceback. Standard library only, and list mode never reads its own file (it arrives on
stdin)."""
from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import sys

ROOT = "app"  # the parent of every image directory in image_layers.LAYER_SPECS
PROCESS = ("/app", "/app/src")  # WORKDIR and PYTHONPATH of images/Containerfile.agent
LISTING_LIMIT = 16 * 1024 * 1024
NAMED = 3  # differing paths named per kind
NAME_LIMIT = 160
SHA256 = re.compile(r"[0-9a-f]{64}")
DIFFERS = "FAIL: served code differs from the signed commit (changed {changed}, extra {extra}, missing {missing} of {total} entries)"
ENTRIES = "FAIL: entries that differ (first {named} of each kind): {names}"
OTHER_PROCESS = ("FAIL: the agent container's working directory or PYTHONPATH is not the image's (/app and /app/src): "
                 "the code compared is not what it imports first")
CANNOT_LIST = "FAIL: /app cannot be listed in the agent container"
BAD_LISTING = "FAIL: the agent pod's code listing is incomplete or malformed; the served code was not compared"
BAD_REFERENCE = "FAIL: the signed commit's code tree cannot be read from this checkout's git objects; the served code was not compared"

Tree = dict[str, tuple[str, str, str]]


class Unreadable(ValueError):
    """An input could not be read; the caller prints the fixed message it carries."""


def list_tree(root: str) -> int:
    """Print where this process starts and the listing of ROOT below root. Nothing is followed: a
    link is an entry of its own. A failure prints one fixed line: no path, no traceback."""
    try:
        return _list_tree(root)
    except (OSError, ValueError):
        print(CANNOT_LIST, file=sys.stderr)
        return 2


def _list_tree(root: str) -> int:
    here = os.path.relpath(os.getcwd(), root)
    print(json.dumps(["process", "/" if here == "." else "/" + here, os.environ.get("PYTHONPATH", "")]))
    count = 0
    pending = [ROOT]
    while pending:
        rel = pending.pop()
        full = os.path.join(root, rel)
        mode = os.lstat(full).st_mode
        if stat.S_ISDIR(mode):
            entry = [rel, "dir", "-", "-"]
            pending.extend(rel + "/" + name for name in os.listdir(full))
        elif stat.S_ISREG(mode):
            digest = hashlib.sha256()
            with open(full, "rb") as handle:
                for chunk in iter(lambda: handle.read(1 << 20), b""):
                    digest.update(chunk)
            entry = [rel, "file", "x" if mode & 0o100 else "-", digest.hexdigest()]
        else:
            entry = [rel, "link" if stat.S_ISLNK(mode) else "other", "-", "-"]
        print(json.dumps(entry))
        count += 1
    print(json.dumps(["end", count]))
    return 0


def parse_listing(raw: bytes) -> tuple[tuple[str, str], Tree]:
    """The pod's listing, accepted only whole: the process line first, every other line of the one
    form, no path twice, and the closing count equal to the entries before it."""
    tree: Tree = {}
    process = None
    end = None
    try:
        if len(raw) > LISTING_LIMIT:
            raise ValueError
        for line in raw.decode("ascii").splitlines():
            item = json.loads(line)
            if end is not None or not isinstance(item, list) or not all(isinstance(value, str) for value in item[:-1]):
                raise ValueError
            if process is None:
                if len(item) != 3 or item[0] != "process" or not isinstance(item[2], str):
                    raise ValueError
                process = (item[1], item[2])
                continue
            if len(item) == 2 and item[0] == "end" and type(item[1]) is int:
                end = item[1]
                continue
            if len(item) != 4 or not isinstance(item[3], str):
                raise ValueError
            path, kind, executable, digest = item
            if kind == "file":
                shape_ok = executable in ("x", "-") and SHA256.fullmatch(digest) is not None
            else:
                shape_ok = kind in ("dir", "link", "other") and (executable, digest) == ("-", "-")
            if not shape_ok or path in tree:
                raise ValueError
            tree[path] = (kind, executable, digest)
        if process is None or end is None or end != len(tree) or not tree:
            raise ValueError
    except (ValueError, RecursionError):
        raise Unreadable(BAD_LISTING) from None
    return process, tree


def reference_tree(repo: str, commit: str) -> Tree:
    """ROOT holding what the code layers hold for commit, read from git objects (replace refs
    ignored). Importing the layer tool leaves no bytecode in the checkout."""
    here = os.path.dirname(os.path.abspath(__file__))
    sys.path.append(os.path.join(os.path.dirname(here), "gap"))
    sys.dont_write_bytecode = True
    import image_layers

    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    env["GIT_NO_REPLACE_OBJECTS"] = "1"
    try:
        entries = image_layers.code_tree_entries(image_layers.Path(repo), commit, env)
    except (image_layers.LayerStop, OSError):
        raise Unreadable(BAD_REFERENCE) from None
    if not entries:
        raise Unreadable(BAD_REFERENCE)
    tree: Tree = {ROOT: ("dir", "-", "-")}
    for entry in entries:
        if entry.kind == "dir":
            tree[entry.name] = ("dir", "-", "-")
        else:
            tree[entry.name] = ("file", "x" if entry.mode & 0o100 else "-", hashlib.sha256(entry.data).hexdigest())
    return tree


def tree_hash(tree: Tree) -> str:
    lines = "".join(f"{path}\t{kind}\t{executable}\t{digest}\n" for path, (kind, executable, digest) in sorted(tree.items()))
    return hashlib.sha256(lines.encode("utf-8")).hexdigest()


def shown(path: str) -> str:
    """A path from the pod as one printable token: escaped (no line break survives) and cut."""
    text = json.dumps(path)
    return text if len(text) <= NAME_LIMIT else text[:NAME_LIMIT] + "..."


def compare(repo: str, commit: str) -> int:
    try:
        process, served = parse_listing(sys.stdin.buffer.read(LISTING_LIMIT + 1))
        signed = reference_tree(repo, commit)
    except Unreadable as exc:
        print(exc, file=sys.stderr)
        return 2
    kinds = {
        "changed": sorted(path for path in signed.keys() & served.keys() if signed[path] != served[path]),
        "extra": sorted(served.keys() - signed.keys()),
        "missing": sorted(signed.keys() - served.keys()),
    }
    if any(kinds.values()):
        counts = {kind: len(paths) for kind, paths in kinds.items()}
        print(DIFFERS.format(total=len(signed), **counts), file=sys.stderr)
        names = "; ".join(f"{kind} " + ", ".join(shown(path) for path in paths[:NAMED]) for kind, paths in kinds.items() if paths)
        print(ENTRIES.format(named=NAMED, names=names), file=sys.stderr)
        return 1
    if process != PROCESS:
        print(OTHER_PROCESS, file=sys.stderr)
        return 1
    print(tree_hash(signed), sum(1 for kind, _, _ in signed.values() if kind == "file"))
    return 0


def main(argv: list[str]) -> int:
    if argv[:1] == ["list"] and len(argv) <= 2:
        return list_tree(argv[1] if len(argv) == 2 else "/")
    if argv[:1] == ["compare"] and len(argv) == 3:
        return compare(argv[1], argv[2])
    print("usage: code_tree.py list [ROOT] | compare REPO COMMIT", file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
