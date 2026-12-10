#!/bin/sh
# One-shot ingest Job against the production stack:
#   sh scripts/tools/run-task.sh airgap:ingest CORPUS_PVC=<existing-pvc>
# Mounts the corpus PVC (any backing, e.g. read-only NFS) read-only at /corpus; never hash mode.

. "$(dirname -- "$0")/common.sh"
. "$(dirname -- "$0")/image_identity.sh"
. "$(dirname -- "$0")/one_shot_job.sh"

enforce_product_rules
resolve_aliases
require_env INTERNAL_REGISTRY NAMESPACE IMAGE_SHA CORPUS_PVC EMBED_MODEL DENSE_DIM EMBED_MODEL_REVISION EMBED_BASE_URL STORAGE_CLASS
require_embed_revision
check_secret_name "${GATEWAY_API_KEY_SECRET:-}" GATEWAY_API_KEY_SECRET
check_secret_name "${PULL_SECRET:-}" PULL_SECRET
check_secret_name "${GATEWAY_CA_CONFIGMAP:-}" GATEWAY_CA_CONFIGMAP
resolve_observability
case "$IMAGE_SHA" in
    ""|HEAD) die "IMAGE_SHA must be the packed git SHA (see dist/MANIFEST.txt)" ;;
esac
MANIFEST=$(find_manifest)
check_manifest_sha
check_checkout_sha
check_gap_release_stage "$MANIFEST"
require_kc
refuse_nfs_storage
KC=${KC:-$(kc)}
check_gateway_ca
# Before any cluster change; on the release path the Job then renders the image as repository@digest.
verify_registry_images ingest

QDRANT_URL="http://${QDRANT_RELEASE}:6333"
INGEST_TIMEOUT=${INGEST_TIMEOUT:-3600}
INGEST_WORK_SIZE=${INGEST_WORK_SIZE:-100Gi}   # CI-rehearsal knob; default = prod size
# Fails closed before rendering or any cluster mutation.
validate_collection_policy required
mkdir -p dist

# Maintenance flags go through this validated launcher, never ad-hoc applies. One Job
# name and the shared ingest-work PVC keep the host-local target lock meaningful (there
# is no distributed lock). Labels may carry '/', '|' and spaces: only shell/YAML
# breakers are rejected; the backend refuses revisions outside the approved inventory.
REINGEST=$(bool_flag INGEST_REINGEST false)
if [ -n "${INGEST_RETIRE_DOCS:-}" ]; then
    _old_ifs=$IFS
    _nl='
'
    IFS=",$_nl"
    set -f  # operator input is data, never a pathname pattern
    for _entry in $INGEST_RETIRE_DOCS; do
        _entry=$(printf '%s' "$_entry" | sed -e 's/^[[:space:]]*//' -e 's/[[:space:]]*$//')
        [ -n "$_entry" ] || continue
        case "$_entry" in
            @*|*@) die "malformed INGEST_RETIRE_DOCS entry '$_entry': expected DOCID or DOCID@SOURCEREV (empty side of '@')" ;;
            *'"'*|*\\*|*\**|*\?*) die "malformed INGEST_RETIRE_DOCS entry '$_entry': quotes, backslashes and wildcards are not allowed" ;;
        esac
        if printf '%s' "$_entry" | LC_ALL=C grep -q '[[:cntrl:]]'; then
            die "malformed INGEST_RETIRE_DOCS entry: control characters are not allowed"
        fi
    done
    set +f
    IFS=$_old_ifs
    unset _old_ifs _nl _entry
fi

echo "==> Helm: explicit ingest Job (corpus PVC: $CORPUS_PVC)"
# Opt out of deploy-owned parts: the Route, Open WebUI (its Route needs the service CA
# only deploy fetches), the Splunk and GitLab gateways (need Open WebUI), z/OS reads (live reads need it)
# and tool research (an answer-path mode; its dataset_read needs z/OS reads).
OPENWEBUI_ENABLED=false SPLUNK_GATEWAY_ENABLED=false GITLAB_GATEWAY_ENABLED=false ZOS_READ_ENABLED=false \
    TOOL_RESEARCH_ENABLED=false TOOL_RESEARCH_TOOLS= map_app_values --out dist/mainframe-rag-ingest-values.yaml
helm template mainframe-rag charts/mainframe-rag -f dist/mainframe-rag-ingest-values.yaml \
    --namespace "$NAMESPACE" --show-only templates/ingest-job.yaml > dist/ingest-rendered.yaml
helm template mainframe-rag charts/mainframe-rag -f dist/mainframe-rag-ingest-values.yaml \
    --namespace "$NAMESPACE" --show-only templates/ingest-work-pvc.yaml > dist/ingest-work-rendered.yaml
fail_on_placeholders dist/ingest-rendered.yaml ingest
# CI-rehearsal knob (never set in the air gap): client-side strategic-merge patch of the
# rendered Job (e.g. lab-quota resources); the production template stays untouched.
INGEST_EXTRA_PATCH=${INGEST_EXTRA_PATCH:-}
if [ -n "$INGEST_EXTRA_PATCH" ]; then
    require_ci_rehearsal INGEST_EXTRA_PATCH "$INGEST_SIZING_KEYS"
    [ -f "$INGEST_EXTRA_PATCH" ] || die "INGEST_EXTRA_PATCH file not found: $INGEST_EXTRA_PATCH"
    $KC patch --local -f dist/ingest-rendered.yaml \
        -p "$(cat "$INGEST_EXTRA_PATCH")" -o yaml > dist/ingest-rendered-patched.yaml
    # Only container resources may differ; no hash-embedding env may appear.
    python3 scripts/airgap/check_ingest_patch.py dist/ingest-rendered.yaml dist/ingest-rendered-patched.yaml ||
        die "INGEST_EXTRA_PATCH may only change container resources (the patched Job differs elsewhere)"
    mv dist/ingest-rendered-patched.yaml dist/ingest-rendered.yaml
fi
check_ingest_qdrant_key dist/ingest-rendered.yaml ingest
require_gateway_secret_keys embed-api-key context-llm-api-key
require_secret_keys "${PULL_SECRET:-}" .dockerconfigjson

# The scratch PVC is deliberately outside the app release: create it only when absent.
if [ "${AIRGAP_DRYRUN:-0}" != "1" ]; then
    _scratch=$($KC -n "$NAMESPACE" get pvc ingest-work --ignore-not-found -o name) || die "cannot check ingest-work PVC"
    if [ -z "$_scratch" ]; then
        $KC apply -f dist/ingest-work-rendered.yaml
    fi
fi
# Jobs are immutable; wait for the old pods too: a terminating pod may hold the publisher lock.
if [ "${AIRGAP_DRYRUN:-0}" = "1" ]; then
    echo "[dryrun] $KC -n $NAMESPACE delete job ingest --ignore-not-found --cascade=foreground --wait=true"
else
    $KC -n "$NAMESPACE" delete job ingest --ignore-not-found --cascade=foreground --wait=true
fi
run $KC apply -f dist/ingest-rendered.yaml

if [ "${AIRGAP_DRYRUN:-0}" = "1" ]; then
    echo "[dryrun] $KC -n $NAMESPACE wait --for=condition=complete job/ingest --timeout=${INGEST_TIMEOUT}s"
    echo "[dryrun] rendered manifest kept at dist/ingest-rendered.yaml"
else
    watch_one_shot_job ingest "$INGEST_TIMEOUT" airgap:ingest follow
fi

next_step "sh scripts/tools/run-task.sh airgap:smoke"
