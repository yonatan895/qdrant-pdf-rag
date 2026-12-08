#!/bin/sh
# AIR-GAP SIDE: deploy Qdrant (vendored chart, PROD sizing) and the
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
resolve_gitlab_gateway
resolve_zos_read
refuse_unknown_zos_keys
resolve_tool_research
require_image_sha
MANIFEST=$(find_manifest)
check_manifest_sha
check_checkout_sha
check_gap_release_stage "$MANIFEST"
select_qdrant_chart
require_kc
command -v helm >/dev/null 2>&1 || die "helm is required on the air-gap bastion"

# Operator console Route (ADR-0004).
if [ "$AGENT_ROUTE" = "true" ]; then
    require_oauth_pin
    echo "==> Notice: the console Route authenticates any OpenShift user (oauth-proxy --email-domain=*, no SAR); restrict the cohort with the site's approved mechanism (issue #373)"
fi

# Optional components: the resolve_* calls above select them; map_values.py
# refuses invalid selections before any mutation.
echo "==> NetworkPolicy $(describe_network_policy)"
echo "==> Feedback service $(describe_feedback)"
if [ "$OPENWEBUI_ENABLED" = "true" ]; then
    require_openwebui_pin
fi
echo "==> Open WebUI front end $(describe_openwebui)"
echo "==> Splunk gateway $(describe_splunk_gateway)"
echo "==> GitLab gateway $(describe_gitlab_gateway)"
# Both team gateways on: each tool set has its own Team model id (the chart's two connection
# entries). Deploy does not see Open WebUI's model rows, so the admin step is named every time.
if [ "$SPLUNK_GATEWAY_ENABLED" = "true" ] && [ "$GITLAB_GATEWAY_ENABLED" = "true" ]; then
    echo "==> Notice: both team gateways are on, so each tool set has its own Team model: team-splunk.<LLM_MODEL_REASONING> and team-gitlab.<LLM_MODEL_REASONING>. An admin edits each once, with its one tool server and Builtin Tools off (docs/deploy.md#team-models-both-gateways); deploy does not see model rows, so this line prints every time"
fi
echo "==> z/OS reads $(describe_zos_read)"

refuse_nfs_storage
resolve_qdrant_release_inputs
QDRANT_URL="http://${QDRANT_RELEASE}:6333"

# Registry image identity before any cluster change, on every entry path; every image
# the chart renders: OpenObserve with bundled tracing (ADR-0006), otelcol when also metrics on.
DEPLOY_IMAGES="qdrant agent"
[ "$OTEL_BUNDLED" != "1" ] || DEPLOY_IMAGES="$DEPLOY_IMAGES openobserve"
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
# The read-only preflight shared with airgap:validate (preflight.sh); dist keeps
# the release values, the render and the inventories the steps below use.
preflight_cluster_inputs dist
preflight_render dist
# Printed only here: map_values.py (preflight_render) has accepted the tool selection, so a
# value it refuses is shown nowhere.
[ "$TOOL_RESEARCH_ENABLED" != "true" ] || echo "==> Tool research $(describe_tool_research)"
describe_tunables "==> "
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

# Retire a disabled or incompatible owned Route first: a failed rollout must not keep
# known direct access. A valid OAuth Route (operator host/certificate choices) stays.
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
# Site sizing keys (validated by validate_helm_inputs) win over
# QDRANT_STORAGE_SIZE; unset keys add nothing.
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
# Whatever the values files and flags produced, the Qdrant render must be
# private and hardened (check_qdrant_render.py) before any apply.
helm template "$QDRANT_RELEASE" "$CHART" -n "$NAMESPACE" "$@" > dist/qdrant-rendered.yaml ||
    die "cannot render the Qdrant release for validation"
python3 scripts/airgap/check_qdrant_render.py "$INTERNAL_REGISTRY/qdrant/qdrant:" "$QDRANT_RELEASE" < dist/qdrant-rendered.yaml ||
    die "rendered Qdrant release refused (see above)"
run helm upgrade -i "$QDRANT_RELEASE" "$CHART" "$@"

echo "==> Helm: mainframe-rag application release"
run helm upgrade --install mainframe-rag charts/mainframe-rag \
    --namespace "$NAMESPACE" -f dist/mainframe-rag-release-values.yaml --take-ownership --server-side=false
if [ "$AGENT_ROUTE" = "true" ]; then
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
[ "$OPENWEBUI_ENABLED" != "true" ] || provision_openwebui_pipe
[ "$OPENWEBUI_ENABLED" != "true" ] || provision_openwebui_prompts
# The Splunk gateway is waited for after the docs platform: it serves only once its start-up backend check
# passes (startup probe 300 s) and may restart on a first enable until the site config is right.
if [ "$SPLUNK_GATEWAY_ENABLED" = "true" ] && [ "${AIRGAP_DRYRUN:-0}" != "1" ]; then
    if ! $KC -n "$NAMESPACE" rollout status deploy/rag-splunk-gateway --timeout=330s; then
        echo "==> Diagnostic: Splunk gateway start-up (the splunk_gateway_start line names the reason)" >&2
        $KC -n "$NAMESPACE" logs deploy/rag-splunk-gateway --tail=20 2>/dev/null || true
        die "Splunk gateway rag-splunk-gateway is not Ready within 330s; the rest of the release, the docs front end included, is deployed. Fix the gateway configuration (docs/deploy.md#splunk-gateway-deploy, steps 7-8) and re-run airgap:deploy, or set SPLUNK_GATEWAY_ENABLED=false"
    fi
    verify_running_images splunk_gateway
fi
# The GitLab gateway likewise: it serves only once its start-up token scope check passes.
if [ "$GITLAB_GATEWAY_ENABLED" = "true" ] && [ "${AIRGAP_DRYRUN:-0}" != "1" ]; then
    if ! $KC -n "$NAMESPACE" rollout status deploy/rag-gitlab-gateway --timeout=330s; then
        echo "==> Diagnostic: GitLab gateway start-up (the gitlab_gateway_start line names the reason)" >&2
        $KC -n "$NAMESPACE" logs deploy/rag-gitlab-gateway --tail=20 2>/dev/null || true
        die "GitLab gateway rag-gitlab-gateway is not Ready within 330s; the rest of the release, the docs front end included, is deployed. Fix the gateway configuration (docs/deploy.md#gitlab-gateway-deploy, steps 7-8) and re-run airgap:deploy, or set GITLAB_GATEWAY_ENABLED=false"
    fi
    verify_running_images gitlab_gateway
fi
# The z/OS bridge connects per call, never at start: not Ready is a pod or config
# fault (a refused setting exits 2 with a fixed line).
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
# Last step: only a completed rollout records a declared gap promotion.
record_gap_promotion

next_step "corpus ready? sh scripts/tools/run-task.sh airgap:ingest CORPUS_PVC=<pvc>   |   smoke: sh scripts/tools/run-task.sh airgap:smoke"
