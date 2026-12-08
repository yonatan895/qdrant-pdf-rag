"""scripts/airgap/prove.sh: one read-only command says whether the applied release is serving.

Hermetic: a real git checkout and a real signed MANIFEST in a temporary tree, a registry and a
client stand-in. The client runs the real pod-side listing program (it arrives on stdin) over a
stand-in for the pod's /app, and the real smoke.sh runs unchanged.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from tests.helpers_airgap import (
    REPO,
    connected_checkout,
    copy_gap_tools,
    make_bin_tree,
    release_anchor,
    release_identity,
    run_sh,
    sha256_bytes,
    system_path,
    write_signed_manifest,
    write_stub,
)

GIT_ENV = {
    **{k: v for k, v in os.environ.items() if not k.startswith("GIT_")},
    "GIT_AUTHOR_NAME": "Prove Tester", "GIT_AUTHOR_EMAIL": "prove@example.invalid",
    "GIT_COMMITTER_NAME": "Prove Tester", "GIT_COMMITTER_EMAIL": "prove@example.invalid",
    "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_SYSTEM": os.devnull,
}
# The release commit: what git tracks. scripts/ci is excluded from the image by .dockerignore.
TRACKED: dict[str, tuple[int, bytes]] = {
    ".dockerignore": (0o644, b"**/__pycache__\nscripts/ci\n"),
    "src/pkg/__init__.py": (0o644, b""),
    "src/pkg/mod.py": (0o644, b"X = 1\n"),
    "scripts/run.sh": (0o755, b"#!/bin/sh\ntrue\n"),
    "scripts/ci/lane.sh": (0o755, b"#!/bin/sh\necho ci\n"),
}
# What the image of that commit holds under /app, written by hand: (mode, bytes), None = directory.
SERVED: dict[str, tuple[int, bytes] | None] = {
    "app/src": None,
    "app/src/pkg": None,
    "app/src/pkg/__init__.py": (0o644, b""),
    "app/src/pkg/mod.py": (0o644, b"X = 1\n"),
    "app/scripts": None,
    "app/scripts/run.sh": (0o755, b"#!/bin/sh\ntrue\n"),
}
SERVED_FILES = 3
REGISTRY = "reg.internal"
REFS = {
    "qdrant": f"{REGISTRY}/qdrant/qdrant:v1.19.2-unprivileged",
    "agent": f"{REGISTRY}/qdrant-pdf-rag-agent:{{sha}}",
    "ingest": f"{REGISTRY}/qdrant-pdf-rag-ingest:{{sha}}",
    "openobserve": f"{REGISTRY}/openobserve/openobserve:v1.1.2",
}
# role -> (kind, workload name, container, image role)
WORKLOADS = {
    "qdrant": ("StatefulSet", "qdrant", "qdrant", "qdrant"),
    "agent": ("Deployment", "rag-agent", "agent", "agent"),
    "openobserve": ("Deployment", "openobserve", "openobserve", "openobserve"),
    "feedback": ("StatefulSet", "rag-feedback", "feedback", "agent"),
    "zos_bridge": ("Deployment", "rag-mcp-ftp", "bridge", "agent"),
}

STUB_KC = r"""#!/bin/sh
printf '%s\n' "$*" >> "$KC_LOG"
case "$*" in
  *'get deployments,statefulsets,replicasets,pods -o json'*)
    cat "$PODS_FILE" ;;
  *'exec -i deploy/rag-agent -c agent -- python3 -I - list')
    case "${LIST_MODE:-}" in
      absent) echo 'Error from server (NotFound): deployments.apps "rag-agent" not found' >&2; exit 1 ;;
      cut) python3 -I - list "$POD_ROOT" | sed -n '1,3p' ;;
      *) exec python3 -I - list "$POD_ROOT" ;;
    esac ;;
  *'exec deploy/rag-agent -- python3 /app/scripts/probe_gateway.py --max-tokens '*)
    [ "${PROBE_FAIL:-}" != 1 ] || { echo 'GATEWAY PROBE FAILED'; exit 1; }
    echo 'GATEWAY PROBE PASSED' ;;
  *'get secret openobserve-credentials '*)
    printf 'dGVzdA==' ;;
  *trace_arrival*)
    cat > /dev/null ;;
  *)
    content=$(cat)
    case "$content" in
      *healthz*) exit "${HEALTH_EXIT:-0}" ;;
      *v1/search*) exit "${SEARCH_EXIT:-0}" ;;
    esac ;;
esac
exit 0
"""

STUB_SKOPEO = r"""#!/bin/sh
printf '%s\n' "$*" >> "$SKOPEO_LOG"
[ "$1" = inspect ] || exit 0
for a in "$@"; do case "$a" in docker://*) ref="${a#docker://}" ;; esac; done
f="$SKOPEO_REGISTRY/$(printf '%s' "$ref" | tr '/:@' '___').raw"
[ -f "$f" ] || { echo "manifest unknown" >&2; exit 1; }
cat "$f"
"""


def _git(root: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(root), *args], env=GIT_ENV, capture_output=True,
                          check=True).stdout.decode().strip()


def _digest(text: str) -> str:
    return "sha256:" + sha256_bytes(text.encode())


def _registry_manifest(role: str, config: str | None = None) -> bytes:
    body = {
        "schemaVersion": 2,
        "mediaType": "application/vnd.docker.distribution.manifest.v2+json",
        "config": {"digest": config or _digest(f"config-{role}"), "size": 7},
        "layers": [{"digest": _digest(f"layer-{role}"), "size": 9}],
    }
    return json.dumps(body, separators=(",", ":")).encode() + b"\n"


class Site:
    """A release workspace with the release loaded and deployed, as the stand-ins show it."""

    def __init__(self, root: Path) -> None:
        self.root = root
        make_bin_tree(root, ["common.sh", "prove.sh", "smoke.sh", "code_tree.py", "image_identity.sh",
                             "image_manifest.py", "check_pod_images.py", "preflight.sh"])
        copy_gap_tools(root)
        for name in ("kubectl", "oc"):
            write_stub(root / "bin" / name, STUB_KC)
        write_stub(root / "bin" / "skopeo", STUB_SKOPEO)
        _git(root, "init", "-q", "-b", "main")
        for rel, (mode, data) in TRACKED.items():
            path = root / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
            path.chmod(mode)
            _git(root, "add", "--", rel)
        _git(root, "commit", "-q", "-m", "release")
        self.sha = _git(root, "rev-parse", "HEAD")
        self.refs = {role: ref.format(sha=self.sha) for role, ref in REFS.items()}
        self.pod = root / "pod"
        self.serve(SERVED)
        self.digests: dict[str, str] = {}
        (root / "registry").mkdir()
        for role in REFS:
            self.push(role, _registry_manifest(role))
        self.manifest()
        self.deploy(("qdrant", "agent"))

    def serve(self, tree: dict[str, tuple[int, bytes] | None]) -> None:
        shutil.rmtree(self.pod, ignore_errors=True)
        for rel, spec in tree.items():
            path = self.pod / rel
            if spec is None:
                path.mkdir(parents=True, exist_ok=True)
                continue
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(spec[1])
            path.chmod(spec[0])

    def push(self, role: str, raw: bytes | None) -> None:
        target = self.root / "registry" / (re.sub(r"[/:@]", "_", self.refs[role]) + ".raw")
        if raw is None:
            target.unlink()
            return
        target.write_bytes(raw)
        self.digests[role] = "sha256:" + sha256_bytes(raw)

    def manifest(self) -> None:
        lines = [f"sha: {self.sha}", *(f"{role}_config_digest: {_digest(f'config-{role}')}" for role in REFS)]
        write_signed_manifest(self.root / "dist", "\n".join(lines) + "\n")

    def deploy(self, roles: tuple[str, ...], **running: str | None) -> None:
        """Workloads and pods for roles; running[role] replaces the digest its pods report
        (None: the workload has no pod)."""
        items: list[dict] = []
        for role in roles:
            kind, name, container, image = WORKLOADS[role]
            repo = self.refs[image].rsplit(":", 1)[0]
            spec = {"containers": [{"name": container, "image": f"{repo}:tag"}]}
            uid = f"{role}-workload"
            items.append({
                "kind": kind,
                "metadata": {"name": name, "namespace": "ns", "uid": uid,
                             "annotations": {"deployment.kubernetes.io/revision": "2"}},
                "spec": {"replicas": 1, "selector": {"matchLabels": {"app": name}}, "template": {"spec": spec}},
                "status": {"updateRevision": "current"},
            })
            owner_kind = kind
            if kind == "Deployment":
                owner_kind, uid = "ReplicaSet", f"{role}-rs"
                items.append({"kind": "ReplicaSet", "metadata": {
                    "name": uid, "namespace": "ns", "uid": uid,
                    "annotations": {"deployment.kubernetes.io/revision": "2"},
                    "ownerReferences": [{"kind": kind, "uid": f"{role}-workload", "controller": True}]}})
            digest = running.get(role, self.digests[image])
            if digest is None:
                continue
            items.append({
                "kind": "Pod",
                "metadata": {"name": f"{role}-0", "namespace": "ns",
                             "labels": {"app": name, "controller-revision-hash": "current"},
                             "ownerReferences": [{"kind": owner_kind, "uid": uid, "controller": True}]},
                "spec": spec,
                "status": {"phase": "Running",
                           "containerStatuses": [{"name": container, "imageID": f"{repo}@{digest}"}]},
            })
        (self.root / "pods.json").write_text(json.dumps({"items": items}), encoding="utf-8")

    def env(self, **extra: str) -> dict[str, str]:
        return {
            "PATH": system_path(self.root / "bin"),
            "KC_LOG": str(self.root / "kc.log"), "SKOPEO_LOG": str(self.root / "skopeo.log"),
            "SKOPEO_REGISTRY": str(self.root / "registry"), "PODS_FILE": str(self.root / "pods.json"),
            "POD_ROOT": str(self.pod),
            "IMAGE_SHA": self.sha, "INTERNAL_REGISTRY": REGISTRY, "NAMESPACE": "ns", "STORAGE_CLASS": "standard",
            "OPENWEBUI_ENABLED": "false", "OTEL_EXPORTER_OTLP_ENDPOINT": "off", "QUERY": "IEA500I test",
            "SNEAKERNET_TRUSTED_PUB": str(release_anchor()),
            **extra,
        }

    def run(self, script: str = "prove.sh", **extra: str):
        for name in ("kc.log", "skopeo.log"):
            (self.root / name).unlink(missing_ok=True)
        return run_sh(self.root / "scripts" / "airgap" / script, self.env(**extra), self.root)

    def calls(self, name: str = "kc.log") -> list[str]:
        log = self.root / name
        return log.read_text(encoding="utf-8").splitlines() if log.exists() else []


@pytest.fixture
def site(tmp_path: Path) -> Site:
    return Site(tmp_path)


def served_tree_hash(tree: dict[str, tuple[int, bytes] | None]) -> str:
    """The documented tree hash, computed here from the hand-written tree."""
    lines = []
    for path in sorted(tree):
        spec = tree[path]
        if spec is None:
            lines.append(f"{path}\tdir\t-\t-\n")
        else:
            lines.append(f"{path}\tfile\t{'x' if spec[0] & 0o100 else '-'}\t{hashlib.sha256(spec[1]).hexdigest()}\n")
    return hashlib.sha256("".join(lines).encode()).hexdigest()


def _refused(result, check: str, *messages: str) -> None:
    assert result.returncode != 0, result.stdout
    for message in messages:
        assert message in result.stderr + result.stdout, result.stderr
    assert result.stderr.rstrip().splitlines()[-1] == f"NOT PROVED: stopped at {check}"
    assert "PROVED " not in result.stdout


def test_a_deployed_release_is_proved_with_one_line_and_a_receipt_of_hashes(site: Site) -> None:
    result = site.run()
    assert result.returncode == 0, result.stderr
    out = result.stdout.splitlines()
    code = served_tree_hash(SERVED)
    start = out.index(f"PROVED {site.sha} {release_identity(site.root / 'dist')} code={code}")
    receipt = out[start + 1:]
    assert receipt[:6] == [
        f"receipt: commit {site.sha}",
        f"receipt: release identity {release_identity(site.root / 'dist')} (origin upstream)",
        f"receipt: image qdrant {site.digests['qdrant']}",
        f"receipt: image agent {site.digests['agent']}",
        f"receipt: image ingest {site.digests['ingest']}",
        "receipt: running workloads on those images: 2 roles",
    ]
    assert receipt[6] == f"receipt: code tree {code} ({SERVED_FILES} files, agent pod; ingest: image id only)"
    assert re.fullmatch(r"receipt: seconds a=\d+ b=\d+ c=\d+ d=\d+ e=\d+ total=\d+", receipt[7])
    assert receipt[8].startswith("not proved here: unexpected workloads, ")
    assert len(receipt) == 9
    # Hashes, counts and durations only: no registry address, namespace or query in what is copied out.
    copied = "\n".join(out[start:])
    assert REGISTRY not in copied and "IEA500I" not in copied and " ns" not in copied
    assert "==> running images match the verified registry digests (2 roles)" in out
    assert "GATEWAY PROBE PASSED" in out
    assert "Status:          ACCEPTANCE CRITERIA PASSED" in out


def test_prove_only_reads_the_cluster_and_the_registry(site: Site) -> None:
    assert site.run().returncode == 0
    calls = site.calls()
    assert calls and all(re.match(r"-n ns (get|exec) ", call) for call in calls), calls
    assert not any(" get secret" in call for call in calls)
    assert [call.split(" ")[0] for call in site.calls("skopeo.log")] == ["inspect"] * 3
    assert sorted(p.name for p in (site.root / "dist").iterdir()) == [
        "MANIFEST.txt", "SHA256SUMS", "SHA256SUMS.sig", "sneakernet-signing.pub"]


def test_the_smoke_runs_unchanged_inside_prove(site: Site) -> None:
    alone = site.run("smoke.sh")
    assert alone.returncode == 0, alone.stderr
    assert alone.stdout in site.run().stdout


def _changed_byte(tree):
    return {**tree, "app/src/pkg/mod.py": (0o644, b"X = 2\n")}


def _extra_file(tree):
    return {**tree, "app/src/pkg/extra.py": (0o644, b"")}


def _missing_file(tree):
    return {path: spec for path, spec in tree.items() if path != "app/scripts/run.sh"}


def _lost_executable_bit(tree):
    return {**tree, "app/scripts/run.sh": (0o644, tree["app/scripts/run.sh"][1])}


def _bytecode_beside_source(tree):
    return {**tree, "app/src/pkg/__pycache__": None,
            "app/src/pkg/__pycache__/mod.cpython-314.pyc": (0o644, b"\x00")}


@pytest.mark.parametrize(("mutate", "counts"), [
    (_changed_byte, "changed 1, extra 0, missing 0"),
    (_extra_file, "changed 0, extra 1, missing 0"),
    (_missing_file, "changed 0, extra 0, missing 1"),
    (_lost_executable_bit, "changed 1, extra 0, missing 0"),
    (_bytecode_beside_source, "changed 0, extra 2, missing 0"),
], ids=["changed-byte", "extra-file", "missing-file", "executable-bit", "bytecode"])
def test_served_code_that_is_not_the_signed_commit_is_refused_while_the_digests_pass(site: Site, mutate, counts) -> None:
    site.serve(mutate(SERVED))
    result = site.run()
    _refused(result, "check c (served code)",
             f"FAIL: served code differs from the signed commit ({counts} of 6 entries)")
    assert "==> running images match the verified registry digests (2 roles)" in result.stdout
    assert not any("probe_gateway" in call for call in site.calls())
    # The same pod serving the commit again is proved by the next ordinary run.
    site.serve(SERVED)
    assert site.run().returncode == 0


def test_a_file_replaced_by_a_link_to_the_same_bytes_is_refused(site: Site) -> None:
    target = site.pod / "app/src/pkg/mod.py"
    kept = site.root / "elsewhere.py"
    kept.write_bytes(target.read_bytes())
    target.unlink()
    target.symlink_to(kept)
    _refused(site.run(), "check c (served code)", "changed 1, extra 0, missing 0 of 6 entries")


@pytest.mark.parametrize(("mode", "message"), [
    ("absent", ("FAIL: cannot list the served code in the agent pod (deploy/rag-agent, container agent); "
                "the served code was not compared")),
    ("cut", "FAIL: the agent pod's code listing is incomplete or malformed; the served code was not compared"),
])
def test_a_listing_that_could_not_be_read_whole_is_a_failure_not_a_skip(site: Site, mode: str, message: str) -> None:
    _refused(site.run(LIST_MODE=mode), "check c (served code)", message)


def test_a_pod_tree_without_one_code_directory_is_a_failure(site: Site) -> None:
    shutil.rmtree(site.pod / "app/scripts")
    _refused(site.run(), "check c (served code)", "FAIL: cannot list the served code in the agent pod")


def test_without_a_packed_manifest_nothing_is_proved(site: Site) -> None:
    shutil.rmtree(site.root / "dist")
    result = site.run(**connected_checkout({}))
    _refused(result, "the inputs (before any check)",
             "FAIL: no packed MANIFEST: there is no signed release to prove the cluster against")
    assert site.calls() == [] and site.calls("skopeo.log") == []


def test_a_checkout_that_is_not_the_signed_release_is_refused_before_any_read(site: Site) -> None:
    (site.root / "src/pkg/mod.py").write_bytes(b"X = 3\n")
    _refused(site.run(), "the inputs (before any check)",
             "executing checkout has tracked changes against the packed MANIFEST sha")
    assert site.calls() == [] and site.calls("skopeo.log") == []


def test_a_registry_tag_that_is_not_the_signed_image_stops_at_the_first_check(site: Site) -> None:
    site.push("agent", _registry_manifest("agent", _digest("another-config")))
    result = site.run()
    _refused(result, "check a (registry images)",
             f"registry image {site.refs['agent']} is not the packed image "
             "(config digest differs from the signed MANIFEST)")
    assert site.calls() == []


def test_the_ingest_image_is_covered_by_its_registry_identity(site: Site) -> None:
    site.push("ingest", None)
    _refused(site.run(), "check a (registry images)",
             f"FAIL: cannot read back registry image {site.refs['ingest']}")


@pytest.mark.parametrize("running", [_digest("another-manifest"), None], ids=["other-digest", "no-pod"])
def test_pods_that_do_not_run_the_verified_images_stop_at_the_second_check(site: Site, running) -> None:
    site.deploy(("qdrant", "agent"), agent=running)
    result = site.run()
    _refused(result, "check b (running images)", "FAIL: running pods do not use the verified registry images")
    assert not any(" exec " in call for call in site.calls())


def test_every_enabled_workload_is_bound_to_its_image(site: Site) -> None:
    """Tracing, the feedback service and the z/OS bridge are checked when the operator file
    enables them: the same selection deploy binds after its rollouts."""
    enabled = {"OTEL_EXPORTER_OTLP_ENDPOINT": "", "FEEDBACK_ENABLED": "true", "FEEDBACK_SECRET": "feedback",
               "ZOS_READ_ENABLED": "true", "ZOS_READ_SECRET": "zos", "ZOS_READ_AUDIT_SECRET": "zos-audit",
               "ZOS_BRIDGE_TOKEN_SECRET": "zos-bridge", "ZOS_READ_PIPE_SECRET": "zos-pipe",
               "TRACE_QUERY_USER": "ops@example.invalid", "TRACE_QUERY_PASSWORD": "stub-secret"}
    site.deploy(("qdrant", "agent", "openobserve", "feedback"))
    result = site.run(**enabled)
    _refused(result, "check b (running images)", "FAIL: missing or ambiguous Deployment rag-mcp-ftp")
    site.deploy(("qdrant", "agent", "openobserve", "feedback", "zos_bridge"))
    result = site.run(**enabled)
    assert result.returncode == 0, result.stderr
    assert f"receipt: image openobserve {site.digests['openobserve']}" in result.stdout
    assert "receipt: running workloads on those images: 5 roles" in result.stdout


def test_a_failed_gateway_probe_stops_before_the_smoke(site: Site) -> None:
    result = site.run(PROBE_FAIL="1")
    _refused(result, "check d (gateway probe)", "GATEWAY PROBE FAILED")
    assert "ACCEPTANCE REPORT" not in result.stdout


def test_the_probe_budget_is_the_operator_key_the_pipeline_passes(site: Site) -> None:
    assert site.run().returncode == 0
    assert any(call.endswith("probe_gateway.py --max-tokens 16") for call in site.calls())
    assert site.run(GATEWAY_PROBE_MAX_TOKENS="64").returncode == 0
    assert any(call.endswith("probe_gateway.py --max-tokens 64") for call in site.calls())


def test_a_smoke_that_did_not_search_is_not_proved(site: Site) -> None:
    result = site.run(SEARCH_EXIT="3")
    _refused(result, "check e (smoke)",
             "SKIP: nothing ingested yet",
             "FAIL: the smoke did not search (nothing ingested yet); a release that has not answered a search "
             "is not proved")


def test_a_failed_smoke_keeps_its_own_message(site: Site) -> None:
    _refused(site.run(HEALTH_EXIT="1"), "check e (smoke)", "FAIL: /healthz probe did not report ok")


def test_dry_run_prints_what_it_would_run_and_reads_nothing(site: Site) -> None:
    result = site.run(AIRGAP_DRYRUN="1")
    assert result.returncode == 0, result.stderr
    out = result.stdout
    for role in ("qdrant", "agent", "ingest"):
        assert f"[dryrun] skopeo inspect --raw docker://{site.refs[role]}" in out
    assert "[dryrun] kubectl -n ns get deployments,statefulsets,replicasets,pods -o json (running images of: qdrant agent)" in out
    assert "[dryrun] kubectl -n ns exec -i deploy/rag-agent -c agent -- python3 -I - list < scripts/airgap/code_tree.py" in out
    assert f"[dryrun] python3 -I scripts/airgap/code_tree.py compare . {site.sha}" in out
    assert "[dryrun] kubectl -n ns exec deploy/rag-agent -- python3 /app/scripts/probe_gateway.py --max-tokens 16" in out
    assert "check /healthz" in out
    assert out.rstrip().endswith("[dryrun] nothing was read from the registry or the cluster; nothing is proved")
    assert "PROVED " not in out and site.calls() == [] and site.calls("skopeo.log") == []


# --- the listing and its comparison (scripts/airgap/code_tree.py) -------------------------------


def _compare(site: Site, listing: bytes, commit: str | None = None):
    return subprocess.run(
        [sys.executable, "-I", str(site.root / "scripts/airgap/code_tree.py"), "compare", str(site.root),
         commit or site.sha], input=listing, capture_output=True, check=False, env=GIT_ENV)


def _listing(site: Site) -> bytes:
    program = (REPO / "scripts/airgap/code_tree.py").read_bytes()
    return subprocess.run([sys.executable, "-I", "-", "list", str(site.pod)], input=program,
                          capture_output=True, check=True).stdout


def test_the_listing_covers_the_directories_the_code_layers_fill() -> None:
    from scripts.airgap import code_tree
    from scripts.gap import image_layers

    assert set(code_tree.ROOTS) == {spec.dest for spec in image_layers.LAYER_SPECS}


def test_equal_trees_print_the_tree_hash_and_the_file_count(site: Site) -> None:
    result = _compare(site, _listing(site))
    assert (result.returncode, result.stdout.decode()) == (0, f"{served_tree_hash(SERVED)} {SERVED_FILES}\n")


def test_the_listing_never_follows_a_link_out_of_the_tree(site: Site) -> None:
    outside = site.root / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_text("not listed\n", encoding="utf-8")
    (site.pod / "app/src/pkg/out").symlink_to(outside)
    lines = [json.loads(line) for line in _listing(site).splitlines()]
    assert ["app/src/pkg/out", "link", "-", "-"] in lines
    assert not any("secret" in str(line[0]) for line in lines)
    assert lines[-1] == ["end", len(lines) - 1]


@pytest.mark.parametrize("damage", [
    lambda lines: lines[:-1],                                    # no closing count
    lambda lines: [*lines[:-1], b'["end", 99]'],                 # a count that is not the entries
    lambda lines: [*lines, lines[0]],                            # an entry after the end
    lambda lines: [lines[0], *lines],                            # a path twice
    lambda lines: [b"not json", *lines],
    lambda lines: [b'["app/src/x.py", "file", "x", "abc"]', *lines],
    lambda lines: [b'["app/src/x", "dir", "x", "-"]', *lines],
    lambda lines: [b'["end", 0]'],                               # an empty tree
    lambda lines: [],
], ids=["no-end", "wrong-count", "after-end", "duplicate", "not-json", "bad-sha", "bad-dir", "empty", "nothing"])
def test_a_malformed_listing_is_never_compared(site: Site, damage) -> None:
    result = _compare(site, b"\n".join(damage(_listing(site).splitlines())) + b"\n")
    assert result.returncode == 2 and result.stdout == b""
    assert result.stderr.decode() == (
        "FAIL: the agent pod's code listing is incomplete or malformed; the served code was not compared\n")


def test_a_commit_that_cannot_be_read_is_never_compared(site: Site) -> None:
    result = _compare(site, _listing(site), "0" * 40)
    assert result.returncode == 2 and result.stdout == b""
    assert result.stderr.decode() == (
        "FAIL: the signed commit's code tree cannot be read from this checkout's git objects; "
        "the served code was not compared\n")


def test_a_replace_ref_cannot_stand_in_for_the_signed_commit(site: Site) -> None:
    """git replace would make every plain read of the release commit return another tree."""
    (site.root / "src/pkg/mod.py").write_bytes(b"X = 2\n")
    _git(site.root, "commit", "-q", "-am", "other")
    other = _git(site.root, "rev-parse", "HEAD")
    _git(site.root, "replace", site.sha, other)
    assert _git(site.root, "show", f"{site.sha}:src/pkg/mod.py") == "X = 2"
    result = _compare(site, _listing(site))
    assert (result.returncode, result.stdout.decode()) == (0, f"{served_tree_hash(SERVED)} {SERVED_FILES}\n")
