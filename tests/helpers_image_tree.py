"""Compare the installed file trees of two image archives without running either.

Each archive is one OCI image (the form scripts/airgap/pack.sh writes). Its layers are applied
in order, whiteouts and opaque directories included, so the result is the tree a container sees
whatever the number of layers. Every entry is compared by name, type, mode, owner, link target,
extended attributes and content; times are not compared. Two differences are accepted, because
two builds of unchanged inputs show them, and only in this exact form:

- a ".pyc" file whose only differing bytes are 8 to 12, the recorded source time of a
  time-checked bytecode file (the flag word is zero);
- "etc/shadow" lines whose only differing field is the third, the day of the last change
  (an image built before the user step wrote a fixed day there holds its build day).

Usage: python3 -I tests/helpers_image_tree.py BASELINE CANDIDATE [--removed PATH]... [--skip PATH]...

--removed names a tree the baseline holds and the candidate must not: it is left out of the
baseline, so any entry the candidate still has there is reported. --skip leaves a tree out of
both sides. Prints one JSON object; exit 0 when no other difference exists, 1 when one does,
2 when an archive cannot be read. Standard library only.
"""
from __future__ import annotations

import argparse
import gzip
import hashlib
import json
import sys
import tarfile
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import IO

try:
    from scripts.airgap import image_manifest as oci
except ModuleNotFoundError:
    # Appended, so no file beside the reader can shadow a standard library module.
    sys.path.append(str(Path(__file__).resolve().parent.parent / "scripts" / "airgap"))
    import image_manifest as _local_oci

    oci = _local_oci

SHADOW = "etc/shadow"
BYTECODE_TIME = "bytecode source time"
SHADOW_DAY = "shadow day of last change"
_SMALL = 1024 * 1024
_KINDS = {
    tarfile.REGTYPE: "file", tarfile.AREGTYPE: "file", tarfile.DIRTYPE: "directory",
    tarfile.SYMTYPE: "symlink", tarfile.CHRTYPE: "character device",
    tarfile.BLKTYPE: "block device", tarfile.FIFOTYPE: "fifo",
}


class TreeError(ValueError):
    """An archive this reader cannot turn into one file tree."""


@dataclass(frozen=True)
class Entry:
    kind: str
    mode: int
    uid: int
    gid: int
    size: int = 0
    sha256: str = ""
    target: str = ""  # symlink target, or "major,minor" of a device
    xattrs: tuple[tuple[str, str], ...] = ()
    # Not part of equality: what the two accepted differences are judged on.
    head: bytes = field(default=b"", compare=False)  # first 16 bytes of a .pyc
    rest_sha256: str = field(default="", compare=False)  # sha256 of a .pyc after its header
    text: bytes | None = field(default=None, compare=False)  # etc/shadow


@dataclass(frozen=True)
class Image:
    config_digest: str
    layers: tuple[dict[str, object], ...]  # per layer: its size in the archive and its build step
    tree: dict[str, Entry]


class _Hashing:
    """A read-only stream that hashes what passes through it (the layer's diff_id)."""

    def __init__(self, inner: IO[bytes] | gzip.GzipFile) -> None:
        self.inner = inner
        self.sha = hashlib.sha256()

    def read(self, size: int = -1) -> bytes:
        data = self.inner.read(size)
        self.sha.update(data)
        return data


def _path(raw: str) -> str:
    parts = [part for part in raw.split("/") if part not in ("", ".")]
    if ".." in parts:
        raise TreeError("a layer entry leaves the image root")
    return "/".join(parts)


def _under(path: str, tree: str) -> bool:
    return path == tree or path.startswith(tree + "/")


def _file_entry(name: str, member: tarfile.TarInfo, stream: IO[bytes],
                xattrs: tuple[tuple[str, str], ...]) -> Entry:
    whole = hashlib.sha256()
    rest = hashlib.sha256()
    head = stream.read(16) if name.endswith(".pyc") else b""
    whole.update(head)
    kept = bytearray() if name == SHADOW and member.size <= _SMALL else None
    while block := stream.read(_SMALL):
        whole.update(block)
        rest.update(block)
        if kept is not None:
            kept += block
    return Entry("file", member.mode, member.uid, member.gid, member.size, whole.hexdigest(),
                 xattrs=xattrs, head=head, rest_sha256=rest.hexdigest(),
                 text=None if kept is None else bytes(kept))


def _apply_layer(tree: dict[str, Entry], stream: _Hashing) -> None:
    """Apply one layer: its whiteouts hide what lower layers hold, then its entries are added."""
    hidden: list[str] = []
    emptied: list[str] = []
    added: dict[str, Entry] = {}
    links: dict[str, str] = {}
    with tarfile.open(fileobj=stream, mode="r|") as layer:  # type: ignore[call-overload]
        for member in layer:
            name = _path(member.name)
            parent, _, leaf = name.rpartition("/")
            if leaf == ".wh..wh..opq":
                emptied.append(parent)
                continue
            if leaf.startswith(".wh."):
                hidden.append(f"{parent}/{leaf[4:]}" if parent else leaf[4:])
                continue
            if not name:
                continue
            xattrs = tuple(sorted((key, value) for key, value in member.pax_headers.items()
                                  if key.startswith(("SCHILY.xattr.", "LIBARCHIVE.xattr."))))
            links.pop(name, None)
            if member.islnk():
                added.pop(name, None)
                links[name] = _path(member.linkname)
            elif member.isfile():
                content = layer.extractfile(member)
                if content is None:
                    raise TreeError("a layer file has no content")
                added[name] = _file_entry(name, member, content, xattrs)
            elif member.type in _KINDS:
                target = (member.linkname if member.issym()
                          else f"{member.devmajor},{member.devminor}" if member.isdev() and not member.isfifo()
                          else "")
                added[name] = Entry(_KINDS[member.type], member.mode, member.uid, member.gid,
                                    target=target, xattrs=xattrs)
            else:
                raise TreeError("a layer entry has a type this reader does not know")
    while stream.read(_SMALL):
        pass
    for path in list(tree):
        if any(_under(path, gone) for gone in hidden) or any(
                path != root and _under(path, root) for root in emptied):
            del tree[path]
    for name, entry in added.items():
        old = tree.get(name)
        if old is not None and old.kind == "directory" and entry.kind != "directory":
            for path in [p for p in tree if p.startswith(name + "/")]:
                del tree[path]
        tree[name] = entry
    for name, target in links.items():
        # A hard link is the same file under a second name: the target's entry as a whole.
        source = tree.get(target)
        if source is None or source.kind != "file":
            raise TreeError("a hard link names no file in the image")
        if (old := tree.get(name)) is not None and old.kind == "directory":
            for path in [p for p in tree if p.startswith(name + "/")]:
                del tree[path]
        tree[name] = source


def read_image(archive: Path) -> Image:
    """The image's layer list and the file tree its layers add up to; every layer is checked
    against the diff_id the image configuration names."""
    try:
        with tarfile.open(archive, "r:") as outer:
            image = oci.read_archive(outer)
            config = json.loads(image.config_raw)
            manifest = json.loads(image.manifest_raw)
            diff_ids = config["rootfs"]["diff_ids"]
            steps = [str(item.get("created_by", "")) for item in config.get("history", [])
                     if not item.get("empty_layer", False)]
            if len(diff_ids) != len(image.layers) or len(steps) not in (0, len(diff_ids)):
                raise TreeError("the image configuration and its layers disagree")
            tree: dict[str, Entry] = {}
            for digest, diff_id in zip(image.layers, diff_ids, strict=True):
                blob = oci.open_blob(outer, image, digest)
                magic = blob.read(2)
                blob.seek(0)
                stream = _Hashing(gzip.GzipFile(fileobj=blob) if magic == b"\x1f\x8b" else blob)
                _apply_layer(tree, stream)
                if "sha256:" + stream.sha.hexdigest() != diff_id:
                    raise TreeError("a layer differs from the diff_id of the image configuration")
            layers = tuple({"bytes": int(item["size"]), "step": steps[k] if steps else ""}
                           for k, item in enumerate(manifest["layers"]))
            return Image("sha256:" + hashlib.sha256(image.config_raw).hexdigest(), layers, tree)
    except TreeError:
        raise
    except (oci.ArchiveError, tarfile.TarError, OSError, EOFError, ValueError, KeyError, TypeError,
            AttributeError):
        raise TreeError("not a readable single-image OCI archive") from None


def _only_source_time(a: Entry, b: Entry) -> bool:
    return (len(a.head) == 16 and len(b.head) == 16 and a.head[:8] == b.head[:8]
            and a.head[4:8] == b"\0\0\0\0" and a.head[12:] == b.head[12:]
            and a.rest_sha256 == b.rest_sha256)


def _only_shadow_day(a: Entry, b: Entry) -> bool:
    if a.text is None or b.text is None:
        return False
    old, new = a.text.split(b"\n"), b.text.split(b"\n")
    if len(old) != len(new):
        return False
    for left, right in zip(old, new, strict=True):
        if left == right:
            continue
        x, y = left.split(b":"), right.split(b":")
        if not (len(x) == len(y) == 9 and x[:2] == y[:2] and x[3:] == y[3:]
                and x[2].isdigit() and y[2].isdigit()):
            return False
    return True


def _difference(name: str, a: Entry, b: Entry) -> str:
    """Why two entries of one name differ; an accepted difference is named by its constant."""
    if a.kind != b.kind:
        return "type"
    fields = [label for label, same in (
        ("mode", a.mode == b.mode), ("owner", (a.uid, a.gid) == (b.uid, b.gid)),
        ("link target" if a.kind == "symlink" else "device", a.target == b.target),
        ("extended attributes", a.xattrs == b.xattrs)) if not same]
    if not fields and a.size == b.size:
        if name.endswith(".pyc") and _only_source_time(a, b):
            return BYTECODE_TIME
        if name == SHADOW and _only_shadow_day(a, b):
            return SHADOW_DAY
    if (a.size, a.sha256) != (b.size, b.sha256):
        fields.append("content")
    return ", ".join(fields)


def compare(baseline: dict[str, Entry], candidate: dict[str, Entry], *,
            removed: Iterable[str] = (), skip: Iterable[str] = ()) -> dict[str, object]:
    removed_trees = [_path(tree) for tree in removed]
    skipped_trees = [_path(tree) for tree in skip]
    if not all(removed_trees + skipped_trees):
        raise TreeError("an empty path would leave out the whole image")
    counts = {tree: sum(_under(p, tree) for p in baseline) for tree in removed_trees}
    skipped = {tree: [sum(_under(p, tree) for p in side) for side in (baseline, candidate)]
               for tree in skipped_trees}
    old = {p: e for p, e in baseline.items()
           if not any(_under(p, tree) for tree in removed_trees + skipped_trees)}
    new = {p: e for p, e in candidate.items() if not any(_under(p, tree) for tree in skipped_trees)}
    accepted = {BYTECODE_TIME: 0, SHADOW_DAY: 0}
    differences: list[tuple[str, str]] = []
    equal = 0
    for name in sorted(old.keys() | new.keys()):
        if name not in new:
            differences.append((name, "only in the baseline"))
        elif name not in old:
            differences.append((name, "only in the candidate"))
        elif old[name] == new[name]:
            equal += 1
        else:
            reason = _difference(name, old[name], new[name])
            if reason in accepted:
                accepted[reason] += 1
            else:
                differences.append((name, reason))
    return {"compared": len(old.keys() | new.keys()), "equal": equal, "accepted": accepted,
            "removed": counts, "skipped": skipped, "differing": len(differences),
            "differences": differences}


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("baseline", type=Path)
    parser.add_argument("candidate", type=Path)
    parser.add_argument("--removed", action="append", default=[], metavar="PATH")
    parser.add_argument("--skip", action="append", default=[], metavar="PATH")
    parser.add_argument("--show", type=int, default=50, help="differences to print (default 50)")
    args = parser.parse_args(argv)
    try:
        images = [read_image(args.baseline), read_image(args.candidate)]
        result = compare(images[0].tree, images[1].tree, removed=args.removed, skip=args.skip)
    except TreeError as exc:
        print(f"image-tree: {exc}", file=sys.stderr)
        return 2
    differences = result.pop("differences")
    assert isinstance(differences, list)
    for side, image in zip(("baseline", "candidate"), images, strict=True):
        result[side] = {"config_digest": image.config_digest, "entries": len(image.tree),
                        "layer_bytes": sum(int(str(layer["bytes"])) for layer in image.layers),
                        "layers": [{**layer, "step": str(layer["step"])[:120]} for layer in image.layers]}
    result["differences"] = differences[:max(args.show, 0)]
    print(json.dumps(result, indent=1))
    return 1 if result["differing"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
