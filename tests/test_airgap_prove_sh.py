"""scripts/airgap/prove.sh: one read-only command says whether the applied release is serving.

Hermetic: a real git checkout and a real signed MANIFEST in a temporary tree, a registry, a
client and a Helm stand-in. The client runs the real pod-side listing program (it arrives on
stdin) over a stand-in for each pod's /app, started as the container starts (working directory,
PYTHONPATH), and the real smoke.sh runs unchanged. The workload listing and Helm's record are
written by hand here: the live objects carry the fields an API server adds.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

from tests.helpers_airgap import (
    REPO,
    UI_ENABLED_RETIRED_LINE,
    connected_checkout,
    copy_gap_tools,
    make_bin_tree,
    release_anchor,
    release_identity,
    retired_keys_listed,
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
    "app": None,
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
    "splunk_gateway": ("Deployment", "rag-splunk-gateway", "gateway", "agent"),
    "gitlab_gateway": ("Deployment", "rag-gitlab-gateway", "gateway", "agent"),
    "zos_bridge": ("Deployment", "rag-mcp-ftp", "bridge", "agent"),
}
REVISION = "deployment.kubernetes.io/revision"
# What Helm recorded for the release: the agent Deployment as the chart renders it, beside another
# object. {image} is the agent image reference.
RECORDED = """\
---
# Source: mainframe-rag/templates/agent-service.yaml
apiVersion: v1
kind: Service
metadata:
  name: rag-agent
---
# Source: mainframe-rag/templates/agent-deployment.yaml
apiVersion: apps/v1
kind: Deployment
metadata:
  name: rag-agent
spec:
  replicas: 1
  selector:
    matchLabels:
      app: rag-agent
  template:
    metadata:
      labels:
        app: rag-agent
    spec:
      automountServiceAccountToken: false
      imagePullSecrets: []
      containers:
        - name: agent
          image: {image}
          env:
            - name: QDRANT_URL
              value: "http://qdrant:6333"
            - name: QDRANT_API_KEY
              valueFrom:
                secretKeyRef:
                  key: read-only-api-key
                  name: qdrant-keys
            - name: EMBED_MODEL_REVISION
              value: ""
            - name: POD_NAMESPACE
              valueFrom:
                fieldRef:
                  fieldPath: metadata.namespace
          volumeMounts:
            - name: tmp
              mountPath: /tmp
            - name: gateway-ca
              mountPath: /etc/gateway-ca
              readOnly: true
      volumes:
        - name: tmp
          emptyDir: {{}}
        - name: gateway-ca
          configMap:
            name: gateway-ca
            items:
              - key: ca-bundle.crt
                path: ca-bundle.crt
        - name: token
          projected:
            sources:
              - serviceAccountToken:
                  path: token
              - downwardAPI:
                  items:
                    - path: namespace
                      fieldRef:
                        fieldPath: metadata.namespace
        - name: keys
          secret:
            secretName: agent-keys
"""


def live_pod_spec(image: str) -> dict:
    """The pod template an API server returns for RECORDED: the same settings, the empty ones
    dropped and its own defaults added."""
    return {
        "automountServiceAccountToken": False,
        "dnsPolicy": "ClusterFirst", "restartPolicy": "Always", "schedulerName": "default-scheduler",
        "securityContext": {}, "terminationGracePeriodSeconds": 30,
        "containers": [{
            "name": "agent", "image": image, "imagePullPolicy": "IfNotPresent", "resources": {},
            "terminationMessagePath": "/dev/termination-log", "terminationMessagePolicy": "File",
            "env": [
                {"name": "QDRANT_URL", "value": "http://qdrant:6333"},
                {"name": "QDRANT_API_KEY", "valueFrom": {"secretKeyRef": {"key": "read-only-api-key", "name": "qdrant-keys"}}},
                {"name": "EMBED_MODEL_REVISION"},
                {"name": "POD_NAMESPACE", "valueFrom": {"fieldRef": {"apiVersion": "v1", "fieldPath": "metadata.namespace"}}},
            ],
            "volumeMounts": [{"name": "tmp", "mountPath": "/tmp"},
                             {"name": "gateway-ca", "mountPath": "/etc/gateway-ca", "readOnly": True}],
        }],
        "volumes": [
            {"name": "tmp", "emptyDir": {}},
            {"name": "gateway-ca", "configMap": {"name": "gateway-ca", "defaultMode": 420,
                                                 "items": [{"key": "ca-bundle.crt", "path": "ca-bundle.crt"}]}},
            {"name": "token", "projected": {"defaultMode": 420, "sources": [
                {"serviceAccountToken": {"path": "token", "expirationSeconds": 3600}},
                {"downwardAPI": {"items": [{"path": "namespace", "fieldRef": {
                    "apiVersion": "v1", "fieldPath": "metadata.namespace"}}]}}]}},
            {"name": "keys", "secret": {"secretName": "agent-keys", "defaultMode": 420}},
        ],
    }


NOT_CHECKED = (
    "receipt: not checked: that Helm's record is this checkout's render of airgap.env; pod template fields other "
    "than image, command, args, working directory, variables, mounts and volumes; the content of the Secrets and "
    "ConfigMaps the template names; changes made to a pod at admission; the interpreter and installed packages "
    "(image id only); the pods of every other workload beyond image id and Running")
LEFT_TO_A_PERSON = ("receipt: left to a person: unexpected workloads, the Open WebUI pod identity, sign-in, a saved chat, "
                    "a rating, the eval session")

STUB_KC = r"""#!/bin/sh
printf '%s\n' "$*" >> "$KC_LOG"
case "$*" in
  *'get deployments,statefulsets,replicasets,pods -o json'*)
    # The listing read again after the smoke is "$PODS_FILE.after" when a test wrote one.
    if [ -f "$PODS_FILE.read" ] && [ -f "$PODS_FILE.after" ]; then cat "$PODS_FILE.after"; else cat "$PODS_FILE"; fi
    : > "$PODS_FILE.read" ;;
  *'exec -i pod/'*' -c agent -- python3 -I - list')
    pod=${*#*exec -i pod/}
    pod=${pod%% *}
    root=$POD_ROOT
    [ ! -d "$POD_ROOT-$pod" ] || root="$POD_ROOT-$pod"
    # As the container starts a process: in the image's working directory, with its PYTHONPATH.
    cd "$root/${POD_CWD:-app}" || exit 1
    export PYTHONPATH="${POD_PYTHONPATH-/app/src}"
    case "${LIST_MODE:-}" in
      absent) echo 'Error from server (NotFound): pods "agent-0" not found' >&2; exit 1 ;;
      cut) python3 -I - list "$root" | sed -n '1,3p' ;;
      *) exec python3 -I - list "$root" ;;
    esac ;;
  *'exec pod/'*' -c agent -- python3 /app/scripts/probe_gateway.py --max-tokens '*)
    [ -z "${PROBE_HOLD:-}" ] || { : > "$PROBE_HOLD"; sleep 30; }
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

STUB_HELM = r"""#!/bin/sh
printf '%s\n' "$*" >> "$HELM_LOG"
case "$1 $2" in
  'get metadata') cat "$HELM_DIR/metadata.json" ;;
  'get manifest') cat "$HELM_DIR/manifest.yaml" ;;
  *) echo "the stand-in Helm only reads" >&2; exit 2 ;;
esac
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
        # The checkout, and beside it what the stand-ins keep: prove writes into neither.
        self.root = root
        self.state = root.with_name(root.name + "-state")
        self.tmp = self.state / "tmp"
        root.mkdir()
        self.tmp.mkdir(parents=True)
        make_bin_tree(root, ["common.sh", "prove.sh", "smoke.sh", "code_tree.py", "image_identity.sh",
                             "image_manifest.py", "check_pod_images.py", "check_agent_rollout.py", "preflight.sh"])
        copy_gap_tools(root)
        for name in ("kubectl", "oc"):
            write_stub(root / "bin" / name, STUB_KC)
        write_stub(root / "bin" / "skopeo", STUB_SKOPEO)
        write_stub(root / "bin" / "helm", STUB_HELM)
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
        self.pod_root = root / "pod"
        self.serve(SERVED)
        self.digests: dict[str, str] = {}
        (root / "registry").mkdir()
        for role in REFS:
            self.push(role, _registry_manifest(role))
        self.manifest()
        self.agent_image = self.refs["agent"].rsplit(":", 1)[0] + ":tag"
        (self.state / "helm").mkdir()
        self.record(RECORDED.format(image=self.agent_image))
        self.deploy(("qdrant", "agent"))

    def record(self, manifest: str, revision: int = 4, status: str = "deployed") -> None:
        """What Helm holds for the release: its latest revision and that revision's manifest."""
        (self.state / "helm/manifest.yaml").write_text(manifest, encoding="utf-8")
        (self.state / "helm/metadata.json").write_text(json.dumps({
            "name": "mainframe-rag", "namespace": "ns", "revision": revision, "status": status}), encoding="utf-8")

    def serve(self, tree: dict[str, tuple[int, bytes] | None], pod: str | None = None) -> None:
        """What a pod holds under /; with pod, what that one pod holds."""
        base = self.pod_root if pod is None else self.pod_root.with_name(f"pod-{pod}")
        shutil.rmtree(base, ignore_errors=True)
        for rel, spec in tree.items():
            path = base / rel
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

    def pod(self, role: str, index: int = 0, *, owner: str | None = None, digest: str | None = None,
            ready: bool = True, leaving: bool = False) -> dict:
        """One pod of role's workload: of its current ReplicaSet (or the workload itself), Running
        and Ready on the verified image unless said otherwise."""
        kind, name, container, image = WORKLOADS[role]
        repo = self.refs[image].rsplit(":", 1)[0]
        owner_kind, owner_uid = ("ReplicaSet", owner or f"{role}-rs") if kind == "Deployment" else (kind, f"{role}-workload")
        pod_name = f"{role.replace('_', '-')}-{index}" if owner is None else f"{owner}-{index}"
        return {
            "kind": "Pod",
            "metadata": {"name": pod_name, "namespace": "ns", "uid": f"{pod_name}-uid",
                         "labels": {"app": name, "controller-revision-hash": "current"},
                         "ownerReferences": [{"kind": owner_kind, "uid": owner_uid, "controller": True}],
                         **({"deletionTimestamp": "2026-12-08T10:00:00Z"} if leaving else {})},
            "spec": {"containers": [{"name": container, "image": f"{repo}:tag"}]},
            "status": {"phase": "Running",
                       "conditions": [{"type": "Ready", "status": "True" if ready else "False"}],
                       "containerStatuses": [{"name": container, "ready": ready,
                                              "imageID": f"{repo}@{digest or self.digests[image]}"}]},
        }

    def replicaset(self, role: str, uid: str, revision: str) -> dict:
        return {"kind": "ReplicaSet", "metadata": {
            "name": uid, "namespace": "ns", "uid": uid, "annotations": {REVISION: revision},
            "ownerReferences": [{"kind": "Deployment", "uid": f"{role}-workload", "controller": True}]}}

    def deploy(self, roles: tuple[str, ...], replicas: int = 1, **running: str | None) -> list[dict]:
        """A completed rollout of roles, written as the workload listing and returned: every workload
        with replicas pods, Ready on the verified image. running[role] replaces the digest its pods
        report (None: the workload has no pod)."""
        items: list[dict] = []
        for role in roles:
            kind, name, container, image = WORKLOADS[role]
            repo = self.refs[image].rsplit(":", 1)[0]
            spec = live_pod_spec(self.agent_image) if role == "agent" else {
                "containers": [{"name": container, "image": f"{repo}:tag"}]}
            items.append({
                "kind": kind,
                "metadata": {"name": name, "namespace": "ns", "uid": f"{role}-workload", "generation": 3,
                             "annotations": {REVISION: "2"}},
                "spec": {"replicas": replicas, "selector": {"matchLabels": {"app": name}}, "template": {"spec": spec}},
                "status": {"updateRevision": "current", "observedGeneration": 3, "replicas": replicas,
                           "updatedReplicas": replicas, "readyReplicas": replicas},
            })
            if kind == "Deployment":
                items.append(self.replicaset(role, f"{role}-rs", "2"))
            if role in running and running[role] is None:
                continue
            items += [self.pod(role, index, digest=running.get(role)) for index in range(replicas)]
        self.listing(items)
        return items

    def listing(self, items: list[dict], after: bool = False) -> None:
        """The workload listing the client returns; with after, the one it returns after the smoke."""
        name = "pods.json.after" if after else "pods.json"
        (self.state / name).write_text(json.dumps({"items": items}), encoding="utf-8")

    def env(self, **extra: str) -> dict[str, str]:
        return {
            "PATH": system_path(self.root / "bin"),
            "KC_LOG": str(self.state / "kc.log"), "SKOPEO_LOG": str(self.state / "skopeo.log"),
            "SKOPEO_REGISTRY": str(self.root / "registry"), "PODS_FILE": str(self.state / "pods.json"),
            "HELM_LOG": str(self.state / "helm.log"), "HELM_DIR": str(self.state / "helm"),
            "POD_ROOT": str(self.pod_root), "TMPDIR": str(self.tmp),
            "IMAGE_SHA": self.sha, "INTERNAL_REGISTRY": REGISTRY, "NAMESPACE": "ns", "STORAGE_CLASS": "standard",
            "OPENWEBUI_ENABLED": "false", "OTEL_EXPORTER_OTLP_ENDPOINT": "off", "QUERY": "IEA500I test",
            "SNEAKERNET_TRUSTED_PUB": str(release_anchor()),
            **extra,
        }

    def run(self, script: str = "prove.sh", **extra: str):
        for name in ("kc.log", "skopeo.log", "helm.log", "pods.json.read"):
            (self.state / name).unlink(missing_ok=True)
        return run_sh(self.root / "scripts" / "airgap" / script, self.env(**extra), self.root)

    def calls(self, name: str = "kc.log") -> list[str]:
        log = self.state / name
        return log.read_text(encoding="utf-8").splitlines() if log.exists() else []


@pytest.fixture
def site(tmp_path: Path) -> Site:
    return Site(tmp_path / "workspace")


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


def test_a_deployed_release_is_proved_with_a_receipt_and_the_verdict_last(site: Site) -> None:
    result = site.run()
    assert result.returncode == 0, result.stderr
    out = result.stdout.splitlines()
    code = served_tree_hash(SERVED)
    identity = release_identity(site.root / "dist")
    start = out.index(f"receipt: commit {site.sha}")
    receipt = out[start:]
    assert receipt[:9] == [
        f"receipt: commit {site.sha}",
        f"receipt: release identity {identity} (origin upstream)",
        f"receipt: image qdrant {site.digests['qdrant']}",
        f"receipt: image agent {site.digests['agent']}",
        f"receipt: image ingest {site.digests['ingest']}",
        "receipt: running workloads on those images: 2 roles",
        "receipt: agent pods 1 of 1 Ready, all of the current revision, the same pods before and after",
        f"receipt: code tree {code} ({SERVED_FILES} files, in each of 1 agent pods; ingest: image id only)",
        "receipt: agent pod template equals Helm revision 4 (1 containers, 4 variables, 2 mounts, 4 volumes)",
    ]
    assert re.fullmatch(r"receipt: seconds a=\d+ b=\d+ c=\d+ d=\d+ e=\d+ total=\d+", receipt[9])
    assert receipt[10] == NOT_CHECKED
    assert receipt[11] == LEFT_TO_A_PERSON
    # The verdict is the last line, and a successful run never says "not proved".
    assert receipt[12:] == [f"PROVED {site.sha} {identity} code={code}"]
    assert "not proved" not in result.stdout.lower() and result.stderr == ""
    # Hashes, counts and durations only: no registry address, namespace or query in what is copied out.
    copied = "\n".join(receipt)
    assert REGISTRY not in copied and "IEA500I" not in copied and " ns" not in copied
    assert "==> running images match the verified registry digests (2 roles)" in out
    assert "GATEWAY PROBE PASSED" in out
    assert "Status:          ACCEPTANCE CRITERIA PASSED" in out


def test_prove_only_reads_the_cluster_the_registry_and_helms_record(site: Site) -> None:
    assert site.run().returncode == 0
    calls = site.calls()
    assert calls and all(re.match(r"-n ns (get|exec) ", call) for call in calls), calls
    assert not any(" get secret" in call for call in calls)
    assert [call.split(" ")[0] for call in site.calls("skopeo.log")] == ["inspect"] * 3
    assert site.calls("helm.log") == ["get metadata mainframe-rag --namespace ns -o json",
                                      "get manifest mainframe-rag --namespace ns --revision 4"]
    assert sorted(p.name for p in (site.root / "dist").iterdir()) == [
        "MANIFEST.txt", "SHA256SUMS", "SHA256SUMS.sig", "sneakernet-signing.pub"]


def _tree(root: Path) -> dict[str, str]:
    """Every entry below root, git's own directory apart: files by content, the rest by kind."""
    seen = {}
    for path in sorted(root.rglob("*")):
        rel = path.relative_to(root).as_posix()
        if rel == ".git" or rel.startswith(".git/"):
            continue
        seen[rel] = hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() and not path.is_symlink() else "-"
    return seen


@pytest.mark.parametrize("env", [{}, {"PROBE_FAIL": "1"}, {"AIRGAP_DRYRUN": "1"}], ids=["proved", "refused", "dry-run"])
def test_prove_writes_nothing_into_the_checkout_and_leaves_no_temporary_file(site: Site, env) -> None:
    """No bytecode beside the programs it runs, no file in the workspace, nothing left in TMPDIR."""
    before = _tree(site.root)
    index = _git(site.root, "status", "--porcelain", "--ignored")
    result = site.run(**env)
    assert (result.returncode == 0) == ("PROBE_FAIL" not in env), result.stderr
    assert _tree(site.root) == before
    assert not any("__pycache__" in rel for rel in before)
    assert _git(site.root, "status", "--porcelain", "--ignored") == index
    assert list(site.tmp.iterdir()) == []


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


def _package_beside_the_code(tree):
    """A package one directory up: the agent starts in /app, so it is imported before /app/src."""
    return {**tree, "app/pkg": None, "app/pkg/__init__.py": (0o644, b""), "app/pkg/mod.py": (0o644, b"X = 2\n")}


def _file_beside_the_code(tree):
    return {**tree, "app/sitecustomize.py": (0o644, b"")}


def _no_scripts_directory(tree):
    return {path: spec for path, spec in tree.items() if not path.startswith("app/scripts")}


@pytest.mark.parametrize(("mutate", "counts", "named"), [
    (_changed_byte, "changed 1, extra 0, missing 0", 'changed "app/src/pkg/mod.py"'),
    (_extra_file, "changed 0, extra 1, missing 0", 'extra "app/src/pkg/extra.py"'),
    (_missing_file, "changed 0, extra 0, missing 1", 'missing "app/scripts/run.sh"'),
    (_lost_executable_bit, "changed 1, extra 0, missing 0", 'changed "app/scripts/run.sh"'),
    (_bytecode_beside_source, "changed 0, extra 2, missing 0",
     'extra "app/src/pkg/__pycache__", "app/src/pkg/__pycache__/mod.cpython-314.pyc"'),
    (_package_beside_the_code, "changed 0, extra 3, missing 0", 'extra "app/pkg", "app/pkg/__init__.py", "app/pkg/mod.py"'),
    (_file_beside_the_code, "changed 0, extra 1, missing 0", 'extra "app/sitecustomize.py"'),
    (_no_scripts_directory, "changed 0, extra 0, missing 2", 'missing "app/scripts", "app/scripts/run.sh"'),
], ids=["changed-byte", "extra-file", "missing-file", "executable-bit", "bytecode", "package-beside", "file-beside",
        "no-scripts"])
def test_served_code_that_is_not_the_signed_commit_is_refused_while_the_digests_pass(site: Site, mutate, counts,
                                                                                    named) -> None:
    site.serve(mutate(SERVED))
    result = site.run()
    _refused(result, "check c (served code)",
             f"FAIL: served code differs from the signed commit ({counts} of 7 entries)",
             f"FAIL: entries that differ (first 3 of each kind): {named}")
    assert "==> running images match the verified registry digests (2 roles)" in result.stdout
    assert not any("probe_gateway" in call for call in site.calls())
    # The same pod serving the commit again is proved by the next ordinary run.
    site.serve(SERVED)
    assert site.run().returncode == 0


def test_a_file_replaced_by_a_link_to_the_same_bytes_is_refused(site: Site) -> None:
    target = site.pod_root / "app/src/pkg/mod.py"
    kept = site.root / "elsewhere.py"
    kept.write_bytes(target.read_bytes())
    target.unlink()
    target.symlink_to(kept)
    _refused(site.run(), "check c (served code)", "changed 1, extra 0, missing 0 of 7 entries")


@pytest.mark.parametrize(("mode", "message"), [
    ("absent", "FAIL: cannot list the served code in an agent pod (container agent); the served code was not compared"),
    ("cut", "FAIL: the agent pod's code listing is incomplete or malformed; the served code was not compared"),
])
def test_a_listing_that_could_not_be_read_whole_is_a_failure_not_a_skip(site: Site, mode: str, message: str) -> None:
    _refused(site.run(LIST_MODE=mode), "check c (served code)", message)


def test_a_container_that_starts_elsewhere_or_with_another_import_path_is_refused(site: Site) -> None:
    """/app holds the signed code, but the process imports from somewhere else first."""
    other = ("FAIL: the agent container's working directory or PYTHONPATH is not the image's (/app and /app/src): "
             "the code compared is not what it imports first")
    _refused(site.run(POD_CWD="app/scripts"), "check c (served code)", other)
    _refused(site.run(POD_PYTHONPATH="/tmp/other:/app/src"), "check c (served code)", other)
    _refused(site.run(POD_PYTHONPATH=""), "check c (served code)", other)
    assert site.run().returncode == 0


def test_a_listing_failure_in_the_pod_prints_a_fixed_line_and_no_traceback(site: Site, tmp_path: Path) -> None:
    program = (REPO / "scripts/airgap/code_tree.py").read_bytes()
    empty = tmp_path / "no-app"
    empty.mkdir()
    result = subprocess.run([sys.executable, "-I", "-", "list", str(empty)], input=program, capture_output=True,
                            check=False, cwd=empty)
    assert result.returncode == 2
    assert result.stderr.decode() == "FAIL: /app cannot be listed in the agent container\n"
    # Through prove: a directory the agent's user cannot read.
    (site.pod_root / "app/src/pkg").chmod(0)
    try:
        result = site.run()
    finally:
        (site.pod_root / "app/src/pkg").chmod(0o755)
    _refused(result, "check c (served code)", "FAIL: /app cannot be listed in the agent container",
             "FAIL: cannot list the served code in an agent pod (container agent); the served code was not compared")
    assert "Traceback" not in result.stderr and str(site.pod_root) not in result.stderr


def test_a_path_from_the_pod_cannot_forge_a_line_of_the_output(site: Site) -> None:
    (site.pod_root / "app/src/x\nPROVED forged").write_bytes(b"")
    (site.pod_root / "app/src" / ("y" * 200)).write_bytes(b"")
    result = site.run()
    _refused(result, "check c (served code)", "changed 0, extra 2, missing 0 of 7 entries",
             'extra "app/src/x\\nPROVED forged", "app/src/' + "y" * 151 + "...")
    assert not any(line.startswith("PROVED") for line in (result.stdout + result.stderr).splitlines())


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


@pytest.mark.parametrize("value", [
    "false",  # the edge: any non-empty value, false included, is refused with one fixed line
])
def test_the_retired_console_switch_in_the_env_file_is_refused_before_any_read(site: Site, value: str) -> None:
    """ADR-0018 D4: any non-empty UI_ENABLED in airgap.env, false included, stops prove with
    the fixed migration line before it reads the registry or the cluster."""
    env_file = site.root.parent / "console-switch.env"
    env_file.write_text(f"UI_ENABLED={value}\n", encoding="utf-8")
    result = site.run(AIRGAP_ENV=str(env_file))
    _refused(result, "the inputs (before any check)", UI_ENABLED_RETIRED_LINE)
    assert re.findall(r"(?m)^  ([A-Z][A-Z0-9_]+) \(retired in ", result.stderr) == ["UI_ENABLED"]
    assert not re.search(rf"(?<![A-Z_])UI_ENABLED={value}", result.stdout + result.stderr)
    assert site.calls() == [] and site.calls("skopeo.log") == [] and site.calls("helm.log") == []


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
               "TRACE_QUERY_USER": "ops@example.invalid", "TRACE_QUERY_PASSWORD": "stub-secret", **LATE_ROLES["zos_bridge"]}
    site.deploy(("qdrant", "agent", "openobserve", "feedback"))
    result = site.run(**enabled)
    _refused(result, "check b (running images)", "FAIL: missing or ambiguous Deployment rag-mcp-ftp")
    site.deploy(("qdrant", "agent", "openobserve", "feedback", "zos_bridge"))
    result = site.run(**enabled)
    assert result.returncode == 0, result.stderr
    assert f"receipt: image openobserve {site.digests['openobserve']}" in result.stdout
    assert "receipt: running workloads on those images: 5 roles" in result.stdout


# What the operator file sets to run each workload deploy binds after its own, later rollout.
LATE_ROLES = {
    "splunk_gateway": {"SPLUNK_GATEWAY_ENABLED": "true", "SPLUNK_GATEWAY_SECRET": "splunk-gw"},
    "gitlab_gateway": {"GITLAB_GATEWAY_ENABLED": "true", "GITLAB_GATEWAY_SECRET": "gitlab-gw"},
    "zos_bridge": {"ZOS_READ_ENABLED": "true", "ZOS_READ_SECRET": "zos", "ZOS_READ_AUDIT_SECRET": "zos-audit",
                   "ZOS_BRIDGE_TOKEN_SECRET": "zos-bridge", "ZOS_READ_PIPE_SECRET": "zos-pipe"},
}


@pytest.mark.parametrize("role", sorted(LATE_ROLES))
def test_each_gateway_and_the_bridge_is_bound_when_enabled_and_only_then(site: Site, role: str) -> None:
    workload = WORKLOADS[role][1]
    result = site.run(**LATE_ROLES[role])
    _refused(result, "check b (running images)", f"FAIL: missing or ambiguous Deployment {workload}")
    site.deploy(("qdrant", "agent", role), **{role: _digest("another-manifest")})
    _refused(site.run(**LATE_ROLES[role]), "check b (running images)",
             f"FAIL: pod {role.replace('_', '-')}-0 container {WORKLOADS[role][2]} runs")
    site.deploy(("qdrant", "agent", role))
    result = site.run(**LATE_ROLES[role])
    assert result.returncode == 0, result.stderr
    assert "==> running images match the verified registry digests (3 roles)" in result.stdout
    # Switched off, its workload is not asked for.
    site.deploy(("qdrant", "agent"))
    assert site.run().returncode == 0


def test_one_function_selects_every_role_for_deploy_and_prove() -> None:
    """The three late roles come from select_release_images; deploy asks it, by role, before each wait."""
    snippet = ('set -eu\n. scripts/airgap/image_identity.sh\nselect_release_images\n'
               'for r in splunk_gateway gitlab_gateway zos_bridge; do release_runs "$r" && printf "%s " "$r"; done\n'
               'printf "|%s|%s|%s\\n" "$DEPLOY_IMAGES" "$RUNNING_IMAGES" "$LATE_IMAGES"\n')
    base = {"OTEL_BUNDLED": "0", "OTEL_COLLECTOR": "0", "OPENWEBUI_ENABLED": "false",
            "FEEDBACK_ENABLED": "false", "PATH": os.environ["PATH"]}
    switches = {"splunk_gateway": "SPLUNK_GATEWAY_ENABLED", "gitlab_gateway": "GITLAB_GATEWAY_ENABLED",
                "zos_bridge": "ZOS_READ_ENABLED"}
    for chosen in ([], ["splunk_gateway"], ["gitlab_gateway"], ["zos_bridge"], list(switches)):
        env = {**base, **{key: "true" if role in chosen else "false" for role, key in switches.items()}}
        out = subprocess.run(["sh", "-c", snippet], cwd=REPO, env=env, capture_output=True, text=True, check=True).stdout
        late = "".join(f" {role}" for role in chosen)
        assert out == "".join(f"{role} " for role in chosen) + f"|qdrant agent|qdrant agent|{late}\n"
    deploy = (REPO / "scripts/airgap/deploy.sh").read_text(encoding="utf-8")
    prove = (REPO / "scripts/airgap/prove.sh").read_text(encoding="utf-8")
    for key in switches.values():
        assert f'"${key}" = "true"' not in deploy and key not in prove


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


def test_a_failed_smoke_keeps_its_own_message_and_exit_code(site: Site) -> None:
    alone = site.run("smoke.sh", HEALTH_EXIT="1")
    result = site.run(HEALTH_EXIT="1")
    _refused(result, "check e (smoke)", "FAIL: /healthz probe did not report ok")
    assert result.returncode == alone.returncode
    assert [line for line in result.stderr.splitlines() if line.startswith("FAIL")] == [
        line for line in alone.stderr.splitlines() if line.startswith("FAIL")]


def test_dry_run_prints_what_it_would_run_and_reads_nothing(site: Site) -> None:
    result = site.run(AIRGAP_DRYRUN="1")
    assert result.returncode == 0, result.stderr
    out = result.stdout
    for role in ("qdrant", "agent", "ingest"):
        assert f"[dryrun] skopeo inspect --raw docker://{site.refs[role]}" in out
    listing = "[dryrun] kubectl -n ns get deployments,statefulsets,replicasets,pods -o json"
    assert f"{listing} (running images of: qdrant agent; the Ready pods of the agent's current revision)" in out
    assert ("[dryrun] kubectl -n ns exec -i pod/<each agent pod> -c agent -- python3 -I - list "
            "< scripts/airgap/code_tree.py") in out
    assert f"[dryrun] python3 -I scripts/airgap/code_tree.py compare . {site.sha}" in out
    assert "[dryrun] helm get metadata mainframe-rag --namespace ns -o json" in out
    assert "[dryrun] helm get manifest mainframe-rag --namespace ns --revision <the deployed revision>" in out
    assert ("[dryrun] kubectl -n ns exec pod/<first agent pod> -c agent -- python3 /app/scripts/probe_gateway.py "
            "--max-tokens 16") in out
    assert "check /healthz" in out
    assert f"{listing} (the same agent pods, still Ready)" in out
    assert out.rstrip().endswith("[dryrun] nothing was read from the registry or the cluster; nothing is proved")
    assert "PROVED " not in out
    assert site.calls() == [] and site.calls("skopeo.log") == [] and site.calls("helm.log") == []


# --- which pods answer: the agent's rollout (scripts/airgap/check_agent_rollout.py) -------------


def _agent(items: list[dict]) -> dict:
    return next(item for item in items if item["kind"] == "Deployment" and item["metadata"]["name"] == "rag-agent")


def _previous_revision_ready_while_the_current_is_not(site: Site) -> list[dict]:
    """The new pod restarts; the pod of the revision before it is Ready, on another image."""
    items = site.deploy(("qdrant", "agent"))
    next(item for item in items if item["kind"] == "Pod" and item["metadata"]["name"] == "agent-0").update(
        site.pod("agent", ready=False))
    _agent(items)["status"].update({"replicas": 2, "readyReplicas": 1, "unavailableReplicas": 1})
    items += [site.replicaset("agent", "agent-old", "1"),
              site.pod("agent", owner="agent-old", digest=_digest("the-image-before"))]
    return items


def _a_pod_of_the_previous_revision_is_being_deleted(site: Site) -> list[dict]:
    items = site.deploy(("qdrant", "agent"))
    return [*items, site.replicaset("agent", "agent-old", "1"),
            site.pod("agent", owner="agent-old", digest=_digest("the-image-before"), leaving=True)]


def _a_pod_of_the_previous_revision_stays(site: Site) -> list[dict]:
    items = site.deploy(("qdrant", "agent"))
    return [*items, site.replicaset("agent", "agent-old", "1"), site.pod("agent", owner="agent-old")]


def _a_rollout_in_progress(site: Site) -> list[dict]:
    """Two ReplicaSets: the new one has one of its two pods Ready, the old one still has a pod."""
    items = site.deploy(("qdrant", "agent"), replicas=2)
    items[:] = [item for item in items if item["metadata"]["name"] != "agent-1"]
    _agent(items)["status"].update({"replicas": 3, "updatedReplicas": 2, "readyReplicas": 2})
    items += [site.pod("agent", 1, ready=False), site.replicaset("agent", "agent-old", "1"),
              site.pod("agent", owner="agent-old")]
    return items


def _a_template_change_the_controller_has_not_seen(site: Site) -> list[dict]:
    """Every count is still equal: the Deployment was changed a moment ago."""
    items = site.deploy(("qdrant", "agent"))
    _agent(items)["metadata"]["generation"] = 4
    return items


def _a_current_pod_that_is_not_ready(site: Site) -> list[dict]:
    items = site.deploy(("qdrant", "agent"), replicas=2)
    next(item for item in items if item["metadata"]["name"] == "agent-1").update(site.pod("agent", 1, ready=False))
    return items


NOT_COMPLETE = ("FAIL: the agent rollout is not complete (desired {}, updated {}, ready {}, total {}, generation "
                "observed: {}); a release that is still rolling out is not proved")


# Each case is a distinct set of refusal lines (a rollout in progress gives the first case's lines).
@pytest.mark.parametrize(("state", "lines"), [
    (_previous_revision_ready_while_the_current_is_not, [
        NOT_COMPLETE.format(1, 1, 1, 2, "yes"),
        "FAIL: 1 agent pod(s) do not belong to the current revision; an earlier revision may still answer",
        "FAIL: 1 of 1 agent pod(s) of the current revision are not Ready"]),
    (_a_pod_of_the_previous_revision_is_being_deleted, [
        "FAIL: 1 agent pod(s) are being deleted; a pod of an earlier revision may still answer"]),
    (_a_pod_of_the_previous_revision_stays, [
        "FAIL: 1 agent pod(s) do not belong to the current revision; an earlier revision may still answer"]),
    (_a_template_change_the_controller_has_not_seen, [NOT_COMPLETE.format(1, 1, 1, 1, "no")]),
    (_a_current_pod_that_is_not_ready, ["FAIL: 1 of 2 agent pod(s) of the current revision are not Ready"]),
], ids=["previous-ready-current-not", "terminating", "earlier-revision", "generation", "not-ready"])
def test_an_agent_rollout_that_is_not_complete_is_not_proved(site: Site, state, lines) -> None:
    """Deploy's own check passes each of these (it reads the pods of the current ReplicaSet that
    are Running): prove asks for more before it names the pods that answer."""
    site.listing(state(site))
    result = site.run()
    _refused(result, "check b (running images)", *lines)
    assert "==> running images match the verified registry digests (2 roles)" in result.stdout
    assert [line for line in result.stderr.splitlines() if line.startswith("FAIL")] == lines
    assert not any(" exec " in call for call in site.calls()) and site.calls("helm.log") == []
    # The same release, its rollout complete, is proved by the next ordinary run.
    site.deploy(("qdrant", "agent"))
    assert site.run().returncode == 0


def test_an_agent_scaled_to_zero_is_not_proved(site: Site) -> None:
    """A complete rollout of no pod (an ingest holds the agent at 0): the API omits the zero counts.
    Deploy's check refuses it first; the rollout rule alone names no pod either."""
    items = [item for item in site.deploy(("qdrant", "agent")) if item["metadata"]["name"] != "agent-0"]
    agent = _agent(items)
    agent["spec"]["replicas"] = 0
    agent["status"] = {"observedGeneration": agent["metadata"]["generation"]}
    site.listing(items)
    result = site.run()
    _refused(result, "check b (running images)", "FAIL: cannot establish current replicas of Deployment rag-agent")
    assert not any(" exec " in call for call in site.calls()) and site.calls("helm.log") == []
    listed = _pods(site, items)
    assert (listed.returncode, listed.stdout) == (2, b"")
    assert listed.stderr.decode().splitlines() == [
        "FAIL: the agent Deployment cannot be read from the workload listing; its pods were not named"]


def _pods(site: Site, items: list[dict], namespace: str = "ns"):
    return subprocess.run(
        [sys.executable, "-I", str(site.root / "scripts/airgap/check_agent_rollout.py"), "pods", namespace],
        input=json.dumps({"items": items}).encode(), capture_output=True, check=False)


def test_the_pods_named_are_those_of_the_current_replicaset(site: Site) -> None:
    result = _pods(site, site.deploy(("qdrant", "agent"), replicas=3))
    assert (result.returncode, result.stdout.decode(), result.stderr) == (
        0, "agent-0 agent-0-uid\nagent-1 agent-1-uid\nagent-2 agent-2-uid\n", b"")


@pytest.mark.parametrize("damage", [
    lambda items: [item for item in items if item["kind"] != "Pod"],
    lambda items: [item for item in items if item["kind"] != "ReplicaSet"],
    lambda items: [item for item in items if item["metadata"]["name"] != "rag-agent"],
    lambda items: [{**item, "metadata": {**item["metadata"], "name": "agent 0; id"}} if item["kind"] == "Pod" else item
                   for item in items],
    lambda items: "not a list",
], ids=["no-pod", "no-replicaset", "no-deployment", "pod-name", "not-a-listing"])
def test_no_pod_is_named_when_the_current_revision_cannot_be_read(site: Site, damage) -> None:
    result = _pods(site, damage(site.deploy(("agent",))))
    assert result.returncode != 0 and result.stdout == b""
    expected = ("FAIL: the current revision has 0 agent pod(s), 1 desired\n" if result.returncode == 1 else
                "FAIL: the agent Deployment cannot be read from the workload listing; its pods were not named\n")
    assert result.stderr.decode() == expected
    assert _pods(site, site.deploy(("agent",)), namespace="elsewhere").returncode == 2


def test_every_in_pod_check_runs_in_a_pod_prove_named(site: Site) -> None:
    """Three replicas: the listing runs in each by name, the probe in the first, and nothing but
    the unchanged smoke asks the Deployment for a pod."""
    site.deploy(("qdrant", "agent"), replicas=3)
    result = site.run()
    assert result.returncode == 0, result.stderr
    execs = [call for call in site.calls() if " exec " in call]
    assert execs[:4] == [
        *(f"-n ns exec -i pod/agent-{index} -c agent -- python3 -I - list" for index in range(3)),
        "-n ns exec pod/agent-0 -c agent -- python3 /app/scripts/probe_gateway.py --max-tokens 16"]
    assert all(call.startswith("-n ns exec -i deploy/rag-agent -- python3 -") for call in execs[4:]) and len(execs) == 6
    assert "receipt: agent pods 3 of 3 Ready, all of the current revision, the same pods before and after" in result.stdout
    assert f"({SERVED_FILES} files, in each of 3 agent pods; ingest: image id only)" in result.stdout


def test_one_replica_serving_other_code_is_refused(site: Site) -> None:
    site.deploy(("qdrant", "agent"), replicas=3)
    site.serve(_changed_byte(SERVED), pod="agent-1")
    result = site.run()
    _refused(result, "check c (served code)", "changed 1, extra 0, missing 0 of 7 entries")
    assert sum(" -- python3 -I - list" in call for call in site.calls()) == 2


def test_agent_pods_that_changed_while_prove_ran_are_not_proved(site: Site) -> None:
    """The smoke asks the Deployment, so the client picks the pod: a pod that was not there at
    check b may have answered."""
    items = site.deploy(("qdrant", "agent"))
    replaced = [item for item in items if item["metadata"]["name"] != "agent-0"]
    renamed = site.pod("agent")
    renamed["metadata"].update({"name": "agent-9", "uid": "agent-9-uid"})
    site.listing([*replaced, renamed], after=True)
    changed = ("FAIL: the agent pods changed while prove ran: the pods that answered may not be the pods that were "
               "checked; run prove again")
    _refused(site.run(), "check e (smoke)", changed)
    # The same name on another pod is another pod.
    again = site.pod("agent")
    again["metadata"]["uid"] = "another-uid"
    site.listing([*replaced, again], after=True)
    _refused(site.run(), "check e (smoke)", changed)
    # A rollout that started meanwhile.
    site.listing(_a_rollout_in_progress(site), after=True)
    site.deploy(("qdrant", "agent"))
    _refused(site.run(), "check e (smoke)", NOT_COMPLETE.format(2, 2, 2, 3, "yes"))
    (site.state / "pods.json.after").unlink()
    assert site.run().returncode == 0


# --- the agent pod template against Helm's record ------------------------------------------------


def _container(spec: dict) -> dict:
    return spec["containers"][0]


def _env_added(spec):
    _container(spec)["env"].append({"name": "PYTHONPATH", "value": "/tmp/other"})


def _env_changed(spec):
    _container(spec)["env"][0]["value"] = "http://elsewhere:6333"


def _env_now_empty(spec):
    del _container(spec)["env"][0]["value"]


def _secret_reference_changed(spec):
    _container(spec)["env"][1]["valueFrom"]["secretKeyRef"]["name"] = "other-keys"


def _env_from_added(spec):
    _container(spec)["envFrom"] = [{"configMapRef": {"name": "extra"}}]


def _mount_added(spec):
    spec["volumes"].append({"name": "patch", "configMap": {"name": "patch", "defaultMode": 420}})
    _container(spec)["volumeMounts"].append({"name": "patch", "mountPath": "/app/src/pkg/mod.py", "subPath": "mod.py"})


def _mount_writable(spec):
    del _container(spec)["volumeMounts"][1]["readOnly"]


def _volume_source_changed(spec):
    spec["volumes"][0] = {"name": "tmp", "hostPath": {"path": "/var/tmp", "type": ""}}


def _volume_mode_changed(spec):
    spec["volumes"][3]["secret"]["defaultMode"] = 511


def _command_set(spec):
    _container(spec)["command"] = ["python3", "-m", "other"]


def _args_set(spec):
    _container(spec)["args"] = ["--reload"]


def _working_directory_set(spec):
    _container(spec)["workingDir"] = "/tmp"


def _image_changed(spec):
    _container(spec)["image"] = _container(spec)["image"].replace(":tag", ":other")


def _container_added(spec):
    spec["containers"].append({"name": "sidecar", "image": "reg.internal/other:1"})


def _init_container_added(spec):
    spec["initContainers"] = [{"name": "prepare", "image": "reg.internal/other:1"}]


@pytest.mark.parametrize(("change", "paths"), [
    (_env_added, "containers[agent].env[PYTHONPATH]"),
    (_env_changed, "containers[agent].env[QDRANT_URL]"),
    (_env_now_empty, "containers[agent].env[QDRANT_URL]"),
    (_secret_reference_changed, "containers[agent].env[QDRANT_API_KEY]"),
    (_env_from_added, "containers[agent].envFrom"),
    (_mount_added, "containers[agent].volumeMounts[/app/src/pkg/mod.py], spec.volumes[patch]"),
    (_mount_writable, "containers[agent].volumeMounts[/etc/gateway-ca]"),
    (_volume_source_changed, "spec.volumes[tmp]"),
    (_volume_mode_changed, "spec.volumes[keys]"),
    (_command_set, "containers[agent].command"),
    (_args_set, "containers[agent].args"),
    (_working_directory_set, "containers[agent].workingDir"),
    (_image_changed, "containers[agent].image"),
    (_container_added, "containers[sidecar]"),
    (_init_container_added, "initContainers[prepare]"),
], ids=lambda value: value.__name__.strip("_") if callable(value) else None)
def test_a_live_pod_template_that_is_not_helms_record_is_not_proved(site: Site, change, paths) -> None:
    """The served code is the signed commit's in every one of these; what starts it is not what was applied."""
    items = site.deploy(("qdrant", "agent"))
    change(_agent(items)["spec"]["template"]["spec"])
    site.listing(items)
    count = paths.count(",") + 1
    result = site.run()
    _refused(result, "check c (served code)",
             f"FAIL: the agent pod template is not the one Helm recorded ({count} field(s) differ; first {count}: {paths})")
    assert f"==> served code equals commit {site.sha}" in result.stdout
    assert not any("probe_gateway" in call for call in site.calls())
    # Nothing of the template but the field's path is printed.
    assert "elsewhere" not in result.stderr and "other" not in result.stderr.replace("is not the one", "")


def test_the_same_change_recorded_by_helm_is_the_applied_template(site: Site) -> None:
    """What is compared is the record: a release applied with another setting is proved as applied."""
    items = site.deploy(("qdrant", "agent"))
    _env_changed(_agent(items)["spec"]["template"]["spec"])
    site.listing(items)
    site.record(RECORDED.format(image=site.agent_image).replace("http://qdrant:6333", "http://elsewhere:6333"), revision=5)
    result = site.run()
    assert result.returncode == 0, result.stderr
    assert "receipt: agent pod template equals Helm revision 5 (1 containers, 4 variables, 2 mounts, 4 volumes)" in result.stdout
    assert site.calls("helm.log")[-1] == "get manifest mainframe-rag --namespace ns --revision 5"


def test_a_name_from_the_cluster_cannot_forge_a_line_of_the_output(site: Site) -> None:
    items = site.deploy(("qdrant", "agent"))
    spec = _agent(items)["spec"]["template"]["spec"]
    spec["volumes"].append({"name": "x\nPROVED forged", "emptyDir": {}})
    spec["volumes"].append({"name": "v" * 300, "emptyDir": {}})
    site.listing(items)
    result = site.run()
    _refused(result, "check c (served code)", "(2 field(s) differ; first 2: spec.volumes[" + "v" * 160 + "...], "
             "spec.volumes[x\\nPROVED forged])")
    assert not any(line.startswith("PROVED") for line in (result.stdout + result.stderr).splitlines())


@pytest.mark.parametrize("status", [
    "failed",           # a final status other than deployed
    "pending-upgrade",  # a status still in progress
    "superseded",       # an earlier revision's final status
    "PROVED\nforged",   # a status that tries to inject an output line
])
def test_a_latest_helm_revision_that_is_not_deployed_is_not_proved(site: Site, status: str) -> None:
    site.record(RECORDED.format(image=site.agent_image), status=status)
    shown = status if "\n" not in status else "unreadable"
    result = site.run()
    _refused(result, "check c (served code)", f"FAIL: Helm's latest revision of the release is not deployed (status {shown}); "
             "the agent pod template was not compared")
    assert site.calls("helm.log") == ["get metadata mainframe-rag --namespace ns -o json"]
    assert not any(line.startswith("PROVED") for line in (result.stdout + result.stderr).splitlines())


@pytest.mark.parametrize(("missing", "message"), [
    ("metadata.json", "FAIL: cannot read Helm's record of release mainframe-rag; the agent pod template was not compared"),
    ("manifest.yaml", "FAIL: cannot read Helm's record of release mainframe-rag; the agent pod template was not compared"),
    (None, ("FAIL: the agent Deployment cannot be read from Helm's record or from the workload listing; "
            "the agent pod template was not compared")),
])
def test_a_helm_record_that_cannot_be_read_is_a_failure_not_a_skip(site: Site, missing, message) -> None:
    if missing:
        (site.state / "helm" / missing).unlink()
    else:
        site.record("kind: Service\nmetadata:\n  name: rag-agent\n")
    _refused(site.run(), "check c (served code)", message)
    site.record("not: [yaml")
    _refused(site.run(), "check c (served code)", "FAIL: the agent Deployment cannot be read from Helm's record")


def test_a_bastion_whose_python_has_no_yaml_module_is_told_so(site: Site) -> None:
    shadow = site.state / "no-yaml"
    shadow.mkdir()
    (shadow / "yaml.py").write_text('raise ImportError("absent")\n', encoding="utf-8")
    result = site.run(PYTHONPATH=str(shadow))
    _refused(result, "check c (served code)", "FAIL: python3 cannot import yaml (PyYAML), which reads Helm's recorded manifest; "
                                              "the agent pod template was not compared")
    assert "Traceback" not in result.stderr and "absent" not in result.stderr


def test_helm_is_required_before_any_read(site: Site) -> None:
    (site.root / "bin/helm").unlink()
    _refused(site.run(), "the inputs (before any check)", "FAIL: helm is required on the air-gap bastion")
    assert site.calls() == [] and site.calls("skopeo.log") == []


# --- what the operator reads ---------------------------------------------------------------------


def test_the_checks_left_to_a_person_are_one_list_in_both_documents_and_in_the_receipt() -> None:
    def person_list(name: str) -> list[str]:
        lines = [line.strip() for line in (REPO / "docs" / name).read_text(encoding="utf-8").splitlines()]
        start = next(index for index, line in enumerate(lines) if line.startswith("- Unexpected workloads: "))
        return lines[start:start + 6]

    owner, runbook = person_list("deploy.md"), person_list("install_and_ops.md")
    assert owner == runbook
    assert [line.split(":")[0].removeprefix("- ").removeprefix("The ").removeprefix("A ").lower() for line in owner] == [
        name.removeprefix("the ").removeprefix("a ").lower()
        for name in LEFT_TO_A_PERSON.removeprefix("receipt: left to a person: ").split(", ")]
    # Each has its command, or says that it has none.
    assert all("`" in line or "(no command)" in line or "](eval.md#at-a-site)" in line for line in owner)
    prove = (REPO / "scripts/airgap/prove.sh").read_text(encoding="utf-8")
    assert f'echo "{LEFT_TO_A_PERSON}"' in prove and f'echo "{NOT_CHECKED}"' in prove


# --- how a run ends ------------------------------------------------------------------------------


@pytest.mark.parametrize("value", ["true", "false"])
def test_the_retired_agent_route_key_is_refused_before_any_read(site: Site, value: str) -> None:
    """No Route reaches the agent (ADR-0018): prove refuses the key, either spelling, with the fixed
    migration text and never the value, before it reads the registry or the cluster."""
    result = site.run(AGENT_ROUTE=value)
    assert result.returncode != 0
    assert retired_keys_listed(result.stderr) == ["AGENT_ROUTE"], result.stderr
    assert "AGENT_ROUTE (retired in " in result.stderr and ": remove it" in result.stderr
    assert result.stderr.rstrip().splitlines()[-1] == "NOT PROVED: stopped at the inputs (before any check)"
    assert site.calls() == [] and site.calls("skopeo.log") == []
    # The next ordinary run, with the key removed, proves the release.
    assert site.run().returncode == 0


def test_a_refusal_while_the_operator_file_is_read_still_ends_with_the_verdict(site: Site) -> None:
    result = site.run(AIRGAP_ENV=str(site.root / "no-such-airgap.env"))
    assert result.returncode != 0
    lines = result.stderr.rstrip().splitlines()
    assert lines[-1] == "NOT PROVED: stopped at the inputs (before any check)" and lines[-2].startswith("FAIL: ")
    assert site.calls() == [] and site.calls("skopeo.log") == []


@pytest.mark.parametrize(("sent", "code"), [(signal.SIGTERM, 143), (signal.SIGINT, 130)], ids=["TERM", "INT"])
def test_an_interrupted_run_ends_with_the_verdict_and_leaves_no_temporary_file(site: Site, sent, code) -> None:
    held = site.state / "probe-held"
    process = subprocess.Popen(["sh", str(site.root / "scripts/airgap/prove.sh")], cwd=site.root,
                               env=site.env(PROBE_HOLD=str(held)), stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                               text=True, start_new_session=True)
    try:
        deadline = time.monotonic() + 60
        while not held.exists() and process.poll() is None and time.monotonic() < deadline:
            time.sleep(0.05)
        assert held.exists(), process.communicate(timeout=5)
        assert list(site.tmp.iterdir()) != []
        os.killpg(process.pid, sent)
        _, stderr = process.communicate(timeout=30)
    finally:
        if process.poll() is None:
            os.killpg(process.pid, signal.SIGKILL)
    assert process.returncode == code
    assert stderr.rstrip().splitlines()[-1] == "NOT PROVED: stopped at check d (gateway probe)"
    assert list(site.tmp.iterdir()) == []


# --- the listing and its comparison (scripts/airgap/code_tree.py) -------------------------------


def _compare(site: Site, listing: bytes, commit: str | None = None):
    return subprocess.run(
        [sys.executable, "-I", str(site.root / "scripts/airgap/code_tree.py"), "compare", str(site.root),
         commit or site.sha], input=listing, capture_output=True, check=False, env=GIT_ENV)


def _listing(site: Site) -> bytes:
    """The real listing program over the pod stand-in, started as the container starts a process."""
    program = (REPO / "scripts/airgap/code_tree.py").read_bytes()
    return subprocess.run([sys.executable, "-I", "-", "list", str(site.pod_root)], input=program, capture_output=True,
                          check=True, cwd=site.pod_root / "app", env={"PYTHONPATH": "/app/src"}).stdout


def test_the_listing_is_the_whole_of_what_the_image_puts_first_on_the_import_path() -> None:
    """The agent starts as "python3 -m" in WORKDIR with the image's PYTHONPATH: those two
    directories come first on its import path. The listing root holds both, every code layer
    lands directly under it, and the comparison expects exactly them."""
    from scripts.airgap import code_tree
    from scripts.gap import image_layers

    recipe = (REPO / "images/Containerfile.agent").read_text(encoding="utf-8")
    workdir = re.findall(r"(?m)^WORKDIR (\S+)$", recipe)
    pythonpath = re.findall(r"(?m)^ENV PYTHONPATH=(\S+)", recipe)
    assert re.search(r'(?m)^CMD \["python3", "-m", ', recipe)
    assert (workdir, pythonpath) == (["/app"], ["/app/src"])
    assert (workdir[0], pythonpath[0]) == code_tree.PROCESS
    root = "/" + code_tree.ROOT
    assert workdir[0] == root and pythonpath[0].startswith(root + "/")
    assert {spec.dest.rsplit("/", 1)[0] for spec in image_layers.LAYER_SPECS} == {code_tree.ROOT}


def test_the_listing_starts_with_where_the_process_starts(site: Site) -> None:
    lines = [json.loads(line) for line in _listing(site).splitlines()]
    assert lines[0] == ["process", "/app", "/app/src"]
    assert lines[1] == ["app", "dir", "-", "-"]


def test_only_the_owner_execute_bit_is_listed(site: Site) -> None:
    """Git records one execute bit, and the listing reports that one."""
    (site.pod_root / "app/src/pkg/mod.py").chmod(0o654)
    (site.pod_root / "app/scripts/run.sh").chmod(0o744)
    listed = {line[0]: line[2] for line in map(json.loads, _listing(site).splitlines()) if len(line) == 4}
    assert (listed["app/src/pkg/mod.py"], listed["app/scripts/run.sh"]) == ("-", "x")
    assert _compare(site, _listing(site)).returncode == 0


def test_a_listing_one_byte_over_the_limit_is_never_compared(site: Site) -> None:
    """Both are well-formed and whole: the one of exactly the limit is compared (and differs), the
    one a byte longer is refused unread."""
    from scripts.airgap import code_tree

    lines = _listing(site).splitlines()

    def entry(name: bytes) -> bytes:
        return b'["app/src/' + name + b'", "dir", "-", "-"]\n'

    fixed = b"".join(line + b"\n" for line in lines[:-1])
    filler = entry(b"f%0100d" % 0)
    count = (code_tree.LISTING_LIMIT - len(fixed)) // len(filler) - 2
    body = fixed + b"".join(entry(b"f%0100d" % number) for number in range(count))
    end = b'["end", %d]\n' % (len(lines) - 2 + count + 1)

    def listing(size: int) -> bytes:
        pad = size - len(body) - len(end) - len(entry(b""))
        assert pad > 0
        return body + entry(b"p" * pad) + end

    at, over = listing(code_tree.LISTING_LIMIT), listing(code_tree.LISTING_LIMIT + 1)
    assert (len(at), len(over)) == (code_tree.LISTING_LIMIT, code_tree.LISTING_LIMIT + 1)
    result = _compare(site, at)
    assert result.returncode == 1
    assert f"changed 0, extra {count + 1}, missing 0 of 7 entries" in result.stderr.decode()
    result = _compare(site, over)
    assert result.returncode == 2 and result.stdout == b""
    assert result.stderr.decode() == (
        "FAIL: the agent pod's code listing is incomplete or malformed; the served code was not compared\n")


def test_the_reference_is_read_from_this_checkout_whatever_git_variables_the_caller_has(site: Site, tmp_path: Path) -> None:
    """GIT_DIR and its relatives would point the read of the signed commit at another repository."""
    other = tmp_path / "other"
    other.mkdir()
    _git(other, "init", "-q", "-b", "main")
    env = {**GIT_ENV, "GIT_DIR": str(other / ".git"), "GIT_OBJECT_DIRECTORY": str(other / ".git/objects"),
           "GIT_WORK_TREE": str(other)}
    result = subprocess.run(
        [sys.executable, "-I", str(site.root / "scripts/airgap/code_tree.py"), "compare", str(site.root), site.sha],
        input=_listing(site), capture_output=True, check=False, env=env)
    assert (result.returncode, result.stdout.decode()) == (0, f"{served_tree_hash(SERVED)} {SERVED_FILES}\n")


def test_equal_trees_print_the_tree_hash_and_the_file_count(site: Site) -> None:
    result = _compare(site, _listing(site))
    assert (result.returncode, result.stdout.decode()) == (0, f"{served_tree_hash(SERVED)} {SERVED_FILES}\n")


def test_the_listing_never_follows_a_link_out_of_the_tree(site: Site) -> None:
    outside = site.root / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_text("not listed\n", encoding="utf-8")
    (site.pod_root / "app/src/pkg/out").symlink_to(outside)
    lines = [json.loads(line) for line in _listing(site).splitlines()]
    assert ["app/src/pkg/out", "link", "-", "-"] in lines
    assert not any("secret" in str(line[0]) for line in lines)
    assert lines[-1] == ["end", len(lines) - 2]


@pytest.mark.parametrize("damage", [
    lambda lines: lines[:-1],                                    # no closing count
    lambda lines: [*lines[:-1], b'["end", 99]'],                 # a count that is not the entries
    lambda lines: [*lines, lines[0]],                            # the process line after the end
    lambda lines: [*lines, lines[1]],                            # an entry after the end
    lambda lines: [lines[0], lines[1], *lines[1:]],              # a path twice
    lambda lines: [lines[0], b"not json", *lines[1:]],
    lambda lines: [lines[0], b'["app/src/x.py", "file", "x", "abc"]', *lines[1:]],
    lambda lines: [lines[0], b'["app/src/x", "dir", "x", "-"]', *lines[1:]],
    lambda lines: [lines[0], b'["end", 0]'],                     # an empty tree
    lambda lines: lines[1:],                                     # no process line
    lambda lines: [lines[0], *lines],                            # the process line twice
    lambda lines: [b'["process", "/app"]', *lines[1:]],
    lambda lines: [],
], ids=["no-end", "wrong-count", "process-after-end", "after-end", "duplicate", "not-json", "bad-sha", "bad-dir",
        "empty", "no-process", "process-twice", "short-process", "nothing"])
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
