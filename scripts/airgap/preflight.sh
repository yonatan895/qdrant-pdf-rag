#!/bin/sh
# Read-only release preflight of airgap:deploy, shared with airgap:validate so both
# refuse the same inputs with the same message. Sourced after common.sh by deploy.sh
# and validate.sh only, so it stays out of the signing closure. Functions write only
# under the work directory they are given (deploy: dist; validate: a temp directory).

# This release's extraction-rules version, by the package's own rule
# (src/mainframe_rag/ingest/rules_version.py, standard library only) over this
# checkout's rule modules: the version its agent requires of the live generation.
# check_stored_layout (common.sh) calls it; it lives here, with the preflight that
# runs that check, because it loads the module by path, which the signing closure
# (tests/helpers_signing_closure.py) refuses in any file it reaches.
release_rules_version() {
    python3 -I -c 'import importlib.util as u, sys
s = u.spec_from_file_location("rules_version", sys.argv[1])
m = u.module_from_spec(s)
s.loader.exec_module(m)
print(m.extraction_rules_version())' src/mainframe_rag/ingest/rules_version.py
}

require_qdrant_values_file() {
    [ -f charts/qdrant-openshift.values.yaml ] && [ -r charts/qdrant-openshift.values.yaml ] ||
        die "required Qdrant values file is missing or unreadable: charts/qdrant-openshift.values.yaml"
}

# map_values.py (preflight_render) checks the full 40-hex form with its own text.
require_image_sha() {
    case "$IMAGE_SHA" in
        ""|HEAD) die "IMAGE_SHA must be the packed git SHA (see dist/MANIFEST.txt)" ;;
    esac
}

# Exactly one vendored Qdrant chart: never pick one of several. Sets CHART.
select_qdrant_chart() {
    CHART=""
    _chart_count=0
    for _c in charts/qdrant-*.tgz; do
        [ -f "$_c" ] || continue
        CHART=$_c
        _chart_count=$((_chart_count + 1))
    done
    [ "$_chart_count" -eq 1 ] || die "exactly one vendored Qdrant chart is required (charts/qdrant-*.tgz); found $_chart_count"
    # A packed MANIFEST binds the chart bytes (skipped in dry-run, which mutates nothing).
    if [ -n "${MANIFEST:-}" ] && [ "${AIRGAP_DRYRUN:-0}" != "1" ]; then
        _chart_packed=$(release_fact fact "$MANIFEST" chart_sha256) || _chart_packed=""
        [ -n "$_chart_packed" ] || die "packed MANIFEST ($MANIFEST) has no chart_sha256 — cannot verify the vendored Qdrant chart"
        _chart_actual=$(sha256sum "$CHART" | awk '{print $1}')
        [ "$_chart_actual" = "$_chart_packed" ] || die "vendored Qdrant chart $CHART does not match the packed MANIFEST chart_sha256 — wrong or altered chart for this sneakernet bundle"
        echo "==> Qdrant chart $CHART verified against packed MANIFEST"
    else
        echo "==> Notice: Qdrant chart $CHART is not release-verified (dry-run or no packed MANIFEST)"
    fi
    unset _c _chart_count _chart_packed _chart_actual
}

# Defaults and validates the Qdrant release inputs before any cluster change.
resolve_qdrant_release_inputs() {
    SNAPSHOT_STORAGE_CLASS=${SNAPSHOT_STORAGE_CLASS:-$STORAGE_CLASS}
    # The chart appends "-unprivileged" to the tag (useUnprivilegedImage=true),
    # so strip it from the pin; set explicitly so it always matches load.sh.
    QDRANT_TAG=${QDRANT_TAG:-$(echo "${QDRANT_IMAGE:-docker.io/qdrant/qdrant:v1.19.2-unprivileged}" | sed "s/.*://; s/-unprivileged\$//")}
    validate_helm_inputs
    # CI-rehearsal knobs (never set in the air gap); empty keeps the git values.
    QDRANT_STORAGE_SIZE=${QDRANT_STORAGE_SIZE:-}
    QDRANT_EXTRA_VALUES=${QDRANT_EXTRA_VALUES:-}
}

# Cluster inputs read before the render; saves the namespace service CA (destination
# CA of the Open WebUI reencrypt Route) as $1/namespace-service-ca.crt.
preflight_cluster_inputs() {
    check_gateway_ca
    # Before the render: a missing key would otherwise fail later as CreateContainerConfigError.
    require_splunk_gateway_secrets
    require_gitlab_gateway_secrets
    require_zos_read_secrets
    require_tool_research_secrets
    check_retired_console_cookie
    mkdir -p "$1"
    if [ "$OPENWEBUI_ENABLED" = "true" ] && [ "${AIRGAP_DRYRUN:-0}" != "1" ]; then
        ROUTE_DESTINATION_CA_FILE=$1/namespace-service-ca.crt
        fetch_route_destination_ca "$ROUTE_DESTINATION_CA_FILE"
    fi
}

# SITE_EVAL_ARMS against the registry and the serving values (site_eval_arms.py owns its
# refusals): before the release values, so validate and deploy refuse with the same text and
# nothing is rendered. Unset runs nothing.
check_site_eval_arms() {
    [ -n "${SITE_EVAL_ARMS:-}" ] || return 0
    command -v python3 >/dev/null 2>&1 || die "python3 is required for Helm release values"
    export_operator_env
    python3 -I -B scripts/airgap/site_eval_arms.py || exit 1
}

# Release values (map_values.py owns their refusals), helm lint and render checks.
# Writes $1/mainframe-rag-release-values.yaml, $1/app-helm-render/, $1/agent-rendered.yaml.
preflight_render() {
    check_site_eval_arms
    map_app_values --out "$1/mainframe-rag-release-values.yaml" --without-ingest-job
    helm lint charts/mainframe-rag -f "$1/mainframe-rag-release-values.yaml"
    # Disabled templates must not leave stale render output from an earlier run.
    rm -rf "$1/app-helm-render"
    helm template mainframe-rag charts/mainframe-rag -f "$1/mainframe-rag-release-values.yaml" \
        --namespace "$NAMESPACE" --output-dir "$1/app-helm-render"
    cat "$1"/app-helm-render/mainframe-rag/templates/*.yaml > "$1/agent-rendered.yaml"
    fail_on_placeholders "$1/agent-rendered.yaml" agent
    check_agent_qdrant_key "$1/agent-rendered.yaml" agent
}

# Operator-created OpenObserve credentials (ADR-0006): key presence; values never printed.
require_openobserve_credentials() {
    [ "$OTEL_BUNDLED" = "1" ] && [ "${AIRGAP_DRYRUN:-0}" != "1" ] || return 0
    for _oo_key in root-user-email root-user-password otlp-headers metrics-auth; do
        _oo_present=$($KC -n "$NAMESPACE" get secret openobserve-credentials \
            -o "go-template={{if index .data \"$_oo_key\"}}present{{end}}" 2>/dev/null) || _oo_present=""
        [ "$_oo_present" = present ] ||
            die "E_OPENOBSERVE_CREDENTIALS: Secret openobserve-credentials must exist with non-empty keys root-user-email, root-user-password, otlp-headers and metrics-auth"
    done
    # OpenObserve v1.1.2 panics at startup on a weak root password (crash-loop). The
    # value stays in a shell variable and reaches the checks on stdin, never argv or output.
    _oo_pw=$(_read_oo_secret_key root-user-password) || _oo_pw=""
    # Characters, not bytes (dash's ${#var} counts bytes): drop UTF-8 continuation bytes.
    _oo_len=$(printf '%s' "$_oo_pw" | LC_ALL=C tr -d '\200-\277' | wc -c)
    _oo_len=$((_oo_len + 0))
    if [ "$_oo_len" -lt 8 ] || [ "$_oo_len" -gt 128 ] ||
        ! printf '%s' "$_oo_pw" | LC_ALL=C grep -q '[a-z]' ||
        ! printf '%s' "$_oo_pw" | LC_ALL=C grep -q '[A-Z]' ||
        ! printf '%s' "$_oo_pw" | LC_ALL=C grep -q '[0-9]' ||
        ! printf '%s' "$_oo_pw" | LC_ALL=C grep -q '[^A-Za-z0-9]'; then
        unset _oo_pw _oo_len
        die "E_OPENOBSERVE_WEAK_PASSWORD: Secret openobserve-credentials key root-user-password must be 8-128 characters with a lowercase letter, an uppercase letter, a digit and a special character"
    fi
    unset _oo_pw _oo_len _oo_key _oo_present
}

# StatefulSet volume claim templates are immutable: the rendered sizes must equal the
# existing StatefulSet's. Writes $1/qdrant-size-probe.yaml, $1/qdrant-live-statefulset.json.
check_qdrant_volume_sizes() {
    [ "${AIRGAP_DRYRUN:-0}" != "1" ] || return 0
    _qv_dir=$1
    set -- -n "$NAMESPACE" -f charts/qdrant-openshift.values.yaml
    if [ -n "$QDRANT_STORAGE_SIZE" ]; then
        set -- "$@" --set-string "persistence.size=$QDRANT_STORAGE_SIZE" \
            --set-string "snapshotPersistence.size=$QDRANT_STORAGE_SIZE"
    fi
    for _assignment in $(python3 scripts/airgap/model_config.py --qdrant-sizing); do
        set -- "$@" --set-string "$_assignment"
    done
    [ -z "$QDRANT_EXTRA_VALUES" ] || set -- "$@" -f "$QDRANT_EXTRA_VALUES"
    helm template "$QDRANT_RELEASE" "$CHART" "$@" > "$_qv_dir/qdrant-size-probe.yaml" ||
        die "cannot render the Qdrant release for the volume size check"
    _sts=$(python3 scripts/airgap/check_qdrant_volumes.py --name < "$_qv_dir/qdrant-size-probe.yaml") ||
        die "cannot determine the Qdrant StatefulSet name from the render"
    _live=$($KC -n "$NAMESPACE" get statefulset "$_sts" -o json --ignore-not-found) ||
        die "cannot read the existing Qdrant StatefulSet"
    if [ -z "$_live" ]; then
        # No StatefulSet is fine only on a fresh install, never with an existing release.
        _rel=$($KC -n "$NAMESPACE" get secret -l "owner=helm,name=$QDRANT_RELEASE" -o name) ||
            die "cannot check for an existing Qdrant release"
        [ -z "$_rel" ] || die "the Qdrant release exists but its StatefulSet was not found; refusing to guess its volume sizes"
    fi
    printf '%s' "$_live" > "$_qv_dir/qdrant-live-statefulset.json"
    python3 scripts/airgap/check_qdrant_volumes.py "$_qv_dir/qdrant-live-statefulset.json" < "$_qv_dir/qdrant-size-probe.yaml" ||
        die "requested Qdrant volume sizes differ from the existing StatefulSet"
    unset _live _assignment _sts _rel _qv_dir
}

# Cluster state read after the render: Secret keys, ownership of rendered and disabled
# legacy objects, Route exposure, stored layout, volume sizes. Writes $1/app-*.json;
# deploy deletes what $1/app-disabled-cleanup.json lists only after its rollouts succeed.
preflight_cluster_state() {
    _pf_dir=$1
    require_gateway_secret_keys llm-api-key embed-api-key rerank-api-key
    require_openobserve_credentials
    require_secret_keys "${PULL_SECRET:-}" .dockerconfigjson
    # Operator-created Secrets: key presence only, values never read.
    [ "$FEEDBACK_ENABLED" != "true" ] || require_secret_keys "$FEEDBACK_SECRET" service-token
    [ "$OPENWEBUI_ENABLED" != "true" ] || require_secret_keys "$OPENWEBUI_SECRET" webui-secret-key oidc-client-secret
    # Adopt only first-party objects this render lists, never another release's or
    # controller's. Nothing here locks: the operator must serialize deployments in the namespace.
    if [ "${AIRGAP_DRYRUN:-0}" != "1" ]; then
        $KC -n "$NAMESPACE" get -f "$_pf_dir/agent-rendered.yaml" --ignore-not-found -o json > "$_pf_dir/app-existing.json"
        python3 scripts/airgap/check_app_ownership.py "$NAMESPACE" < "$_pf_dir/app-existing.json"

        # Objects omitted from the first Helm release never enter its history: inspect the
        # fixed legacy inventory; failed discovery or reads stop the deploy.
        _app_apis=$($KC api-resources -o name) || die "cannot discover optional application APIs"
        set --
        # Jaeger (ADR-0006) and the console Route's ServiceAccount and Route (ADR-0018)
        # are retired; PVCs are never cleanup members.
        set -- "$@" deployment.apps/jaeger service/jaeger configmap/jaeger-config serviceaccount/rag-agent
        if printf '%s\n' "$_app_apis" | grep -qx 'routes.route.openshift.io'; then
            set -- "$@" route.route.openshift.io/rag-agent
        fi
        if [ "$#" -gt 0 ]; then
            $KC -n "$NAMESPACE" get "$@" --ignore-not-found -o json > "$_pf_dir/app-disabled-existing.json"
        else
            printf '%s\n' '{"apiVersion":"v1","kind":"List","items":[]}' > "$_pf_dir/app-disabled-existing.json"
        fi
        # OpenShift's namespace admin role has no monitoring.coreos.com rights: Forbidden is a
        # notice (metrics-only object this identity could not remove); other failures stop.
        # The client's text is not echoed (it can carry identities).
        if [ "$SERVICEMONITOR_DEPLOY" != "1" ] &&
            printf '%s\n' "$_app_apis" | grep -qx 'servicemonitors.monitoring.coreos.com'; then
            if _sm_err=$($KC -n "$NAMESPACE" get servicemonitor.monitoring.coreos.com/rag-agent \
                --ignore-not-found -o json 2>&1 >"$_pf_dir/app-disabled-servicemonitor.json"); then
                python3 - "$_pf_dir/app-disabled-existing.json" "$_pf_dir/app-disabled-servicemonitor.json" \
                    > "$_pf_dir/app-disabled-merged.json" <<'PY' || die "cannot merge disabled application resources"
import json, sys
items = []
for path in sys.argv[1:]:
    with open(path) as f:
        raw = f.read()
    if raw.strip():
        doc = json.loads(raw)
        items += doc.get('items', []) if doc.get('kind') == 'List' else [doc]
json.dump({'apiVersion': 'v1', 'kind': 'List', 'items': items}, sys.stdout)
PY
                mv "$_pf_dir/app-disabled-merged.json" "$_pf_dir/app-disabled-existing.json"
            else
                case "$_sm_err" in
                    *"(Forbidden)"*)
                        echo "==> Notice: this identity may not read ServiceMonitors (Forbidden); a leftover ServiceMonitor rag-agent from an earlier metrics-enabled release is NOT checked or removed. Remove it with a monitoring-capable identity if one exists." ;;
                    *) die "cannot read disabled ServiceMonitor rag-agent (unexpected client error)" ;;
                esac
            fi
            unset _sm_err
        fi
        python3 scripts/airgap/check_app_ownership.py "$NAMESPACE" --disabled \
            < "$_pf_dir/app-disabled-existing.json" > "$_pf_dir/app-disabled-cleanup.json"

        # No Route may reach the unauthenticated agent port, Qdrant or the feedback store;
        # rag-openwebui only through its own Route.
        check_route_exposure "${ROUTE_DESTINATION_CA_FILE:-}"
        unset _app_apis
    fi

    if [ -n "$QDRANT_EXTRA_VALUES" ]; then
        require_ci_rehearsal QDRANT_EXTRA_VALUES "$QDRANT_SIZING_KEYS"
        [ -f "$QDRANT_EXTRA_VALUES" ] || die "QDRANT_EXTRA_VALUES file not found: $QDRANT_EXTRA_VALUES"
    fi

    # Before the first cluster change: an unservable stored layout refuses with the
    # maintenance-window steps, not at the agent rollout after the upgrades.
    check_stored_layout

    check_qdrant_volume_sizes "$_pf_dir"
    unset _pf_dir
}
