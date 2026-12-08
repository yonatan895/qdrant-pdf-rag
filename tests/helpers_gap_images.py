"""Factory-shaped app image archives for the gap layer tool tests.

Independent of scripts/gap/image_layers.py (callers list layer entries themselves); go_header
is pinned to factory bytes by test_gap_image_layers.py::test_header_writers_match_factory_bytes.
"""
from __future__ import annotations

import copy
import gzip
import hashlib
import importlib.util
import io
import json
import subprocess
import sys
import tarfile
from pathlib import Path

BUILD_TIME = 1795891336
CONTEXT_TIMES = (1795891301, 1795891302)
OCI_MANIFEST = "application/vnd.oci.image.manifest.v1+json"
DOCKER_MANIFEST = "application/vnd.docker.distribution.manifest.v2+json"
_FAMILY = {
    OCI_MANIFEST: ("application/vnd.oci.image.config.v1+json", "application/vnd.oci.image.layer.v1.tar+gzip"),
    DOCKER_MANIFEST: ("application/vnd.docker.container.image.v1+json",
                      "application/vnd.docker.image.rootfs.diff.tar.gzip"),
}
SRC_STEP = "COPY src/ /app/src/ # buildkit"
SCRIPTS_STEP = "COPY scripts/ /app/scripts/ # buildkit"
RUN_STEP = ("RUN /bin/sh -c useradd -u 1000 -M -s /sbin/nologin rag     && chown -R rag:0 /opt/bm25"
            "     && chmod -R g=u /opt/bm25 # buildkit")
# Go's encoding/json writes "&" as this six-character escape.
GO_AMP = "\\" + "u0026"


def rehearsal_checks():
    """scripts/ci/gap_rehearsal_checks.py as a module (scripts/ci is not a package)."""
    name = "gap_rehearsal_checks"
    if name not in sys.modules:
        path = Path(__file__).resolve().parents[1] / "scripts/ci/gap_rehearsal_checks.py"
        spec = importlib.util.spec_from_file_location(name, path)
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        sys.modules[name] = module
        spec.loader.exec_module(module)
    return sys.modules[name]


def sha(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()


def go_header(name: str, mode: int, size: int, mtime: int, *, directory: bool) -> bytes:
    """A USTAR header as Go's archive/tar writes it for a BuildKit COPY layer."""
    fields = {
        0: (name + ("/" if directory else "")).encode().ljust(100, b"\0"),
        100: f"{mode:07o}".encode() + b"\0",
        108: b"0000000\0",
        116: b"0000000\0",
        124: f"{size:011o}".encode() + b"\0",
        136: f"{mtime:011o}".encode() + b"\0",
        148: b"        ",
        156: b"5" if directory else b"0",
        257: b"ustar\x0000",
        329: b"0000000\0",
        337: b"0000000\0",
    }
    block = bytearray(512)
    for offset, value in fields.items():
        block[offset:offset + len(value)] = value
    block[148:156] = f"{sum(block):06o}".encode() + b"\0 "
    return bytes(block)


def tree_layer(entries: list[tuple[str, int, bytes | None, int]]) -> bytes:
    """entries: (name without trailing slash, mode, data or None for a directory, mtime), in order."""
    out = bytearray()
    for name, mode, data, mtime in entries:
        out += go_header(name, mode, len(data or b""), mtime, directory=data is None)
        if data:
            out += data + b"\0" * (-len(data) % 512)
    return bytes(out + b"\0" * 1024)


def layer_entries(dest: str, files: dict[str, tuple[int, bytes]], extra_dirs: tuple[str, ...] = (),
                  mtime_of=None) -> list[tuple[str, int, bytes | None, int]]:
    """Entries of COPY <src>/ /<dest>/ for the given included files (keys relative to the
    copied directory) and any directories that hold only excluded files, in walk order."""
    names: dict[str, tuple[int, bytes | None]] = {}
    top = dest.split("/")
    for n in range(1, len(top) + 1):
        names["/".join(top[:n])] = (0o755, None)
    for rel in extra_dirs:
        names[f"{dest}/{rel}"] = (0o755, None)
    for rel, (mode, data) in files.items():
        parts = rel.split("/")
        for n in range(1, len(parts)):
            names[f"{dest}/" + "/".join(parts[:n])] = (0o755, None)
        names[f"{dest}/{rel}"] = (mode, data)
    ordered = sorted(names, key=lambda n: n.split("/"))

    def default_mtime(name: str) -> int:
        if name == "app":
            return BUILD_TIME
        return CONTEXT_TIMES[len(name) % 2]

    when = mtime_of or default_mtime
    return [(n, names[n][0], names[n][1], when(n)) for n in ordered]


def tracked_files(repo: Path, commit: str, directory: str, exclude=lambda path: False) -> dict[str, tuple[int, bytes]]:
    """The regular files git tracks under directory at commit, keyed relative to it."""
    out = subprocess.run(["git", "-C", str(repo), "ls-tree", "-r", "-z", commit, "--", directory],
                         capture_output=True, check=True).stdout
    files = {}
    for rec in out.split(b"\0"):
        if not rec:
            continue
        meta, _, path = rec.partition(b"\t")
        mode, _, oid = meta.decode().split(" ")
        rel = path.decode()
        if exclude(rel):
            continue
        data = subprocess.run(["git", "-C", str(repo), "cat-file", "blob", oid], capture_output=True, check=True).stdout
        files[rel[len(directory) + 1:]] = (0o755 if mode == "100755" else 0o644, data)
    return files


def _plain_tar(members: list[tuple[str, bytes | None]]) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w", format=tarfile.PAX_FORMAT) as tf:
        for name, data in members:
            info = tarfile.TarInfo(name)
            info.mtime = 1700000000
            if data is None:
                info.type = tarfile.DIRTYPE
                info.mode = 0o755
                tf.addfile(info)
            else:
                info.size = len(data)
                tf.addfile(info, io.BytesIO(data))
    return buf.getvalue()


def _gz(data: bytes) -> bytes:
    buf = io.BytesIO()
    with gzip.GzipFile(fileobj=buf, mode="wb", mtime=0) as gz:
        gz.write(data)
    return buf.getvalue()


def make_app_image(
    path: Path,
    *,
    src_layer: bytes,
    scripts_layer: bytes,
    manifest_type: str = OCI_MANIFEST,
    run_extra: list[tuple[str, bytes | None]] | None = None,
    steps: tuple[str, ...] = (SRC_STEP, SCRIPTS_STEP),
    corrupt_diff_id: int | None = None,
    extra_history: bool = False,
    workdir: str = "/app",
    extra_steps: tuple[str, ...] = (),
) -> tuple[str, str]:
    """Write a factory-shaped single-image oci-archive; return (manifest digest, config digest).
    Gzip layers as the factory pushes them, plus one empty layer per extra_steps item;
    the config is compact JSON with Go's escaping of "&"."""
    run_members: list[tuple[str, bytes | None]] = [("etc", None), ("etc/passwd", b"rag:x:1000:0::/:/sbin/nologin\n")]
    layers_plain = [
        _plain_tar([("etc", None), ("etc/os-release", b"ID=test\n")]),
        _plain_tar([("opt", None), ("opt/rag-locks", None), ("opt/rag-locks/requirements.lock.txt", b"pkg==1.0\n")]),
        src_layer,
        scripts_layer,
        _plain_tar(run_members + list(run_extra or [])),
        b"\0" * 1024,
        *(b"\0" * 1024 for _ in extra_steps),
    ]
    layer_steps = [
        "/bin/sh -c #(nop) ADD file:base in / ",
        "COPY requirements.lock.txt /opt/rag-locks/requirements.lock.txt # buildkit",
        steps[0],
        steps[1],
        RUN_STEP,
        f"WORKDIR {workdir}",
        *extra_steps,
    ]
    history: list[dict[str, object]] = [
        {"created": "2026-11-12T07:09:34Z", "created_by": layer_steps[0]},
        {"created": "2026-11-12T07:09:35Z", "created_by": "/bin/sh -c #(nop) CMD [\"/bin/bash\"]", "empty_layer": True},
        {"created": "2026-11-28T18:41:00Z", "created_by": "USER root", "comment": "buildkit.dockerfile.v0",
         "empty_layer": True},
    ]
    for i, step in enumerate(layer_steps[1:], start=1):
        history.append({"created": f"2026-11-28T18:42:{i:02d}Z", "created_by": step,
                        "comment": "buildkit.dockerfile.v0"})
        if i == 3:
            history.append({"created": "2026-11-28T18:42:10Z", "created_by": "ENV PYTHONPATH=/app/src",
                            "comment": "buildkit.dockerfile.v0", "empty_layer": True})
    if extra_history:
        history.append({"created": "2026-11-28T18:43:00Z", "created_by": "RUN true # buildkit"})
    diff_ids = [sha(layer) for layer in layers_plain]
    if corrupt_diff_id is not None:
        diff_ids[corrupt_diff_id] = "sha256:" + "f" * 64
    config = {
        "architecture": "amd64",
        "config": {"User": "1000", "Env": ["PYTHONPATH=/app/src", "PYTHONDONTWRITEBYTECODE=1"],
                   "WorkingDir": workdir},
        "created": "2026-11-28T18:42:16.370661111Z",
        "history": history,
        "os": "linux",
        "rootfs": {"type": "layers", "diff_ids": diff_ids},
    }
    config_raw = json.dumps(config, separators=(",", ":")).replace("&", GO_AMP).encode()
    config_type, layer_type = _FAMILY[manifest_type]
    blobs = {sha(config_raw): config_raw}
    descriptors = []
    for layer in layers_plain:
        gz = _gz(layer)
        blobs[sha(gz)] = gz
        descriptors.append({"mediaType": layer_type, "digest": sha(gz), "size": len(gz)})
    manifest = {
        "schemaVersion": 2,
        "mediaType": manifest_type,
        "config": {"mediaType": config_type, "digest": sha(config_raw), "size": len(config_raw)},
        "layers": descriptors,
    }
    manifest_raw = json.dumps(manifest, indent=2).encode()
    blobs[sha(manifest_raw)] = manifest_raw
    index_raw = json.dumps({"schemaVersion": 2, "manifests": [
        {"mediaType": manifest_type, "digest": sha(manifest_raw), "size": len(manifest_raw)}]}).encode()
    with tarfile.open(path, "w") as tf:
        for name, data in [("oci-layout", b'{"imageLayoutVersion": "1.0.0"}'), ("index.json", index_raw),
                           *((f"blobs/sha256/{d[7:]}", b) for d, b in blobs.items())]:
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tf.addfile(info, io.BytesIO(data))
    return sha(manifest_raw), sha(config_raw)


def read_image(path: Path) -> tuple[dict, bytes, bytes, dict[str, bytes]]:
    """(manifest, manifest bytes, config bytes, every blob by digest) of an oci-archive."""
    with tarfile.open(path) as tf:
        files = {m.name: tf.extractfile(m).read() for m in tf.getmembers() if m.isfile()}  # type: ignore[union-attr]
    index = json.loads(files["index.json"])
    manifest_raw = files["blobs/sha256/" + index["manifests"][0]["digest"][7:]]
    manifest = json.loads(manifest_raw)
    config_raw = files["blobs/sha256/" + manifest["config"]["digest"][7:]]
    blobs = {"sha256:" + n.rsplit("/", 1)[1]: b for n, b in files.items() if n.startswith("blobs/sha256/")}
    return manifest, manifest_raw, config_raw, blobs


def archive_variants(good: Path, dest: Path) -> dict[str, Path]:
    """Archives that hold the same image as good (same manifest, config and blob names)
    yet differ from it as bytes. Each passes the OCI consistency check."""
    with tarfile.open(good, "r:") as tf:
        members = [(m, tf.extractfile(m).read() if m.isfile() else None) for m in tf.getmembers()]  # type: ignore[union-attr]

    def rewrite(name: str, items: list[tuple[tarfile.TarInfo, bytes | None]]) -> Path:
        path = dest / f"{name}.tar"
        with tarfile.open(path, "w", format=tarfile.USTAR_FORMAT) as out:
            for info, data in items:
                info = copy.copy(info)
                if data is not None:
                    info.size = len(data)
                out.addfile(info, None if data is None else io.BytesIO(data))
        return path

    def replaced(member: str, change: dict) -> list[tuple[tarfile.TarInfo, bytes | None]]:
        return [(info, json.dumps({**json.loads(data), **change}).encode() if info.name == member and data else data)
                for info, data in members]

    extra_dir = tarfile.TarInfo("blobs/extra")
    extra_dir.type, extra_dir.mode = tarfile.DIRTYPE, 0o755
    trailing = dest / "trailing-bytes.tar"
    trailing.write_bytes(good.read_bytes() + b"trailing bytes after the end of the archive")
    return {
        "index-annotation": rewrite("index-annotation", replaced("index.json", {"annotations": {"org.example": "x"}})),
        "oci-layout-key": rewrite("oci-layout-key", replaced("oci-layout", {"extra": True})),
        "reversed-order": rewrite("reversed-order", members[::-1]),
        "extra-directory": rewrite("extra-directory", [*members, (extra_dir, None)]),
        "trailing-bytes": trailing,
    }
