#!/usr/bin/env python3
"""The code tree a release serves, as a listing, and its comparison with a commit (prove.sh, check c).

  python3 -I - list < code_tree.py           in the agent pod: one JSON line [path, kind, exec, sha256]
                                             for each entry at and under /app/src and /app/scripts,
                                             then ["end", <entries>]
  python3 -I code_tree.py compare REPO COMMIT
                                             on the bastion: stdin is that listing. The reference is
                                             COMMIT's git objects after the code layers' own file
                                             selection (scripts/gap/image_layers.py). Prints
                                             "<tree hash> <files>" when the two are equal.

kind is dir, file, link or other; exec is "x" for a file whose owner-execute bit is set. No times,
no owners, no directory modes. The tree hash is the sha256 of the lines "path<TAB>kind<TAB>exec
<TAB>sha256<LF>" sorted by path. Exit 1: the trees differ. Exit 2: the listing or the reference
could not be read, so nothing was compared. The messages are fixed: counts only, never a path.
Standard library only, and list mode never reads its own file (it arrives on stdin)."""
from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import sys

ROOTS = ("app/src", "app/scripts")  # the image directories of image_layers.LAYER_SPECS
LISTING_LIMIT = 16 * 1024 * 1024
SHA256 = re.compile(r"[0-9a-f]{64}")
DIFFERS = "FAIL: served code differs from the signed commit (changed {changed}, extra {extra}, missing {missing} of {total} entries)"
BAD_LISTING = "FAIL: the agent pod's code listing is incomplete or malformed; the served code was not compared"
BAD_REFERENCE = "FAIL: the signed commit's code tree cannot be read from this checkout's git objects; the served code was not compared"

Tree = dict[str, tuple[str, str, str]]


class Unreadable(ValueError):
    """An input could not be read; the caller prints the fixed message it carries."""


def list_tree(root: str) -> int:
    """Print the listing of ROOTS below root. Nothing is followed: a link is an entry of its own."""
    count = 0
    pending = list(reversed(ROOTS))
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


def parse_listing(raw: bytes) -> Tree:
    """The pod's listing, accepted only whole: every line of the one form, no path twice, and the
    closing count equal to the entries before it."""
    tree: Tree = {}
    end = None
    try:
        if len(raw) > LISTING_LIMIT:
            raise ValueError
        for line in raw.decode("ascii").splitlines():
            item = json.loads(line)
            if end is not None or not isinstance(item, list):
                raise ValueError
            if len(item) == 2 and item[0] == "end" and type(item[1]) is int:
                end = item[1]
                continue
            if len(item) != 4 or not all(isinstance(value, str) for value in item):
                raise ValueError
            path, kind, executable, digest = item
            if kind == "file":
                shape_ok = executable in ("x", "-") and SHA256.fullmatch(digest) is not None
            else:
                shape_ok = kind in ("dir", "link", "other") and (executable, digest) == ("-", "-")
            if not shape_ok or path in tree:
                raise ValueError
            tree[path] = (kind, executable, digest)
        if end is None or end != len(tree) or not tree:
            raise ValueError
    except (ValueError, RecursionError):
        raise Unreadable(BAD_LISTING) from None
    return tree


def reference_tree(repo: str, commit: str) -> Tree:
    """What the code layers hold for commit, read from git objects (replace refs ignored)."""
    here = os.path.dirname(os.path.abspath(__file__))
    sys.path.append(os.path.join(os.path.dirname(here), "gap"))
    import image_layers

    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    env["GIT_NO_REPLACE_OBJECTS"] = "1"
    try:
        entries = image_layers.code_tree_entries(image_layers.Path(repo), commit, env)
    except (image_layers.LayerStop, OSError):
        raise Unreadable(BAD_REFERENCE) from None
    tree: Tree = {}
    for entry in entries:
        if entry.kind == "dir":
            tree[entry.name] = ("dir", "-", "-")
        else:
            tree[entry.name] = ("file", "x" if entry.mode & 0o100 else "-", hashlib.sha256(entry.data).hexdigest())
    if not tree:
        raise Unreadable(BAD_REFERENCE)
    return tree


def tree_hash(tree: Tree) -> str:
    lines = "".join(f"{path}\t{kind}\t{executable}\t{digest}\n" for path, (kind, executable, digest) in sorted(tree.items()))
    return hashlib.sha256(lines.encode("utf-8")).hexdigest()


def compare(repo: str, commit: str) -> int:
    try:
        served = parse_listing(sys.stdin.buffer.read(LISTING_LIMIT + 1))
        signed = reference_tree(repo, commit)
    except Unreadable as exc:
        print(exc, file=sys.stderr)
        return 2
    changed = sum(1 for path in signed.keys() & served.keys() if signed[path] != served[path])
    extra, missing = len(served.keys() - signed.keys()), len(signed.keys() - served.keys())
    if changed or extra or missing:
        print(DIFFERS.format(changed=changed, extra=extra, missing=missing, total=len(signed)), file=sys.stderr)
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
