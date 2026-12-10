"""Stored-layout check, and going back to a retained generation: check, rollback --to.

Runs inside the agent pod (the Qdrant image has no Python; Qdrant is ClusterIP-only); rollback may
run on the host through a loopback port-forward. The running agent may be an earlier release, which
cannot import this release's package, so it is stdlib-only and repeats two id derivations that tests
pin to the package.
stdin's first line is the Qdrant key, never in argv or output: empty means the pod's read-only key
for `check`; rollback refuses an empty key. `check` prints `LAYOUT <code>`
(empty, ok, flat_legacy, rolled_back, unbound_alias; with --rules also rules_changed and no_contract;
unreadable exits 3). flat_legacy (release d53595e's plain collection) and rolled_back (the alias on its
kept copy) are refused by the caller: the stages that migrated them are retired
(docs/adr/0021-retire-flat-collection-migration.md).
`check --rules V` compares V, the deploying release's extraction-rules version, with the one the live
generation's representation manifest records: rules_changed (also printed: `LIVE <physical> <rules>`,
and `FORWARD <physical>` for each other generation the re-point accepts that records V: that
release's own generations, kept after going back) means that release's agent refuses the live
generation, so the new generation is built first, or the alias is pointed forward to a kept one.
`rollback --to PHYSICAL` re-points the alias at a retained generation it published (going back across
a rules change: docs/install_and_ops.md "What the re-embed means").
Output is fixed text, names and counts: never payloads, keys or upstream error text.
"""

from __future__ import annotations

import argparse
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
MANIFEST_PREFIX = "representation-manifest"
PUBLICATION_PREFIX = "publication-metadata"
BUILD_FIELDS = ("build_schema", "build_id", "logical_alias", "data_collection")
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

    def retrieve(self, name: str, point_id: str) -> dict | None:
        found = self.call(
            "POST", f"/collections/{_q(name)}/points",
            {"ids": [point_id], "with_payload": True, "with_vector": True}, allow_404=True,
        )
        return found[0] if found else None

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


def forward_generations(store: Qdrant, logical: str, rules: str) -> list[str]:
    """The kept generations, other than the live one, that the re-point accepts and whose manifest
    records `rules`: after going back, the deploying release's own published generations (more
    than one after a dense quantization change). Empty when anything is unreadable (the caller
    then names no re-point)."""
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
        return []
    return sorted(found)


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


# --- entry ------------------------------------------------------------------


def main(argv: list[str], stdin_key: str) -> int:
    parser = argparse.ArgumentParser(prog="legacy_layout.py")
    parser.add_argument("command", choices=("check", "rollback"))
    parser.add_argument("--collection", required=True)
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
    if args.command == "rollback" and args.to is None:
        print("FAIL: rollback takes --to <physical>", file=sys.stderr)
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
                for forward in forward_generations(store, args.collection, args.rules):
                    print(f"FORWARD {forward}")
            print(f"LAYOUT {code}")
        else:
            repoint(store, args.collection, args.to)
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
