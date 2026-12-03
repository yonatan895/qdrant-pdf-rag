#!/bin/sh
# AIR-GAP SIDE (issue #15): deploy Qdrant (vendored chart, PROD sizing) and the
# agent (first-party Helm chart) into $NAMESPACE, then wait for Ready.
#
#   sh scripts/tools/run-task.sh airgap:deploy
#
# Prod Qdrant: 3 replicas / 500Gi RWO block / unprivileged / ClusterIP, no
# Route (charts/qdrant-openshift.values.yaml is never shrunk). No NFS. No Cloud.

. "$(dirname -- "$0")/common.sh"
. "$(dirname -- "$0")/image_identity.sh"
. "$(dirname -- "$0")/preflight.sh"

require_qdrant_values_file

enforce_product_rules
resolve_aliases
require_env INTERNAL_REGISTRY NAMESPACE STORAGE_CLASS EMBED_MODEL DENSE_DIM EMBED_MODEL_REVISION EMBED_BASE_URL
require_embed_revision
check_secret_name "${GATEWAY_API_KEY_SECRET:-}" GATEWAY_API_KEY_SECRET
check_secret_name "${PULL_SECRET:-}" PULL_SECRET
check_secret_name "${GATEWAY_CA_CONFIGMAP:-}" GATEWAY_CA_CONFIGMAP
resolve_observability
resolve_agent_route
resolve_network_policy
resolve_feedback
resolve_openwebui
resolve_splunk_gateway
resolve_zos_read
refuse_unknown_zos_keys
require_image_sha
# Cross-check against the packed MANIFEST when it is reachable (dist/ or ../).
MANIFEST=$(find_manifest)
check_manifest_sha
# The executing checkout itself must resolve to the packed SHA (issue #414):
# an explicitly set IMAGE_SHA alone never changes which code executes.
check_checkout_sha
# A gap bundle deploys only as a declared rehearsal or promotion (#1338).
check_gap_release_stage "$MANIFEST"
select_qdrant_chart
require_kc
command -v helm >/dev/null 2>&1 || die "helm is required on the air-gap bastion"

# Operator console Route (ADR-0004, issue #373): rendering the OAuth sidecar
# and the reencrypt Route needs a recorded oauth-proxy pin (not the
# sha256:PENDING placeholder) that matches the chart and the packed bundle.
if [ "$AGENT_ROUTE" = "true" ]; then
    require_oauth_pin
    echo "==> Notice: the console Route authenticates any OpenShift user (oauth-proxy --email-domain=*, no SAR); restrict the cohort with the site's approved mechanism (issue #373)"
fi

# Issue #373: the agent's unauthenticated HTTP port is namespace-scoped by
# default. Enforcement and coexistence with site policies are site evidence.
echo "==> NetworkPolicy $(describe_network_policy)"
# Issue #804: the answer-feedback service is default off; enabling it refuses
# (in map_values.py, before any mutation) a missing Secret name or a disabled
# agent NetworkPolicy. Content stays on the kept claim even when disabled later.
echo "==> Feedback service $(describe_feedback)"
# Issue #1074 (ADR-0007): the Open WebUI docs front end is default off. Enabling
# needs the recorded image pin (images.txt, chart and packed bundle agree);
# map_values.py refuses missing OIDC/host/IdP-egress settings before mutation.
if [ "$OPENWEBUI_ENABLED" = "true" ]; then
    require_openwebui_pin
fi
echo "==> Open WebUI front end $(describe_openwebui)"
# Issue #1077 (ADR-0015): team tools, the Splunk gateway, default off. It runs
# the verified agent image; map_values.py refuses missing or invalid inputs
# (Open WebUI off, files, CIDRs, model connection) before any mutation.
echo "==> Splunk gateway $(describe_splunk_gateway)"
# Issue #1294 (ADR-0012): the read-only z/OS FTP bridge, default off. It runs
# the verified agent image; map_values.py refuses missing or invalid inputs and
# the ADR's unsafe combinations (roles, Route, policy, namespaces) before any
# mutation.
echo "==> z/OS reads $(describe_zos_read)"

refuse_nfs_storage
resolve_qdrant_release_inputs
QDRANT_URL="http://${QDRANT_RELEASE}:6333"

# Registry image identity (issue #272), before any cluster change and for every
# entry path (load -> deploy, pipeline --skip-load, standalone deploy): each
# deployed image must be the packed one. First-party images are then rendered
# as repository@digest; the Qdrant digest is checked against the pods below.
DEPLOY_IMAGES="qdrant agent"
# OpenObserve is the only trace backend (ADR-0006, #956): with tracing on, the
# chart renders it (and, with metrics on, the otelcol collector), so those are
# identity-checked.
[ "$OTEL_BUNDLED" != "1" ] || DEPLOY_IMAGES="$DEPLOY_IMAGES openobserve"
# otelcol (the /metrics scraper) renders only with metrics on (OTEL_COLLECTOR).
[ "$OTEL_COLLECTOR" != "1" ] || DEPLOY_IMAGES="$DEPLOY_IMAGES otelcol"
[ "$AGENT_ROUTE" != "true" ] || DEPLOY_IMAGES="$DEPLOY_IMAGES oauth_proxy"
[ "$OPENWEBUI_ENABLED" != "true" ] || DEPLOY_IMAGES="$DEPLOY_IMAGES openwebui openwebui_proxy"
# shellcheck disable=SC2086
verify_registry_images $DEPLOY_IMAGES
# The feedback pod runs the agent image: no extra registry read-back, but its
# own StatefulSet is bound to the verified agent digest after rollout.
RUNNING_IMAGES=$DEPLOY_IMAGES
[ "$FEEDBACK_ENABLED" != "true" ] || RUNNING_IMAGES="$RUNNING_IMAGES feedback"

KC=${KC:-$(kc)}
# Issue #1301: the read-only preflight, shared with airgap:validate (preflight.sh).
# dist keeps the release values, the render and the inventories the steps
# below use.
preflight_cluster_inputs dist
preflight_render dist
rm -f dist/openobserve-rendered.yaml dist/servicemonitor-rendered.yaml dist/agent-route.yaml
if [ "$OTEL_BUNDLED" = "1" ]; then
    cat dist/app-helm-render/mainframe-rag/templates/openobserve-*.yaml > dist/openobserve-rendered.yaml
fi
if [ "$SERVICEMONITOR_DEPLOY" = "1" ]; then
    cp dist/app-helm-render/mainframe-rag/templates/servicemonitor.yaml dist/servicemonitor-rendered.yaml
fi
if [ "$AGENT_ROUTE" = "true" ]; then
    cp dist/app-helm-render/mainframe-rag/templates/route.yaml dist/agent-route.yaml
fi
preflight_cluster_state dist

echo "==> Namespace: $NAMESPACE"
if [ "${AIRGAP_DRYRUN:-0}" != "1" ]; then
    if ! $KC get namespace "$NAMESPACE" >/dev/null 2>&1; then
        if command -v oc >/dev/null 2>&1; then
            oc new-project "$NAMESPACE"
        else
            $KC create namespace "$NAMESPACE"
        fi
    fi
fi

# Retire a disabled or confirmed incompatible owned Route before release work.
# Early Helm/rollout failure must not preserve known direct access. A valid
# existing OAuth Route, including operator host/certificate choices, stays.
if [ "${OWNED_ROUTE_PRESENT:-0}" = "1" ] && { [ "$AGENT_ROUTE" != "true" ] || [ "${OWNED_ROUTE_INCOMPATIBLE:-0}" = "1" ]; }; then
    echo "==> Removing disabled or incompatible owned Route rag-agent before the release"
    $KC -n "$NAMESPACE" delete route.route.openshift.io/rag-agent --ignore-not-found ||
        die "cannot remove disabled or incompatible owned Route rag-agent before the release"
fi
if [ "${OPENWEBUI_ROUTE_INCOMPATIBLE:-0}" = "1" ]; then
    echo "==> Removing incompatible owned Route rag-openwebui before the release"
    $KC -n "$NAMESPACE" delete route.route.openshift.io/rag-openwebui --ignore-not-found ||
        die "cannot remove incompatible owned Route rag-openwebui before the release"
fi

echo "==> Helm: Qdrant from the vendored chart with PROD values"
set -- -n "$NAMESPACE" \
    -f charts/qdrant-openshift.values.yaml \
    --set-string "image.repository=$INTERNAL_REGISTRY/qdrant/qdrant" \
    --set-string "image.tag=$QDRANT_TAG" \
    --set-string "persistence.storageClassName=$STORAGE_CLASS" \
    --set-string "snapshotPersistence.storageClassName=$SNAPSHOT_STORAGE_CLASS"
if [ -n "$QDRANT_STORAGE_SIZE" ]; then
    set -- "$@" --set-string "persistence.size=$QDRANT_STORAGE_SIZE" \
        --set-string "snapshotPersistence.size=$QDRANT_STORAGE_SIZE"
fi
# Site sizing keys (#1070 R2), validated by validate_helm_inputs; they win
# over QDRANT_STORAGE_SIZE. Unset keys add nothing, so the default is unchanged.
_sizing=$(python3 scripts/airgap/model_config.py --qdrant-sizing) || die "invalid Qdrant sizing"
for _assignment in $_sizing; do
    set -- "$@" --set-string "$_assignment"
done
unset _sizing _assignment
if [ -n "$QDRANT_EXTRA_VALUES" ]; then
    set -- "$@" -f "$QDRANT_EXTRA_VALUES"
fi
if [ -n "${PULL_SECRET:-}" ]; then
    set -- "$@" --set-string "imagePullSecrets[0].name=$PULL_SECRET"
else
    # values.yaml ships a placeholder pull-secret name; without a real secret
    # that placeholder must never reach the cluster (fail closed, not open).
    set -- "$@" --set "imagePullSecrets=null"
fi
# Issue #1014: whatever the values files and flags produced, the Qdrant render
# must be private and hardened (no Ingress/Route, ClusterIP, API keys, non-
# privileged, read-only root, the verified registry image) before any apply.
helm template "$QDRANT_RELEASE" "$CHART" -n "$NAMESPACE" "$@" > dist/qdrant-rendered.yaml ||
    die "cannot render the Qdrant release for validation"
python3 scripts/airgap/check_qdrant_render.py "$INTERNAL_REGISTRY/qdrant/qdrant:" "$QDRANT_RELEASE" < dist/qdrant-rendered.yaml ||
    die "rendered Qdrant release refused (see above)"
run helm upgrade -i "$QDRANT_RELEASE" "$CHART" "$@"

echo "==> Helm: mainframe-rag application release"
run helm upgrade --install mainframe-rag charts/mainframe-rag \
    --namespace "$NAMESPACE" -f dist/mainframe-rag-release-values.yaml --take-ownership --server-side=false
if [ "$AGENT_ROUTE" = "true" ]; then
    # Require the live OAuth contract, remove a readable owned mismatch,
    # and refuse unknown/unreadable exposure without claiming verification.
    verify_agent_route "${ROUTE_DESTINATION_CA_FILE:-}"
fi
[ "$OPENWEBUI_ENABLED" != "true" ] || verify_openwebui_route "${ROUTE_DESTINATION_CA_FILE:-}"
[ "${METRICS_ENABLED:-false}" = "true" ] || echo "==> Metrics off: ServiceMonitor not deployed"
[ "$OTEL_BUNDLED" = "1" ] || echo "==> OpenObserve not deployed (tracing off or external OTLP endpoint)"

wait_rollout() {
    target=$1
    timeout_s=$2
    if ! $KC -n "$NAMESPACE" rollout status "$target" --timeout="${timeout_s}s"; then
        echo "::error::Rollout failed for $target" >&2
        echo "==> Diagnostic: Pod statuses in $NAMESPACE" >&2
        $KC -n "$NAMESPACE" get pods -o wide 2>/dev/null || true
        echo "==> Diagnostic: Recent warning events" >&2
        $KC -n "$NAMESPACE" get events --field-selector type=Warning --sort-by=.lastTimestamp 2>/dev/null | tail -20 || true
        echo "==> Diagnostic: Pod logs (tail 50)" >&2
        $KC -n "$NAMESPACE" logs "$target" --tail=50 --all-containers=true 2>/dev/null || true
        die "rollout of $target did not succeed within ${timeout_s}s"
    fi
}

if [ "${AIRGAP_DRYRUN:-0}" = "1" ]; then
    echo "[dryrun] workloads would be checked for readiness"
    echo "[dryrun] chart values kept at dist/mainframe-rag-release-values.yaml"
    echo "[dryrun] rendered manifest kept at dist/agent-rendered.yaml"
else
    wait_rollout "statefulset/$QDRANT_RELEASE" 600
    wait_rollout "deploy/rag-agent" 300
    if [ "$OTEL_BUNDLED" = "1" ]; then
        wait_rollout "deploy/openobserve" 120
        [ "$OTEL_COLLECTOR" != "1" ] || wait_rollout "deploy/otelcol" 120
    fi
    if [ "$FEEDBACK_ENABLED" = "true" ]; then
        wait_rollout "statefulset/rag-feedback" 120
    fi
    # Open WebUI migrates its schema at startup (startupProbe allows 10 min).
    if [ "$OPENWEBUI_ENABLED" = "true" ]; then
        wait_rollout "deploy/rag-openwebui" 660
    fi
    # Tags can move after the registry read-back: the running pods must report
    # the verified digests (fail closed; legacy cleanup below is skipped).
    # shellcheck disable=SC2086
    verify_running_images $RUNNING_IMAGES
    # Reconcile disabled legacy resources only after the selected workloads
    # are ready. PVCs are never members of this validated cleanup inventory.
    if [ -s dist/app-disabled-cleanup.json ]; then
        $KC -n "$NAMESPACE" delete -f dist/app-disabled-cleanup.json --ignore-not-found
    fi
fi
# #1074: the docs Pipe is the front end's only model; install it hash-checked.
[ "$OPENWEBUI_ENABLED" != "true" ] || provision_openwebui_pipe
# #1255: the shared prompt templates (chat `/` commands), repository-owned.
[ "$OPENWEBUI_ENABLED" != "true" ] || provision_openwebui_prompts
# #1077: the Splunk gateway is waited for last, after the docs platform is
# complete: it serves only once its start-up backend check passes (its startup
# probe allows 300 s), and on a first enable it may restart until the site
# configuration is right (docs/deploy.md site procedure). A gateway that does
# not become Ready fails the deploy here, with the docs front end deployed.
# It runs the agent image: its pod must report the verified agent digest.
if [ "$SPLUNK_GATEWAY_ENABLED" = "true" ] && [ "${AIRGAP_DRYRUN:-0}" != "1" ]; then
    if ! $KC -n "$NAMESPACE" rollout status deploy/rag-splunk-gateway --timeout=330s; then
        echo "==> Diagnostic: Splunk gateway start-up (the splunk_gateway_start line names the reason)" >&2
        $KC -n "$NAMESPACE" logs deploy/rag-splunk-gateway --tail=20 2>/dev/null || true
        die "Splunk gateway rag-splunk-gateway is not Ready within 330s; the rest of the release, the docs front end included, is deployed. Fix the gateway configuration (docs/deploy.md#splunk-gateway-deploy, steps 7-8) and re-run airgap:deploy, or set SPLUNK_GATEWAY_ENABLED=false"
    fi
    verify_running_images splunk_gateway
fi
# #1294: the z/OS bridge serves once its listener is up (it connects to z/OS
# per call, never at start), so a bridge that is not Ready is a pod or
# configuration fault (a refused setting exits 2 with a fixed line). The agent
# probes the bridge's tool list at start and logs zowe_mcp_unreachable when it
# cannot reach it. It runs the agent image: its pod must report the agent digest.
if [ "$ZOS_READ_ENABLED" = "true" ] && [ "${AIRGAP_DRYRUN:-0}" != "1" ]; then
    if ! $KC -n "$NAMESPACE" rollout status deploy/rag-mcp-ftp --timeout=180s; then
        echo "==> Diagnostic: z/OS bridge start-up (the 'mcp bridge:' line names the setting)" >&2
        $KC -n "$NAMESPACE" logs deploy/rag-mcp-ftp --tail=20 2>/dev/null || true
        die "z/OS bridge rag-mcp-ftp is not Ready within 180s; the rest of the release is deployed. Fix the bridge configuration (docs/deploy.md#zos-read-deploy) and re-run airgap:deploy, or set ZOS_READ_ENABLED=false"
    fi
    verify_running_images zos_bridge
fi
if [ "$AGENT_ROUTE" = "true" ]; then
    echo "Route rag-agent -> svc port oauth, reencrypt, timeout 300s"
fi
# #1344: a declared gap promotion whose rollout completed is recorded, so later
# stages from this workspace need no export (no-op otherwise and in dry-run).
record_gap_promotion

next_step "corpus ready? sh scripts/tools/run-task.sh airgap:ingest CORPUS_PVC=<pvc>   |   smoke: sh scripts/tools/run-task.sh airgap:smoke"
