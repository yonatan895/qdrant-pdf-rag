#!/bin/sh
# AIR-GAP SIDE, read-only: is the release that was applied the release that is serving?
#
#   sh scripts/airgap/prove.sh
#
# Five checks in this order, stopping at the first failure:
#   a. each role's registry image has the signed config digest (image_identity.sh);
#   b. the running pods use those images;
#   c. the code the agent pod serves is the signed commit's (code_tree.py): every entry at and
#      under /app/src and /app/scripts against the commit's git objects. The ingest role runs
#      as a Job, so no ingest pod exists here: its image is covered by (a) only;
#   d. the gateway probe, from the agent pod;
#   e. the smoke (smoke.sh, unchanged), which must have searched.
# It writes nothing to the cluster or the registry and uses no writer credential. It ends with
# "PROVED <commit> <release identity> code=<tree hash>" and the receipt: hashes, counts and
# durations only. A check that cannot run fails. Left to a person, or needing a value from
# before the deploy: unexpected workloads (the list of expected ones is the chart render's),
# the Open WebUI pod identity, sign-in, a saved chat, a rating and the eval session.

. "$(dirname -- "$0")/common.sh"
. "$(dirname -- "$0")/image_identity.sh"
. "$(dirname -- "$0")/preflight.sh"

# Whatever stops the run, its last line says so and names the check.
PROVE_CHECK="the inputs (before any check)"
PROVE_TMP=""
trap '_rc=$?; [ -z "$PROVE_TMP" ] || rm -rf "$PROVE_TMP"; [ "$_rc" -eq 0 ] || echo "NOT PROVED: stopped at $PROVE_CHECK" >&2; exit "$_rc"' EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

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

# (a) reads back what deploy reads back, and the ingest image; (b) binds what deploy binds,
# the gateways and the bridge included (deploy checks each after its own rollout).
select_release_images
REGISTRY_ROLES="$DEPLOY_IMAGES ingest"
RUNNING_ROLES=$RUNNING_IMAGES
[ "$SPLUNK_GATEWAY_ENABLED" != "true" ] || RUNNING_ROLES="$RUNNING_ROLES splunk_gateway"
[ "$GITLAB_GATEWAY_ENABLED" != "true" ] || RUNNING_ROLES="$RUNNING_ROLES gitlab_gateway"
[ "$ZOS_READ_ENABLED" != "true" ] || RUNNING_ROLES="$RUNNING_ROLES zos_bridge"
PROBE_TOKENS=${GATEWAY_PROBE_MAX_TOKENS:-16}

if [ "${AIRGAP_DRYRUN:-0}" = "1" ]; then
    for _role in $REGISTRY_ROLES; do
        echo "[dryrun] skopeo inspect --raw docker://$(image_role_ref "$_role")"
    done
    echo "[dryrun] $KC -n $NAMESPACE get deployments,statefulsets,replicasets,pods -o json (running images of: $RUNNING_ROLES)"
    echo "[dryrun] $KC -n $NAMESPACE exec -i deploy/rag-agent -c agent -- python3 -I - list < scripts/airgap/code_tree.py"
    echo "[dryrun] python3 -I scripts/airgap/code_tree.py compare . $IMAGE_SHA"
    echo "[dryrun] $KC -n $NAMESPACE exec deploy/rag-agent -- python3 /app/scripts/probe_gateway.py --max-tokens $PROBE_TOKENS"
    sh scripts/airgap/smoke.sh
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

begin_check a "registry images"
# shellcheck disable=SC2086
verify_registry_images $REGISTRY_ROLES
end_check

begin_check b "running images"
# shellcheck disable=SC2086
verify_running_images $RUNNING_ROLES
end_check

begin_check c "served code"
$KC -n "$NAMESPACE" exec -i deploy/rag-agent -c agent -- python3 -I - list \
    < scripts/airgap/code_tree.py > "$PROVE_TMP/served" ||
    die "cannot list the served code in the agent pod (deploy/rag-agent, container agent); the served code was not compared"
python3 -I scripts/airgap/code_tree.py compare "$REPO_ROOT" "$IMAGE_SHA" \
    < "$PROVE_TMP/served" > "$PROVE_TMP/code" || exit 1
read -r CODE_HASH CODE_FILES < "$PROVE_TMP/code"
echo "==> served code equals commit $IMAGE_SHA ($CODE_FILES files, agent pod; ingest: image id only)"
end_check

begin_check d "gateway probe"
$KC -n "$NAMESPACE" exec deploy/rag-agent -- python3 /app/scripts/probe_gateway.py \
    --max-tokens "$PROBE_TOKENS"
end_check

begin_check e "smoke"
_smoke_rc=0
sh scripts/airgap/smoke.sh > "$PROVE_TMP/smoke" || _smoke_rc=$?
cat "$PROVE_TMP/smoke"
[ "$_smoke_rc" -eq 0 ] || exit "$_smoke_rc"
grep -qx 'Status:          ACCEPTANCE CRITERIA PASSED' "$PROVE_TMP/smoke" ||
    die "the smoke did not search (nothing ingested yet); a release that has not answered a search is not proved"
end_check

echo ""
echo "PROVED $IMAGE_SHA $RELEASE_IDENTITY code=$CODE_HASH"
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
echo "receipt: code tree $CODE_HASH ($CODE_FILES files, agent pod; ingest: image id only)"
echo "receipt: seconds$DURATIONS total=$(( $(date +%s) - PROVE_START ))"
echo "not proved here: unexpected workloads, the Open WebUI pod identity, sign-in, a saved chat, a rating, the eval session"
