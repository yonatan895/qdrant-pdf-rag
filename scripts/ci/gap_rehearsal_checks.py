#!/usr/bin/env python3
"""CI-only runner-side judgements for the gap release rehearsal lane (gap_rehearsal.sh).

Owner: docs/runbooks/gap-release.md, "Kind rehearsal lane and factory differential". Standard
library only, and independent of scripts/gap: the image reader below is not image_layers.py's,
so the differential does not check that tool against itself. Output is one verdict line per
check plus ids, digests, counts and path names; never file content, keys or Secret values.

    gap_rehearsal_checks.py marker-apply --file F --nonce HEX
    gap_rehearsal_checks.py marker-check --openapi F --expect VERSION
    gap_rehearsal_checks.py classify-layer --json F --path P
    gap_rehearsal_checks.py classify-refused --rc N --log F --path P
    gap_rehearsal_checks.py refusal-text --name stage-guard | --name layer-digest --archive NAME
    gap_rehearsal_checks.py expect-refusal --rc N --log F --message TEXT [--forbid TEXT]
    gap_rehearsal_checks.py tamper-layer --archive IN --out OUT
    gap_rehearsal_checks.py diff-images --replaced A --factory B [--expect-file NAME=SHA256] [--out F]
    gap_rehearsal_checks.py setting --settings F --key K      (F: a workspace's resolved settings)
    gap_rehearsal_checks.py stand-in-objects --settings F
    gap_rehearsal_checks.py gateway-hosts --settings F
    gap_rehearsal_checks.py stand-in-manifests [--host H]... --installed-namespace NS --egress-policy F
    gap_rehearsal_checks.py portable-object            (object JSON on stdin, copy on stdout)
    gap_rehearsal_checks.py unchanged --before F --after F
    gap_rehearsal_checks.py agent-pods --workloads F --pods-out F     (exit 3: a rollout has not settled)
    gap_rehearsal_checks.py pod-images --stage S --namespace NS --workloads F --manifest F --archive A
                                       [--other-archive B] [--same-as F --same-as-label TEXT] --out F
    gap_rehearsal_checks.py smoke-check --log F --namespace NS
    gap_rehearsal_checks.py installed-facts --before F --after F --settings-before F --settings-after F
                                            --manifest F --base-sha SHA --namespace NS
"""
from __future__ import annotations

import argparse
import copy
import gzip
import hashlib
import io
import json
import re
import sys
import tarfile
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit


class CheckFailed(Exception):
    pass


# --- the visible src/ change ---------------------------------------------------------------------

# The agent already serves this string as info.version of GET /openapi.json, so the rehearsal
# needs no product endpoint. Exactly one such line must exist; anything else fails closed.
MARKER_FILE = "src/mainframe_rag/agent/app.py"
MARKER_LINE = re.compile(
    r'^app = FastAPI\(title="mainframe-rag agent", version="(?P<version>[0-9A-Za-z.]+)", lifespan=lifespan\)$',
    re.MULTILINE,
)
NONCE = re.compile(r"[0-9a-f]{12}")


def apply_marker(source: str, nonce: str) -> tuple[str, str, str]:
    """source with the agent's OpenAPI version marked for this run: (text, base version, marked version)."""
    if not NONCE.fullmatch(nonce):
        raise CheckFailed("the marker nonce must be 12 lowercase hex characters")
    found = list(MARKER_LINE.finditer(source))
    if len(found) != 1:
        raise CheckFailed(
            f"{MARKER_FILE} holds {len(found)} lines that set the agent's OpenAPI version; exactly one is "
            "expected (the rehearsal marks that line and nothing else)"
        )
    base = found[0].group("version")
    marked = f"{base}+gap-rehearsal.{nonce}"
    start, end = found[0].span("version")
    return source[:start] + marked + source[end:], base, marked


def openapi_version(document: object) -> str:
    info = document.get("info") if isinstance(document, dict) else None
    version = info.get("version") if isinstance(info, dict) else None
    if not isinstance(version, str) or not version:
        raise CheckFailed("the agent's /openapi.json has no info.version")
    return version


# --- refusals --------------------------------------------------------------------------------------

# Fixed lines of the release path, as it prints them (tests pin each against its source).
CLASSIFY_REFUSAL = "STOP: gap release refused: the tagged commit differs from its base upstream release in paths"
STAGE_GUARD_REFUSAL = (
    "this checkout is a gap release (origin: gap): it runs only as a declared rehearsal or promotion"
)
LAYER_DIGEST_REFUSAL = "failed structural or digest verification"


def refusal_line(name: str, archive: str | None) -> str:
    """The fixed line one control waits for; the layer control's line names its archive."""
    if name == "stage-guard" and archive is None:
        return STAGE_GUARD_REFUSAL
    if name == "layer-digest" and archive:
        return f"STOP: OCI image archive {archive} {LAYER_DIGEST_REFUSAL}"
    raise CheckFailed("that control has no such refusal line")


def classify_layer(payload: object, path: str) -> None:
    """classify --json for the rehearsal tag: allowed, and only the marked file needs a layer."""
    if not isinstance(payload, dict) or payload.get("all_allowed") is not True:
        raise CheckFailed("classify did not allow the rehearsal tag")
    replaced = [item.get("path") for item in payload.get("layer_replacement", [])]
    if payload.get("needs_layer_replacement") is not True or replaced != [path]:
        raise CheckFailed(f"classify must name exactly {path} for layer replacement, got {len(replaced)} path(s)")
    if payload.get("refused"):
        raise CheckFailed("classify refused a path of the rehearsal tag")


def classify_refused(rc: int, log: str, path: str) -> None:
    """classify for the control tag: exit 1, the refused path listed, the fixed refusal line."""
    if rc != 1:
        raise CheckFailed(f"classify exited {rc} for a commit that changes {path}; it must exit 1")
    verdicts = {}
    for line in log.splitlines():
        parts = line.split("\t")
        if len(parts) == 3:
            verdicts[parts[1]] = parts[0]
    if verdicts.get(path) != "refused":
        raise CheckFailed(f"classify did not list {path} as refused")
    if CLASSIFY_REFUSAL not in log:
        raise CheckFailed("classify did not print its fixed refusal line")


def expect_refusal(rc: int, log: str, message: str, forbid: str | None) -> None:
    if not message.strip():
        raise CheckFailed("no refusal line was given to wait for")
    if rc == 0:
        raise CheckFailed("the step succeeded; it must be refused")
    if message not in log:
        raise CheckFailed("the step failed, but not with the expected refusal")
    if forbid and forbid in log:
        raise CheckFailed("the refused step still printed its success line")


# --- OCI archives (an independent reader) ------------------------------------------------------------

SRC_STEP = "COPY src/ /app/src/"
SCRIPTS_STEP = "COPY scripts/ /app/scripts/"
UNCOMPRESSED_LAYERS = frozenset({
    "application/vnd.oci.image.layer.v1.tar",
    "application/vnd.docker.image.rootfs.diff.tar",
})
_DIGEST = re.compile(r"sha256:[0-9a-f]{64}")
_CHUNK = 1 << 20


@dataclass(frozen=True)
class Layer:
    digest: str
    media_type: str
    created_by: str


@dataclass(frozen=True)
class Image:
    path: Path
    config: dict
    config_digest: str
    layers: tuple[Layer, ...]

    def tree_layers(self) -> dict[str, int]:
        """Index of the one layer each COPY step of the two trees made."""
        found = {}
        for step in (SRC_STEP, SCRIPTS_STEP):
            hits = [i for i, layer in enumerate(self.layers) if layer.created_by.startswith(step)]
            if len(hits) != 1:
                raise CheckFailed(f"{self.path.name}: expected one layer made by '{step}', found {len(hits)}")
            found[step] = hits[0]
        return found


def _blob_name(digest: str) -> str:
    if not isinstance(digest, str) or not _DIGEST.fullmatch(digest):
        raise CheckFailed("an image descriptor has no sha256 digest")
    return "blobs/sha256/" + digest[len("sha256:"):]


def _member(outer: tarfile.TarFile, name: str) -> tarfile.TarInfo:
    try:
        info = outer.getmember(name)
    except KeyError:
        raise CheckFailed(f"{name} is missing from the image archive") from None
    if not info.isreg():
        raise CheckFailed(f"{name} is not a regular member of the image archive")
    return info


def _verified_bytes(outer: tarfile.TarFile, digest: str) -> bytes:
    stream = outer.extractfile(_member(outer, _blob_name(digest)))
    assert stream is not None
    data = stream.read()
    if "sha256:" + hashlib.sha256(data).hexdigest() != digest:
        raise CheckFailed("an image blob does not match its descriptor digest")
    return data


def read_image(path: Path, outer: tarfile.TarFile) -> Image:
    """The single image of an oci-archive: its config and its layers with the step that made each."""
    try:
        index_stream = outer.extractfile(_member(outer, "index.json"))
        assert index_stream is not None
        index = json.loads(index_stream.read())
        manifests = index["manifests"]
        if len(manifests) != 1:
            raise CheckFailed(f"{path.name} holds {len(manifests)} images; exactly one is expected")
        manifest = json.loads(_verified_bytes(outer, manifests[0]["digest"]))
        config_digest = manifest["config"]["digest"]
        config = json.loads(_verified_bytes(outer, config_digest))
        steps = [str(item.get("created_by", "")) for item in config["history"] if not item.get("empty_layer", False)]
        descriptors = manifest["layers"]
        if len(steps) != len(descriptors) or len(config["rootfs"]["diff_ids"]) != len(descriptors):
            raise CheckFailed(f"{path.name}: config history, diff_ids and manifest layers disagree")
        layers = tuple(
            Layer(str(d["digest"]), str(d.get("mediaType", "")), step)
            for d, step in zip(descriptors, steps, strict=True)
        )
    except (KeyError, TypeError, ValueError, tarfile.TarError) as exc:
        raise CheckFailed(f"{path.name} is not a readable oci-archive ({type(exc).__name__})") from None
    return Image(path, config, config_digest, layers)


# Header fields that are times, or that tarfile already folded into the member's attributes.
_PAX_IGNORED = frozenset({"mtime", "atime", "ctime", "path", "linkpath", "size", "uid", "gid", "uname", "gname"})
ENTRY_FIELDS = ("type", "mode", "uid", "gid", "uname", "gname", "size", "linkname", "device", "pax", "sha256")


def layer_entries(outer: tarfile.TarFile, layer: Layer) -> dict[str, tuple]:
    """path -> (type, mode, uid, gid, owner name, group name, size, link target, device, other
    PAX records, content sha256, bytecode) for every entry of one layer; the blob is checked
    against its digest first. Entry times are not read: two builds of one tree never agree on
    them. `bytecode` is "" except for a `__pycache__/*.pyc` file that validates by its source's
    time: then it is the sha256 of the content with that recorded time zeroed."""
    stream = outer.extractfile(_member(outer, _blob_name(layer.digest)))
    assert stream is not None
    seen = hashlib.sha256()
    while block := stream.read(_CHUNK):
        seen.update(block)
    if "sha256:" + seen.hexdigest() != layer.digest:
        raise CheckFailed("an image layer does not match its descriptor digest")
    stream.seek(0)
    magic = stream.read(2)
    stream.seek(0)
    raw = gzip.GzipFile(fileobj=stream) if magic == b"\x1f\x8b" else stream
    entries: dict[str, tuple] = {}
    try:
        with tarfile.open(fileobj=raw, mode="r|") as inner:
            for item in inner:
                content = bytecode = ""
                if item.isreg():
                    data = inner.extractfile(item)
                    assert data is not None
                    digest = hashlib.sha256()
                    if _BYTECODE.search(item.name):
                        whole = data.read()
                        digest.update(whole)
                        bytecode = timestamp_bytecode_hash(whole)
                    else:
                        while block := data.read(_CHUNK):
                            digest.update(block)
                    content = digest.hexdigest()
                name, repeat = item.name, 1
                while name in entries:  # a path listed again keeps its place: "<path>#2", ...
                    repeat += 1
                    name = f"{item.name}#{repeat}"
                pax = tuple(sorted((k, v) for k, v in item.pax_headers.items() if k not in _PAX_IGNORED))
                entries[name] = (
                    item.type.decode("ascii", "replace"), item.mode, item.uid, item.gid, item.uname, item.gname,
                    item.size, item.linkname, (item.devmajor, item.devminor), pax, content, bytecode,
                )
    except (tarfile.TarError, OSError, EOFError) as exc:
        raise CheckFailed(f"an image layer is not a readable tar ({type(exc).__name__})") from None
    return entries


# --- the factory differential ----------------------------------------------------------------------

# Compiled bytecode that validates by time records the time of its source in header bytes 8-11
# (after the magic number and the flags word, which is 0 for this kind), and an install step
# writes each source at install time, so two runs of the same step never agree on those four
# bytes. They are the only bytes left out, only for that kind of file (a hash-validated one is
# compared whole), and only outside the two tree layers (which hold no bytecode: .dockerignore).
_BYTECODE = re.compile(r"(^|/)__pycache__/[^/]+\.pyc$")
_PYC_HEADER = 16


def timestamp_bytecode_hash(content: bytes) -> str:
    """sha256 of a time-validated .pyc with its recorded source time zeroed; "" for any other."""
    if len(content) < _PYC_HEADER or content[4:8] != b"\0\0\0\0":
        return ""
    return hashlib.sha256(content[:8] + b"\0\0\0\0" + content[12:]).hexdigest()
_CONFIG_TIMES = ("created",)
MAX_SHOWN = 20


def comparable_config(config: dict) -> dict:
    """The image config without what two builds of one tree cannot share: creation times and
    the layer hashes (their count stays)."""
    out = copy.deepcopy(config)
    for key in _CONFIG_TIMES:
        out.pop(key, None)
    for item in out.get("history", []):
        if isinstance(item, dict):
            item.pop("created", None)
    rootfs = out.get("rootfs")
    if isinstance(rootfs, dict) and isinstance(rootfs.get("diff_ids"), list):
        rootfs["diff_ids"] = len(rootfs["diff_ids"])
    return out


@dataclass
class Differential:
    layers: list[dict] = field(default_factory=list)
    differences: list[str] = field(default_factory=list)
    bytecode_excepted: int = 0

    def to_dict(self) -> dict:
        return {
            "equal": not self.differences,
            "differences": len(self.differences),
            "shown": self.differences[:MAX_SHOWN],
            "bytecode_equal_apart_from_source_time": self.bytecode_excepted,
            "layers": self.layers,
        }


def compare_layer(index: int, tree: bool, ours: dict[str, tuple], theirs: dict[str, tuple], out: Differential) -> None:
    differing = excepted = 0
    for name in sorted(set(ours) | set(theirs)):
        if name not in theirs:
            out.differences.append(f"layer {index}: {name}: only in the layer-replaced image")
            differing += 1
            continue
        if name not in ours:
            out.differences.append(f"layer {index}: {name}: only in the factory image")
            differing += 1
            continue
        mine, other = ours[name], theirs[name]
        fields = [f for f, a, b in zip(ENTRY_FIELDS, mine[:-1], other[:-1], strict=True) if a != b]
        if fields == ["sha256"] and not tree and mine[-1] and mine[-1] == other[-1]:
            excepted += 1
            continue
        if fields:
            out.differences.append(f"layer {index}: {name}: {', '.join(fields)} differ")
            differing += 1
    out.bytecode_excepted += excepted
    out.layers.append({
        "index": index, "tree_layer": tree, "entries_replaced": len(ours), "entries_factory": len(theirs),
        "differing": differing, "bytecode_equal_apart_from_source_time": excepted,
    })


def compare_images(replaced_path: Path, factory_path: Path, expect_files: dict[str, str]) -> Differential:
    """The layer-replaced image against the factory build of the same commit.

    Equal means: the same config apart from creation times and layer hashes; and, layer by
    layer, the same paths with the same type, mode, numeric and named owner, size, link target,
    device numbers, extended records and content. Not compared: entry times, entry order,
    compression and blob digests, and the four source-time bytes of time-validated bytecode
    outside the two tree layers."""
    out = Differential()
    with tarfile.open(replaced_path, "r:") as ours_tar, tarfile.open(factory_path, "r:") as theirs_tar:
        ours, theirs = read_image(replaced_path, ours_tar), read_image(factory_path, theirs_tar)
        mine, other = comparable_config(ours.config), comparable_config(theirs.config)
        for key in sorted(set(mine) | set(other)):
            if mine.get(key) != other.get(key):
                out.differences.append(f"config: {key} differs")
        trees = ours.tree_layers()
        if trees != theirs.tree_layers() or len(ours.layers) != len(theirs.layers):
            out.differences.append("the two images do not have the same layers in the same places")
            return out
        if ours.layers[trees[SRC_STEP]].media_type not in UNCOMPRESSED_LAYERS:
            raise CheckFailed(
                f"{replaced_path.name}: its src/ layer was not replaced, so the differential would compare "
                "two factory builds"
            )
        wanted = dict(expect_files)
        for index, (a, b) in enumerate(zip(ours.layers, theirs.layers, strict=True)):
            tree = index in trees.values()
            entries = layer_entries(ours_tar, a)
            for name in [n for n in wanted if n in entries]:
                if entries[name][-2] != wanted.pop(name):
                    out.differences.append(f"layer {index}: {name}: not the tagged commit's content")
            compare_layer(index, tree, entries, layer_entries(theirs_tar, b), out)
        for name in wanted:
            out.differences.append(f"{name}: missing from the layer-replaced image")
    return out


# --- the tamper control ----------------------------------------------------------------------------


def mismatched_blobs(path: Path) -> list[str]:
    """Digests of the layer blobs of an archive that do not hash to their own name."""
    bad = []
    with tarfile.open(path, "r:") as outer:
        for layer in read_image(path, outer).layers:
            stream = outer.extractfile(_member(outer, _blob_name(layer.digest)))
            assert stream is not None
            seen = hashlib.sha256()
            while block := stream.read(_CHUNK):
                seen.update(block)
            if "sha256:" + seen.hexdigest() != layer.digest:
                bad.append(layer.digest)
    return bad


def tamper_layer(source: Path, dest: Path, *, flip: bool = True) -> str:
    """Copy an app archive, changing one content byte of its replaced src/ layer and nothing
    else, so that blob no longer matches the digest the manifest records. Returns that digest.
    The copy is read back: it must be a readable image whose only defect is that one blob
    (flip=False copies without the change, which shows the copy itself is not the defect)."""
    with tarfile.open(source, "r:") as outer:
        image = read_image(source, outer)
        layer = image.layers[image.tree_layers()[SRC_STEP]]
        if layer.media_type not in UNCOMPRESSED_LAYERS:
            raise CheckFailed(f"{source.name}: the src/ layer was not replaced, so there is nothing to tamper with")
        target = _blob_name(layer.digest)
        stream = outer.extractfile(_member(outer, target))
        assert stream is not None
        blob = bytearray(stream.read())
        with tarfile.open(fileobj=io.BytesIO(bytes(blob)), mode="r:") as inner:
            offsets = [m.offset_data for m in inner if m.isreg() and m.size > 0]
        if not offsets:
            raise CheckFailed(f"{source.name}: the src/ layer holds no file content")
        if flip:
            blob[offsets[0]] ^= 0x01
        with tarfile.open(dest, "x:") as out:
            for member in outer.getmembers():
                if member.name == target:
                    out.addfile(member, io.BytesIO(bytes(blob)))
                elif member.isreg():
                    out.addfile(member, outer.extractfile(member))
                else:
                    out.addfile(member)
    if mismatched_blobs(dest) != ([layer.digest] if flip else []):
        raise CheckFailed(f"{dest.name}: the copy differs from its source in more than the one changed layer")
    return layer.digest


# --- the rehearsal namespace's platform stand-ins ------------------------------------------------------

# The lane reads no airgap.env: gap_rehearsal.sh asks the workspace's own common.sh for the
# settings its stages resolve (shell quoting and comments, aliases, defaults) and passes them
# here as NUL-separated KEY=value records.
_DNS_LABEL = re.compile(r"[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?")
_OBJECT_NAME = re.compile(r"[a-z0-9]([a-z0-9.-]{0,251}[a-z0-9])?")
# Operator-created objects the deploy reads by name from its own namespace.
_COPIED = (("secret", "GATEWAY_API_KEY_SECRET"), ("secret", "PULL_SECRET"), ("configmap", "GATEWAY_CA_CONFIGMAP"))
OPENOBSERVE_SECRET = "openobserve-credentials"  # preflight.sh requires it when tracing is bundled
_URL_KEYS = ("EMBED_BASE_URL", "LLM_BASE_URL", "RERANK_BASE_URL", "CONTEXT_LLM_BASE_URL")
EGRESS_POLICY = "gap-rehearsal-default-deny-egress"


def settings_values(data: bytes) -> dict[str, str]:
    """The records gap_rehearsal.sh wrote from a workspace's resolved settings, exactly."""
    values: dict[str, str] = {}
    for record in data.split(b"\0")[:-1]:
        key, sep, value = record.decode("utf-8").partition("=")
        if not sep or not key:
            raise CheckFailed("the resolved settings are not KEY=value records")
        values[key] = value
    if not values or not data.endswith(b"\0"):
        raise CheckFailed("the resolved settings are empty or cut short")
    return values


def setting(values: dict[str, str], key: str) -> str:
    if key not in values:
        raise CheckFailed(f"{key} was not resolved for this workspace")
    return values[key]


def stand_in_objects(settings: dict[str, str]) -> list[tuple[str, str]]:
    """(kind, name) of the operator-created objects the deploy reads by name from its namespace.
    Names are the tooling's to judge (check_secret_name, then the API server), not the lane's."""
    out = []
    for kind, key in _COPIED:
        name = settings.get(key, "")
        if name and (kind, name) not in out:
            out.append((kind, name))
    if settings.get("OTEL_BUNDLED") == "1":
        out.append(("secret", OPENOBSERVE_SECRET))
    return out


def gateway_hosts(settings: dict[str, str]) -> list[str]:
    """Hosts of the resolved model endpoints that can be a Service name: such a name resolves
    only inside its own namespace. Any other value is the deploy's to accept or refuse."""
    hosts = set()
    for key in _URL_KEYS:
        try:
            host = urlsplit(settings.get(key, "")).hostname or ""
        except ValueError:
            continue
        if _DNS_LABEL.fullmatch(host):
            hosts.add(host)
    return sorted(hosts)


def rehearsal_egress_policy(installed_policy: object, installed_namespace: str) -> dict:
    """The installed namespace's default-deny egress policy with one more peer: that namespace's
    pods (its model gateway stand-in). A namespace without such a policy is refused: the rehearsal
    would run outside the boundary the installed release runs behind."""
    if not isinstance(installed_policy, dict) or installed_policy.get("kind") != "NetworkPolicy":
        raise CheckFailed("the installed namespace's egress policy is not a NetworkPolicy")
    spec = installed_policy.get("spec")
    if not isinstance(spec, dict):
        raise CheckFailed("the installed namespace's egress policy is not a NetworkPolicy")
    rules = spec.get("egress")
    if "Egress" not in (spec.get("policyTypes") or []) or not isinstance(rules, list):
        raise CheckFailed("the installed namespace's policy does not restrict egress")
    for rule in rules:
        peers = rule.get("to") if isinstance(rule, dict) else None
        if not isinstance(peers, list) or not peers or not all(isinstance(p, dict) and p for p in peers):
            raise CheckFailed("the installed namespace's egress policy has a rule that allows every destination")
    gateway = {"to": [{
        "namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": installed_namespace}},
        "podSelector": {},
    }]}
    return {
        "apiVersion": "networking.k8s.io/v1", "kind": "NetworkPolicy", "metadata": {"name": EGRESS_POLICY},
        "spec": {
            "podSelector": copy.deepcopy(spec.get("podSelector") or {}),
            "policyTypes": ["Egress"],
            "egress": [*copy.deepcopy(rules), gateway],
        },
    }


def stand_in_manifests(hosts: list[str], installed_namespace: str, installed_policy: object) -> dict:
    """What the rehearsal namespace needs besides copies of the operator's objects, in kinds the
    rehearsal's emptiness check does not count: each given Service name of the installed namespace
    (a model endpoint there) under the same name (the TLS name), and the egress policy above."""
    if not _DNS_LABEL.fullmatch(installed_namespace):
        raise CheckFailed("the installed namespace is not a namespace name")
    if not all(_DNS_LABEL.fullmatch(host) for host in hosts):
        raise CheckFailed("a model endpoint host is not a Service name")
    items: list[dict] = [
        {
            "apiVersion": "v1", "kind": "Service", "metadata": {"name": host},
            "spec": {"type": "ExternalName", "externalName": f"{host}.{installed_namespace}.svc.cluster.local"},
        }
        for host in sorted(set(hosts))
    ]
    items.append(rehearsal_egress_policy(installed_policy, installed_namespace))
    return {"apiVersion": "v1", "kind": "List", "items": items}


def portable_object(document: object) -> dict:
    """A Secret or ConfigMap reduced to what another namespace can take: name, type and data."""
    if not isinstance(document, dict) or document.get("kind") not in ("Secret", "ConfigMap"):
        raise CheckFailed("only a Secret or a ConfigMap can be copied")
    name = document.get("metadata", {}).get("name")
    if not isinstance(name, str) or not _OBJECT_NAME.fullmatch(name):
        raise CheckFailed("the object to copy has no usable name")
    out: dict = {"apiVersion": "v1", "kind": document["kind"], "metadata": {"name": name}}
    for key in ("type", "data", "binaryData", "immutable"):
        if key in document:
            out[key] = document[key]
    return out


# --- the installed release is untouched ---------------------------------------------------------------


def workload_fingerprint(document: object) -> list[tuple]:
    """Deployments and StatefulSets by generation, pods by identity and running image ids."""
    items = document.get("items") if isinstance(document, dict) else None
    if not isinstance(items, list):
        raise CheckFailed("the workload listing is not a Kubernetes List")
    out = []
    for item in items:
        meta = item.get("metadata", {})
        kind = item.get("kind", "")
        if kind == "Pod":
            statuses = item.get("status", {}).get("containerStatuses", []) or []
            detail: tuple = tuple(sorted((s.get("name", ""), s.get("imageID", "")) for s in statuses))
        else:
            detail = (meta.get("generation"),)
        out.append((kind, meta.get("name", ""), meta.get("uid", ""), detail))
    return sorted(out)


def unchanged(before: object, after: object) -> int:
    first, second = workload_fingerprint(before), workload_fingerprint(after)
    if not first:
        raise CheckFailed("the installed namespace listed no workload before the rehearsal")
    if first != second:
        changed = sorted({f"{k}/{n}" for k, n, _, _ in set(first) ^ set(second)})
        raise CheckFailed("the rehearsal changed the installed release: " + ", ".join(changed[:MAX_SHOWN]))
    return len(first)


# --- which image the agent pods run --------------------------------------------------------------

AGENT_DEPLOYMENT = "rag-agent"
AGENT_CONTAINER = "agent"
_IMAGE_ID = re.compile(r"[^\s@]+@(?P<digest>sha256:[0-9a-f]{64})")


class NotSettled(CheckFailed):
    """A rollout's leftovers are still listed: the same listing a little later can be judged."""


def agent_pods(document: object) -> tuple[int, list[tuple[str, str]]]:
    """(replicas, [(pod, image id of its agent container)]) for the namespace's rag-agent
    Deployment: the pods its selector matches. They must be exactly its replicas, each Running
    with a ready agent container that reports an image id. A pod that is being deleted, or one
    pod too many or too few, is a rollout that has not settled (NotSettled); anything else fails."""
    items = document.get("items") if isinstance(document, dict) else None
    if not isinstance(items, list) or not all(isinstance(item, dict) for item in items):
        raise CheckFailed("the workload listing is not a Kubernetes List")
    deployments = [item for item in items if item.get("kind") == "Deployment"
                   and (item.get("metadata") or {}).get("name") == AGENT_DEPLOYMENT]
    if len(deployments) != 1:
        raise CheckFailed(f"the namespace lists {len(deployments)} Deployments named {AGENT_DEPLOYMENT}; one is expected")
    spec = deployments[0].get("spec") or {}
    replicas = spec.get("replicas")
    labels = (spec.get("selector") or {}).get("matchLabels")
    if type(replicas) is not int or replicas < 1 or not isinstance(labels, dict) or not labels:
        raise CheckFailed(f"the replicas and selector of Deployment {AGENT_DEPLOYMENT} cannot be read")
    pods = [item for item in items if item.get("kind") == "Pod"
            and all(((item.get("metadata") or {}).get("labels") or {}).get(k) == v for k, v in labels.items())]
    leaving = sum(1 for pod in pods if pod["metadata"].get("deletionTimestamp"))
    if leaving:
        raise NotSettled(f"{leaving} agent pod(s) of an earlier rollout are still being deleted")
    if len(pods) != replicas:
        raise NotSettled(f"Deployment {AGENT_DEPLOYMENT} wants {replicas} pod(s) and {len(pods)} are listed")
    out = []
    for pod in pods:
        name = pod["metadata"].get("name")
        if not isinstance(name, str) or not _OBJECT_NAME.fullmatch(name):
            raise CheckFailed("an agent pod has no usable name")
        status = pod.get("status") or {}
        if status.get("phase") != "Running":
            raise CheckFailed(f"agent pod {name} is not Running")
        containers = [s for s in status.get("containerStatuses") or [] if s.get("name") == AGENT_CONTAINER]
        if len(containers) != 1 or containers[0].get("ready") is not True:
            raise CheckFailed(f"the agent container of pod {name} is not ready")
        image_id = containers[0].get("imageID")
        if not isinstance(image_id, str) or not _IMAGE_ID.fullmatch(image_id):
            raise CheckFailed(f"the agent container of pod {name} reports no image id")
        out.append((name, image_id))
    return replicas, sorted(out)


def one_image_digest(pods: list[tuple[str, str]]) -> str:
    """The digest every listed pod's image id names; pods on two images are refused."""
    digests = {image_id.rpartition("@")[2] for _, image_id in pods}
    if len(digests) != 1:
        raise CheckFailed(f"the agent pods run {len(digests)} different images; one rollout runs one")
    return digests.pop()


def manifest_config_digest(manifest: bytes) -> str:
    """The image config digest a single-image manifest names (an index names none)."""
    try:
        document = json.loads(manifest)
        digest = document["config"]["digest"]
    except (ValueError, KeyError, TypeError):
        raise CheckFailed("the registry did not return a single-image manifest") from None
    if not isinstance(digest, str) or not _DIGEST.fullmatch(digest):
        raise CheckFailed("the registry manifest names no image config digest")
    return digest


def archive_config_digest(path: Path) -> str:
    with tarfile.open(path, "r:") as outer:
        return read_image(path, outer).config_digest


def pod_images(
    stage: str, namespace: str, workloads: object, manifest: bytes, archive: Path,
    other_archive: Path | None = None, same_as: object | None = None, same_as_label: str = "",
) -> tuple[dict, str]:
    """(record, verdict line) for one deploy: the agent pods of the namespace run one image id,
    the registry manifest fetched under that id is the manifest it names, and that manifest's
    config is the config of the release's agent archive. With other_archive, that archive (the
    other release's) must have another config, or the comparison could not tell the two releases
    apart. With same_as (an earlier workload listing), the image ids must equal the ones the
    agent pods of that listing ran. The record holds every id and digest compared; when
    anything differs it says so in "problems" and the check fails after the record is written."""
    replicas, pods = agent_pods(workloads)
    record: dict = {
        "stage": stage, "namespace": namespace, "workload": f"Deployment/{AGENT_DEPLOYMENT}", "replicas": replicas,
        "pods": [{"pod": name, "image_id": image_id} for name, image_id in pods],
    }
    problems = []
    digest = one_image_digest(pods)
    fetched = "sha256:" + hashlib.sha256(manifest).hexdigest()
    record["registry_manifest_digest"] = fetched
    if fetched != digest:
        problems.append("the manifest fetched from the registry is not the one the pods' image id names")
    config = manifest_config_digest(manifest)
    record["registry_manifest_config_digest"] = config
    record["archive"] = archive.name
    record["archive_config_digest"] = archive_config_digest(archive)
    if config != record["archive_config_digest"]:
        problems.append(f"the running image is not {archive.name}: the config digests differ")
    if other_archive is not None:
        record["other_archive"] = other_archive.name
        record["other_archive_config_digest"] = archive_config_digest(other_archive)
        if record["other_archive_config_digest"] == record["archive_config_digest"]:
            problems.append(f"{archive.name} and {other_archive.name} hold the same image config, so this "
                            "comparison cannot tell the two releases apart")
    verdict = (f"agent image: {len(pods)} of {replicas} {AGENT_DEPLOYMENT} pods are ready and run {pods[0][1]}; the "
               f"registry manifest under that digest has the config {config}, the config of {archive.name}")
    if same_as is not None:
        if not same_as_label.strip():
            raise CheckFailed("the earlier listing to compare with has no description")
        earlier = sorted({image_id for _, image_id in agent_pods(same_as)[1]})
        record["image_ids_compared_with"] = same_as_label
        record["image_ids_compared"] = earlier
        if earlier != sorted({image_id for _, image_id in pods}):
            problems.append(f"the image ids are not the ones {same_as_label}")
        verdict += f"; the same image id as {same_as_label}"
    record["equal"] = not problems
    record["problems"] = problems
    return record, verdict


# --- the smoke after the rollback ---------------------------------------------------------------------

# The acceptance report scripts/airgap/smoke.sh prints when /healthz is ok and its search returned
# hits (tests pin each line against that script). With nothing ingested it exits 0 with another
# status line, which is not the proof this lane needs.
SMOKE_NAMESPACE = "Namespace:       "
SMOKE_HEALTH = "Agent /healthz:  OK (Qdrant, embedding, and representation gate operational)"
SMOKE_SEARCH = "Smoke Search:    OK (Query: "
SMOKE_PASSED = "Status:          ACCEPTANCE CRITERIA PASSED"
SMOKE_NOT_INGESTED = "Status:          INFRASTRUCTURE READY (Corpus not yet ingested)"


def smoke_passed(log: str, namespace: str) -> None:
    lines = log.splitlines()
    if SMOKE_NOT_INGESTED in lines:
        raise CheckFailed("the smoke found nothing ingested: its search proved nothing")
    if SMOKE_NAMESPACE + namespace not in lines:
        raise CheckFailed("the smoke did not report on the installed release's namespace")
    if SMOKE_HEALTH not in lines or not any(line.startswith(SMOKE_SEARCH) for line in lines):
        raise CheckFailed("the smoke did not report /healthz ok and a search with hits")
    if SMOKE_PASSED not in lines:
        raise CheckFailed("the smoke did not report its acceptance criteria passed")


# --- the installed release's facts after the rollback -------------------------------------------------

_FACT_KEYS = ("head", "tracked_changes", "manifest_sha256", "sums_sha256", "promotion_marker")
_TARGET_KEYS = ("NAMESPACE", "INTERNAL_REGISTRY", "IMAGE_SHA")


def _facts(text: str) -> dict[str, str]:
    facts = dict(line.split("=", 1) for line in text.splitlines() if "=" in line)
    if tuple(facts) != _FACT_KEYS or not all(facts.values()):
        raise CheckFailed("the installed release's facts were not all read")
    return facts


def installed_facts(
    before: str, after: str, settings_before: dict[str, str], settings_after: dict[str, str],
    manifest: bytes, base_sha: str, namespace: str,
) -> str:
    """What the release guards and the stages read of the installed release is the base
    release's, and is what it was before the promotion: the workspace's commit with no tracked
    change, its signed MANIFEST (one sha: line naming the base, origin: upstream, no gap field)
    and checksum list, no promotion marker, and the target its own tooling resolves."""
    first, second = _facts(before), _facts(after)
    if not re.fullmatch(r"[0-9a-f]{40}", base_sha):
        raise CheckFailed("the base commit is not a full commit id")
    if second["head"] != base_sha:
        raise CheckFailed("the installed workspace is not at the base release's commit")
    if second["tracked_changes"] != "0":
        raise CheckFailed("the installed workspace has tracked changes")
    if second["promotion_marker"] != "absent":
        raise CheckFailed("the installed workspace holds a gap promotion marker")
    lines = manifest.decode("utf-8").splitlines()
    if hashlib.sha256(manifest).hexdigest() != second["manifest_sha256"]:
        raise CheckFailed("the installed MANIFEST changed while it was read")
    if lines.count(f"sha: {base_sha}") != 1 or sum(line.startswith("sha: ") for line in lines) != 1:
        raise CheckFailed("the installed MANIFEST does not name the base release's commit")
    if lines.count("origin: upstream") != 1 or sum(line.startswith("origin: ") for line in lines) != 1:
        raise CheckFailed("the installed MANIFEST is not an upstream release's")
    if any(line.startswith("gap_") for line in lines):
        raise CheckFailed("the installed MANIFEST carries gap release fields")
    changed = [key for key in _FACT_KEYS if first[key] != second[key]]
    target_before = {key: setting(settings_before, key) for key in _TARGET_KEYS}
    target_after = {key: setting(settings_after, key) for key in _TARGET_KEYS}
    changed += [key for key in _TARGET_KEYS if target_before[key] != target_after[key]]
    if changed:
        raise CheckFailed("the installed release's facts changed since before the promotion: " + ", ".join(changed))
    if target_after["NAMESPACE"] != namespace or target_after["IMAGE_SHA"] != base_sha:
        raise CheckFailed("the installed workspace does not resolve to its namespace and the base release's commit")
    return (f"installed release facts: commit {base_sha} with no tracked change, MANIFEST sha256 "
            f"{second['manifest_sha256']} (origin: upstream, sha: {base_sha}), SHA256SUMS sha256 {second['sums_sha256']}, "
            f"no promotion marker, NAMESPACE={namespace} INTERNAL_REGISTRY={target_after['INTERNAL_REGISTRY']} "
            f"IMAGE_SHA={base_sha}; all as before the promotion")


# --- command line ------------------------------------------------------------------------------------


def _read(path: str) -> str:
    return Path(path).read_text(encoding="utf-8")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Judgements for the gap release rehearsal lane.")
    sub = parser.add_subparsers(dest="command", required=True)
    p = sub.add_parser("marker-apply")
    p.add_argument("--file", required=True)
    p.add_argument("--nonce", required=True)
    p = sub.add_parser("marker-check")
    p.add_argument("--openapi", required=True)
    p.add_argument("--expect", required=True)
    p = sub.add_parser("classify-layer")
    p.add_argument("--json", required=True, dest="json_file")
    p.add_argument("--path", required=True)
    p = sub.add_parser("classify-refused")
    p.add_argument("--rc", required=True, type=int)
    p.add_argument("--log", required=True)
    p.add_argument("--path", required=True)
    p = sub.add_parser("refusal-text")
    p.add_argument("--name", required=True, choices=("layer-digest", "stage-guard"))
    p.add_argument("--archive", default=None)
    p = sub.add_parser("expect-refusal")
    p.add_argument("--rc", required=True, type=int)
    p.add_argument("--log", required=True)
    p.add_argument("--message", required=True)
    p.add_argument("--forbid", default=None)
    p = sub.add_parser("tamper-layer")
    p.add_argument("--archive", required=True, type=Path)
    p.add_argument("--out", required=True, type=Path)
    p = sub.add_parser("diff-images")
    p.add_argument("--replaced", required=True, type=Path)
    p.add_argument("--factory", required=True, type=Path)
    p.add_argument("--expect-file", action="append", default=[], metavar="NAME=SHA256")
    p.add_argument("--out", type=Path, default=None)
    p = sub.add_parser("setting")
    p.add_argument("--settings", required=True, type=Path)
    p.add_argument("--key", required=True)
    p = sub.add_parser("stand-in-objects")
    p.add_argument("--settings", required=True, type=Path)
    p = sub.add_parser("gateway-hosts")
    p.add_argument("--settings", required=True, type=Path)
    p = sub.add_parser("stand-in-manifests")
    p.add_argument("--host", action="append", default=[])
    p.add_argument("--installed-namespace", required=True)
    p.add_argument("--egress-policy", required=True)
    sub.add_parser("portable-object")
    p = sub.add_parser("unchanged")
    p.add_argument("--before", required=True)
    p.add_argument("--after", required=True)
    p = sub.add_parser("agent-pods")
    p.add_argument("--workloads", required=True)
    p.add_argument("--pods-out", required=True, type=Path)
    p = sub.add_parser("pod-images")
    p.add_argument("--stage", required=True)
    p.add_argument("--namespace", required=True)
    p.add_argument("--workloads", required=True)
    p.add_argument("--manifest", required=True, type=Path)
    p.add_argument("--archive", required=True, type=Path)
    p.add_argument("--other-archive", type=Path, default=None)
    p.add_argument("--same-as", default=None)
    p.add_argument("--same-as-label", default="")
    p.add_argument("--out", required=True, type=Path)
    p = sub.add_parser("smoke-check")
    p.add_argument("--log", required=True)
    p.add_argument("--namespace", required=True)
    p = sub.add_parser("installed-facts")
    p.add_argument("--before", required=True)
    p.add_argument("--after", required=True)
    p.add_argument("--settings-before", required=True, type=Path)
    p.add_argument("--settings-after", required=True, type=Path)
    p.add_argument("--manifest", required=True, type=Path)
    p.add_argument("--base-sha", required=True)
    p.add_argument("--namespace", required=True)
    args = parser.parse_args(argv)
    try:
        if args.command == "marker-apply":
            text, base, marked = apply_marker(_read(args.file), args.nonce)
            Path(args.file).write_text(text, encoding="utf-8")
            print(f"{base} {marked}")
        elif args.command == "marker-check":
            served = openapi_version(json.loads(_read(args.openapi)))
            if served != args.expect:
                raise CheckFailed("the agent does not serve the expected OpenAPI version")
            print(f"marker: the agent serves OpenAPI version {served}")
        elif args.command == "classify-layer":
            classify_layer(json.loads(_read(args.json_file)), args.path)
            print(f"classify: allowed, {args.path} replaces a layer")
        elif args.command == "classify-refused":
            classify_refused(args.rc, _read(args.log), args.path)
            print(f"classify: refused {args.path}")
        elif args.command == "refusal-text":
            print(refusal_line(args.name, args.archive))
        elif args.command == "expect-refusal":
            expect_refusal(args.rc, _read(args.log), args.message, args.forbid)
            print(f"refused as expected (exit {args.rc})")
        elif args.command == "tamper-layer":
            print(tamper_layer(args.archive, args.out))
        elif args.command == "diff-images":
            expect = dict(item.split("=", 1) for item in args.expect_file)
            result = compare_images(args.replaced, args.factory, expect)
            if args.out is not None:
                args.out.write_text(json.dumps(result.to_dict(), indent=2, sort_keys=True) + "\n", encoding="utf-8")
            if result.differences:
                for line in result.differences[:MAX_SHOWN]:
                    print(line, file=sys.stderr)
                raise CheckFailed(
                    f"the layer-replaced image differs from the factory build in {len(result.differences)} place(s)"
                )
            print(f"differential: equal over {len(result.layers)} layers and "
                  f"{sum(item['entries_replaced'] for item in result.layers)} entries "
                  f"({result.bytecode_excepted} bytecode files equal apart from their recorded source time)")
        elif args.command == "setting":
            print(setting(settings_values(args.settings.read_bytes()), args.key))
        elif args.command == "stand-in-objects":
            for kind, name in stand_in_objects(settings_values(args.settings.read_bytes())):
                print(f"{kind} {name}")
        elif args.command == "gateway-hosts":
            for host in gateway_hosts(settings_values(args.settings.read_bytes())):
                print(host)
        elif args.command == "stand-in-manifests":
            json.dump(stand_in_manifests(args.host, args.installed_namespace,
                                         json.loads(_read(args.egress_policy))), sys.stdout)
        elif args.command == "portable-object":
            json.dump(portable_object(json.load(sys.stdin)), sys.stdout)
        elif args.command == "unchanged":
            count = unchanged(json.loads(_read(args.before)), json.loads(_read(args.after)))
            print(f"installed release unchanged: {count} workloads and pods")
        elif args.command == "agent-pods":
            _, pods = agent_pods(json.loads(_read(args.workloads)))
            digest = one_image_digest(pods)
            args.pods_out.write_text("".join(f"{name} {image_id}\n" for name, image_id in pods), encoding="utf-8")
            print(digest)
        elif args.command == "pod-images":
            record, verdict = pod_images(
                args.stage, args.namespace, json.loads(_read(args.workloads)), args.manifest.read_bytes(), args.archive,
                args.other_archive, None if args.same_as is None else json.loads(_read(args.same_as)), args.same_as_label)
            args.out.write_text(json.dumps(record, indent=2, sort_keys=True) + "\n", encoding="utf-8")
            if record["problems"]:
                raise CheckFailed("; ".join(record["problems"]))
            print(verdict)
        elif args.command == "smoke-check":
            smoke_passed(_read(args.log), args.namespace)
            print("smoke: /healthz ok and the search returned hits (airgap:smoke reported ACCEPTANCE CRITERIA PASSED)")
        elif args.command == "installed-facts":
            print(installed_facts(
                _read(args.before), _read(args.after), settings_values(args.settings_before.read_bytes()),
                settings_values(args.settings_after.read_bytes()), args.manifest.read_bytes(), args.base_sha,
                args.namespace))
    except NotSettled as exc:
        print(f"gap rehearsal check: not settled yet: {exc}", file=sys.stderr)
        return 3
    except CheckFailed as exc:
        print(f"gap rehearsal check failed: {exc}", file=sys.stderr)
        return 1
    except (OSError, ValueError, tarfile.TarError) as exc:
        print(f"gap rehearsal check failed: unreadable input ({type(exc).__name__})", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
