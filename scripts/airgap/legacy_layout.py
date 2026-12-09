"""Stored-layout check and legacy-collection retirement: check, copy, retire, rollback.

Runs inside the agent pod (the Qdrant image has no Python; Qdrant is ClusterIP-only); rollback may
run on the host through a loopback port-forward. The old d53595e agent cannot import this release's
package, so it is stdlib-only and repeats two id derivations that tests pin to the package.
stdin's first line is the Qdrant key, never in argv or output: empty means the pod's read-only key
for `check`; copy, retire and rollback refuse an empty key. `check` prints `LAYOUT <code>`
(empty, ok, flat_legacy, rolled_back, unbound_alias; with --rules also rules_changed and no_contract;
unreadable exits 3); stages: docs/install_and_ops.md "Upgrade from a legacy flat collection".
`check --rules V` compares V, the deploying release's extraction-rules version, with the one the live
generation's representation manifest records: rules_changed (also printed: `LIVE <physical> <rules>`,
and `FORWARD <physical>` when exactly one other generation the re-point accepts records V: that
release's own generation, kept after going back) means that release's agent refuses the live
generation, so the new generation is built first, or the alias is pointed forward to the kept one.
`rollback --to PHYSICAL` re-points the alias at a retained generation it published (going back across
a rules change: docs/install_and_ops.md "What the re-embed means").
Output is fixed text, names and counts: never payloads, keys or upstream error text.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
import uuid

COMPLETIONS_SUFFIX = "__completions"
KEEP_SUFFIX = "_d53595e_keep"
RECORD_SUFFIX = "_d53595e_retire_record"
RECORD_TYPE = "legacy-retire-record"
MANIFEST_PREFIX = "representation-manifest"
PUBLICATION_PREFIX = "publication-metadata"
BUILD_FIELDS = ("build_schema", "build_id", "logical_alias", "data_collection")
PAGE = 256
CHECKSUM_RE = re.compile(r"[0-9a-f]{64}")
RUNBOOK = "docs/install_and_ops.md#upgrade-from-a-legacy-flat-collection-issue-1070"
EXIT_REFUSED = 4  # distinct from a failed kubectl exec (1)
EXIT_UNREADABLE = 3


class Refusal(Exception):
    """A fixed, operator-facing refusal (exit 4). Nothing further is changed."""


class Unreadable(Exception):
    """A transport or server failure (exit 3). Fixed text only."""


def manifest_point_id(completions: str) -> str:
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"{MANIFEST_PREFIX}|{completions}"))


def publication_point_id(completions: str) -> str:
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"{PUBLICATION_PREFIX}|{completions}"))


def ids_digest(ids: list[str]) -> str:
    return hashlib.sha256("\n".join(sorted(ids)).encode()).hexdigest()[:16]


class Qdrant:
    """Minimal REST client. Paths are built from validated names only."""

    def __init__(self, url: str, key: str, timeout: float = 120.0) -> None:
        self.url = url.rstrip("/")
        self.key = key
        self.timeout = timeout

    def call(self, method: str, path: str, body: object = None, *, allow_404: bool = False):
        data = None if body is None else json.dumps(body).encode()
        headers = {"Content-Type": "application/json"}
        if self.key:
            headers["api-key"] = self.key
        request = urllib.request.Request(self.url + path, data=data, method=method, headers=headers)
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                raw = response.read()
        except urllib.error.HTTPError as exc:
            if exc.code == 404 and allow_404:
                return None
            raise Unreadable(f"Qdrant {method} {_route(path)} returned HTTP {exc.code}") from None
        except (OSError, ValueError):
            raise Unreadable(f"Qdrant {method} {_route(path)} failed (transport)") from None
        try:
            return json.loads(raw or b"null").get("result")
        except (ValueError, AttributeError):
            raise Unreadable(f"Qdrant {method} {_route(path)} returned a malformed body") from None

    def aliases(self) -> dict[str, str]:
        result = self.call("GET", "/aliases") or {}
        return {a["alias_name"]: a["collection_name"] for a in result.get("aliases", [])}

    def exists(self, name: str) -> bool:
        # On Qdrant 1.19 `exists` is also true for an alias name: callers
        # read the aliases first and never take this alone as a collection.
        return bool((self.call("GET", f"/collections/{_q(name)}/exists") or {}).get("exists"))

    def info(self, name: str) -> dict:
        return self.call("GET", f"/collections/{_q(name)}") or {}

    def scroll(self, name: str, *, with_data: bool):
        offset = None
        while True:
            body: dict = {"limit": PAGE, "with_payload": with_data, "with_vector": with_data}
            if offset is not None:
                body["offset"] = offset
            page = self.call("POST", f"/collections/{_q(name)}/points/scroll", body) or {}
            yield from page.get("points", [])
            offset = page.get("next_page_offset")
            if offset is None:
                return

    def ids(self, name: str) -> list[str]:
        return [str(p["id"]) for p in self.scroll(name, with_data=False)]

    def retrieve(self, name: str, point_id: str) -> dict | None:
        found = self.call(
            "POST", f"/collections/{_q(name)}/points",
            {"ids": [point_id], "with_payload": True, "with_vector": True}, allow_404=True,
        )
        return found[0] if found else None

    def upsert(self, name: str, points: list[dict]) -> None:
        self.call("PUT", f"/collections/{_q(name)}/points?wait=true", {"points": points})

    def delete(self, name: str) -> None:
        self.call("DELETE", f"/collections/{_q(name)}?timeout=300")

    def snapshots(self, name: str) -> list[dict]:
        return self.call("GET", f"/collections/{_q(name)}/snapshots") or []

    def create_snapshot(self, name: str) -> dict:
        return self.call("POST", f"/collections/{_q(name)}/snapshots?wait=true") or {}


def _q(name: str) -> str:
    return urllib.parse.quote(name, safe="")


def _route(path: str) -> str:
    """The request route without the query, for fixed error text."""
    return path.split("?", 1)[0]


# --- check ------------------------------------------------------------------


def live_rules(store: Qdrant, control: str) -> str | None:
    """The extraction-rules version the generation's manifest records; None when the manifest is
    absent or unreadable (the serving gate rates such a generation legacy and refuses it)."""
    record = store.retrieve(control, manifest_point_id(control))
    payload = (record or {}).get("payload") or {}
    manifest = payload.get("manifest") if payload.get("record_type") == MANIFEST_PREFIX else None
    rules = manifest.get("extraction_rules") if isinstance(manifest, dict) else None
    return rules if isinstance(rules, str) and rules else None


def classify(store: Qdrant, logical: str, rules: str | None = None) -> str:
    """The deploy/validate preflight rule (mirrors qdrant_io.live_collection_from
    plus the serving build-binding gate). Aliases are read first. With `rules`, a bound
    generation is also held to the deploying release's extraction-rules version."""
    aliases = store.aliases()
    if logical in aliases:
        if aliases[logical] == logical + KEEP_SUFFIX:
            return "rolled_back"
        control = aliases[logical] + COMPLETIONS_SUFFIX
        record = store.retrieve(control, publication_point_id(control))
        payload = (record or {}).get("payload") or {}
        if payload.get("record_type") != PUBLICATION_PREFIX or not set(BUILD_FIELDS) & set(payload):
            return "unbound_alias"
        if rules is not None:
            stored = live_rules(store, control)
            if stored is None:
                return "no_contract"
            if stored != rules:
                return "rules_changed"
        return "ok"
    return "flat_legacy" if store.exists(logical) else "empty"


# --- retire -----------------------------------------------------------------


def _creation_body(info: dict) -> dict:
    config = info.get("config") or {}
    params = dict(config.get("params") or {})
    if params.get("sharding_method") == "custom":
        raise Refusal("E_RETIRE_CUSTOM_SHARDING: the legacy collection uses custom sharding; not supported here")
    body = {k: params[k] for k in (
        "vectors", "sparse_vectors", "shard_number", "replication_factor",
        "write_consistency_factor", "on_disk_payload",
    ) if params.get(k) is not None}
    for key in ("hnsw_config", "quantization_config"):
        if config.get(key) is not None:
            body[key] = config[key]
    return body


def _same_shape(source: dict, copy: dict) -> bool:
    params = lambda i: (i.get("config") or {}).get("params") or {}
    return all(params(source).get(k) == params(copy).get(k) for k in ("vectors", "sparse_vectors"))


def preserve(store: Qdrant, source: str, copy: str, extra_ids: frozenset[str] = frozenset()) -> int:
    """Points-API copy source -> copy, verified by exact id sets. Resumes a
    partial copy (ids(copy) - extra must be a subset of ids(source)); any
    other existing copy is refused, never overwritten or deleted."""
    source_info = store.info(source)
    if store.exists(copy):
        if not _same_shape(source_info, store.info(copy)):
            raise Refusal(f"E_RETIRE_KEEP_MISMATCH: {copy} exists with a different vector shape; inspect it")
        present = set(store.ids(copy)) - extra_ids
        if not present <= set(store.ids(source)):
            raise Refusal(f"E_RETIRE_KEEP_MISMATCH: {copy} holds points that {source} does not; inspect it")
    else:
        store.call("PUT", f"/collections/{_q(copy)}", _creation_body(source_info))
        for field, schema in sorted((source_info.get("payload_schema") or {}).items()):
            field_schema = schema.get("params") or schema.get("data_type")
            store.call("PUT", f"/collections/{_q(copy)}/index?wait=true",
                       {"field_name": field, "field_schema": field_schema})
    batch: list[dict] = []
    for point in store.scroll(source, with_data=True):
        batch.append({"id": point["id"], "vector": point.get("vector") or {}, "payload": point.get("payload") or {}})
        if len(batch) >= PAGE:
            store.upsert(copy, batch)
            batch = []
    if batch:
        store.upsert(copy, batch)
    return verify_copy(store, source, copy, extra_ids)


def verify_copy(store: Qdrant, source: str, copy: str, extra_ids: frozenset[str] = frozenset()) -> int:
    source_ids = store.ids(source)
    if set(store.ids(copy)) - extra_ids != set(source_ids):
        raise Refusal(f"E_RETIRE_COPY_UNVERIFIED: {copy} does not hold exactly the points of {source}; nothing deleted")
    return len(source_ids)


def rekey_manifest(store: Qdrant, legacy_control: str, keep_control: str) -> None:
    """Copy the d53595e representation manifest to the id derived from the
    kept control's name, verbatim (payload and vector): the d53595e agent
    then rates the kept generation `compatible`, not `legacy`."""
    target_id = manifest_point_id(keep_control)
    if store.retrieve(keep_control, target_id) is not None:
        return
    record = store.retrieve(keep_control, manifest_point_id(legacy_control))
    if record is None:
        raise Refusal(f"E_RETIRE_NO_MANIFEST: {legacy_control} has no representation manifest; nothing deleted")
    store.upsert(keep_control, [{"id": target_id, "vector": record.get("vector") or {},
                                 "payload": record.get("payload") or {}}])
    if store.retrieve(keep_control, target_id) is None:
        raise Refusal(f"E_RETIRE_NO_MANIFEST: the re-keyed manifest is not readable in {keep_control}")


def _valid_snapshot(entry: dict) -> bool:
    return (isinstance(entry.get("size"), int) and entry["size"] > 0
            and isinstance(entry.get("checksum"), str) and bool(CHECKSUM_RE.fullmatch(entry["checksum"])))


def _listed(peer: Qdrant, name: str, snapshot: str) -> dict | None:
    match = [s for s in peer.snapshots(name) if s.get("name") == snapshot]
    return match[0] if match and _valid_snapshot(match[0]) else None


# The run record: one point in a small collection R (never in KC, which stays
# a faithful copy). It names the snapshots THIS retire created, each bound to
# the snapshotted collection's point count and id digest.


def _record_id(logical: str) -> str:
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"{RECORD_TYPE}|{logical}"))


def read_record(store: Qdrant, logical: str) -> dict[str, dict]:
    record = logical + RECORD_SUFFIX
    if not store.exists(record):
        return {}
    point = store.retrieve(record, _record_id(logical))
    payload = (point or {}).get("payload") or {}
    if payload.get("record_type") != RECORD_TYPE or payload.get("logical") != logical:
        return {}
    return {f"{e['peer']}|{e['collection']}": e for e in payload.get("snapshots", [])
            if isinstance(e, dict) and {"peer", "collection", "name"} <= set(e)}


def write_record(store: Qdrant, logical: str, entries: dict[str, dict], replication: int) -> None:
    record = logical + RECORD_SUFFIX
    if not store.exists(record):
        store.call("PUT", f"/collections/{_q(record)}", {
            "vectors": {"size": 1, "distance": "Dot"}, "shard_number": 1,
            "replication_factor": replication, "write_consistency_factor": 1,
        })
    store.upsert(record, [{"id": _record_id(logical), "vector": [1.0], "payload": {
        "record_type": RECORD_TYPE, "logical": logical,
        "snapshots": [entries[k] for k in sorted(entries)],
    }}])
    if read_record(store, logical) != entries:
        raise Refusal("E_RETIRE_RECORD: the run record did not read back; nothing deleted")


def bound_snapshot(store: Qdrant, peer: Qdrant, peer_url: str, name: str,
                   binding: tuple[int, str], entries: dict[str, dict]) -> tuple[dict, bool]:
    """This run's verified snapshot of `name` on `peer`: reuse only the one the run record names
    whose listed checksum, size and binding still match, else create one with the id set unchanged
    across it. Qdrant lists older snapshots under the same name; those are never used."""
    points, digest = binding
    recorded = entries.get(f"{peer_url}|{name}")
    if recorded and recorded.get("points") == points and recorded.get("ids_digest") == digest:
        listed = _listed(peer, name, recorded["name"])
        if listed and listed["checksum"] == recorded.get("checksum") and listed["size"] == recorded.get("size"):
            return recorded, False
    created = peer.create_snapshot(name)
    listed = _listed(peer, name, created.get("name") or "")
    if listed is None or (created.get("checksum") and created["checksum"] != listed["checksum"]):
        raise Refusal(f"E_RETIRE_SNAPSHOT_UNVERIFIED: this run's snapshot of {name} is not listed "
                      "with a size and checksum; nothing deleted")
    after = store.ids(name)
    if (len(after), ids_digest(after)) != binding:
        raise Refusal(f"E_RETIRE_SNAPSHOT_UNBOUND: {name} changed while it was snapshotted; "
                      "freeze ingest and re-run; nothing deleted")
    entry = {"peer": peer_url, "collection": name, "name": listed["name"], "size": listed["size"],
             "checksum": listed["checksum"], "creation_time": listed.get("creation_time") or "",
             "points": points, "ids_digest": digest}
    return entry, True


def _refuse_alias_conflicts(aliases: dict[str, str], names: tuple[str, ...]) -> None:
    for name in names:
        if name in aliases:
            raise Refusal(f"E_RETIRE_ALIAS_CONFLICT: {name} is an alias; never deleted or copied by name")
    targeted = sorted(alias for alias, target in aliases.items() if target in names[:2])
    if targeted:
        raise Refusal("E_RETIRE_ALIAS_CONFLICT: the legacy pair is the target of an alias "
                      f"({', '.join(targeted)}); it is a published generation, not the legacy layout")


def _kept(store: Qdrant, keep: str, keep_control: str) -> bool:
    return (store.exists(keep) and store.exists(keep_control)
            and store.retrieve(keep_control, manifest_point_id(keep_control)) is not None)


def _names(logical: str) -> tuple[str, str, str, str, str]:
    keep = logical + KEEP_SUFFIX
    return (logical, logical + COMPLETIONS_SUFFIX, keep, keep + COMPLETIONS_SUFFIX,
            logical + RECORD_SUFFIX)


def copy_stage(store: Qdrant, logical: str, out=print) -> None:
    """Stage 1, safe while d53595e serves: K/KC verified and re-keyed. No delete."""
    _, control, keep, keep_control, record = _names(logical)
    aliases = store.aliases()
    if logical in aliases:
        out(f"STATE published: alias {logical} -> {aliases[logical]}; nothing to copy")
        return
    _refuse_alias_conflicts(aliases, (logical, control, keep, keep_control, record))
    if not store.exists(logical):
        if _kept(store, keep, keep_control):
            out(f"STATE retired: {logical} is already gone and {keep} is kept; nothing to copy")
            return
        raise Refusal(f"E_RETIRE_NOTHING_TO_COPY: {logical} does not exist; nothing to copy")
    if not store.exists(control):
        raise Refusal(f"E_RETIRE_PAIR_INCOMPLETE: {logical} exists without {control}; not a d53595e layout, inspect it")
    count = preserve(store, logical, keep)
    out(f"KEPT {keep}: {count} points, ids {ids_digest(store.ids(keep))} (verified equal to {logical})")
    preserve(store, control, keep_control, frozenset({manifest_point_id(keep_control)}))
    rekey_manifest(store, control, keep_control)
    out(f"KEPT {keep_control}: verified equal to {control}; manifest re-keyed")
    out(f"STATE copied: {logical} untouched and still serving; in the window run --stage retire")


def retire_stage(store: Qdrant, peers: list[tuple[str, Qdrant]], logical: str, *,
                 no_keep_ok: bool, out=print) -> None:
    """Stage 2, the maintenance window: this run's bound snapshots, then delete."""
    _, control, keep, keep_control, record = _names(logical)
    extra = frozenset({manifest_point_id(keep_control)})
    aliases = store.aliases()
    if aliases.get(logical) == keep:
        # The rolled-back state: unpoint L (the kept copy stays) so this
        # release can publish L again.
        if store.call("POST", "/collections/aliases",
                      {"actions": [{"delete_alias": {"alias_name": logical}}]}) is not True:
            raise Unreadable("Qdrant alias update was not acknowledged")
        out(f"UNPOINTED alias {logical} (it pointed at the kept copy {keep}, which stays)")
        aliases = store.aliases()
    if logical in aliases:
        out(f"STATE published: alias {logical} -> {aliases[logical]}; nothing to retire (an alias is never deleted)")
        return
    _refuse_alias_conflicts(aliases, (logical, control, keep, keep_control, record))
    if not store.exists(logical):
        if not store.exists(keep):
            if no_keep_ok:
                out(f"STATE empty: no {logical} and no kept copy; nothing to retire (--no-keep-ok)")
                return
            raise Refusal(f"E_RETIRE_NOTHING_KEPT: {logical} does not exist and no kept copy {keep} exists, "
                          "so no rollback data exists; re-run with --no-keep-ok to accept that")
        if not _kept(store, keep, keep_control):
            raise Refusal(f"E_RETIRE_KEEP_INCOMPLETE: {logical} is gone but {keep}/{keep_control} is incomplete; inspect it")
        if store.exists(control):
            # Crash between the two deletes: the control's snapshot must be
            # this run's, still bound to it, before it goes too.
            verify_copy(store, control, keep_control, extra)
            entries = read_record(store, logical)
            ids = store.ids(control)
            for url, _peer in peers:
                entry = entries.get(f"{url}|{control}")
                if not entry or (entry.get("points"), entry.get("ids_digest")) != (len(ids), ids_digest(ids)):
                    raise Refusal(f"E_RETIRE_SNAPSHOT_UNBOUND: no recorded snapshot of {control} on {url} "
                                  "matches it; nothing deleted, inspect it")
            store.delete(control)
        _report(store, logical, out)
        return
    if not store.exists(control):
        raise Refusal(f"E_RETIRE_PAIR_INCOMPLETE: {logical} exists without {control}; not a d53595e layout, inspect it")
    if not _kept(store, keep, keep_control):
        raise Refusal(f"E_RETIRE_NOT_COPIED: no verified kept copy {keep}; run --stage copy first; nothing deleted")
    verify_copy(store, logical, keep)
    verify_copy(store, control, keep_control, extra)
    bindings = {}
    for name in (logical, control):
        ids = store.ids(name)
        bindings[name] = (len(ids), ids_digest(ids))
    replication = int(((store.info(logical).get("config") or {}).get("params") or {}).get("replication_factor") or 1)
    entries = read_record(store, logical)
    for index, (url, peer) in enumerate(peers):
        for name in (logical, control):
            entry, created = bound_snapshot(store, peer, url, name, bindings[name], entries)
            if created:
                entries[f"{url}|{name}"] = entry
                write_record(store, logical, entries, replication)
            out(f"SNAPSHOT peer {index} {name}: {entry['name']} size {entry['size']} sha256 {entry['checksum']} "
                f"({entry['points']} points, ids {entry['ids_digest']}{', created by this run' if created else ', recorded'})")
    # Immediately before the deletes, re-observe: no alias took the name,
    # the kept copies still equal the sources, and the sources still equal
    # what every recorded snapshot is bound to.
    _refuse_alias_conflicts(store.aliases(), (logical, control, keep, keep_control, record))
    verify_copy(store, logical, keep)
    verify_copy(store, control, keep_control, extra)
    if not _kept(store, keep, keep_control):
        raise Refusal(f"E_RETIRE_KEEP_INCOMPLETE: {keep_control} lost its re-keyed manifest; nothing deleted")
    for name in (logical, control):
        ids = store.ids(name)
        if (len(ids), ids_digest(ids)) != bindings[name]:
            raise Refusal(f"E_RETIRE_SNAPSHOT_UNBOUND: {name} changed after its snapshot; re-run; nothing deleted")
    store.delete(logical)
    store.delete(control)
    _report(store, logical, out)


def _report(store: Qdrant, logical: str, out) -> None:
    _, control, keep, keep_control, record = _names(logical)
    if logical in store.aliases() or store.exists(logical) or store.exists(control):
        raise Refusal(f"E_RETIRE_NOT_CONVERGED: {logical} or its control still exists; re-run")
    ids = store.ids(keep)
    out(f"STATE retired: {logical} and {control} deleted; "
        f"kept {keep} ({len(ids)} points, ids {ids_digest(ids)}) and {keep_control}")
    for _key, entry in sorted(read_record(store, logical).items()):
        out(f"RECORDED snapshot {entry['collection']} on {entry['peer']}: {entry['name']} "
            f"sha256 {entry.get('checksum')} ({entry.get('points')} points)")
    out(f"RECORD {record} keeps these snapshot names after the collections are gone")
    out(f"ROLLBACK fast: retire_legacy.sh --rollback --confirm {logical} "
        f"(one alias call: {logical} -> {keep}; works through a port-forward, see the runbook)")
    out(f"ROLLBACK snapshot: PUT /collections/{logical}/snapshots/recover "
        f'{{"location": "file:///qdrant/snapshots/{logical}/<SNAPSHOT>", "priority": "snapshot"}} '
        "on the peer that holds it, after deleting the alias (node-local, unqualified for 6/3/2)")
    out(f"RUNBOOK {RUNBOOK}")


def build_alias_names(logical: str, build_id: str) -> tuple[str, str]:
    """The two immutable aliases a publication creates at its switch (mirrors the package's
    build.build_aliases; pinned by tests). A held or interrupted build has neither."""
    data = f"{logical}__build_{uuid.UUID(build_id)}"
    return data, data + COMPLETIONS_SUFFIX


def repoint_refusal(store: Qdrant, logical: str, target: str, aliases: dict[str, str]) -> str | None:
    """Why `target` is not a generation `logical` may be re-pointed to, or None when it is: its
    publication record names both, it has its build identity and both build aliases (it served),
    and a readable representation manifest. Read-only."""
    control = target + COMPLETIONS_SUFFIX
    record = store.retrieve(control, publication_point_id(control)) if store.exists(control) else None
    payload = (record or {}).get("payload") or {}
    if (payload.get("record_type") != PUBLICATION_PREFIX or payload.get("logical_alias") != logical
            or payload.get("data_collection") != target):
        return f"E_REPOINT_TARGET: {target} is not a generation published under {logical}; nothing changed"
    build_id = payload.get("build_id")
    try:
        canonical = isinstance(build_id, str) and str(uuid.UUID(build_id)) == build_id
    except ValueError:
        canonical = False
    if not canonical or not isinstance(build_id, str):
        return f"E_REPOINT_TARGET: {target} has no build identity; nothing changed"
    data_alias, control_alias = build_alias_names(logical, build_id)
    if data_alias not in aliases and control_alias not in aliases:
        return (
            f"E_REPOINT_NOT_PUBLISHED: {target} was built but never switched to (a held or interrupted "
            "build): going back takes a generation that served. Nothing changed. To switch to it, run the "
            "ingest of the release that built it again without INGEST_HOLD_BEFORE_SWITCH (the short step: "
            'docs/install_and_ops.md "Upgrade across a rules change")')
    if aliases.get(data_alias) != target or aliases.get(control_alias) != control:
        return f"E_REPOINT_TARGET: the build aliases of {target} name another collection; nothing changed"
    if live_rules(store, control) is None:
        return f"E_REPOINT_NO_CONTRACT: {target} has no readable representation manifest; nothing changed"
    return None


def forward_generation(store: Qdrant, logical: str, rules: str) -> str | None:
    """The one kept generation, other than the live one, that the re-point accepts and whose
    manifest records `rules`: after going back, the deploying release's own published generation.
    None for none, several, or anything unreadable (the caller then names no re-point)."""
    try:
        aliases = store.aliases()
        live = aliases.get(logical)
        prefix = logical + "__build_"
        found = set()
        for name, target in sorted(aliases.items()):
            if not name.startswith(prefix) or name.endswith(COMPLETIONS_SUFFIX) or target in (live, None):
                continue
            if (repoint_refusal(store, logical, target, aliases) is None
                    and live_rules(store, target + COMPLETIONS_SUFFIX) == rules):
                found.add(target)
    except (Refusal, Unreadable):
        return None
    return found.pop() if len(found) == 1 else None


def repoint(store: Qdrant, logical: str, target: str) -> None:
    """One atomic alias call: `logical` -> `target`, a retained generation this alias published
    (its publication record names both) with a readable manifest. The generation the alias leaves
    is kept; nothing is deleted."""
    aliases = store.aliases()
    if aliases.get(logical) == target:
        print(f"STATE re-pointed: alias {logical} -> {target} already")
        return
    if logical not in aliases:
        raise Refusal(f"E_REPOINT_NO_ALIAS: {logical} is not an alias; nothing changed")
    if target in aliases:
        raise Refusal(f"E_REPOINT_TARGET: {target} is an alias, not a generation; nothing changed")
    refusal = repoint_refusal(store, logical, target, aliases)
    if refusal is not None:
        raise Refusal(refusal)
    actions = [{"delete_alias": {"alias_name": logical}},
               {"create_alias": {"collection_name": target, "alias_name": logical}}]
    if store.call("POST", "/collections/aliases", {"actions": actions}) is not True:
        raise Unreadable("Qdrant alias update was not acknowledged")
    if store.aliases().get(logical) != target:
        raise Refusal(f"E_ROLLBACK_NOT_CONVERGED: alias {logical} does not point at {target}")
    print(f"STATE re-pointed: alias {logical} -> {target} (was {aliases[logical]}, kept)")


def rollback(store: Qdrant, logical: str) -> None:
    _, _, keep, keep_control, _ = _names(logical)
    aliases = store.aliases()
    if aliases.get(logical) == keep:
        print(f"STATE rolled back: alias {logical} -> {keep} already")
        return
    if not _kept(store, keep, keep_control):
        raise Refusal(f"E_ROLLBACK_NO_KEEP: {keep}/{keep_control} with the re-keyed manifest is missing; no fast rollback")
    if logical not in aliases and store.exists(logical):
        raise Refusal(f"E_ROLLBACK_NAME_TAKEN: {logical} is a collection, not an alias; nothing changed")
    actions: list[dict] = []
    if logical in aliases:
        actions.append({"delete_alias": {"alias_name": logical}})
    actions.append({"create_alias": {"collection_name": keep, "alias_name": logical}})
    if store.call("POST", "/collections/aliases", {"actions": actions}) is not True:
        raise Unreadable("Qdrant alias update was not acknowledged")
    if store.aliases().get(logical) != keep:
        raise Refusal(f"E_ROLLBACK_NOT_CONVERGED: alias {logical} does not point at {keep}")
    previous = f" (was {aliases[logical]}, kept)" if logical in aliases else ""
    print(f"STATE rolled back: alias {logical} -> {keep}{previous}")


# --- entry ------------------------------------------------------------------


def main(argv: list[str], stdin_key: str) -> int:
    parser = argparse.ArgumentParser(prog="legacy_layout.py")
    parser.add_argument("command", choices=("check", "copy", "retire", "rollback"))
    parser.add_argument("--collection", required=True)
    parser.add_argument("--peer-url", action="append", default=[])
    parser.add_argument("--no-keep-ok", action="store_true")
    parser.add_argument("--rules", default=None)
    parser.add_argument("--to", default=None)
    args = parser.parse_args(argv)
    names = [args.collection] + ([args.to] if args.to is not None else [])
    if not all(re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,200}", name) for name in names):
        print("FAIL: invalid collection name", file=sys.stderr)
        return EXIT_REFUSED
    if (args.rules is not None and (args.command != "check" or not re.fullmatch(r"[0-9a-f]{16}", args.rules))) or (
            args.to is not None and args.command != "rollback"):
        print("FAIL: --rules takes a 16-hex rules version with check; --to goes with rollback", file=sys.stderr)
        return EXIT_REFUSED
    url = os.environ.get("QDRANT_URL", "")
    if not url:
        print("FAIL: QDRANT_URL is not set in this pod", file=sys.stderr)
        return EXIT_UNREADABLE
    if args.command == "check":
        key = stdin_key or os.environ.get("QDRANT_API_KEY", "")
    else:
        key = stdin_key
        if not key:
            print("FAIL: the writer key did not arrive on stdin", file=sys.stderr)
            return EXIT_REFUSED
    store = Qdrant(url, key)
    try:
        if args.command == "check":
            code = classify(store, args.collection, args.rules)
            if code == "rules_changed":
                physical = store.aliases()[args.collection]
                print(f"LIVE {physical} {live_rules(store, physical + COMPLETIONS_SUFFIX)}")
                forward = forward_generation(store, args.collection, args.rules)
                if forward is not None:
                    print(f"FORWARD {forward}")
            print(f"LAYOUT {code}")
        elif args.command == "copy":
            copy_stage(store, args.collection)
        elif args.command == "retire":
            peers = [(u, Qdrant(u, key)) for u in args.peer_url] or [(url, store)]
            retire_stage(store, peers, args.collection, no_keep_ok=args.no_keep_ok)
        elif args.to is not None:
            repoint(store, args.collection, args.to)
        else:
            rollback(store, args.collection)
    except Refusal as exc:
        print(f"FAIL: {exc}", file=sys.stderr)
        return EXIT_REFUSED
    except Unreadable as exc:
        if args.command == "check":
            print("LAYOUT unreadable")
        print(f"FAIL: {exc}", file=sys.stderr)
        return EXIT_UNREADABLE
    return 0


if __name__ == "__main__":
    _key = globals().get("QDRANT_KEY_FROM_STDIN")
    if _key is None:
        _key = sys.stdin.readline().rstrip("\n") if not sys.stdin.isatty() else ""
    sys.exit(main(sys.argv[1:], _key))
