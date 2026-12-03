#!/bin/sh
# Issue #1301: the read-only release preflight of airgap:deploy, shared with
# airgap:validate. Sourced after common.sh by deploy.sh and validate.sh only:
# it stays out of the signing closure that pack.sh, load.sh and bootstrap.sh
# reach through common.sh (tests/test_gap_codeowners.py).

# --- The functions ---------------------------------------------------------
# airgap:deploy runs these functions before its first cluster change, and
# airgap:validate runs the same ones, so validate refuses what deploy's
# preflight refuses, with the same message. They read the workspace and the
# cluster and write files only under the work directory they are given:
# deploy passes dist (its release evidence and later inputs), validate a
# temporary directory it removes on exit. tests/test_airgap_validate_sh.py
# derives deploy's preflight from deploy.sh and fails on a check validate
# does not reach.

require_qdrant_values_file() {
    [ -f charts/qdrant-openshift.values.yaml ] && [ -r charts/qdrant-openshift.values.yaml ] ||
        die "required Qdrant values file is missing or unreadable: charts/qdrant-openshift.values.yaml"
}

# The full 40-hex form is refused by map_values.py, the owner of the render
# inputs (preflight_render), with its own fixed text.
require_image_sha() {
    case "$IMAGE_SHA" in
        ""|HEAD) die "IMAGE_SHA must be the packed git SHA (see dist/MANIFEST.txt)" ;;
    esac
}

# Exactly one vendored Qdrant chart (issue #272): never pick one of several.
# Sets CHART.
select_qdrant_chart() {
    CHART=""
    _chart_count=0
    for _c in charts/qdrant-*.tgz; do
        [ -f "$_c" ] || continue
        CHART=$_c
        _chart_count=$((_chart_count + 1))
    done
    [ "$_chart_count" -eq 1 ] || die "exactly one vendored Qdrant chart is required (charts/qdrant-*.tgz); found $_chart_count"
    # A packed MANIFEST binds the chart bytes: the same release gate as the SHA
    # checks (skipped in dry-run, which mutates nothing).
    if [ -n "${MANIFEST:-}" ] && [ "${AIRGAP_DRYRUN:-0}" != "1" ]; then
        _chart_packed=$(awk '/^chart_sha256: /{print $2}' "$MANIFEST")
        [ -n "$_chart_packed" ] || die "packed MANIFEST ($MANIFEST) has no chart_sha256 — cannot verify the vendored Qdrant chart"
        _chart_actual=$(sha256sum "$CHART" | awk '{print $1}')
        [ "$_chart_actual" = "$_chart_packed" ] || die "vendored Qdrant chart $CHART does not match the packed MANIFEST chart_sha256 — wrong or altered chart for this sneakernet bundle"
        echo "==> Qdrant chart $CHART verified against packed MANIFEST"
    else
        echo "==> Notice: Qdrant chart $CHART is not release-verified (dry-run or no packed MANIFEST)"
    fi
    unset _c _chart_count _chart_packed _chart_actual
}

# The Qdrant release inputs every later step reads, defaulted and validated
# before any cluster change. Sets SNAPSHOT_STORAGE_CLASS, QDRANT_TAG,
# QDRANT_STORAGE_SIZE and QDRANT_EXTRA_VALUES.
resolve_qdrant_release_inputs() {
    SNAPSHOT_STORAGE_CLASS=${SNAPSHOT_STORAGE_CLASS:-$STORAGE_CLASS}
    # Chart appends "-unprivileged" to the tag when useUnprivilegedImage=true;
    # values.yaml pins v1.19.2 — set it explicitly so it always matches load.sh.
    # Strip a "-unprivileged" suffix from the pin: the chart re-adds it itself.
    QDRANT_TAG=${QDRANT_TAG:-$(echo "${QDRANT_IMAGE:-docker.io/qdrant/qdrant:v1.19.2-unprivileged}" | sed "s/.*://; s/-unprivileged\$//")}
    validate_helm_inputs
    # CI-rehearsal knobs (never set in the air gap): shrink PVCs / resources for
    # the lab run WITHOUT touching the prod values in git. Empty = git values.
    QDRANT_STORAGE_SIZE=${QDRANT_STORAGE_SIZE:-}
    QDRANT_EXTRA_VALUES=${QDRANT_EXTRA_VALUES:-}
}

# Cluster inputs read before the render: the gateway CA, the Splunk gateway
# and z/OS bridge Secrets, the console cookie Secret, and the namespace
# service CA (the destination CA of both reencrypt Routes, console and Open
# WebUI), saved as $1/namespace-service-ca.crt for the render.
preflight_cluster_inputs() {
    check_gateway_ca
    # Splunk gateway Secrets (#1077): key presence and the bearer secret's shape,
    # read-only and before the render (a missing key would otherwise surface as
    # CreateContainerConfigError after the release).
    require_splunk_gateway_secrets
    # z/OS bridge Secret (#1294): key presence and the bearer's shape, read-only
    # and before the render.
    require_zos_read_secrets
    mkdir -p "$1"
    if [ "$AGENT_ROUTE" = "true" ] && [ "${AIRGAP_DRYRUN:-0}" != "1" ]; then
        require_oauth_cookie_secret
    fi
    if { [ "$AGENT_ROUTE" = "true" ] || [ "$OPENWEBUI_ENABLED" = "true" ]; } && [ "${AIRGAP_DRYRUN:-0}" != "1" ]; then
        ROUTE_DESTINATION_CA_FILE=$1/namespace-service-ca.crt
        fetch_route_destination_ca "$ROUTE_DESTINATION_CA_FILE"
    fi
}

# The application release values (map_values.py owns their refusals: IMAGE_SHA,
# OPENWEBUI_IDP_CA_FILE, the Open WebUI, Splunk and z/OS selections), helm
# lint, and the render checks. Writes $1/mainframe-rag-release-values.yaml,
# $1/app-helm-render/ and $1/agent-rendered.yaml.
preflight_render() {
    map_app_values --out "$1/mainframe-rag-release-values.yaml" --without-ingest-job
    helm lint charts/mainframe-rag -f "$1/mainframe-rag-release-values.yaml"
    # Clear only this stage's generated render directory; disabled templates
    # must not leave stale evidence from an earlier invocation.
    rm -rf "$1/app-helm-render"
    helm template mainframe-rag charts/mainframe-rag -f "$1/mainframe-rag-release-values.yaml" \
        --namespace "$NAMESPACE" --output-dir "$1/app-helm-render"
    cat "$1"/app-helm-render/mainframe-rag/templates/*.yaml > "$1/agent-rendered.yaml"
    fail_on_placeholders "$1/agent-rendered.yaml" agent
    check_agent_qdrant_key "$1/agent-rendered.yaml" agent
}

# Operator-created OpenObserve credentials (ADR-0006, #956), checked before any
# mutation. Only presence of keys is read; values are never printed.
require_openobserve_credentials() {
    [ "$OTEL_BUNDLED" = "1" ] && [ "${AIRGAP_DRYRUN:-0}" != "1" ] || return 0
    for _oo_key in root-user-email root-user-password otlp-headers metrics-auth; do
        _oo_present=$($KC -n "$NAMESPACE" get secret openobserve-credentials \
            -o "go-template={{if index .data \"$_oo_key\"}}present{{end}}" 2>/dev/null) || _oo_present=""
        [ "$_oo_present" = present ] ||
            die "E_OPENOBSERVE_CREDENTIALS: Secret openobserve-credentials must exist with non-empty keys root-user-email, root-user-password, otlp-headers and metrics-auth"
    done
    # OpenObserve v1.1.2 panics at startup on a weak root password (8-128
    # characters with a lowercase, an uppercase, a digit and a special
    # character), which would crash-loop the rollout. The value stays in a shell
    # variable and reaches the checks on stdin, never argv or output.
    _oo_pw=$(_read_oo_secret_key root-user-password) || _oo_pw=""
    # Characters, not bytes (dash counts bytes in ${#var}): drop UTF-8
    # continuation bytes, locale-independent.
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

# Issue #1070 R2 (read-only, before any change): a StatefulSet's volume claim
# templates are immutable, so the sizes this run would render must equal the
# existing StatefulSet's. Writes $1/qdrant-size-probe.yaml and
# $1/qdrant-live-statefulset.json.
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
    # The StatefulSet's name comes from the render (the chart's fullname logic).
    _sts=$(python3 scripts/airgap/check_qdrant_volumes.py --name < "$_qv_dir/qdrant-size-probe.yaml") ||
        die "cannot determine the Qdrant StatefulSet name from the render"
    _live=$($KC -n "$NAMESPACE" get statefulset "$_sts" -o json --ignore-not-found) ||
        die "cannot read the existing Qdrant StatefulSet"
    if [ -z "$_live" ]; then
        # No StatefulSet is fine only on a fresh install: an existing Helm release
        # without it must never pass silently.
        _rel=$($KC -n "$NAMESPACE" get secret -l "owner=helm,name=$QDRANT_RELEASE" -o name) ||
            die "cannot check for an existing Qdrant release"
        [ -z "$_rel" ] || die "the Qdrant release exists but its StatefulSet was not found; refusing to guess its volume sizes"
    fi
    printf '%s' "$_live" > "$_qv_dir/qdrant-live-statefulset.json"
    python3 scripts/airgap/check_qdrant_volumes.py "$_qv_dir/qdrant-live-statefulset.json" < "$_qv_dir/qdrant-size-probe.yaml" ||
        die "requested Qdrant volume sizes differ from the existing StatefulSet"
    unset _live _assignment _sts _rel _qv_dir
}

# Cluster state read after the render: the Secret keys the release references,
# the OpenObserve credentials, ownership of every object the render lists and
# of the disabled legacy inventory, Route exposure, the CI-rehearsal Qdrant
# overlay, the stored Qdrant layout and the Qdrant volume sizes. Reads
# $1/agent-rendered.yaml; writes $1/app-*.json (deploy deletes what
# $1/app-disabled-cleanup.json lists only after its rollouts succeed).
preflight_cluster_state() {
    _pf_dir=$1
    require_gateway_secret_keys llm-api-key embed-api-key rerank-api-key
    require_openobserve_credentials
    require_secret_keys "${PULL_SECRET:-}" .dockerconfigjson
    # Operator-created, never rendered: the bearer token both the service and the
    # agent read. Checked before any mutation (a missing key would otherwise show
    # as CreateContainerConfigError after the release).
    [ "$FEEDBACK_ENABLED" != "true" ] || require_secret_keys "$FEEDBACK_SECRET" service-token
    # Open WebUI (#1074): the session-signing key and the OIDC client secret are
    # operator-created; presence only, values never read here.
    [ "$OPENWEBUI_ENABLED" != "true" ] || require_secret_keys "$OPENWEBUI_SECRET" webui-secret-key oidc-client-secret
    # Only first-party objects listed by this render may be adopted. Never take
    # resources belonging to a different release/controller. All deployments
    # in the owned namespace must be serialized by the operator.
    if [ "${AIRGAP_DRYRUN:-0}" != "1" ]; then
        $KC -n "$NAMESPACE" get -f "$_pf_dir/agent-rendered.yaml" --ignore-not-found -o json > "$_pf_dir/app-existing.json"
        python3 scripts/airgap/check_app_ownership.py "$NAMESPACE" < "$_pf_dir/app-existing.json"

        # Objects omitted from the first Helm release never enter its history.
        # Discover supported optional APIs, then inspect only the fixed legacy
        # inventory selected for removal. Failed discovery/reads stop deployment.
        _app_apis=$($KC api-resources -o name) || die "cannot discover optional application APIs"
        set --
        # Jaeger is retired (ADR-0006, #956): a leftover from an earlier release is
        # removed through the validated cleanup inventory (PVCs are never members).
        set -- "$@" deployment.apps/jaeger service/jaeger configmap/jaeger-config
        if [ "$AGENT_ROUTE" != "true" ]; then
            set -- "$@" serviceaccount/rag-agent
            if printf '%s\n' "$_app_apis" | grep -qx 'routes.route.openshift.io'; then
                set -- "$@" route.route.openshift.io/rag-agent
            fi
        fi
        if [ "$#" -gt 0 ]; then
            $KC -n "$NAMESPACE" get "$@" --ignore-not-found -o json > "$_pf_dir/app-disabled-existing.json"
        else
            printf '%s\n' '{"apiVersion":"v1","kind":"List","items":[]}' > "$_pf_dir/app-disabled-existing.json"
        fi
        # Issue #680: OpenShift's namespace admin role has no monitoring.coreos.com
        # rights, so read the ServiceMonitor alone. A Forbidden read is a notice:
        # the object is metrics-only (never an exposure path, unlike the Route) and
        # this identity could not remove one anyway. Any other failure still stops.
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

        # Issue #373: no Route other than the OAuth-protected rag-agent Route may
        # reach the unauthenticated agent HTTP port or Qdrant, whatever the
        # AGENT_ROUTE selection. Refused here, before any mutation.
        # #1074: rag-openwebui is protected the same way; only its own Route may
        # back it, and with the front end on an incompatible owned Route is retired.
        if [ "$AGENT_ROUTE" = "true" ]; then
            check_route_exposure enabled "$ROUTE_DESTINATION_CA_FILE" "${ROUTE_DESTINATION_CA_FILE:-}"
        else
            check_route_exposure disabled "" "${ROUTE_DESTINATION_CA_FILE:-}"
        fi
        unset _app_apis
    fi

    if [ -n "$QDRANT_EXTRA_VALUES" ]; then
        require_ci_rehearsal QDRANT_EXTRA_VALUES "$QDRANT_SIZING_KEYS"
        [ -f "$QDRANT_EXTRA_VALUES" ] || die "QDRANT_EXTRA_VALUES file not found: $QDRANT_EXTRA_VALUES"
    fi

    # Issue #1070 (R1): the stored Qdrant layout must be one this release can
    # serve, read before the first cluster change (namespace, Route deletes,
    # both helm upgrades). A d53595e plain collection refuses here with the
    # maintenance-window steps instead of failing at the agent rollout after
    # Qdrant and the application were already upgraded.
    check_stored_layout

    # Kept separate from the layout preflight above.
    check_qdrant_volume_sizes "$_pf_dir"
    unset _pf_dir
}
