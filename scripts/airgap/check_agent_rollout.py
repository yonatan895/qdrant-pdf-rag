#!/usr/bin/env python3
"""The agent Deployment as prove.sh needs it (checks b and c): which pods answer, and whether its
pod template is the one Helm recorded.

  python3 -I check_agent_rollout.py pods NAMESPACE        stdin: get deployments,replicasets,pods -o json
      Prints "<pod> <uid>" for each pod of rag-agent's current ReplicaSet, sorted. Refuses unless the
      rollout is complete: the Deployment's generation is observed, its desired, updated, ready and
      total replica counts are equal, and every pod its selector matches belongs to the current
      ReplicaSet, is not being deleted and is Ready.
  python3 -I check_agent_rollout.py revision              stdin: helm get metadata RELEASE -o json
      Prints the revision when Helm's latest revision of the release is deployed.
  python3 -I check_agent_rollout.py template NAMESPACE MANIFEST     stdin: the same workload listing
      MANIFEST is helm get manifest for that revision. Compares COMPARED of the live Deployment's
      pod template with the recorded one and prints "<containers> <env> <mounts> <volumes>".

Exit 1: the rule does not hold. Exit 2: an input could not be read, so nothing was judged. The
messages are fixed but for counts and field paths; a path names containers, variables, volumes and
mount points (escaped and cut), never a value."""
from __future__ import annotations

import json
import re
import sys

DEPLOYMENT = "rag-agent"
REVISION = "deployment.kubernetes.io/revision"
POD_NAME = re.compile(r"[a-z0-9]([-a-z0-9.]{0,251}[a-z0-9])?")
UID = re.compile(r"[0-9A-Za-z-]{1,64}")
# What of each container is compared, then what of the pod: the fields that decide which code and
# settings a container starts with.
COMPARED = ("image", "command", "args", "workingDir", "env", "envFrom", "volumeMounts")
COMPARED_POD = ("volumes",)
# Fields the API server adds to those when the manifest leaves them out, with the value it adds.
# Only that value is ignored; any other is a difference. An empty value ("", false, [], null)
# equals an absent one: the API server does not store an empty field.
CLUSTER_ADDED = {
    ("fieldRef", "apiVersion"): "v1",              # a field reference without a version means the pod's own
    ("configMap", "defaultMode"): 420,             # file mode 0644 for a volume that names none
    ("secret", "defaultMode"): 420,
    ("projected", "defaultMode"): 420,
    ("downwardAPI", "defaultMode"): 420,
    ("serviceAccountToken", "expirationSeconds"): 3600,  # a projected token without a lifetime gets one hour
}
PATHS_NAMED = 5
PATH_LIMIT = 160

NO_DEPLOYMENT = "FAIL: the agent Deployment cannot be read from the workload listing; its pods were not named"
NOT_COMPLETE = ("FAIL: the agent rollout is not complete (desired {desired}, updated {updated}, ready {ready}, "
                "total {total}, generation observed: {observed}); a release that is still rolling out is not proved")
TERMINATING = "FAIL: {count} agent pod(s) are being deleted; a pod of an earlier revision may still answer"
OTHER_REVISION = "FAIL: {count} agent pod(s) do not belong to the current revision; an earlier revision may still answer"
POD_COUNT = "FAIL: the current revision has {count} agent pod(s), {desired} desired"
NOT_READY = "FAIL: {count} of {desired} agent pod(s) of the current revision are not Ready"
NOT_DEPLOYED = "FAIL: Helm's latest revision of the release is not deployed (status {status}); the agent pod template was not compared"
BAD_RECORD = ("FAIL: the agent Deployment cannot be read from Helm's record or from the workload listing; "
              "the agent pod template was not compared")
NO_YAML = "FAIL: python3 cannot import yaml (PyYAML), which reads Helm's recorded manifest; the agent pod template was not compared"
TEMPLATE_DIFFERS = "FAIL: the agent pod template is not the one Helm recorded ({count} field(s) differ; first {named}: {paths})"
HELM_STATUSES = ("deployed", "failed", "pending-install", "pending-upgrade", "pending-rollback", "superseded",
                 "uninstalled", "uninstalling", "unknown")


class Unreadable(ValueError):
    """An input could not be read; the caller prints the fixed message it carries."""


def shown(path: str) -> str:
    """A name from the cluster as one printable token: escaped (no line break survives) and cut."""
    text = json.dumps(path)[1:-1]
    return text if len(text) <= PATH_LIMIT else text[:PATH_LIMIT] + "..."


def agent_deployment(document: object, namespace: str) -> tuple[dict, list[dict]]:
    """(the one rag-agent Deployment of namespace, every item of namespace)."""
    items = document.get("items") if isinstance(document, dict) else None
    if not isinstance(items, list) or not all(isinstance(item, dict) for item in items):
        raise Unreadable(NO_DEPLOYMENT)
    items = [item for item in items if (item.get("metadata") or {}).get("namespace") == namespace]
    found = [item for item in items if item.get("kind") == "Deployment" and item["metadata"].get("name") == DEPLOYMENT]
    if len(found) != 1:
        raise Unreadable(NO_DEPLOYMENT)
    return found[0], items


def controlled_by(item: dict, kind: str, uid: str) -> bool:
    return any(ref.get("controller") is True and ref.get("kind") == kind and ref.get("uid") == uid
               for ref in item["metadata"].get("ownerReferences") or [])


def ready(pod: dict) -> bool:
    status = pod.get("status") or {}
    return status.get("phase") == "Running" and any(
        condition.get("type") == "Ready" and condition.get("status") == "True"
        for condition in status.get("conditions") or [])


def serving_pods(document: object, namespace: str) -> tuple[list[tuple[str, str]], list[str]]:
    """(the pods of the current ReplicaSet as (name, uid), the reasons the rollout is not complete)."""
    deployment, items = agent_deployment(document, namespace)
    meta, spec, status = deployment["metadata"], deployment.get("spec") or {}, deployment.get("status") or {}
    uid, desired = meta.get("uid"), spec.get("replicas", 1)
    labels = (spec.get("selector") or {}).get("matchLabels")
    revision = (meta.get("annotations") or {}).get(REVISION)
    current = [item for item in items if item.get("kind") == "ReplicaSet" and uid and controlled_by(item, "Deployment", uid)
               and revision and (item["metadata"].get("annotations") or {}).get(REVISION) == revision
               and not item["metadata"].get("deletionTimestamp")]
    if (not uid or meta.get("deletionTimestamp") or type(desired) is not int or desired < 1
            or not isinstance(labels, dict) or not labels or (spec.get("selector") or {}).get("matchExpressions")
            or len(current) != 1 or not current[0]["metadata"].get("uid")):
        raise Unreadable(NO_DEPLOYMENT)
    problems = []
    observed = type(meta.get("generation")) is int and status.get("observedGeneration") == meta["generation"]
    counts = {name: status.get(field, 0) for name, field in
              (("updated", "updatedReplicas"), ("ready", "readyReplicas"), ("total", "replicas"))}
    if not observed or any(count != desired for count in counts.values()):
        problems.append(NOT_COMPLETE.format(desired=desired, observed="yes" if observed else "no", **counts))
    pods = [item for item in items if item.get("kind") == "Pod"
            and all((item["metadata"].get("labels") or {}).get(key) == value for key, value in labels.items())]
    leaving = [pod for pod in pods if pod["metadata"].get("deletionTimestamp")]
    staying = [pod for pod in pods if not pod["metadata"].get("deletionTimestamp")]
    mine = [pod for pod in staying if controlled_by(pod, "ReplicaSet", current[0]["metadata"]["uid"])]
    if leaving:
        problems.append(TERMINATING.format(count=len(leaving)))
    if len(mine) != len(staying):
        problems.append(OTHER_REVISION.format(count=len(staying) - len(mine)))
    if len(mine) != desired:
        problems.append(POD_COUNT.format(count=len(mine), desired=desired))
    unready = sum(1 for pod in mine if not ready(pod))
    if unready:
        problems.append(NOT_READY.format(count=unready, desired=desired))
    named = []
    for pod in mine:
        name, pod_uid = pod["metadata"].get("name"), pod["metadata"].get("uid")
        if not isinstance(name, str) or not POD_NAME.fullmatch(name) or not isinstance(pod_uid, str) or not UID.fullmatch(pod_uid):
            raise Unreadable(NO_DEPLOYMENT)
        named.append((name, pod_uid))
    return sorted(named), problems


def latest_revision(document: object) -> tuple[int, str]:
    """(revision, status) of Helm's latest revision of the release; the status is one of Helm's own words."""
    if not isinstance(document, dict) or type(document.get("revision")) is not int or document["revision"] < 1:
        raise Unreadable(BAD_RECORD)
    status = document.get("status")
    return document["revision"], status if status in HELM_STATUSES else "unreadable"


def empty(value: object) -> bool:
    return value is None or value is False or value == "" or value == []


def stored(value: object, parent: str = "") -> object:
    """value as the API server stores it when nothing else changed: empty fields dropped, and the
    fields of CLUSTER_ADDED dropped where they hold the value the server adds."""
    if isinstance(value, dict):
        out = {}
        for key, item in value.items():
            item = stored(item, key)
            if empty(item) or ((parent, key) in CLUSTER_ADDED and type(item) in (int, str)
                               and CLUSTER_ADDED[(parent, key)] == item):
                continue
            out[key] = item
        return out
    if isinstance(value, list):
        return [stored(item, parent) for item in value]
    return value


def _named(items: object, key: str) -> dict[str, object]:
    """A list of objects as a mapping by its key (name, or the mount point)."""
    if not isinstance(items, list):
        raise Unreadable(BAD_RECORD)
    out: dict[str, object] = {}
    for item in items:
        if not isinstance(item, dict) or not isinstance(item.get(key), str) or item[key] in out:
            raise Unreadable(BAD_RECORD)
        out[item[key]] = item
    return out


def template_differences(recorded: dict, live: dict) -> tuple[list[str], tuple[int, int, int, int]]:
    """(paths of the fields that differ, counts of what was compared) for two pod specs."""
    paths: list[str] = []
    env = mounts = 0

    def listed(where: str, field: str, ours: object, theirs: object) -> int:
        if field in ("command", "args", "envFrom"):
            if stored(ours or []) != stored(theirs or []):
                paths.append(f"{where}.{field}")
            return 0
        key = "mountPath" if field == "volumeMounts" else "name"
        a, b = _named(ours or [], key), _named(theirs or [], key)
        for name in sorted(a.keys() | b.keys()):
            if stored(a.get(name)) != stored(b.get(name)):
                paths.append(f"{where}.{field}[{shown(name)}]")
        return len(a)

    containers = 0
    for group in ("initContainers", "containers"):
        ours, theirs = _named(recorded.get(group) or [], "name"), _named(live.get(group) or [], "name")
        containers += len(ours)
        for name in sorted(ours.keys() | theirs.keys()):
            where = f"{group}[{shown(name)}]"
            a, b = ours.get(name), theirs.get(name)
            if not isinstance(a, dict) or not isinstance(b, dict):
                paths.append(where)
                continue
            for field in COMPARED:
                if field in ("image", "workingDir"):
                    if stored(a.get(field)) != stored(b.get(field)):
                        paths.append(f"{where}.{field}")
                    continue
                count = listed(where, field, a.get(field), b.get(field))
                env += count if field == "env" else 0
                mounts += count if field == "volumeMounts" else 0
    volumes = 0
    for field in COMPARED_POD:
        volumes += listed("spec", field, recorded.get(field), live.get(field))
    return paths, (containers, env, mounts, volumes)


def recorded_pod_spec(manifest: str) -> dict:
    try:
        import yaml
    except ImportError:
        raise Unreadable(NO_YAML) from None
    try:
        found = [doc for doc in yaml.safe_load_all(manifest) if isinstance(doc, dict) and doc.get("kind") == "Deployment"
                 and (doc.get("metadata") or {}).get("name") == DEPLOYMENT]
        if len(found) != 1:
            raise ValueError
        return _pod_spec(found[0])
    except (yaml.YAMLError, ValueError):
        raise Unreadable(BAD_RECORD) from None


def _pod_spec(deployment: dict) -> dict:
    spec = ((deployment.get("spec") or {}).get("template") or {}).get("spec")
    if not isinstance(spec, dict) or not spec.get("containers"):
        raise Unreadable(BAD_RECORD)
    return spec


def main(argv: list[str]) -> int:
    try:
        if argv[:1] == ["pods"] and len(argv) == 2:
            pods, problems = serving_pods(json.load(sys.stdin), argv[1])
            for problem in problems:
                print(problem, file=sys.stderr)
            if problems:
                return 1
            for name, uid in pods:
                print(name, uid)
            return 0
        if argv == ["revision"]:
            revision, status = latest_revision(json.load(sys.stdin))
            if status != "deployed":
                print(NOT_DEPLOYED.format(status=status), file=sys.stderr)
                return 1
            print(revision)
            return 0
        if argv[:1] == ["template"] and len(argv) == 3:
            with open(argv[2], encoding="utf-8") as handle:
                recorded = recorded_pod_spec(handle.read())
            try:
                live = _pod_spec(agent_deployment(json.load(sys.stdin), argv[1])[0])
            except Unreadable:
                raise Unreadable(BAD_RECORD) from None
            paths, counts = template_differences(recorded, live)
            if paths:
                print(TEMPLATE_DIFFERS.format(count=len(paths), named=min(len(paths), PATHS_NAMED),
                                              paths=", ".join(paths[:PATHS_NAMED])), file=sys.stderr)
                return 1
            print(*counts)
            return 0
    except Unreadable as exc:
        print(exc, file=sys.stderr)
        return 2
    except (ValueError, KeyError, TypeError, AttributeError, OSError):
        print(BAD_RECORD if argv[:1] in (["template"], ["revision"]) else NO_DEPLOYMENT, file=sys.stderr)
        return 2
    print("usage: check_agent_rollout.py pods NAMESPACE | revision | template NAMESPACE MANIFEST", file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
