#!/usr/bin/env python3
"""Gap release image layer replacement (GH#1207 Rev 2 §3a, D1; increment 2).

Both product images end with ``COPY src/ /app/src/`` and ``COPY scripts/ /app/scripts/``
[images/Containerfile.agent, images/Containerfile.ingest]. A gap release whose
tagged tree changes what those two steps copy gets new app images that differ
from the signed base release's in exactly those layers, rebuilt here from the
tagged commit's git objects. Nothing is built or run in the gap.

- **Unchanged trees.** When the tagged commit's ``src`` and ``scripts`` trees
  and ``.dockerignore`` equal the base commit's, the base archive is reused
  byte for byte (class A) and no layer is read.
- **Self-check.** Otherwise, both tree layers of the base archive are rebuilt
  from the *base* commit, with each entry's mtime read from the base layer, and
  every rebuilt layer must equal the base layer byte for byte (its ``diff_id``).
  If one does not, the tool no longer models the factory build and nothing is
  written.
- **Replacement.** A layer whose rebuilt content (names, types, modes, bytes)
  equals the base's keeps the base blob. A changed layer is written
  **uncompressed**, with every entry's mtime set to the tagged commit's committer
  time, so its blob digest equals its ``diff_id`` and depends on no compression
  library. Only that layer's descriptor, its ``rootfs.diff_ids`` entry, the config
  descriptor and the index entry change; every other config byte is kept. The
  config's ``created`` and history timestamps stay the base build's and are
  reported as stale.
- **Refused** (fixed messages): an archive whose config and layers disagree; a
  base image without exactly one layer per COPY step; any other layer that
  touches ``/app/src`` or ``/app/scripts`` (it would shadow or survive a
  replaced layer); a ``.dockerignore`` form the tool does not model (``!``
  exceptions, unusual characters); a symbolic link, submodule or other non-regular
  tree entry the build would copy; a non-ASCII name or one over 100 bytes (the
  factory then writes PAX headers, which this writer does not).

The tar form is the one the factory's builder writes (Go ``archive/tar`` USTAR):
directories with a trailing ``/``, uid/gid 0, empty user and group names,
zero device fields, entries in per-directory lexical order, and two zero blocks
at the end with no record padding. Python's stock ``tarfile`` writer differs.

Standard library only (runs under ``python3 -I``).
"""
from __future__ import annotations

import gzip
import hashlib
import io
import json
import os
import re
import subprocess
import sys
import tarfile
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import IO, cast

try:
    from scripts.airgap import image_manifest as oci
except ModuleNotFoundError:
    sys.path.append(str(Path(__file__).resolve().parent.parent / "airgap"))
    import image_manifest as _local_oci

    oci = _local_oci


@dataclass(frozen=True)
class LayerSpec:
    """One Containerfile COPY step whose layer the tool rebuilds from the tree."""

    created_by: str
    source: str  # tree directory, relative to the build context
    dest: str  # image path without the leading "/"


LAYER_SPECS: tuple[LayerSpec, ...] = (
    LayerSpec("COPY src/ /app/src/", "src", "app/src"),
    LayerSpec("COPY scripts/ /app/scripts/", "scripts", "app/scripts"),
)
DOCKERIGNORE = ".dockerignore"

# Uncompressed layer media type for each manifest family image_manifest.py accepts.
UNCOMPRESSED_LAYER_TYPES: dict[str, str] = {
    "application/vnd.oci.image.manifest.v1+json": "application/vnd.oci.image.layer.v1.tar",
    "application/vnd.docker.distribution.manifest.v2+json": "application/vnd.docker.image.rootfs.diff.tar",
}

USTAR_NAME_LIMIT = 100
_OCTAL11_LIMIT = 8**11
_BLOCK = 512

SELF_CHECK_FAILED = (
    "STOP: gap release refused: the base release's src/ and scripts/ image layers do not "
    "reproduce from the base commit (the Containerfile, .dockerignore or the factory's "
    "builder changed), so the layer tool no longer models the factory build. Nothing was "
    "packed. Release the change upstream."
)


class LayerStop(ValueError):
    """Fixed ``STOP: ...`` refusal; never carries paths, file content or tool output."""

    def __init__(self, message: str) -> None:
        super().__init__(message if message.startswith("STOP:") else f"STOP: {message}")


@dataclass(frozen=True)
class TreeEntry:
    name: str  # tar name without the trailing "/" of a directory
    kind: str  # "dir" or "file"
    mode: int
    data: bytes


@dataclass(frozen=True)
class ReplacedLayer:
    index: int
    source: str
    created_by: str
    base_diff_id: str
    diff_id: str
    blob: bytes

    @property
    def digest(self) -> str:
        return self.diff_id  # uncompressed: the blob digest is the diff_id


@dataclass(frozen=True)
class ImagePlan:
    """The replaced image: its new manifest, config and index, and the replaced layers.
    base_archive is the signed base archive the plan was made from; the packed archive is
    a deterministic function of it and the plan (write_archive, archive_sha256)."""

    base_archive: Path
    base_manifest_digest: str
    base_config_digest: str
    manifest_raw: bytes
    config_raw: bytes
    index_raw: bytes
    oci_layout_raw: bytes
    layers: tuple[str, ...]  # every layer blob digest, in manifest order
    replaced: tuple[ReplacedLayer, ...]
    stale_timestamps: tuple[str, ...]

    @property
    def manifest_digest(self) -> str:
        return _sha256(self.manifest_raw)

    @property
    def config_digest(self) -> str:
        return _sha256(self.config_raw)

    def member_names(self) -> frozenset[str]:
        digests = {self.manifest_digest, self.config_digest, *self.layers}
        return frozenset({"oci-layout", "index.json", *("blobs/sha256/" + d[7:] for d in digests)})


def _sha256(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()


# --- git objects -----------------------------------------------------------------------------


def _git_env(env: Mapping[str, str] | None) -> dict[str, str]:
    if env is not None:
        return dict(env)
    return {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}


def _git(repo: Path, args: Sequence[str], env: Mapping[str, str] | None, stdin: bytes | None = None) -> bytes:
    proc = subprocess.run(
        ["git", "--literal-pathspecs", "-C", str(repo), *args],
        input=stdin,
        env=_git_env(env),
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        check=False,
    )
    if proc.returncode != 0:
        raise LayerStop("gap release refused: the image layer tool could not read the release commit's git objects")
    return proc.stdout


def _tree_records(repo: Path, commit: str, path: str, env: Mapping[str, str] | None) -> list[tuple[str, str, str]]:
    """(mode, oid, path) for every non-tree entry under path at commit (recursive)."""
    out = _git(repo, ("ls-tree", "-r", "-z", "--full-tree", commit, "--", path), env)
    records = []
    for rec in out.split(b"\0"):
        if not rec:
            continue
        meta, _, raw_path = rec.partition(b"\t")
        mode, _typ, oid = meta.decode("ascii").split(" ")
        # Not ASCII: kept as is and refused by name validation when the path is copied.
        records.append((mode, oid, raw_path.decode("utf-8", "surrogateescape")))
    return records


def _cat_blobs(repo: Path, oids: Sequence[str], env: Mapping[str, str] | None) -> dict[str, bytes]:
    if not oids:
        return {}
    wanted = list(dict.fromkeys(oids))
    out = _git(repo, ("cat-file", "--batch"), env, stdin=("\n".join(wanted) + "\n").encode("ascii"))
    blobs: dict[str, bytes] = {}
    pos = 0
    for oid in wanted:
        end = out.index(b"\n", pos)
        header = out[pos:end].decode("ascii").split(" ")
        if len(header) != 3 or header[0] != oid or header[1] != "blob":
            raise LayerStop("gap release refused: the image layer tool could not read the release commit's git objects")
        size = int(header[2])
        blobs[oid] = out[end + 1:end + 1 + size]
        pos = end + 1 + size + 1
    return blobs


def _tree_id(repo: Path, commit: str, path: str, env: Mapping[str, str] | None) -> str:
    out = _git(repo, ("ls-tree", "-z", "--full-tree", commit, "--", path), env)
    return out.decode("ascii", "replace")


# --- .dockerignore (the exclusion subset of moby/patternmatcher) -------------------------------

_PATTERN_CHARS = re.compile(r"^[A-Za-z0-9._@+~,/*?\[\]-]+$")


def _pattern_regex(pattern: str) -> re.Pattern[str]:
    """Translate one cleaned exclusion pattern the way moby's patternmatcher does."""
    if not _PATTERN_CHARS.fullmatch(pattern) or "[!" in pattern or "[^" in pattern:
        raise LayerStop("gap release refused: .dockerignore uses a pattern form the image layer tool does not model")
    out = "^"
    i = 0
    while i < len(pattern):
        ch = pattern[i]
        if ch == "*":
            if pattern[i + 1:i + 2] == "*":
                i += 2
                if pattern[i:i + 1] == "/":
                    i += 1
                out += ".*" if i >= len(pattern) else "(.*/)?"
                continue
            out += "[^/]*"
        elif ch == "?":
            out += "[^/]"
        elif ch == "[":
            close = pattern.find("]", i + 1)
            if close <= i + 1:
                raise LayerStop("gap release refused: .dockerignore uses a pattern form the image layer tool does not model")
            out += "[" + pattern[i + 1:close].replace("\\", "\\\\") + "]"
            i = close
        else:
            out += re.escape(ch)
        i += 1
    return re.compile(out + "$")


def parse_dockerignore(text: str) -> tuple[re.Pattern[str], ...]:
    """Exclusion patterns of a .dockerignore, cleaned as Docker cleans them; "!" is refused."""
    patterns = []
    for lineno, raw in enumerate(text.splitlines()):
        line = raw.removeprefix("\N{ZERO WIDTH NO-BREAK SPACE}") if lineno == 0 else raw
        if line.startswith("#"):
            continue
        line = line.strip()
        if not line:
            continue
        if line.startswith("!"):
            raise LayerStop("gap release refused: .dockerignore uses a pattern form the image layer tool does not model")
        cleaned = str(PurePosixPath(line)) if line not in (".", "/") else line
        while cleaned.startswith("./"):
            cleaned = cleaned[2:]
        if len(cleaned) > 1 and cleaned.startswith("/"):
            cleaned = cleaned[1:]
        if cleaned in (".", "/") or ".." in cleaned.split("/"):
            raise LayerStop("gap release refused: .dockerignore uses a pattern form the image layer tool does not model")
        patterns.append(_pattern_regex(cleaned))
    return tuple(patterns)


def is_ignored(path: str, patterns: Sequence[re.Pattern[str]]) -> bool:
    """True when the context path or one of its parent directories matches a pattern."""
    parts = path.split("/")
    candidates = ["/".join(parts[:n]) for n in range(1, len(parts) + 1)]
    return any(p.match(c) for p in patterns for c in candidates)


def _read_dockerignore(repo: Path, commit: str, env: Mapping[str, str] | None) -> bytes:
    records = _tree_records(repo, commit, DOCKERIGNORE, env)
    files = [r for r in records if r[2] == DOCKERIGNORE]
    if not files:
        return b""
    mode, oid, _ = files[0]
    if mode not in ("100644", "100755"):
        raise LayerStop("gap release refused: .dockerignore uses a pattern form the image layer tool does not model")
    return _cat_blobs(repo, [oid], env)[oid]


# --- tree -> layer entries -------------------------------------------------------------------


def _check_name(name: str) -> None:
    if (not name or len(name.encode("ascii", "replace")) > USTAR_NAME_LIMIT
            or any(not (0x20 <= ord(c) <= 0x7E) for c in name)):
        raise LayerStop(
            "gap release refused: a tree path the image copies is not plain ASCII or is over 100 bytes "
            "in the image; the factory writes it with a PAX header, which the layer tool does not model"
        )


def tree_layer_entries(
    repo: Path, commit: str, spec: LayerSpec, patterns: Sequence[re.Pattern[str]],
    env: Mapping[str, str] | None = None,
) -> tuple[TreeEntry, ...]:
    """The entries ``COPY <source>/ /<dest>/`` puts in its layer, from commit's git objects."""
    if is_ignored(spec.source, patterns):
        raise LayerStop("gap release refused: .dockerignore excludes a directory an image COPY step copies")
    dirs: set[str] = set()
    files: dict[str, tuple[int, str]] = {}
    for mode, oid, path in _tree_records(repo, commit, spec.source, env):
        if not path.startswith(spec.source + "/"):
            raise LayerStop("gap release refused: a tree directory an image COPY step copies is not a directory")
        parts = path.split("/")
        for n in range(1, len(parts)):
            ancestor = "/".join(parts[:n])
            if is_ignored(ancestor, patterns):
                break
            dirs.add(ancestor)
        if is_ignored(path, patterns):
            continue
        if mode == "100644":
            files[path] = (0o644, oid)
        elif mode == "100755":
            files[path] = (0o755, oid)
        else:
            raise LayerStop(
                "gap release refused: an image COPY step would copy a symbolic link, submodule or other "
                "non-regular tree entry, which the layer tool does not model"
            )
    if not files:
        raise LayerStop("gap release refused: a tree directory an image COPY step copies is empty or missing")
    blobs = _cat_blobs(repo, [oid for _, oid in files.values()], env)
    prefix = spec.dest.rsplit("/", 1)[0] if "/" in spec.dest else ""
    entries: list[TreeEntry] = []
    if prefix:
        top = prefix.split("/")
        for n in range(1, len(top) + 1):
            entries.append(TreeEntry("/".join(top[:n]), "dir", 0o755, b""))

    def image_name(path: str) -> str:
        return spec.dest + path[len(spec.source):]

    for d in dirs:
        entries.append(TreeEntry(image_name(d), "dir", 0o755, b""))
    for path, (perm, oid) in files.items():
        entries.append(TreeEntry(image_name(path), "file", perm, blobs[oid]))
    for e in entries:
        _check_name(e.name + ("/" if e.kind == "dir" else ""))
    # Per-directory lexical order, as a directory walk emits it.
    return tuple(sorted(entries, key=lambda e: e.name.split("/")))


# --- tar writer (Go archive/tar USTAR, as the factory's builder writes it) --------------------


def ustar_header(name: str, kind: str, mode: int, size: int, mtime: int) -> bytes:
    """One 512-byte USTAR header in the factory builder's form."""
    if kind == "dir":
        name += "/"
    raw = name.encode("ascii")
    if len(raw) > USTAR_NAME_LIMIT:
        raise LayerStop(
            "gap release refused: a tree path the image copies is not plain ASCII or is over 100 bytes "
            "in the image; the factory writes it with a PAX header, which the layer tool does not model"
        )
    if not (0 <= size < _OCTAL11_LIMIT and 0 <= mtime < _OCTAL11_LIMIT and 0 <= mode <= 0o7777):
        raise LayerStop("gap release refused: a tree entry's size or time does not fit the image layer format")
    h = bytearray(_BLOCK)
    h[0:len(raw)] = raw
    h[100:108] = b"%07o\0" % mode
    h[108:116] = b"0000000\0"
    h[116:124] = b"0000000\0"
    h[124:136] = b"%011o\0" % size
    h[136:148] = b"%011o\0" % mtime
    h[148:156] = b" " * 8
    h[156:157] = b"5" if kind == "dir" else b"0"
    h[257:265] = b"ustar\x0000"
    h[329:337] = b"0000000\0"
    h[337:345] = b"0000000\0"
    h[148:156] = b"%06o\0 " % sum(h)
    return bytes(h)


def write_layer(entries: Sequence[TreeEntry], mtime_of: Callable[[str], int]) -> bytes:
    out = io.BytesIO()
    for e in entries:
        out.write(ustar_header(e.name, e.kind, e.mode, len(e.data), mtime_of(e.name)))
        out.write(e.data)
        out.write(b"\0" * (-len(e.data) % _BLOCK))
    out.write(b"\0" * (2 * _BLOCK))
    return out.getvalue()


def _content(entries: Sequence[TreeEntry]) -> tuple[tuple[str, str, int, bytes], ...]:
    return tuple((e.name, e.kind, e.mode, e.data) for e in entries)


# --- the base image --------------------------------------------------------------------------


@dataclass(frozen=True)
class _BaseImage:
    manifest_raw: bytes
    config_raw: bytes
    index_raw: bytes
    oci_layout_raw: bytes
    manifest: dict
    config: dict
    layers: tuple[str, ...]
    diff_ids: tuple[str, ...]
    created_by: tuple[str, ...]  # per layer, from the non-empty history entries
    history_index: tuple[int, ...]  # per layer, its index in config history
    tree_layers: dict[str, tuple[int, bytes]]  # spec.source -> (layer index, uncompressed bytes)


class _HashingReader(io.RawIOBase):
    def __init__(self, inner: IO[bytes] | gzip.GzipFile) -> None:
        self.inner = inner
        self.sha = hashlib.sha256()

    def readable(self) -> bool:
        return True

    def readinto(self, buffer: memoryview) -> int:  # type: ignore[override]
        data = self.inner.read(len(buffer))
        self.sha.update(data)
        buffer[:len(data)] = data
        return len(data)


def _inconsistent() -> LayerStop:
    return LayerStop("gap release refused: a base app image archive is inconsistent (its config and layers disagree)")


def _shadows(name: str) -> bool:
    """True for a layer entry that would hide, extend or delete /app/src or /app/scripts."""
    path = name
    while path.startswith(("./", "/")):
        path = path[2:] if path.startswith("./") else path[1:]
    path = path.rstrip("/")
    if path in (".wh.app", ".wh..wh..opq", "app/.wh..wh..opq"):
        return True
    for spec in LAYER_SPECS:
        leaf = spec.dest.rsplit("/", 1)[-1]
        parent = spec.dest.rsplit("/", 1)[0]
        if path == spec.dest or path.startswith(spec.dest + "/") or path == f"{parent}/.wh.{leaf}":
            return True
    return False


def _layer_index(created_by: Sequence[str], spec: LayerSpec) -> int:
    hits = [k for k, c in enumerate(created_by) if c in (spec.created_by, spec.created_by + " # buildkit")]
    if len(hits) != 1:
        raise LayerStop(
            "gap release refused: a base app image does not have exactly one layer for each COPY step the "
            "layer tool replaces (the Containerfile shape changed). Release the change upstream."
        )
    return hits[0]


def load_base_image(archive_path: Path) -> _BaseImage:
    """Read and check a base app archive: descriptors, diff_ids, history, shape and shadowing."""
    try:
        with tarfile.open(archive_path, "r:") as outer:
            image = oci.read_archive(outer)
            manifest = json.loads(image.manifest_raw)
            config = json.loads(image.config_raw)
            rootfs = config.get("rootfs") if isinstance(config, dict) else None
            diff_ids = rootfs.get("diff_ids") if isinstance(rootfs, dict) else None
            history = config.get("history") if isinstance(config, dict) else None
            if (not isinstance(diff_ids, list) or len(diff_ids) != len(image.layers) or not diff_ids
                    or not all(isinstance(d, str) and oci.DIGEST.fullmatch(d) for d in diff_ids)
                    or not isinstance(history, list)):
                raise _inconsistent()
            non_empty = [i for i, h in enumerate(history) if isinstance(h, dict) and not h.get("empty_layer", False)]
            if len(non_empty) != len(diff_ids):
                raise _inconsistent()
            created_by = tuple(str(history[i].get("created_by", "")) for i in non_empty)
            spec_index = {spec.source: _layer_index(created_by, spec) for spec in LAYER_SPECS}
            tree_layers: dict[str, tuple[int, bytes]] = {}
            for k, (digest, diff_id) in enumerate(zip(image.layers, diff_ids, strict=True)):
                with oci.open_blob(outer, image, digest) as stream:
                    magic = stream.read(2)
                    stream.seek(0)
                    plain = gzip.GzipFile(fileobj=stream) if magic == b"\x1f\x8b" else stream
                    if k in spec_index.values():
                        data = plain.read()
                        if _sha256(data) != diff_id:
                            raise _inconsistent()
                        source = next(s for s, i in spec_index.items() if i == k)
                        tree_layers[source] = (k, data)
                        continue
                    reader = _HashingReader(plain)
                    with tarfile.open(fileobj=io.BufferedReader(reader), mode="r|") as layer:
                        for member in layer:
                            if _shadows(member.name):
                                raise LayerStop(
                                    "gap release refused: a base app image layer other than the two COPY steps "
                                    "touches /app/src or /app/scripts, so a replaced layer would not decide "
                                    "their content. Release the change upstream."
                                )
                    while reader.read(1024 * 1024):
                        pass
                    if "sha256:" + reader.sha.hexdigest() != diff_id:
                        raise _inconsistent()
            index_raw = outer.extractfile(image.blobs["index.json"]).read()  # type: ignore[union-attr]
            layout_raw = outer.extractfile(image.blobs["oci-layout"]).read()  # type: ignore[union-attr]
    except LayerStop:
        raise
    except (oci.ArchiveError, tarfile.TarError, ValueError, KeyError, OSError, EOFError, AttributeError):
        raise _inconsistent() from None
    return _BaseImage(
        manifest_raw=image.manifest_raw,
        config_raw=image.config_raw,
        index_raw=index_raw,
        oci_layout_raw=layout_raw,
        manifest=manifest,
        config=config,
        layers=tuple(image.layers),
        diff_ids=tuple(diff_ids),
        created_by=created_by,
        history_index=tuple(non_empty),
        tree_layers=tree_layers,
    )


def _entry_mtimes(layer: bytes) -> dict[str, int]:
    mtimes: dict[str, int] = {}
    with tarfile.open(fileobj=io.BytesIO(layer), mode="r:") as tf:
        for member in tf:
            mtimes[member.name.rstrip("/")] = int(member.mtime)
    return mtimes


# --- plan, write, check ----------------------------------------------------------------------


def trees_unchanged(repo: Path, base_sha: str, target_sha: str, env: Mapping[str, str] | None = None) -> bool:
    """True when what the two COPY steps read (the trees and .dockerignore) is identical."""
    return all(
        _tree_id(repo, base_sha, path, env) == _tree_id(repo, target_sha, path, env)
        for path in (*(s.source for s in LAYER_SPECS), DOCKERIGNORE)
    )


def plan_image(
    base_archive: Path, *, repo: Path, base_sha: str, target_sha: str, mtime: int,
    env: Mapping[str, str] | None = None,
) -> ImagePlan | None:
    """The app image for target_sha built from base_archive, or None when it is the base unchanged."""
    if trees_unchanged(repo, base_sha, target_sha, env):
        return None
    ignore_base = _read_dockerignore(repo, base_sha, env)
    if ignore_base != _read_dockerignore(repo, target_sha, env):
        raise LayerStop("gap release refused: .dockerignore differs from the base release's")
    patterns = parse_dockerignore(ignore_base.decode("utf-8", "replace"))
    base = load_base_image(base_archive)

    # Self-check: the base commit's trees must rebuild the base layers byte for byte.
    base_entries: dict[str, tuple[TreeEntry, ...]] = {}
    for spec in LAYER_SPECS:
        index, layer = base.tree_layers[spec.source]
        entries = tree_layer_entries(repo, base_sha, spec, patterns, env)
        try:
            mtimes = _entry_mtimes(layer)
        except (tarfile.TarError, ValueError):
            raise LayerStop(SELF_CHECK_FAILED) from None
        if any(e.name not in mtimes for e in entries):
            raise LayerStop(SELF_CHECK_FAILED)
        if _sha256(write_layer(entries, mtimes.__getitem__)) != base.diff_ids[index]:
            raise LayerStop(SELF_CHECK_FAILED)
        base_entries[spec.source] = entries

    replaced: list[ReplacedLayer] = []
    for spec in LAYER_SPECS:
        index, _ = base.tree_layers[spec.source]
        entries = tree_layer_entries(repo, target_sha, spec, patterns, env)
        if _content(entries) == _content(base_entries[spec.source]):
            continue
        blob = write_layer(entries, lambda _name: mtime)
        replaced.append(ReplacedLayer(
            index=index, source=spec.source, created_by=base.created_by[index],
            base_diff_id=base.diff_ids[index], diff_id=_sha256(blob), blob=blob,
        ))
    if not replaced:
        return None
    return _assemble(base_archive, base, tuple(replaced))


def _assemble(base_archive: Path, base: _BaseImage, replaced: tuple[ReplacedLayer, ...]) -> ImagePlan:
    # Config: substitute each replaced diff_id in place, so every other byte (Go's
    # escaping, key order, timestamps) stays the base build's.
    config_raw = base.config_raw
    want_diff_ids = list(base.diff_ids)
    for layer in replaced:
        old = f'"{layer.base_diff_id}"'.encode("ascii")
        if config_raw.count(old) != 1:
            raise _inconsistent()
        config_raw = config_raw.replace(old, f'"{layer.diff_id}"'.encode("ascii"))
        want_diff_ids[layer.index] = layer.diff_id
    expected_config = json.loads(base.config_raw)
    expected_config["rootfs"]["diff_ids"] = want_diff_ids
    if json.loads(config_raw) != expected_config:
        raise _inconsistent()

    manifest = json.loads(base.manifest_raw)
    media = UNCOMPRESSED_LAYER_TYPES.get(manifest.get("mediaType", ""))
    if media is None:
        raise _inconsistent()
    layers = list(base.layers)
    for layer in replaced:
        manifest["layers"][layer.index] = {"mediaType": media, "digest": layer.digest, "size": len(layer.blob)}
        layers[layer.index] = layer.digest
    manifest["config"] = {**manifest["config"], "digest": _sha256(config_raw), "size": len(config_raw)}
    manifest_raw = json.dumps(manifest, indent=2, ensure_ascii=False).encode("utf-8")

    index = json.loads(base.index_raw)
    index["manifests"][0] = {**index["manifests"][0], "digest": _sha256(manifest_raw), "size": len(manifest_raw)}
    index_raw = json.dumps(index, ensure_ascii=False).encode("utf-8")

    stale = [f"config created {base.config.get('created', 'unset')}"]
    for layer in replaced:
        h = base.config["history"][base.history_index[layer.index]]
        stale.append(f"layer {layer.index} history created {h.get('created', 'unset')}")
    return ImagePlan(
        base_archive=base_archive,
        base_manifest_digest=_sha256(base.manifest_raw),
        base_config_digest=_sha256(base.config_raw),
        manifest_raw=manifest_raw,
        config_raw=config_raw,
        index_raw=index_raw,
        oci_layout_raw=base.oci_layout_raw,
        layers=tuple(layers),
        replaced=replaced,
        stale_timestamps=tuple(stale),
    )


class _HashSink:
    """A write-only file object that keeps only the sha256 of what is written to it."""

    def __init__(self) -> None:
        self.sha = hashlib.sha256()
        self.offset = 0

    def write(self, data: bytes) -> int:
        self.sha.update(data)
        self.offset += len(data)
        return len(data)

    def tell(self) -> int:
        return self.offset


def _sha256_path(path: Path) -> str:
    sha = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            sha.update(chunk)
    return sha.hexdigest()


def write_archive(base_archive: Path, plan: ImagePlan, out_path: Path) -> None:
    """Write the planned image as a deterministic oci-archive (sorted members, owner 0, mtime 0)."""
    try:
        with out_path.open("wb") as fh:
            _emit_archive(base_archive, plan, fh)
    except OSError:
        raise _inconsistent() from None


def archive_sha256(plan: ImagePlan) -> str:
    """The sha256 (hex) of the archive write_archive produces for this plan, computed by
    streaming the same bytes into a hash instead of a file."""
    sink = _HashSink()
    _emit_archive(plan.base_archive, plan, cast(IO[bytes], sink))
    return sink.sha.hexdigest()


def _emit_archive(base_archive: Path, plan: ImagePlan, fileobj: IO[bytes]) -> None:
    new_blobs = {plan.manifest_digest: plan.manifest_raw, plan.config_digest: plan.config_raw}
    new_blobs.update({layer.digest: layer.blob for layer in plan.replaced})
    digests = sorted({plan.manifest_digest, plan.config_digest, *plan.layers})

    def info(name: str, size: int | None) -> tarfile.TarInfo:
        ti = tarfile.TarInfo(name)
        ti.mtime = 0
        ti.uid = ti.gid = 0
        ti.uname = ti.gname = ""
        if size is None:
            ti.type = tarfile.DIRTYPE
            ti.mode = 0o755
        else:
            ti.mode = 0o644
            ti.size = size
        return ti

    try:
        with tarfile.open(base_archive, "r:") as base, \
                tarfile.open(fileobj=fileobj, mode="w", format=tarfile.USTAR_FORMAT) as out:
            image = oci.read_archive(base)
            out.addfile(info("blobs", None))
            out.addfile(info("blobs/sha256", None))
            for digest in digests:
                name = "blobs/sha256/" + digest[7:]
                if digest in new_blobs:
                    data = new_blobs[digest]
                    out.addfile(info(name, len(data)), io.BytesIO(data))
                else:
                    member = image.blobs[name]
                    with oci.open_blob(base, image, digest) as stream:
                        out.addfile(info(name, member.size), stream)
            out.addfile(info("index.json", len(plan.index_raw)), io.BytesIO(plan.index_raw))
            out.addfile(info("oci-layout", len(plan.oci_layout_raw)), io.BytesIO(plan.oci_layout_raw))
    except (oci.ArchiveError, tarfile.TarError, KeyError, OSError):
        raise _inconsistent() from None


def check_candidate(archive_path: Path, plan: ImagePlan) -> None:
    """A packed app archive is byte for byte the archive write_archive produces for the plan:
    its blobs, index.json, oci-layout, member order, tar headers and end padding, and
    nothing after it. The rebuild streams from plan.base_archive."""
    refused = LayerStop("gap release refused: an app image archive does not hold the layers rebuilt from the tagged commit")
    try:
        actual = _sha256_path(archive_path)
    except OSError:
        raise refused from None
    if actual != archive_sha256(plan):
        raise refused


def main(argv: Sequence[str] | None = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(description="Plan (and optionally write) a gap app image with replaced tree layers.")
    parser.add_argument("--base-archive", type=Path, required=True)
    parser.add_argument("--repo", type=Path, required=True)
    parser.add_argument("--base-sha", required=True)
    parser.add_argument("--target-sha", required=True)
    parser.add_argument("--mtime", type=int, required=True)
    parser.add_argument("--out", type=Path, help="write the oci-archive here (refuses an existing file)")
    args = parser.parse_args(argv)
    try:
        plan = plan_image(args.base_archive, repo=args.repo, base_sha=args.base_sha,
                          target_sha=args.target_sha, mtime=args.mtime)
        if plan is None:
            print("unchanged: reuse the base archive byte for byte")
            return 0
        for layer in plan.replaced:
            print(f"layer {layer.index} replaced {layer.diff_id} (base {layer.base_diff_id})")
        print(f"config_digest {plan.config_digest}")
        print(f"manifest_digest {plan.manifest_digest}")
        if args.out is not None:
            if args.out.exists():
                raise LayerStop("refusing to overwrite an existing --out file")
            write_archive(args.base_archive, plan, args.out)
            check_candidate(args.out, plan)
            print(f"archive_sha256 {_sha256_path(args.out)}")
    except LayerStop as exc:
        print(str(exc), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
