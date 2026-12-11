#!/bin/sh
# Read-only pre-flight of environment, tools, storage classes, cluster access
# and security context; probes no registry and changes no cluster state.
#
#   sh scripts/tools/run-task.sh airgap:validate

. "$(dirname -- "$0")/common.sh"
. "$(dirname -- "$0")/preflight.sh"

enforce_product_rules
resolve_aliases

echo "==> 1. Validating environment variables"
require_env INTERNAL_REGISTRY NAMESPACE STORAGE_CLASS EMBED_MODEL DENSE_DIM EMBED_MODEL_REVISION EMBED_BASE_URL
require_embed_revision
refuse_nfs_storage
validate_collection_policy required

case "$DENSE_DIM" in
    ''|*[!0-9]*) die "DENSE_DIM must be a positive integer, got '$DENSE_DIM'" ;;
    0) die "DENSE_DIM must be greater than 0, got 0" ;;
esac

validate_model_config
# Warn-only for now: unknown or deprecated keys do not fail pre-flight.
export_operator_env
python3 -I scripts/airgap/config_tool.py check --env-file "${_AIRGAP_ENV_FILE:-}" --warn-only || true

check_secret_name "${GATEWAY_API_KEY_SECRET:-}" GATEWAY_API_KEY_SECRET
check_secret_name "${PULL_SECRET:-}" PULL_SECRET
check_secret_name "${GATEWAY_CA_CONFIGMAP:-}" GATEWAY_CA_CONFIGMAP
resolve_observability
resolve_network_policy
resolve_feedback
resolve_openwebui
resolve_splunk_gateway
resolve_gitlab_gateway
resolve_zos_read
refuse_unknown_zos_keys
resolve_tool_research

case "${RERANK_ENDPOINT_ORDER:-score_first}" in
    score_first|rerank_first) ;;
    *) die "RERANK_ENDPOINT_ORDER must be score_first or rerank_first, got '${RERANK_ENDPOINT_ORDER}'" ;;
esac

require_image_sha

echo "    INTERNAL_REGISTRY: $INTERNAL_REGISTRY"
echo "    NAMESPACE:         $NAMESPACE"
echo "    STORAGE_CLASS:     $STORAGE_CLASS"
echo "    EMBED_MODEL:       $EMBED_MODEL"
echo "    EMBED_MODEL_REVISION: $EMBED_MODEL_REVISION"
echo "    DENSE_DIM:         $DENSE_DIM"
echo "    EMBED_BASE_URL:    $EMBED_BASE_URL"
echo "    Collection policy: S=$QDRANT_SHARD_NUMBER RF=$QDRANT_REPLICATION_FACTOR W=$QDRANT_WRITE_CONSISTENCY_FACTOR"
echo "    IMAGE_SHA:         $IMAGE_SHA"
if [ "$OTEL_TRACING_ENABLED" = "1" ]; then
    echo "    Tracing:           ON (${OTEL_ENDPOINT_RESOLVED:-bundled OpenObserve})"
else
    echo "    Tracing:           OFF (OTEL_EXPORTER_OTLP_ENDPOINT=off)"
fi
if [ "$OTEL_BUNDLED" = "1" ]; then
    echo "    Trace backend:     OpenObserve (bundled)"
else
    echo "    Trace backend:     not deployed"
fi
if [ "$SERVICEMONITOR_DEPLOY" = "1" ]; then
    echo "    ServiceMonitor:    rendered"
else
    echo "    ServiceMonitor:    not rendered"
fi
if [ -n "${GATEWAY_API_KEY_SECRET:-}" ]; then
    echo "    GATEWAY_API_KEY_SECRET: $GATEWAY_API_KEY_SECRET"
fi
echo "    NetworkPolicy:     $(describe_network_policy)"
echo "    Feedback service:  $(describe_feedback)"
echo "    Splunk gateway:    $(describe_splunk_gateway)"
echo "    GitLab gateway:    $(describe_gitlab_gateway)"
echo "    z/OS reads:        $(describe_zos_read)"
[ "$TOOL_RESEARCH_ENABLED" != "true" ] || echo "    Tool research:     $(describe_tool_research)"
describe_tunables "    "

echo "==> 2. Validating required CLI tools"
command -v skopeo >/dev/null 2>&1 || die "skopeo is required on the air-gap bastion"
command -v helm >/dev/null 2>&1 || die "helm is required on the air-gap bastion"
command -v openssl >/dev/null 2>&1 || die "openssl is required on the air-gap bastion"
require_kc
KC=${KC:-$(kc)}
command -v "$KC" >/dev/null 2>&1 || die "oc or kubectl is required on the air-gap bastion"
echo "    skopeo: $(command -v skopeo)"
echo "    helm:   $(command -v helm)"
echo "    client: $(command -v "$KC") ($KC)"

echo "==> 3. Validating sneakernet package manifest"
MANIFEST=$(find_manifest)
if [ -n "$MANIFEST" ]; then
    packed_sha=$(release_fact fact "$MANIFEST" sha) || packed_sha=""
    [ "$IMAGE_SHA" = "$packed_sha" ] || \
        die "IMAGE_SHA=$IMAGE_SHA does not match packed MANIFEST sha ($packed_sha)"
    echo "    Verified matching MANIFEST at $MANIFEST ($packed_sha)"
else
    echo "    Notice: no MANIFEST.txt found in ./dist or ../ (using env IMAGE_SHA=$IMAGE_SHA)"
fi
check_checkout_sha

# Image pin checks (Open WebUI, ADR-0007) are static, so they run in dry-run too.
if [ "${OPENWEBUI_ENABLED:-true}" = "true" ]; then
    require_openwebui_pin
    echo "    Open WebUI pin recorded; matches the chart${MANIFEST:+ and the packed bundle}"
fi

require_qdrant_values_file
select_qdrant_chart
echo "    Vendored chart: $CHART"
resolve_qdrant_release_inputs

# Serving is read-only, ingest owns mutation. Source-level gate (no cluster);
# deploy.sh/ingest.sh re-check the rendered manifests.
# The agent container's env list (the Deployment and the site-evaluation CronJob include it).
AGENT_TEMPLATE=charts/mainframe-rag/templates/_agent-env.tpl
_agent_block=$(grep -A8 -- "- name: QDRANT_API_KEY" "$AGENT_TEMPLATE" || true)
printf '%s\n' "$_agent_block" | grep -Eq '^[[:space:]]*key: read-only-api-key$' || \
    die "prod agent template must wire QDRANT_API_KEY to read-only-api-key (issue #366)"
if printf '%s\n' "$_agent_block" | grep -Eq '^[[:space:]]*key: api-key$'; then
    die "prod agent template wires QDRANT_API_KEY to the full-access key (issue #366)"
fi
unset _agent_block
INGEST_TEMPLATE=charts/mainframe-rag/templates/ingest-job.yaml
_ingest_block=$(grep -A8 -- "- name: QDRANT_API_KEY" "$INGEST_TEMPLATE" || true)
printf '%s\n' "$_ingest_block" | grep -Eq '^[[:space:]]*key: api-key$' || \
    die "ingest template must wire QDRANT_API_KEY to api-key (ingest owns corpus mutation)"
if printf '%s\n' "$_ingest_block" | grep -Eq '^[[:space:]]*key: read-only-api-key$'; then
    die "ingest template wires a read-only Qdrant key into the ingest path (issue #366)"
fi
unset _ingest_block
echo "    Qdrant key separation verified (agent read-only, ingest write)"

# airgap:deploy's read-only preflight (preflight.sh). Its files go to a
# temporary directory removed on exit, never to dist/.
PREFLIGHT_DIR=$(mktemp -d) || die "cannot create a temporary directory"
trap 'rm -rf "$PREFLIGHT_DIR"' EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
trap 'exit 129' HUP
run_deploy_preflight() {
    preflight_cluster_inputs "$PREFLIGHT_DIR"
    # Dry-run reads no cluster: the Open WebUI Route render uses the caller's
    # ROUTE_DESTINATION_CA_FILE, else the repository's dry-run stand-in. The live
    # run always reads the namespace service CA.
    if [ "${AIRGAP_DRYRUN:-0}" = "1" ] && [ -z "${ROUTE_DESTINATION_CA_FILE:-}" ] &&
        [ "$OPENWEBUI_ENABLED" = "true" ]; then
        ROUTE_DESTINATION_CA_FILE=charts/mainframe-rag/ci/openwebui-route-ca.pem
        echo "    [dryrun] Route rendering uses the stand-in CA $ROUTE_DESTINATION_CA_FILE; the live run reads the namespace service CA"
    fi
    preflight_render "$PREFLIGHT_DIR"
    preflight_cluster_state "$PREFLIGHT_DIR"
}

if [ "${AIRGAP_DRYRUN:-0}" = "1" ]; then
    echo "==> [dryrun] airgap:deploy preflight: render and static checks (cluster reads skipped)"
    run_deploy_preflight
    echo "==> [dryrun] Cluster and registry live probes skipped"
    echo ""
    echo "SUCCESS: Pre-flight validation passed (dry-run mode)."
    next_step "sh scripts/tools/run-task.sh airgap:load"
    exit 0
fi

# Sets PROBE to ok|notfound|forbidden|error from the client's "(Forbidden)"/"(NotFound)"
# reason token, not exit status alone; the client's text is never echoed (it can carry identities).
probe() {
    if _probe_err=$("$@" 2>&1 >/dev/null); then
        PROBE=ok
    else
        case "$_probe_err" in
            *"(Forbidden)"*) PROBE=forbidden ;;
            *"(NotFound)"*|*"doesn't have a resource type"*) PROBE=notfound ;;
            *) PROBE=error ;;
        esac
    fi
    unset _probe_err
}

echo "==> 4. Validating cluster context & StorageClass"
# API discovery needs an authenticated identity but no namespace beyond the
# deployer's own: `cluster-info` lists kube-system Services, which a
# namespace admin cannot, and /version is readable anonymously.
if ! $KC get --raw /api >/dev/null 2>&1; then
    die "cannot connect to Kubernetes/OpenShift API server using $KC"
fi

check_storageclass() {
    probe $KC get storageclass "$1"
    case "$PROBE" in
        ok) echo "    StorageClass '$1' verified in cluster" ;;
        notfound)
            echo "    WARNING: StorageClass '$1' not found in cluster. Available classes:"
            $KC get storageclass --no-headers 2>/dev/null | awk '{print "      - " $1}' || true
            die "StorageClass '$1' must exist before deployment"
            ;;
        forbidden)
            echo "    Notice: this identity may not read StorageClass '$1' (Forbidden); existence is NOT verified — confirm it with the platform owner"
            ;;
        *) die "cannot read StorageClass '$1' (unexpected client error)" ;;
    esac
}

check_storageclass "$STORAGE_CLASS"
# Deploy resolves an unset/empty snapshot class to the data class. Probe a
# distinct selection too; existence does not establish backend block semantics.
if [ "${SNAPSHOT_STORAGE_CLASS:-$STORAGE_CLASS}" != "$STORAGE_CLASS" ]; then
    check_storageclass "$SNAPSHOT_STORAGE_CLASS"
fi

if [ -n "${GATEWAY_API_KEY_SECRET:-}" ]; then
    probe $KC get namespace "$NAMESPACE"
    case "$PROBE" in
        notfound)
            die "namespace '$NAMESPACE' does not exist: airgap:deploy reads Secret '$GATEWAY_API_KEY_SECRET' there before it changes anything — create the namespace and the Secret first"
            ;;
        ok|forbidden)
            # A namespace-scoped deployer cannot read the cluster-scoped
            # Namespace object (Forbidden); that is not absence, so check the
            # Secret in its own namespace instead of skipping the check.
            probe $KC -n "$NAMESPACE" get secret "$GATEWAY_API_KEY_SECRET"
            case "$PROBE" in
                ok) echo "    Gateway key Secret '$GATEWAY_API_KEY_SECRET' verified in namespace '$NAMESPACE'" ;;
                notfound) die "Secret '$GATEWAY_API_KEY_SECRET' not found in namespace '$NAMESPACE' — create it before deploying (see airgap.env.example)" ;;
                forbidden) die "this identity may not read Secret '$GATEWAY_API_KEY_SECRET' in namespace '$NAMESPACE' (Forbidden); grant namespace-scoped get on secrets, not cluster-admin" ;;
                *) die "cannot read Secret '$GATEWAY_API_KEY_SECRET' in namespace '$NAMESPACE' (unexpected client error)" ;;
            esac
            ;;
        *) die "cannot read namespace '$NAMESPACE' (unexpected client error)" ;;
    esac
fi

if [ "$FEEDBACK_ENABLED" = "true" ]; then
    probe $KC get namespace "$NAMESPACE"
    case "$PROBE" in
        notfound)
            die "namespace '$NAMESPACE' does not exist: airgap:deploy reads Secret '$FEEDBACK_SECRET' (key service-token) there before it changes anything — create the namespace and the Secret first"
            ;;
        ok|forbidden)
            probe $KC -n "$NAMESPACE" get secret "$FEEDBACK_SECRET"
            case "$PROBE" in
                ok) require_secret_keys "$FEEDBACK_SECRET" service-token
                    echo "    Feedback Secret '$FEEDBACK_SECRET' has a nonempty service-token key" ;;
                notfound) die "Secret '$FEEDBACK_SECRET' not found in namespace '$NAMESPACE' — create it before FEEDBACK_ENABLED=true (docs/install_and_ops.md)" ;;
                forbidden) die "this identity may not read Secret '$FEEDBACK_SECRET' in namespace '$NAMESPACE' (Forbidden); grant namespace-scoped get on secrets, not cluster-admin" ;;
                *) die "cannot read Secret '$FEEDBACK_SECRET' in namespace '$NAMESPACE' (unexpected client error)" ;;
            esac
            ;;
        *) die "cannot read namespace '$NAMESPACE' (unexpected client error)" ;;
    esac
fi

if [ "$SPLUNK_GATEWAY_ENABLED" = "true" ]; then
    probe $KC get namespace "$NAMESPACE"
    case "$PROBE" in
        notfound)
            die "namespace '$NAMESPACE' does not exist: airgap:deploy reads Secret '$SPLUNK_GATEWAY_SECRET' (key splunk-mcp-token, and bearer-secret in bearer mode) there before it changes anything — create the namespace and the Secret first"
            ;;
        ok|forbidden)
            probe $KC -n "$NAMESPACE" get secret "$SPLUNK_GATEWAY_SECRET"
            case "$PROBE" in
                ok) require_splunk_gateway_secrets
                    echo "    Splunk gateway Secret '$SPLUNK_GATEWAY_SECRET' has the keys ${SPLUNK_GATEWAY_AUTH_MODE:-oidc} mode reads" ;;
                notfound) die "Secret '$SPLUNK_GATEWAY_SECRET' not found in namespace '$NAMESPACE' — create it before SPLUNK_GATEWAY_ENABLED=true (docs/deploy.md#splunk-gateway-deploy)" ;;
                forbidden) die "this identity may not read Secret '$SPLUNK_GATEWAY_SECRET' in namespace '$NAMESPACE' (Forbidden); grant namespace-scoped get on secrets, not cluster-admin" ;;
                *) die "cannot read Secret '$SPLUNK_GATEWAY_SECRET' in namespace '$NAMESPACE' (unexpected client error)" ;;
            esac
            ;;
        *) die "cannot read namespace '$NAMESPACE' (unexpected client error)" ;;
    esac
fi

if [ "$GITLAB_GATEWAY_ENABLED" = "true" ]; then
    probe $KC get namespace "$NAMESPACE"
    case "$PROBE" in
        notfound)
            die "namespace '$NAMESPACE' does not exist: airgap:deploy reads Secret '$GITLAB_GATEWAY_SECRET' (key gitlab-token, and bearer-secret in bearer mode) there before it changes anything — create the namespace and the Secret first"
            ;;
        ok|forbidden)
            probe $KC -n "$NAMESPACE" get secret "$GITLAB_GATEWAY_SECRET"
            case "$PROBE" in
                ok) require_gitlab_gateway_secrets
                    echo "    GitLab gateway Secret '$GITLAB_GATEWAY_SECRET' has the keys ${GITLAB_GATEWAY_AUTH_MODE:-oidc} mode reads" ;;
                notfound) die "Secret '$GITLAB_GATEWAY_SECRET' not found in namespace '$NAMESPACE' — create it before GITLAB_GATEWAY_ENABLED=true (docs/deploy.md#gitlab-gateway-deploy)" ;;
                forbidden) die "this identity may not read Secret '$GITLAB_GATEWAY_SECRET' in namespace '$NAMESPACE' (Forbidden); grant namespace-scoped get on secrets, not cluster-admin" ;;
                *) die "cannot read Secret '$GITLAB_GATEWAY_SECRET' in namespace '$NAMESPACE' (unexpected client error)" ;;
            esac
            ;;
        *) die "cannot read namespace '$NAMESPACE' (unexpected client error)" ;;
    esac
fi

if [ "$ZOS_READ_ENABLED" = "true" ]; then
    probe $KC get namespace "$NAMESPACE"
    case "$PROBE" in
        notfound)
            die "namespace '$NAMESPACE' does not exist: airgap:deploy reads Secret '$ZOS_READ_SECRET' (keys ftp-user, ftp-password), Secret '$ZOS_BRIDGE_TOKEN_SECRET' (key bridge-token) and Secret '${ZOS_READ_PIPE_SECRET:-}' (key pipe-secret) there before it changes anything — create the namespace and the Secrets first"
            ;;
        ok|forbidden)
            probe $KC -n "$NAMESPACE" get secret "$ZOS_READ_SECRET"
            case "$PROBE" in
                ok) require_zos_read_secrets
                    echo "    z/OS read Secret '$ZOS_READ_SECRET' has the keys the bridge and the agent read" ;;
                notfound) die "Secret '$ZOS_READ_SECRET' not found in namespace '$NAMESPACE' — create it before ZOS_READ_ENABLED=true (docs/deploy.md#zos-read-deploy)" ;;
                forbidden) die "this identity may not read Secret '$ZOS_READ_SECRET' in namespace '$NAMESPACE' (Forbidden); grant namespace-scoped get on secrets, not cluster-admin" ;;
                *) die "cannot read Secret '$ZOS_READ_SECRET' in namespace '$NAMESPACE' (unexpected client error)" ;;
            esac
            ;;
        *) die "cannot read namespace '$NAMESPACE' (unexpected client error)" ;;
    esac
fi

if [ "$TOOL_RESEARCH_ENABLED" = "true" ] && [ -n "${TOOL_RESEARCH_PIPE_SECRET:-}" ]; then
    probe $KC get namespace "$NAMESPACE"
    case "$PROBE" in
        notfound)
            die "namespace '$NAMESPACE' does not exist: airgap:deploy reads Secret '$TOOL_RESEARCH_PIPE_SECRET' (key pipe-secret) there before it changes anything — create the namespace and the Secret first"
            ;;
        ok|forbidden)
            probe $KC -n "$NAMESPACE" get secret "$TOOL_RESEARCH_PIPE_SECRET"
            case "$PROBE" in
                ok) if [ -n "${TOOL_RESEARCH_SPLUNK_SECRET:-}" ]; then
                        probe $KC -n "$NAMESPACE" get secret "$TOOL_RESEARCH_SPLUNK_SECRET"
                        case "$PROBE" in
                            ok) ;;
                            notfound) die "Secret '$TOOL_RESEARCH_SPLUNK_SECRET' not found in namespace '$NAMESPACE' — create it (key agent-secret), or unset TOOL_RESEARCH_SPLUNK_SECRET (docs/deploy.md#owui-tool-research)" ;;
                            forbidden) die "this identity may not read Secret '$TOOL_RESEARCH_SPLUNK_SECRET' in namespace '$NAMESPACE' (Forbidden); grant namespace-scoped get on secrets, not cluster-admin" ;;
                            *) die "cannot read Secret '$TOOL_RESEARCH_SPLUNK_SECRET' in namespace '$NAMESPACE' (unexpected client error)" ;;
                        esac
                    fi
                    if [ -n "${TOOL_RESEARCH_GITLAB_SECRET:-}" ]; then
                        probe $KC -n "$NAMESPACE" get secret "$TOOL_RESEARCH_GITLAB_SECRET"
                        case "$PROBE" in
                            ok) ;;
                            notfound) die "Secret '$TOOL_RESEARCH_GITLAB_SECRET' not found in namespace '$NAMESPACE' — create it (key agent-secret), or unset TOOL_RESEARCH_GITLAB_SECRET (docs/deploy.md#owui-tool-research)" ;;
                            forbidden) die "this identity may not read Secret '$TOOL_RESEARCH_GITLAB_SECRET' in namespace '$NAMESPACE' (Forbidden); grant namespace-scoped get on secrets, not cluster-admin" ;;
                            *) die "cannot read Secret '$TOOL_RESEARCH_GITLAB_SECRET' in namespace '$NAMESPACE' (unexpected client error)" ;;
                        esac
                    fi
                    require_tool_research_secrets ;;
                notfound) die "Secret '$TOOL_RESEARCH_PIPE_SECRET' not found in namespace '$NAMESPACE' — create it (key pipe-secret) before TOOL_RESEARCH_TOOLS lists a tool (docs/deploy.md#owui-tool-research)" ;;
                forbidden) die "this identity may not read Secret '$TOOL_RESEARCH_PIPE_SECRET' in namespace '$NAMESPACE' (Forbidden); grant namespace-scoped get on secrets, not cluster-admin" ;;
                *) die "cannot read Secret '$TOOL_RESEARCH_PIPE_SECRET' in namespace '$NAMESPACE' (unexpected client error)" ;;
            esac
            ;;
        *) die "cannot read namespace '$NAMESPACE' (unexpected client error)" ;;
    esac
fi

echo "==> 4b. Retired console Route leftovers (ADR-0018)"
check_retired_console_cookie
if [ "$RETIRED_COOKIE_IN_USE" = "1" ]; then
    echo "    Secret 'rag-agent-oauth-cookie' is still mounted by the running release: deploy keeps it (a rollback needs it) and prints its delete command after the rollout"
else
    echo "    No unused cookie Secret 'rag-agent-oauth-cookie'"
fi

echo "==> 4c. airgap:deploy read-only preflight (issue #1301)"
run_deploy_preflight
if [ "$OPENWEBUI_ENABLED" = "true" ]; then
    echo "    Namespace service CA readable (PEM bundle)"
fi
echo "    No Route reaches the agent, Qdrant or feedback Services (a chart-owned rag-agent Route is deleted before the release)"
echo "    airgap:deploy's preflight passes (read-only; nothing was changed)"

echo "==> 5. Checking OpenShift Security Context Constraints (SCC)"
# A failed `get scc` is evidence of a non-OpenShift cluster only when the API
# server lacks the resource type; a denied or failed read proves nothing.
probe $KC get scc
case "$PROBE" in
    ok)
        if [ -n "${QDRANT_EXTRA_VALUES:-}" ] && [ -f "$QDRANT_EXTRA_VALUES" ]; then
            echo "    QDRANT_EXTRA_VALUES provided ($QDRANT_EXTRA_VALUES); overriding default UID settings."
        else
            echo "    OpenShift cluster detected. Qdrant unprivileged image runs as UID 1000."
            echo "    If namespace '$NAMESPACE' enforces MustRunAsRange UID allocation,"
            echo "    keep restricted-v2 admission; use the documented unprivileged Qdrant values."
        fi
        ;;
    notfound)
        echo "    Standard Kubernetes cluster detected (non-OpenShift SCC)."
        ;;
    forbidden)
        echo "    Notice: this identity may not list SCCs (Forbidden); the cluster type is NOT determined."
        echo "    On OpenShift keep restricted-v2 admission for namespace '$NAMESPACE' and the documented unprivileged Qdrant values; never grant anyuid/cluster-admin."
        ;;
    *)
        echo "    Notice: SCC discovery failed (unexpected client error); the cluster type is NOT determined."
        ;;
esac

echo ""
echo "SUCCESS: Pre-flight validation passed cleanly."
next_step "sh scripts/tools/run-task.sh airgap:load"
