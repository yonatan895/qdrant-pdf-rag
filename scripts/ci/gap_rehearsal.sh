#!/bin/sh
# CI-only: rehearse a gap release whose src/ change is carried by layer replacement, on the Kind
# lane's cluster, and compare the replaced images with the factory's build of the same commit.
# Owner: docs/runbooks/gap-release.md, "Kind rehearsal lane and factory differential".
#
# The lane's own upstream bundle, already bootstrapped and deployed by the job, is the installed
# release. Every release step below is the shipped one; this script only supplies what a site
# supplies: a fork with a tagged change, a signing key (generated here, thrown away with the
# runner), a second namespace and the declarations. It reads no airgap.env: a workspace's settings
# are what that workspace's own common.sh resolves.
#
# Needs SNEAKERNET_TRUSTED_PUB (the installed release's anchor). Evidence (verdict lines, ids,
# digests, counts) goes to <state-dir>/evidence; each fact the run observed is also printed as a
# "gap rehearsal proved:" line and, in CI, added to the job summary. The signing key and its passphrase stay in
# <state-dir>/signer, copies of the platform's Secrets pass through <state-dir>/private; neither
# directory is evidence.

set -eu

SCRIPT_DIR=$(CDPATH='' cd -- "$(dirname -- "$0")" && pwd)
CHECKS="$SCRIPT_DIR/gap_rehearsal_checks.py"
KUBECTL="${KUBECTL:-kubectl}"
MARKER_FILE=src/mainframe_rag/agent/app.py
LOCK_FILE=requirements.lock.txt
# The fork's ledger wants an issue reference per patch; the throwaway fork has one issue.
FORK_ISSUE='GL#1'
INSTALLED_EGRESS_POLICY="${GAP_REHEARSAL_INSTALLED_EGRESS_POLICY:-rehearsal-default-deny-egress}"

usage() {
    cat >&2 <<'EOF'
gap_rehearsal.sh prepare <installed-workspace> <base-bundle.tar> <state-dir>
    No cluster or registry access. Forks the installed release's repository, tags a merge whose
    only change is the agent's OpenAPI version, then: classify, pack, sign, assemble, verify,
    bootstrap into <state-dir>/gapbox/qdrant-pdf-rag. Controls: a tag that changes a lock is
    refused by classify; a re-signed bundle with a changed replaced layer is refused by verify.
gap_rehearsal.sh rehearse <installed-workspace> <state-dir> <rehearsal-namespace>
    Control: an undeclared airgap:load from the gap workspace is refused. Then rehearse-check,
    the declared airgap:load and airgap:deploy, and the marked version read from the agent
    running in the rehearsal namespace while the installed release is unchanged.
gap_rehearsal.sh differential <state-dir> <build-inputs-dir> <python>
    Connected build host step: builds both app images from the tagged commit with the ordinary
    artifacts:image task and compares each with the bundle's layer-replaced archive.
EOF
    exit 2
}

die() {
    echo "gap rehearsal: $*" >&2
    exit 1
}

step() {
    echo "==> gap rehearsal: $*"
}

check() {
    python3 -I "$CHECKS" "$@"
}

absolute() {
    [ -d "$1" ] || die "$1 is not a directory"
    (CDPATH='' cd -- "$1" && pwd)
}

# state_get KEY: one value of <state-dir>/state.env (written by prepare; the values are ids).
state_get() {
    [ -f "$STATE/state.env" ] || die "$STATE/state.env is missing (did prepare finish?)"
    _value=$(sed -n "s/^$1=//p" "$STATE/state.env")
    [ -n "$_value" ] || die "$1 is missing from $STATE/state.env"
    printf '%s\n' "$_value"
}

fork_git() {
    GIT_AUTHOR_NAME='gap rehearsal' GIT_AUTHOR_EMAIL='gap-rehearsal@ci.invalid' \
        GIT_COMMITTER_NAME='gap rehearsal' GIT_COMMITTER_EMAIL='gap-rehearsal@ci.invalid' \
        git -C "$STATE/fork" -c core.hooksPath=/dev/null -c commit.gpgsign=false -c tag.gpgsign=false "$@"
}

# The release tool, as the runbook runs it: from the installed workspace.
release() {
    sh "$INSTALLED/scripts/gap/release.sh" "$@"
}

# sign_sums <SHA256SUMS> <signature out>: the runbook's fallback signing command, with the
# throwaway key. The identity it is asked to sign is read from the file it signs.
sign_sums() {
    python3 -I "$INSTALLED/scripts/gap/sign_vault.py" key-sign --sums "$1" --out "$2" \
        --key "$STATE/signer/gap.key" --passin "file:$STATE/signer/passphrase" \
        --expected-identity "$(sha256sum "$1" | awk '{print $1}')" --verify-pub "$GAP_PUB"
}

# proved <line>: a verdict this run observed, stated in the step log, in the retained evidence
# and (in CI) in the job summary. A recorded green run cites the job's conclusion and these lines.
proved() {
    echo "gap rehearsal proved: $*"
    printf '%s\n' "$*" >> "$EVIDENCE/proved.txt"
    if [ -n "${GITHUB_STEP_SUMMARY:-}" ]; then
        printf -- '- gap rehearsal proved: %s\n' "$*" >> "$GITHUB_STEP_SUMMARY" ||
            echo "gap rehearsal: the job summary could not be written" >&2
    fi
}

# The settings the lane needs from a workspace. It reads no airgap.env itself.
SETTING_KEYS="NAMESPACE INTERNAL_REGISTRY IMAGE_SHA PULL_SECRET GATEWAY_API_KEY_SECRET GATEWAY_CA_CONFIGMAP \
EMBED_BASE_URL LLM_BASE_URL RERANK_BASE_URL CONTEXT_LLM_BASE_URL OTEL_BUNDLED"

# settings <workspace> <out>: what that workspace's own tooling resolves from its airgap.env and
# this environment (its common.sh: shell quoting and comments, aliases, defaults, and whether
# tracing is bundled), as NUL-separated KEY=value records.
settings() {
    sh -c '. "$1"
resolve_aliases
resolve_observability
for _gr_key in $2; do
    eval "_gr_value=\${$_gr_key:-}"
    printf "%s=%s\\0" "$_gr_key" "$_gr_value"
done' "$1/scripts/airgap/gap-rehearsal" "$1/scripts/airgap/common.sh" "$SETTING_KEYS" > "$2" < /dev/null ||
        die "the settings of $1 could not be resolved by its own common.sh"
}

# field <prefix> <n> <file>: field n of the one line that starts with prefix.
field() {
    awk -v prefix="$1" -v n="$2" '$1 == prefix { print $n; found++ } END { exit found == 1 ? 0 : 1 }' "$3"
}

cmd_prepare() {
    [ "$#" -eq 3 ] || usage
    INSTALLED=$(absolute "$1")
    BASE_BUNDLE=$2
    [ -f "$BASE_BUNDLE" ] || die "the base bundle $BASE_BUNDLE is not a file"
    BASE_BUNDLE="$(absolute "$(dirname -- "$BASE_BUNDLE")")/$(basename -- "$BASE_BUNDLE")"
    [ -n "${SNEAKERNET_TRUSTED_PUB:-}" ] || die "SNEAKERNET_TRUSTED_PUB (the installed release's anchor) is not set"
    { [ -f "$INSTALLED/scripts/gap/release.sh" ] && [ -f "$INSTALLED/dist/MANIFEST.txt" ]; } ||
        die "$INSTALLED is not an installed release workspace"
    [ ! -e "$3" ] || die "the state directory $3 already exists; one directory per rehearsal"
    umask 077
    mkdir -p "$3"
    STATE=$(absolute "$3")
    mkdir "$STATE/signer" "$STATE/anchors" "$STATE/evidence" "$STATE/session" "$STATE/scratch"
    chmod 0755 "$STATE" "$STATE/anchors" "$STATE/evidence"
    EVIDENCE="$STATE/evidence"
    GAP_PUB="$STATE/anchors/gap.pub"
    BASE_SHA=$(git -C "$INSTALLED" rev-parse --verify 'HEAD^{commit}')
    NONCE=$(od -An -N6 -tx1 /dev/urandom | tr -d ' \n')
    TAG="gap-rehearsal-$NONCE"
    CONTROL_TAG="gap-rehearsal-lock-$NONCE"

    step "a throwaway gap release key (RSA-3072, passphrase-encrypted) and its anchor"
    od -An -N32 -tx1 /dev/urandom | tr -d ' \n' > "$STATE/signer/passphrase"
    openssl genpkey -algorithm RSA -pkeyopt rsa_keygen_bits:3072 -aes-256-cbc \
        -pass "file:$STATE/signer/passphrase" -out "$STATE/signer/gap.key" 2>/dev/null
    openssl pkey -in "$STATE/signer/gap.key" -passin "file:$STATE/signer/passphrase" -pubout -out "$GAP_PUB"
    chmod 0444 "$GAP_PUB"
    umask 022

    step "a fork of the installed release with one ledgered src/ change, merged and tagged $TAG"
    git clone -q --no-hardlinks -- "$INSTALLED" "$STATE/fork"
    fork_git checkout -q -B main "$BASE_SHA"
    mkdir "$STATE/fork/gap"
    printf '# Gap fork\n\nThrowaway fork of a CI rehearsal.\n' > "$STATE/fork/gap/README.md"
    printf '# Gap patches\n' > "$STATE/fork/gap/patches.md"
    fork_git add gap/README.md gap/patches.md
    fork_git commit -q -m "Create the rehearsal fork

Upstream-Release: $BASE_SHA"
    FORK_BASE=$(fork_git rev-parse HEAD)

    fork_git checkout -q -b rehearsal-marker
    MARKER=$(check marker-apply --file "$STATE/fork/$MARKER_FILE" --nonce "$NONCE")
    MARKER_BASE=${MARKER%% *}
    MARKER_VERSION=${MARKER##* }
    [ "$(fork_git diff --name-only)" = "$MARKER_FILE" ] || die "the marker changed something else than $MARKER_FILE"
    fork_git add "$MARKER_FILE"
    fork_git commit -q -m "Mark the agent's OpenAPI version for this rehearsal

Gap-Patch: $FORK_ISSUE"
    PATCH_SHA=$(fork_git rev-parse HEAD)
    printf '\n## %s %s\n- path: %s\n' "$FORK_ISSUE" "$PATCH_SHA" "$MARKER_FILE" >> "$STATE/fork/gap/patches.md"
    fork_git add gap/patches.md
    fork_git commit -q -m "Record the rehearsal marker in the ledger"
    fork_git checkout -q main
    fork_git merge -q --no-ff rehearsal-marker -m "Merge the rehearsal marker ($FORK_ISSUE)"
    FORK_SHA=$(fork_git rev-parse HEAD)
    fork_git tag -a "$TAG" -m "Gap release rehearsal

Gap-Release: $FORK_ISSUE" "$FORK_SHA"
    MARKER_SHA256=$(fork_git show "$FORK_SHA:$MARKER_FILE" | sha256sum | awk '{print $1}')

    step "control: a tagged commit that changes a lock is refused by classify"
    fork_git checkout -q -b rehearsal-lock "$FORK_BASE"
    [ -f "$STATE/fork/$LOCK_FILE" ] || die "the installed release tracks no $LOCK_FILE"
    printf '# gap rehearsal control\n' >> "$STATE/fork/$LOCK_FILE"
    fork_git add "$LOCK_FILE"
    fork_git commit -q -m "Change a lock (a change a gap release cannot carry)"
    fork_git tag -a "$CONTROL_TAG" -m "Gap release rehearsal control

Gap-Release: $FORK_ISSUE" HEAD
    fork_git checkout -q main
    rc=0
    release classify --repo "$STATE/fork" --tag "$CONTROL_TAG" --base-sha "$BASE_SHA" \
        > "$EVIDENCE/control-classify.log" 2>&1 || rc=$?
    check classify-refused --rc "$rc" --log "$EVIDENCE/control-classify.log" --path "$LOCK_FILE"
    proved "control: classify refused a tagged commit that changes $LOCK_FILE (exit $rc)"

    step "classify the rehearsal tag"
    release classify --repo "$STATE/fork" --tag "$TAG" --base-sha "$BASE_SHA" --json > "$EVIDENCE/classify.json"
    check classify-layer --json "$EVIDENCE/classify.json" --path "$MARKER_FILE"

    step "pack, in a process that names no registry or cluster credential"
    (
        unset REGISTRY_AUTH_FILE KUBECONFIG
        SNEAKERNET_GAP_TRUSTED_PUB="$GAP_PUB" sh "$INSTALLED/scripts/gap/release.sh" pack --tag "$TAG" \
            --remote "$STATE/fork" --base-bundle "$BASE_BUNDLE" --work-dir "$STATE/work" \
            --session-dir "$STATE/session" --signed-label ephemeral --require-rsa-3072
    ) > "$EVIDENCE/pack.log" 2>&1 || { cat "$EVIDENCE/pack.log" >&2; die "pack failed"; }
    [ "$(field PACKED 2 "$EVIDENCE/pack.log")" = "$FORK_SHA" ] || die "pack did not report the tagged commit"
    IDENTITY=$(field PACKED 3 "$EVIDENCE/pack.log")
    [ "$IDENTITY" = "$(sha256sum "$STATE/work/out/SHA256SUMS" | awk '{print $1}')" ] ||
        die "the packed release identity is not the sha256 of its SHA256SUMS"
    grep -qx 'origin: gap' "$STATE/work/out/MANIFEST.txt" || die "the packed MANIFEST is not origin: gap"
    grep -qx 'signed: ephemeral' "$STATE/work/out/MANIFEST.txt" ||
        die "the packed MANIFEST does not say its key is ephemeral"

    step "sign outside the pack, assemble, verify against the test anchor"
    sign_sums "$STATE/work/out/SHA256SUMS" "$STATE/signer/SHA256SUMS.sig" > "$EVIDENCE/sign.log" 2>&1 ||
        { cat "$EVIDENCE/sign.log" >&2; die "signing failed"; }
    SNEAKERNET_GAP_TRUSTED_PUB="$GAP_PUB" release assemble --work-dir "$STATE/work" \
        --signature "$STATE/signer/SHA256SUMS.sig" > "$EVIDENCE/assemble.log" 2>&1 ||
        { cat "$EVIDENCE/assemble.log" >&2; die "assemble failed"; }
    [ "$(field ASSEMBLED 3 "$EVIDENCE/assemble.log")" = "$IDENTITY" ] ||
        die "assemble reported another release identity"
    TARBALL="$STATE/work/qdrant-pdf-rag-$FORK_SHA.tar"
    [ -f "$TARBALL" ] || die "assemble wrote no tarball"
    SNEAKERNET_GAP_TRUSTED_PUB="$GAP_PUB" release verify --bundle "$TARBALL" --base-bundle "$BASE_BUNDLE" \
        --remote "$STATE/fork" --scratch-dir "$STATE/scratch" > "$EVIDENCE/verify.log" 2>&1 ||
        { cat "$EVIDENCE/verify.log" >&2; die "verify refused the rehearsal bundle"; }
    { [ "$(field VERIFIED 2 "$EVIDENCE/verify.log")" = "$FORK_SHA" ] &&
        [ "$(field VERIFIED 3 "$EVIDENCE/verify.log")" = "$IDENTITY" ]; } ||
        die "verify did not report the packed commit and release identity"
    proved "verify: VERIFIED $FORK_SHA $IDENTITY (src change carried by layer replacement: $MARKER_FILE)"

    step "unpack the signed bundle as an operator receives it"
    mkdir "$STATE/gapbox"
    tar -xf "$TARBALL" -C "$STATE/gapbox"
    rm -rf "${STATE:?}/work"

    step "control: a re-signed bundle whose replaced layer does not match its recorded digest is refused by verify"
    mkdir "$STATE/tampered"
    for member in "$STATE/gapbox"/*; do
        ln "$member" "$STATE/tampered/$(basename -- "$member")"
    done
    AGENT_ARCHIVE="app-agent-$FORK_SHA.tar"
    rm "$STATE/tampered/$AGENT_ARCHIVE" "$STATE/tampered/SHA256SUMS" "$STATE/tampered/SHA256SUMS.sig"
    check tamper-layer --archive "$STATE/gapbox/$AGENT_ARCHIVE" --out "$STATE/tampered/$AGENT_ARCHIVE" \
        > "$EVIDENCE/control-tamper-layer.txt"
    TAMPERED_SUM=$(sha256sum "$STATE/tampered/$AGENT_ARCHIVE" | awk '{print $1}')
    awk -v name="$AGENT_ARCHIVE" -v sum="$TAMPERED_SUM" \
        '$2 == name { print sum "  " name; next } { print }' "$STATE/gapbox/SHA256SUMS" > "$STATE/tampered/SHA256SUMS"
    sign_sums "$STATE/tampered/SHA256SUMS" "$STATE/tampered/SHA256SUMS.sig" > /dev/null 2>&1 ||
        die "could not re-sign the tampered bundle"
    rc=0
    SNEAKERNET_GAP_TRUSTED_PUB="$GAP_PUB" release verify --bundle "$STATE/tampered" --base-bundle "$BASE_BUNDLE" \
        --scratch-dir "$STATE/scratch" > "$EVIDENCE/control-tamper-verify.log" 2>&1 || rc=$?
    refusal=$(check refusal-text --name layer-digest --archive "$AGENT_ARCHIVE")
    check expect-refusal --rc "$rc" --log "$EVIDENCE/control-tamper-verify.log" --message "$refusal" --forbid VERIFIED
    proved "control: verify refused a re-signed bundle whose replaced layer was changed: $refusal"
    rm -rf "${STATE:?}/tampered" "${STATE:?}/scratch"

    step "bootstrap the gap bundle into a second workspace (both anchors)"
    (
        cd "$STATE/gapbox"
        SNEAKERNET_GAP_TRUSTED_PUB="$GAP_PUB" AIRGAP_WORKSPACE=qdrant-pdf-rag sh bootstrap.sh
    ) > "$EVIDENCE/bootstrap.log" 2>&1 ||
        { cat "$EVIDENCE/bootstrap.log" >&2; die "bootstrap refused the rehearsal bundle"; }
    WORKSPACE="$STATE/gapbox/qdrant-pdf-rag"
    [ "$(git -C "$WORKSPACE" rev-parse HEAD)" = "$FORK_SHA" ] || die "the gap workspace is not at the tagged commit"
    # bootstrap copied every member into the workspace's dist/; the unpacked copies are spent.
    for member in "$STATE/gapbox"/*; do
        [ -d "$member" ] || rm -f "$member"
    done

    {
        echo "BASE_SHA=$BASE_SHA"
        echo "FORK_SHA=$FORK_SHA"
        echo "TAG=$TAG"
        echo "IDENTITY=$IDENTITY"
        echo "MARKER_BASE=$MARKER_BASE"
        echo "MARKER_VERSION=$MARKER_VERSION"
        echo "MARKER_SHA256=$MARKER_SHA256"
    } > "$STATE/state.env"
    cp "$STATE/state.env" "$EVIDENCE/state.env"
    step "prepared: commit $FORK_SHA, release identity $IDENTITY, marked version $MARKER_VERSION"
}

# served_version <namespace> <out file>: the agent's own /openapi.json, read inside its pod.
served_version() {
    "$KUBECTL" -n "$1" exec deploy/rag-agent -c agent -- python3 -c '
import sys, urllib.request
sys.stdout.write(urllib.request.urlopen("http://127.0.0.1:8080/openapi.json", timeout=30).read().decode())
' > "$2" < /dev/null
}

# A rehearsal that stops: the rehearsal namespace's state goes to the step log, as the job's own
# failure step prints the installed namespace's. It is not evidence.
rehearsal_stopped() {
    {
        "$KUBECTL" -n "$REHEARSAL_NS" get pods,pvc,svc,jobs,networkpolicies -o wide
        "$KUBECTL" -n "$REHEARSAL_NS" get events --sort-by=.lastTimestamp | tail -n 40
        "$KUBECTL" -n "$REHEARSAL_NS" logs deploy/rag-agent --all-containers --tail=100
    } >&2 < /dev/null || true
    rm -rf "${STATE:?}/private"
}

cmd_rehearse() {
    [ "$#" -eq 3 ] || usage
    INSTALLED=$(absolute "$1")
    STATE=$(absolute "$2")
    REHEARSAL_NS=$3
    EVIDENCE="$STATE/evidence"
    GAP_PUB="$STATE/anchors/gap.pub"
    WORKSPACE="$STATE/gapbox/qdrant-pdf-rag"
    [ -n "${SNEAKERNET_TRUSTED_PUB:-}" ] || die "SNEAKERNET_TRUSTED_PUB (the installed release's anchor) is not set"
    FORK_SHA=$(state_get FORK_SHA)
    MARKER_BASE=$(state_get MARKER_BASE)
    MARKER_VERSION=$(state_get MARKER_VERSION)
    case "$REHEARSAL_NS" in
        '' | *[!a-z0-9-]* | -* | *-) die "the rehearsal namespace is not a namespace name" ;;
    esac
    settings "$INSTALLED" "$STATE/settings-installed"
    INSTALLED_NS=$(check setting --settings "$STATE/settings-installed" --key NAMESPACE)
    REGISTRY=$(check setting --settings "$STATE/settings-installed" --key INTERNAL_REGISTRY)
    [ "$REHEARSAL_NS" != "$INSTALLED_NS" ] || die "the rehearsal namespace is the installed release's namespace"
    CONTEXT=$("$KUBECTL" config current-context)
    export SNEAKERNET_GAP_TRUSTED_PUB="$GAP_PUB"
    unset GAP_REHEARSAL_INSTALLED_WORKSPACE GAP_REHEARSAL_KUBE_CONTEXT GAP_PROMOTE_IDENTITY

    step "the gap workspace's own airgap.env: the installed release's file, then its own namespace and commit"
    {
        cat "$INSTALLED/airgap.env"
        echo
        echo "# gap rehearsal: this workspace's own target (the last assignment wins)"
        echo "NAMESPACE=$REHEARSAL_NS"
        echo "IMAGE_SHA=$FORK_SHA"
    } > "$WORKSPACE/airgap.env"
    settings "$WORKSPACE" "$STATE/settings-rehearsal"
    { [ "$(check setting --settings "$STATE/settings-rehearsal" --key NAMESPACE)" = "$REHEARSAL_NS" ] &&
        [ "$(check setting --settings "$STATE/settings-rehearsal" --key IMAGE_SHA)" = "$FORK_SHA" ]; } ||
        die "the gap workspace does not resolve to its own namespace and commit (is NAMESPACE or IMAGE_SHA set in this environment?)"

    step "control: a gap bundle with no rehearsal declaration is refused by the stage guard"
    rc=0
    (cd "$WORKSPACE" && sh scripts/tools/run-task.sh airgap:load) \
        > "$EVIDENCE/control-undeclared-load.log" 2>&1 < /dev/null || rc=$?
    refusal=$(check refusal-text --name stage-guard)
    check expect-refusal --rc "$rc" --log "$EVIDENCE/control-undeclared-load.log" --message "$refusal"
    proved "control: an undeclared airgap:load from the gap workspace was refused by the stage guard (exit $rc)"

    step "the rehearsal namespace $REHEARSAL_NS, with the platform's objects and no workload"
    (umask 077 && mkdir "$STATE/private")
    trap rehearsal_stopped EXIT
    "$KUBECTL" create namespace "$REHEARSAL_NS"
    check stand-in-objects --settings "$STATE/settings-rehearsal" > "$STATE/stand-in-objects.txt"
    while read -r kind name; do
        (
            umask 077
            "$KUBECTL" -n "$INSTALLED_NS" get "$kind" "$name" -o json > "$STATE/private/object.json" < /dev/null
            check portable-object < "$STATE/private/object.json" > "$STATE/private/copy.json"
            "$KUBECTL" -n "$REHEARSAL_NS" create -f "$STATE/private/copy.json" > /dev/null < /dev/null
        )
        rm -f "$STATE/private/object.json" "$STATE/private/copy.json"
        echo "    copied $kind/$name"
    done < "$STATE/stand-in-objects.txt"
    PULL_SECRET=$(check setting --settings "$STATE/settings-rehearsal" --key PULL_SECRET)
    if [ -n "$PULL_SECRET" ]; then
        attempt=0
        until "$KUBECTL" -n "$REHEARSAL_NS" get serviceaccount default > /dev/null 2>&1; do
            attempt=$((attempt + 1))
            [ "$attempt" -lt 30 ] || die "the rehearsal namespace has no default service account"
            sleep 1
        done
        "$KUBECTL" -n "$REHEARSAL_NS" patch serviceaccount default \
            -p "{\"imagePullSecrets\":[{\"name\":\"$PULL_SECRET\"}]}" > /dev/null
    fi
    "$KUBECTL" -n "$INSTALLED_NS" get networkpolicy "$INSTALLED_EGRESS_POLICY" -o json \
        > "$STATE/installed-egress-policy.json"
    # A model endpoint named by a bare host is a Service of the installed namespace (its gateway
    # stand-in), or it is not this lane's to alias.
    check gateway-hosts --settings "$STATE/settings-rehearsal" > "$STATE/gateway-hosts.txt"
    set --
    while read -r host; do
        if "$KUBECTL" -n "$INSTALLED_NS" get service "$host" -o name > /dev/null 2>&1 < /dev/null; then
            set -- "$@" --host "$host"
            echo "    $host: a Service of $INSTALLED_NS, reachable here under the same name"
        fi
    done < "$STATE/gateway-hosts.txt"
    check stand-in-manifests "$@" --installed-namespace "$INSTALLED_NS" \
        --egress-policy "$STATE/installed-egress-policy.json" > "$STATE/stand-in-manifests.json"
    "$KUBECTL" -n "$REHEARSAL_NS" apply -f "$STATE/stand-in-manifests.json"

    step "rehearse-check, from the installed release"
    release rehearse-check --rehearsal-workspace "$WORKSPACE" --installed-workspace "$INSTALLED" \
        --rehearsal-namespace "$REHEARSAL_NS" --prod-namespace "$INSTALLED_NS" \
        --rehearsal-registry "$REGISTRY" --prod-registry "$REGISTRY" --kube-context "$CONTEXT" \
        --candidate-manifest "$WORKSPACE/dist/MANIFEST.txt" --installed-manifest "$INSTALLED/dist/MANIFEST.txt" \
        > "$EVIDENCE/rehearse-check.log" 2>&1 ||
        { cat "$EVIDENCE/rehearse-check.log" >&2; die "rehearse-check refused"; }
    ready=$(grep "^REHEARSE READY namespace=$REHEARSAL_NS " "$EVIDENCE/rehearse-check.log") ||
        die "rehearse-check did not report the rehearsal namespace ready"
    proved "rehearse-check: $ready"

    "$KUBECTL" -n "$INSTALLED_NS" get deployments,statefulsets,pods -o json > "$STATE/installed-before.json"

    step "declared rehearsal: airgap:load and airgap:deploy from the gap workspace"
    export GAP_REHEARSAL_INSTALLED_WORKSPACE="$INSTALLED" GAP_REHEARSAL_KUBE_CONTEXT="$CONTEXT"
    (cd "$WORKSPACE" && sh scripts/tools/run-task.sh airgap:load)
    (cd "$WORKSPACE" && sh scripts/tools/run-task.sh airgap:deploy)
    proved "declared rehearsal: airgap:load and airgap:deploy of $FORK_SHA into $REHEARSAL_NS succeeded"

    step "the running agent serves the tagged commit's marked version"
    served_version "$REHEARSAL_NS" "$STATE/openapi-rehearsal.json"
    check marker-check --openapi "$STATE/openapi-rehearsal.json" --expect "$MARKER_VERSION" > "$EVIDENCE/marker-rehearsal.txt"
    line=$(cat "$EVIDENCE/marker-rehearsal.txt")
    proved "rehearsal namespace $REHEARSAL_NS, read inside the running agent pod: $line"

    step "the installed release still serves its own version and was not changed"
    served_version "$INSTALLED_NS" "$STATE/openapi-installed.json"
    check marker-check --openapi "$STATE/openapi-installed.json" --expect "$MARKER_BASE" > "$EVIDENCE/marker-installed.txt"
    line=$(cat "$EVIDENCE/marker-installed.txt")
    proved "installed namespace $INSTALLED_NS, read inside the running agent pod: $line"
    "$KUBECTL" -n "$INSTALLED_NS" get deployments,statefulsets,pods -o json > "$STATE/installed-after.json"
    check unchanged --before "$STATE/installed-before.json" --after "$STATE/installed-after.json" \
        > "$EVIDENCE/installed-unchanged.txt"
    line=$(cat "$EVIDENCE/installed-unchanged.txt")
    proved "installed namespace $INSTALLED_NS: $line"
    trap - EXIT
    rm -rf "${STATE:?}/private"
}

cmd_differential() {
    [ "$#" -eq 3 ] || usage
    STATE=$(absolute "$1")
    INPUTS=$(absolute "$2")
    PY=$3
    EVIDENCE="$STATE/evidence"
    WORKSPACE="$STATE/gapbox/qdrant-pdf-rag"
    FORK_SHA=$(state_get FORK_SHA)
    MARKER_SHA256=$(state_get MARKER_SHA256)
    { [ -d "$INPUTS/wheelhouse" ] && [ -d "$INPUTS/bm25-weights" ]; } ||
        die "$INPUTS does not hold the build's wheelhouse and bm25-weights"
    command -v "$PY" > /dev/null 2>&1 || die "$PY is not a Python interpreter on this host"

    step "a clean checkout of the tagged commit for the factory build"
    git clone -q --no-hardlinks -- "$STATE/fork" "$STATE/factory"
    git -C "$STATE/factory" -c advice.detachedHead=false checkout -q --detach "$FORK_SHA"
    (cd "$STATE/factory" && sh scripts/tools/install-task.sh --archive "$WORKSPACE/dist/task_linux_amd64.tar.gz") > /dev/null

    for role in agent ingest; do
        step "factory build of the $role image from $FORK_SHA"
        (cd "$STATE/factory" && sh scripts/tools/run-task.sh artifacts:image ROLE="$role" \
            IMAGE_NAME="gap-rehearsal/$role" IMAGE_TAG="$FORK_SHA" BUNDLE_DIR="$INPUTS" PY="$PY")
        skopeo copy --quiet "docker-daemon:gap-rehearsal/$role:$FORK_SHA" "oci-archive:$STATE/factory-$role.tar"
        step "differential: the layer-replaced $role image against the factory build"
        check diff-images --replaced "$WORKSPACE/dist/app-$role-$FORK_SHA.tar" --factory "$STATE/factory-$role.tar" \
            --expect-file "app/$MARKER_FILE=$MARKER_SHA256" --out "$EVIDENCE/differential-$role.json" \
            > "$EVIDENCE/differential-$role.txt"
        line=$(cat "$EVIDENCE/differential-$role.txt")
        proved "$role image of $FORK_SHA, layer-replaced against a factory build: $line"
        rm -f "$STATE/factory-$role.tar"
    done
}

case "${1:-}" in
    prepare) shift; cmd_prepare "$@" ;;
    rehearse) shift; cmd_rehearse "$@" ;;
    differential) shift; cmd_differential "$@" ;;
    *) usage ;;
esac
