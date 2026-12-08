#!/bin/sh
# AIR-GAP SIDE, read-only: is the release that was applied the release that is serving?
#
#   sh scripts/airgap/prove.sh
#
# Five checks in this order, stopping at the first failure:
#   a. each role's registry image has the signed config digest (image_identity.sh);
#   b. the running pods use those images, and the agent's rollout is complete: its current
#      revision's pods are Ready and no other agent pod exists (check_agent_rollout.py). Those
#      pods are named here, and the checks below run in them;
#   c. in each of those pods, /app holds exactly the signed commit's code and the container starts
#      in the image's working directory with its PYTHONPATH (code_tree.py); then the agent pod
#      template is the one Helm recorded for its deployed revision. The ingest role runs as a
#      Job, so no ingest pod exists here: its image is covered by (a) only;
#   d. the gateway probe, from the first of those pods;
#   e. the smoke (smoke.sh, unchanged), which must have searched; the agent pods are then read
#      again and must be the same pods, still the only ones and Ready.
# It writes nothing to the cluster, the registry or this checkout. Its last line is the verdict:
# "PROVED <commit> <release identity> code=<tree hash>" after the receipt (hashes, counts and
# durations, then what was not checked and what is left to a person), or "NOT PROVED: stopped at
# <check>". A check that cannot run fails.

# Whatever stops the run, its last line says so and names the check: set before anything is
# sourced, so a refusal while the operator file is read ends the same way.
PROVE_CHECK="the inputs (before any check)"
PROVE_TMP=""
trap '_rc=$?; [ -z "$PROVE_TMP" ] || rm -rf "$PROVE_TMP"; [ "$_rc" -eq 0 ] || echo "NOT PROVED: stopped at $PROVE_CHECK" >&2; exit "$_rc"' EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

. "$(dirname -- "$0")/common.sh"
. "$(dirname -- "$0")/image_identity.sh"
. "$(dirname -- "$0")/preflight.sh"

refuse_retired_keys
resolve_aliases
require_env INTERNAL_REGISTRY NAMESPACE STORAGE_CLASS
resolve_observability
resolve_agent_route
resolve_feedback
resolve_openwebui
resolve_splunk_gateway
resolve_gitlab_gateway
resolve_zos_read
require_image_sha
MANIFEST=$(find_manifest)
check_manifest_sha
check_checkout_sha
resolve_qdrant_release_inputs
require_kc
KC=${KC:-$(kc)}
command -v helm >/dev/null 2>&1 || die "helm is required on the air-gap bastion"

# (a) reads back what deploy reads back, and the ingest image; (b) binds what deploy binds,
# the gateways and the bridge included (deploy checks each after its own rollout).
select_release_images
REGISTRY_ROLES="$DEPLOY_IMAGES ingest"
RUNNING_ROLES="$RUNNING_IMAGES$LATE_IMAGES"
PROBE_TOKENS=${GATEWAY_PROBE_MAX_TOKENS:-16}
WORKLOADS="deployments,statefulsets,replicasets,pods"

if [ "${AIRGAP_DRYRUN:-0}" = "1" ]; then
    for _role in $REGISTRY_ROLES; do
        echo "[dryrun] skopeo inspect --raw docker://$(image_role_ref "$_role")"
    done
    echo "[dryrun] $KC -n $NAMESPACE get $WORKLOADS -o json (running images of: $RUNNING_ROLES; the Ready pods of the agent's current revision)"
    echo "[dryrun] $KC -n $NAMESPACE exec -i pod/<each agent pod> -c agent -- python3 -I - list < scripts/airgap/code_tree.py"
    echo "[dryrun] python3 -I scripts/airgap/code_tree.py compare . $IMAGE_SHA"
    echo "[dryrun] helm get metadata mainframe-rag --namespace $NAMESPACE -o json"
    echo "[dryrun] helm get manifest mainframe-rag --namespace $NAMESPACE --revision <the deployed revision>"
    echo "[dryrun] $KC -n $NAMESPACE exec pod/<first agent pod> -c agent -- python3 /app/scripts/probe_gateway.py --max-tokens $PROBE_TOKENS"
    sh scripts/airgap/smoke.sh
    echo "[dryrun] $KC -n $NAMESPACE get $WORKLOADS -o json (the same agent pods, still Ready)"
    echo "[dryrun] nothing was read from the registry or the cluster; nothing is proved"
    exit 0
fi

# The digest checks skip without a packed MANIFEST; here that is a failure, not a skip.
[ -n "$MANIFEST" ] ||
    die "no packed MANIFEST: there is no signed release to prove the cluster against; run from the checkout that bootstrap.sh creates from the signed bundle"
RELEASE_IDENTITY=$(sha256sum "$(dirname -- "$MANIFEST")/SHA256SUMS" | awk '{print $1}')

PROVE_TMP=$(mktemp -d) || die "cannot create a temporary directory"
PROVE_START=$(date +%s)
DURATIONS=""

# $1 = letter, $2 = name: names the check a failure stops at, and times it.
begin_check() {
    PROVE_CHECK="check $1 ($2)"
    echo "==> prove $1: $2"
    _check_letter=$1
    _check_start=$(date +%s)
}
end_check() {
    DURATIONS="$DURATIONS $_check_letter=$(( $(date +%s) - _check_start ))"
}
# $1 = a workload listing, $2 = file receiving "<pod> <uid>" per agent pod of a complete rollout.
agent_pods() {
    python3 -I scripts/airgap/check_agent_rollout.py pods "$NAMESPACE" < "$1" > "$2"
}

begin_check a "registry images"
# shellcheck disable=SC2086
verify_registry_images $REGISTRY_ROLES
end_check

begin_check b "running images"
RUNNING_INVENTORY="$PROVE_TMP/workloads"
# shellcheck disable=SC2086
verify_running_images $RUNNING_ROLES
agent_pods "$PROVE_TMP/workloads" "$PROVE_TMP/pods"
AGENT_PODS=$(cut -d' ' -f1 "$PROVE_TMP/pods")
end_check

begin_check c "served code"
POD_COUNT=0
for _pod in $AGENT_PODS; do
    $KC -n "$NAMESPACE" exec -i "pod/$_pod" -c agent -- python3 -I - list \
        < scripts/airgap/code_tree.py > "$PROVE_TMP/served" ||
        die "cannot list the served code in an agent pod (container agent); the served code was not compared"
    python3 -I scripts/airgap/code_tree.py compare "$REPO_ROOT" "$IMAGE_SHA" \
        < "$PROVE_TMP/served" > "$PROVE_TMP/code"
    POD_COUNT=$((POD_COUNT + 1))
done
read -r CODE_HASH CODE_FILES < "$PROVE_TMP/code"
echo "==> served code equals commit $IMAGE_SHA ($CODE_FILES files, in each of $POD_COUNT agent pods; ingest: image id only)"
helm get metadata mainframe-rag --namespace "$NAMESPACE" -o json > "$PROVE_TMP/helm" ||
    die "cannot read Helm's record of release mainframe-rag; the agent pod template was not compared"
HELM_REVISION=$(python3 -I scripts/airgap/check_agent_rollout.py revision < "$PROVE_TMP/helm")
helm get manifest mainframe-rag --namespace "$NAMESPACE" --revision "$HELM_REVISION" > "$PROVE_TMP/recorded" ||
    die "cannot read Helm's record of release mainframe-rag; the agent pod template was not compared"
# Without -I, as deploy's own manifest checks run: PyYAML is found wherever deploy finds it.
TEMPLATE=$(python3 scripts/airgap/check_agent_rollout.py template "$NAMESPACE" "$PROVE_TMP/recorded" < "$PROVE_TMP/workloads")
echo "==> agent pod template equals Helm's record (revision $HELM_REVISION)"
end_check

begin_check d "gateway probe"
# shellcheck disable=SC2086
set -- $AGENT_PODS
$KC -n "$NAMESPACE" exec "pod/$1" -c agent -- python3 /app/scripts/probe_gateway.py \
    --max-tokens "$PROBE_TOKENS"
end_check

begin_check e "smoke"
_smoke_rc=0
sh scripts/airgap/smoke.sh > "$PROVE_TMP/smoke" || _smoke_rc=$?
cat "$PROVE_TMP/smoke"
[ "$_smoke_rc" -eq 0 ] || exit "$_smoke_rc"
grep -qx 'Status:          ACCEPTANCE CRITERIA PASSED' "$PROVE_TMP/smoke" ||
    die "the smoke did not search (nothing ingested yet); a release that has not answered a search is not proved"
# The smoke asks deploy/rag-agent, so the client picks its pod: the pods are read again, and they
# must be the pods named at check b, still the only agent pods and Ready.
$KC -n "$NAMESPACE" get "$WORKLOADS" -o json > "$PROVE_TMP/workloads-after" ||
    die "cannot read the agent pods again after the smoke"
agent_pods "$PROVE_TMP/workloads-after" "$PROVE_TMP/pods-after"
cmp -s "$PROVE_TMP/pods" "$PROVE_TMP/pods-after" ||
    die "the agent pods changed while prove ran: the pods that answered may not be the pods that were checked; run prove again"
end_check

echo ""
echo "receipt: commit $IMAGE_SHA"
echo "receipt: release identity $RELEASE_IDENTITY (origin $VERIFIED_RELEASE_ORIGIN)"
_roles=0
for _role in $REGISTRY_ROLES; do
    _upper=$(printf '%s' "$_role" | tr 'a-z' 'A-Z')
    eval "_digest=\${IMAGE_DIGEST_${_upper}}"
    echo "receipt: image $_role $_digest"
done
for _role in $RUNNING_ROLES; do
    _roles=$((_roles + 1))
done
echo "receipt: running workloads on those images: $_roles roles"
echo "receipt: agent pods $POD_COUNT of $POD_COUNT Ready, all of the current revision, the same pods before and after"
echo "receipt: code tree $CODE_HASH ($CODE_FILES files, in each of $POD_COUNT agent pods; ingest: image id only)"
# shellcheck disable=SC2086
set -- $TEMPLATE
echo "receipt: agent pod template equals Helm revision $HELM_REVISION ($1 containers, $2 variables, $3 mounts, $4 volumes)"
echo "receipt: seconds$DURATIONS total=$(( $(date +%s) - PROVE_START ))"
echo "receipt: not checked: that Helm's record is this checkout's render of airgap.env; pod template fields other than image, command, args, working directory, variables, mounts and volumes; the content of the Secrets and ConfigMaps the template names; changes made to a pod at admission; the interpreter and installed packages (image id only); the pods of every other workload beyond image id and Running"
echo "receipt: left to a person: unexpected workloads, the Open WebUI pod identity, sign-in, a saved chat, a rating, the eval session"
echo "PROVED $IMAGE_SHA $RELEASE_IDENTITY code=$CODE_HASH"
