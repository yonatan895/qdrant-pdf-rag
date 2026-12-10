#!/bin/sh
# AIR-GAP SIDE: list retained publication generations, delete the snapshots of
# named retained builds, or dispose of one superseded build's data, as a
# one-shot Job (usage: GENERATIONS_USAGE). The module owns every eligibility
# rule (docs/ingest.md#retained-generations, docs/ingest.md#data-disposal).
#
# The Job is the ingest Job's template in generations mode (chart
# ingest.generations.args) on the ingest-work volume, which holds the inventory,
# the publish sidecar and the publish lock (the second exclusion against a
# concurrent publisher). dispose-snapshots and dispose are dry runs unless
# --execute; snapshots are never served, so dispose-snapshots needs no reader
# stop. AIRGAP_DRYRUN=1 only renders the Job and prints the cluster calls; it
# starts no Job. Without it even the
# module's own dry run runs as a Job.
#
# dispose --execute stops the readers: it proves the deployed agent is this
# release's reader-aware image, records its replica count on the Deployment,
# scales it to 0, runs the Job and restores the count from the exit trap
# (INT, TERM, HUP and PIPE included). Every stop or restore patch is
# conditional on the Deployment version it was decided on; a refused one reads
# and checks again, a bounded number of times. The Job is created create-only
# (refused while any job/generations exists) and suspended, and is started by a
# patch conditional on its uid only after the final held-at-0 check; a run
# deletes only the Job its own create returned, by a delete conditional on its uid. The agent stays at 0
# with its record, for example, while a disposal Job may still delete (its
# delete failed, or an earlier run's Job is unfinished or unreadable) or when
# the agent image changed after the stop; stop_own_job, the exit trap and
# restore_agent list every case. The record is honoured only while the agent is
# held at 0; a rerun restores after a killed run. The launcher must
# come from the release the deployed agent runs.
#
# The scheduled site evaluation reads the corpus from its own pods
# (app=rag-site-eval), which the agent stop does not reach: dispose --execute
# refuses while cronjob/rag-site-eval exists or a Job or pod labelled
# app=rag-site-eval has not ended, before the first change and again at the
# held-at-0 recheck (refuse_while_site_eval).

. "$(dirname -- "$0")/common.sh"
. "$(dirname -- "$0")/image_identity.sh"
. "$(dirname -- "$0")/one_shot_job.sh"

GENERATIONS_USAGE="usage: generations.sh list [--keep N] [--format text|json] | dispose-snapshots --build-id UUID... [--keep N] [--allow-below-keep] [--execute] [--recovery-ref REF] | dispose --build-id UUID [--keep N] [--allow-below-keep] [--execute --plan-digest DIGEST --recovery-ref REF]"
GENERATIONS_TIMEOUT=3600
AGENT_DEPLOYMENT=rag-agent
AGENT_SELECTOR=app=rag-agent
PRIOR_KEY=mainframe-rag/disposal-prior-replicas
IMAGE_KEY=mainframe-rag/disposal-agent-image
AGENT_STOP_TIMEOUT=600
AGENT_READY_TIMEOUT=600
# Every stop or restore patch of the agent Deployment is conditional on the
# resourceVersion of the read it was decided on. A refused patch (a write by
# anything else since, a status write included) reads and decides again, at
# most this many times in all.
AGENT_PATCH_ATTEMPTS=3
SITE_EVAL_APP=rag-site-eval

# --- arguments (validated before anything else; values are data) ----------
[ $# -ge 1 ] || die "$GENERATIONS_USAGE"
GEN_COMMAND=$1
shift
case "$GEN_COMMAND" in
    list|dispose-snapshots|dispose) ;;
    *) die "$GENERATIONS_USAGE" ;;
esac
# A value is one argument checked whole by `case` (a line-wise grep would pass a
# multi-line value), every allowed character spelled out so no locale range
# widens a set. The arguments are never word-split.
_GEN_DIGITS=0123456789
_GEN_ALNUM=ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz$_GEN_DIGITS
_h='[0123456789abcdef]'
_GEN_UUID=$_h$_h$_h$_h$_h$_h$_h$_h-$_h$_h$_h$_h-$_h$_h$_h$_h-$_h$_h$_h$_h-$_h$_h$_h$_h$_h$_h$_h$_h$_h$_h$_h$_h
_GEN_DIGEST=$_h$_h$_h$_h$_h$_h$_h$_h$_h$_h$_h$_h$_h$_h$_h$_h
_GEN_DIGEST=$_GEN_DIGEST$_GEN_DIGEST$_GEN_DIGEST$_GEN_DIGEST
unset _h
gen_keep_ok() {
    case "$1" in
        ""|0*|*[!"$_GEN_DIGITS"]*) return 1 ;;
    esac
    [ "${#1}" -le 4 ]
}
gen_build_ok() {
    # shellcheck disable=SC2254 # the variable is the pattern
    case "$1" in
        $_GEN_UUID) return 0 ;;
    esac
    return 1
}
gen_digest_ok() {
    # shellcheck disable=SC2254 # the variable is the pattern
    case "$1" in
        $_GEN_DIGEST) return 0 ;;
    esac
    return 1
}
gen_ref_ok() {
    case "$1" in
        ""|[!"$_GEN_ALNUM"]*|*[!"$_GEN_ALNUM"._:/#-]*) return 1 ;;
    esac
    [ "${#1}" -le 128 ]
}
gen_operator_ok() {
    case "$1" in
        ""|[!"$_GEN_ALNUM"]*|*[!"$_GEN_ALNUM"._@-]*) return 1 ;;
    esac
    [ "${#1}" -le 64 ]
}
gen_builds=0
gen_digests=0
gen_refs=0
gen_execute=false
_expect=""
for _arg in "$@"; do
    case "$_expect" in
        "") ;;
        --keep)
            gen_keep_ok "$_arg" || die "--keep takes a whole number from 1 to 9999 (keeping 0 is not supported)"
            _expect=""
            continue ;;
        --format)
            case "$_arg" in text|json) ;; *) die "--format takes text or json" ;; esac
            _expect=""
            continue ;;
        --build-id)
            gen_build_ok "$_arg" ||
                die "--build-id takes a full lowercase build UUID (see the listing), never a collection name"
            gen_builds=$((gen_builds + 1))
            _expect=""
            continue ;;
        --recovery-ref)
            gen_ref_ok "$_arg" ||
                die "--recovery-ref takes a ticket or decision id ([A-Za-z0-9._:/#-], at most 128 characters, one line)"
            gen_refs=$((gen_refs + 1))
            _expect=""
            continue ;;
        --plan-digest)
            gen_digest_ok "$_arg" ||
                die "--plan-digest takes the 64-character lowercase PLAN DIGEST the dry run printed"
            gen_digests=$((gen_digests + 1))
            _expect=""
            continue ;;
    esac
    case "$GEN_COMMAND:$_arg" in
        *:--keep|list:--format|dispose-snapshots:--build-id|dispose-snapshots:--recovery-ref|dispose:--build-id|dispose:--recovery-ref|dispose:--plan-digest)
            _expect=$_arg ;;
        dispose-snapshots:--allow-below-keep|dispose:--allow-below-keep) ;;
        dispose-snapshots:--execute|dispose:--execute)
            gen_execute=true ;;
        *) die "unknown or misplaced argument for $GEN_COMMAND: $_arg ($GENERATIONS_USAGE)" ;;
    esac
done
[ -z "$_expect" ] || die "$_expect needs a value"
unset _arg _expect
if [ "$GEN_COMMAND" = dispose ]; then
    # --readers-stopped is never the operator's: this script sets it once no agent pod is left.
    [ "$gen_builds" -eq 1 ] || die "dispose takes exactly one --build-id per run"
    if [ "$gen_execute" = true ]; then
        [ "$gen_digests" -eq 1 ] ||
            die "dispose --execute needs --plan-digest once: the PLAN DIGEST its dry run printed (run it without --execute first)"
        [ "$gen_refs" -eq 1 ] ||
            die "dispose --execute needs --recovery-ref once: the ticket or decision id that says how the deleted data could be recovered"
    elif [ "$gen_digests" -ne 0 ] || [ "$gen_refs" -ne 0 ]; then
        die "--plan-digest and --recovery-ref go with dispose --execute; the dry run takes neither"
    fi
fi
if [ "$GEN_COMMAND" = dispose-snapshots ] || [ "$GEN_COMMAND" = dispose ]; then
    [ "$GEN_COMMAND" = dispose ] || [ "$gen_builds" -ge 1 ] || die "dispose-snapshots needs at least one --build-id"
    if [ "$gen_execute" = true ]; then
        # The audit name: a control character (a newline above all) refuses; any
        # other unusable name falls back to the module's uid and never reaches the Job.
        _operator=${USER:-${LOGNAME:-}}
        case "$_operator" in
            *[[:cntrl:]]*) die "the bastion login name (USER or LOGNAME) contains a control character; refusing to run" ;;
        esac
        if gen_operator_ok "$_operator"; then
            set -- "$@" --operator "$_operator"
        else
            echo "::warning::the bastion login name is not usable as an audit name ([A-Za-z0-9._@-]); the audit record names the pod's uid instead" >&2
        fi
        unset _operator
    fi
fi
set -- "$GEN_COMMAND" --progress /work/inventory.jsonl "$@"
DISPOSE_EXECUTE=false
if [ "$GEN_COMMAND" = dispose ] && [ "$gen_execute" = true ]; then
    DISPOSE_EXECUTE=true
fi

# --- the same preflight as the ingest launcher, without a corpus ----------
enforce_product_rules
resolve_aliases
require_env INTERNAL_REGISTRY NAMESPACE IMAGE_SHA EMBED_MODEL DENSE_DIM EMBED_MODEL_REVISION EMBED_BASE_URL STORAGE_CLASS
require_kc
KC=${KC:-$(kc)}

# --- reader stop for data disposal (dispose --execute) ----------------------
# The record (replica count and proven agent image) is two annotations on
# deployment/rag-agent, so a rerun from any bastion checkout finds it. The exit
# trap restores it, armed before any refusal a rerun after a killed run could hit.
# OWN_JOB_UID is the uid of the Job this run created (from the create call's own
# output), empty until then: the exit deletes only that Job, by a delete
# conditional on this uid.
OWN_JOB_UID=""
# The Job is created suspended (it cannot start a pod) and started by a
# patch conditional on its uid only after the final held-at-0 check.
# OWN_JOB_STARTED: that patch was confirmed. START_UNKNOWN: it was sent and
# not confirmed (refused, failed or interrupted), so the Job may run.
OWN_JOB_STARTED=false
START_UNKNOWN=false
WATCH_PID=""
# The watcher's stop record (one_shot_job.sh), named and cleared before any watcher starts.
one_shot_stop_init generations
DISPOSE_FINISHED=false

# One read of job/$1: JR_UID (empty when there is no Job of that name),
# JR_DELETING (its deletionTimestamp) and JR_CONDITIONS. 1 when unreadable.
read_job() {
    JR_UID=""
    JR_DELETING=""
    JR_CONDITIONS=""
    _rj=$($KC -n "$NAMESPACE" get job "$1" --ignore-not-found --request-timeout=30s \
        -o jsonpath='{.metadata.uid}{"|"}{.metadata.deletionTimestamp}{"|"}{range .status.conditions[*]}{.type}{"="}{.status}{","}{end}' 2>/dev/null) ||
        return 1
    [ -n "$_rj" ] || return 0
    IFS='|' read -r JR_UID JR_DELETING JR_CONDITIONS <<EOF
$_rj
EOF
    unset _rj
    [ -n "$JR_UID" ]
}

# Sets JS_STATE to finished (absent, or Complete/Failed with no live or
# terminating pod, which could still hold the work volume or publish lock),
# unfinished or unreadable, and JS_UID to the uid of the Job that read judged
# (empty when absent). Never exits: the exit trap uses it.
job_state() {
    JS_UID=""
    JS_STATE=unreadable
    read_job "$1" || return 0
    _js_pods=$($KC -n "$NAMESPACE" get pods -l "job-name=$1" --request-timeout=30s \
        -o jsonpath='{range .items[*]}{.status.phase}{"|"}{.metadata.deletionTimestamp}{"\n"}{end}' 2>/dev/null) ||
        return 0
    JS_UID=$JR_UID
    JS_STATE=finished
    if [ -n "$JR_UID" ]; then
        case "$JR_CONDITIONS" in
            *Complete=True*|*Failed=True*) ;;
            *) JS_STATE=unfinished ;;
        esac
    fi
    if printf '%s\n' "$_js_pods" | grep -v -e '^$' -e '^Succeeded|$' -e '^Failed|$' | grep -q .; then
        JS_STATE=unfinished
    fi
    unset _js_pods
}

# Sends one delete of job/generations conditional on uid $1 (foreground):
# the server refuses it when the Job of that name has another uid. 0 when
# the request was accepted.
delete_job_by_uid() {
    _dj_opts=$(job_delete_options generations "$1") || return 1
    $KC delete --raw "$(job_api_path generations)" -f "$_dj_opts" --request-timeout=30s >/dev/null 2>&1 || {
        unset _dj_opts
        return 1
    }
    unset _dj_opts
}

# Reads deployment/rag-agent into AGENT_* (one call): 0 read, 1 unreadable,
# 2 absent.
read_agent_state() {
    _ras=$($KC -n "$NAMESPACE" get deployment "$AGENT_DEPLOYMENT" --ignore-not-found --request-timeout=30s \
        -o 'jsonpath={.metadata.resourceVersion}{"|"}{.spec.replicas}{"|"}{.spec.paused}{"|"}{.metadata.annotations.mainframe-rag/disposal-prior-replicas}{"|"}{.metadata.annotations.mainframe-rag/disposal-agent-image}{"|"}{.spec.template.spec.containers[?(@.name=="agent")].image}' 2>/dev/null) ||
        return 1
    [ -n "$_ras" ] || return 2
    IFS='|' read -r AGENT_RV AGENT_REPLICAS AGENT_PAUSED AGENT_PRIOR AGENT_RECORDED_IMAGE AGENT_IMAGE <<EOF
$_ras
EOF
    unset _ras
    case "$AGENT_RV" in ""|*[!0123456789]*) return 1 ;; esac
    case "$AGENT_REPLICAS" in ""|*[!0123456789]*) return 1 ;; esac
    return 0
}

replicas_ok() {
    case "$1" in
        ""|*[!0123456789]*) return 1 ;;
    esac
    [ "${#1}" -le 4 ]
}

agent_pods() {
    $KC -n "$NAMESPACE" get pods -l "$AGENT_SELECTOR" -o name --request-timeout=30s
}

restore_command() {
    echo "$KC -n $NAMESPACE patch deployment $AGENT_DEPLOYMENT --type=merge -p '{\"metadata\":{\"annotations\":{\"$PRIOR_KEY\":null,\"$IMAGE_KEY\":null}},\"spec\":{\"replicas\":$1}}'"
}

# Puts the recorded replica count back and removes the record in one patch,
# then waits for the agent to be ready on the proven image. 0 when there is
# nothing to restore or the restore is confirmed. The patch is conditional on
# the version of the read it was decided on: a hand scale or a template edit
# since that read is never overwritten. A refused patch reads again and
# repeats every check (record, held at 0, recorded image) within
# AGENT_PATCH_ATTEMPTS; the record stays whenever the agent is not restored.
restore_agent() {
    _ra_attempt=1
    while :; do
        _ra_read=0
        read_agent_state || _ra_read=$?
        [ "$_ra_read" -ne 2 ] || return 0
        if [ "$_ra_read" -ne 0 ]; then
            echo "::error::cannot read deployment/$AGENT_DEPLOYMENT in namespace $NAMESPACE, so a replica count held by a disposal could not be restored. If it carries the $PRIOR_KEY annotation, rerun this command or put that count back with: $(restore_command '<count>')" >&2
            return 1
        fi
        [ -n "$AGENT_PRIOR" ] || return 0
        if [ "$AGENT_REPLICAS" != 0 ]; then
            # Not held at 0: the record is stale and the live count stands.
            echo "::warning::deployment/$AGENT_DEPLOYMENT runs $AGENT_REPLICAS replica(s) next to a disposal record ($PRIOR_KEY=$AGENT_PRIOR); the record is stale and was not applied. Remove it with: $KC -n $NAMESPACE annotate deployment $AGENT_DEPLOYMENT $PRIOR_KEY- $IMAGE_KEY-" >&2
            return 0
        fi
        if ! replicas_ok "$AGENT_PRIOR"; then
            echo "::error::the $PRIOR_KEY record on deployment/$AGENT_DEPLOYMENT is not a replica count; the agent was not restored. Check the count the site runs and put it back with: $(restore_command '<count>')" >&2
            return 1
        fi
        _ra_prior=$AGENT_PRIOR
        if [ "$AGENT_IMAGE" != "$AGENT_RECORDED_IMAGE" ]; then
            # A deploy changed the template since the stop: not the proven image.
            echo "::error::deployment/$AGENT_DEPLOYMENT's agent image changed after the agent was stopped for the disposal; it was not restored. Rerun the disposal with the launcher of the release now deployed (it proves the image again and restores), or check the image and put $_ra_prior replica(s) back with: $(restore_command "$_ra_prior")" >&2
            return 1
        fi
        if $KC -n "$NAMESPACE" patch deployment "$AGENT_DEPLOYMENT" --type=merge --request-timeout=30s -p \
            "{\"metadata\":{\"resourceVersion\":\"$AGENT_RV\",\"annotations\":{\"$PRIOR_KEY\":null,\"$IMAGE_KEY\":null}},\"spec\":{\"replicas\":$_ra_prior}}" >/dev/null 2>&1; then
            break
        fi
        if [ "$_ra_attempt" -ge "$AGENT_PATCH_ATTEMPTS" ]; then
            echo "::error::the agent was not restored: deployment/$AGENT_DEPLOYMENT could not be set back to $_ra_prior replica(s) (the patch was refused, or the Deployment changed before each of $AGENT_PATCH_ATTEMPTS attempts); the record stays. Restore it with: $(restore_command "$_ra_prior")" >&2
            return 1
        fi
        _ra_attempt=$((_ra_attempt + 1))
        sleep 1
    done
    unset _ra_attempt
    if ! read_agent_state || [ "$AGENT_REPLICAS" != "$_ra_prior" ] || [ -n "$AGENT_PRIOR" ]; then
        echo "::error::the agent was not restored: deployment/$AGENT_DEPLOYMENT could not be set back to $_ra_prior replica(s). Restore it with: $(restore_command "$_ra_prior")" >&2
        return 1
    fi
    echo "==> agent restored: deployment/$AGENT_DEPLOYMENT is back at $_ra_prior replica(s); the record is removed"
    [ "$_ra_prior" -gt 0 ] || return 0
    if ! $KC -n "$NAMESPACE" rollout status "deployment/$AGENT_DEPLOYMENT" --timeout="${AGENT_READY_TIMEOUT}s" >/dev/null 2>&1; then
        echo "::error::deployment/$AGENT_DEPLOYMENT was set back to $_ra_prior replica(s) but did not become ready within ${AGENT_READY_TIMEOUT}s; check it with: $KC -n $NAMESPACE rollout status deployment/$AGENT_DEPLOYMENT" >&2
        return 1
    fi
    if [ -n "${IMAGE_DIGEST_AGENT:-}" ]; then
        # A failure is reported; the replica count stays restored.
        ( verify_running_images agent ) || return 1
    fi
    echo "==> agent ready: deployment/$AGENT_DEPLOYMENT rolled out at $_ra_prior replica(s)"
    unset _ra_prior
}

# Deletes this run's unfinished Job so no deletion runs once readers return (the
# module resumes from its tombstone), by a delete conditional on the uid its own
# create returned: a Job of the same name with another uid is never touched.
# Returns 1 when the delete request failed (Job present, not marked for deletion,
# or unreadable) after the Job was started: it may still delete, so the agent
# stays at 0 with its record. A never-started (suspended) Job cannot delete, so a
# failed delete of it warns and the restore goes on. An accepted delete restores
# the agent; when the Job's pod cannot be confirmed
# gone it warns first.
stop_own_job() {
    job_state generations
    if [ "$JS_STATE" != unreadable ] && [ "$JS_UID" != "$OWN_JOB_UID" ]; then
        return 0 # this run's Job is gone
    fi
    [ "$JS_STATE" != finished ] || return 0
    echo "==> job/generations has not finished; deleting it before the agent comes back (a rerun of the same command resumes the disposal)" >&2
    if delete_job_by_uid "$OWN_JOB_UID"; then
        $KC -n "$NAMESPACE" wait --for=delete job/generations --timeout=300s --request-timeout=30s >/dev/null 2>&1 || true
    else
        # A refused request, or this run's Job already gone: the Job's own
        # state tells (gone, replaced by another uid, or marked for deletion).
        if ! read_job generations || { [ "$JR_UID" = "$OWN_JOB_UID" ] && [ -z "$JR_DELETING" ]; }; then
            if [ "$OWN_JOB_STARTED" = false ]; then
                # Created suspended and never started: it cannot delete, so
                # the restore goes on; the next run refuses until it is gone.
                echo "::warning::this run's job/generations was created suspended and never started; the request to delete it failed. It cannot run, but the next run refuses while it exists: delete it with: $KC -n $NAMESPACE delete job generations" >&2
                return 0
            fi
            echo "::error::job/generations could not be deleted (the delete request failed), so it may still delete: this run does not restore the agent (it last left deployment/$AGENT_DEPLOYMENT held at 0 with its recorded count). Delete the Job with: $KC -n $NAMESPACE delete job generations; once it has ended, rerun this command, which finishes the disposal and restores the agent" >&2
            return 1
        fi
        [ "$JR_UID" = "$OWN_JOB_UID" ] || return 0 # this run's Job is gone
    fi
    _so_pods=$($KC -n "$NAMESPACE" get pods -l job-name=generations -o name --request-timeout=30s 2>/dev/null) ||
        _so_pods=unreadable
    if [ -n "$_so_pods" ]; then
        echo "::warning::could not confirm that the disposal Job's pod has stopped; the agent is restored anyway (it is the proven reader-aware image, which refuses a retiring build). Delete the Job with: $KC -n $NAMESPACE delete job generations, then rerun this command to finish the disposal" >&2
    fi
    unset _so_pods
}

dispose_finish() {
    _df_rc=$1
    [ "$DISPOSE_FINISHED" = false ] || return 0
    DISPOSE_FINISHED=true
    # The restore runs to its end: neither a second Ctrl-C nor a closed terminal
    # or pipe cuts it short (every cluster call in it is bounded).
    trap '' INT TERM HUP PIPE
    set +e
    if [ -n "$WATCH_PID" ]; then
        # Recorded first: a watcher still taking over its handlers drops the TERM.
        command : 2>/dev/null > "$OSJ_STOP_RECORD" || true
        reap_owned_child "$WATCH_PID"
        rm -f "$OSJ_STOP_RECORD" 2>/dev/null || true
        WATCH_PID=""
    fi
    if [ "$START_UNKNOWN" = true ]; then
        # The start patch was sent and not confirmed: the Job may run. Nothing
        # is deleted and the agent is not restored.
        echo "::error::the patch that starts job/generations (spec.suspend false, conditional on this run's uid) was refused or could not be confirmed, so a job/generations may be running: nothing was deleted and this run does not restore the agent (it last left deployment/$AGENT_DEPLOYMENT held at 0 with its recorded count). Check the Job with: $KC -n $NAMESPACE get job generations -o jsonpath='{.metadata.uid} {.spec.suspend}'; once it has ended, or after deleting it while it is still suspended ($KC -n $NAMESPACE delete job generations), rerun this command, which restores the agent" >&2
        exit 1
    fi
    if [ -n "$OWN_JOB_UID" ]; then
        stop_own_job || exit 1
    fi
    # Any other job/generations (an earlier or a concurrent run's, or one
    # whose creation this run could not confirm) that has not finished may
    # still delete: the agent stays held.
    job_state generations
    if [ -z "$OWN_JOB_UID" ] || [ "$JS_UID" != "$OWN_JOB_UID" ]; then
        case "$JS_STATE" in
            finished) ;;
            unfinished)
                echo "::error::a job/generations that this run did not create (or could not confirm as its own) has not finished: the agent stays as it is while that Job may still delete (a recorded replica count stays on deployment/$AGENT_DEPLOYMENT). Wait for it to end, then rerun this command, which restores the agent" >&2
                exit 1 ;;
            *)
                echo "::error::cannot read job/generations, so the agent is left as it is. When no disposal Job is running, rerun this command: it restores an agent held at 0 by an interrupted disposal ($PRIOR_KEY on deployment/$AGENT_DEPLOYMENT)" >&2
                exit 1 ;;
        esac
    fi
    restore_agent || _df_rc=1
    exit "$_df_rc"
}

if [ "$DISPOSE_EXECUTE" = true ] && [ "${AIRGAP_DRYRUN:-0}" != "1" ]; then
    trap 'dispose_finish $?' 0
    trap 'exit 130' INT
    trap 'exit 143' TERM
    trap 'exit 129' HUP
    # A vanished stdout reader raises SIGPIPE on the next message: take the restore
    # path. Handled, not ignored, so the children keep the default disposition.
    trap 'exit 141' PIPE
fi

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
refuse_nfs_storage
check_gateway_ca
if [ "$DISPOSE_EXECUTE" = true ]; then
    # The reader-aware proof needs the agent's signed digest from this release's
    # packed MANIFEST; without it nothing is proven and the run refuses.
    if [ "${AIRGAP_DRYRUN:-0}" != "1" ] && ! image_identity_enforced; then
        die "dispose --execute needs this release's packed MANIFEST (dist/MANIFEST.txt) to prove the deployed agent refuses a retiring build; nothing changed"
    fi
    verify_registry_images ingest agent
else
    verify_registry_images ingest
fi
# The listing judges peer completeness exactly as the publication gate does.
validate_collection_policy required
mkdir -p dist

# Renders the generations Job from "$@" (the module's arguments).
render_generations_job() {
    echo "==> Helm: generations Job ($GEN_COMMAND)"
    _gen_count=$#
    for _arg in "$@"; do
        set -- "$@" --generations-arg "$_arg"
    done
    shift "$_gen_count"
    unset _arg _gen_count
    OPENWEBUI_ENABLED=false SPLUNK_GATEWAY_ENABLED=false GITLAB_GATEWAY_ENABLED=false ZOS_READ_ENABLED=false \
        TOOL_RESEARCH_ENABLED=false TOOL_RESEARCH_TOOLS= \
        map_app_values --out dist/mainframe-rag-generations-values.yaml "$@"
    helm template mainframe-rag charts/mainframe-rag -f dist/mainframe-rag-generations-values.yaml \
        --namespace "$NAMESPACE" --show-only templates/ingest-job.yaml > dist/generations-rendered.yaml
    fail_on_placeholders dist/generations-rendered.yaml generations
    grep -Eq '^  name: generations$' dist/generations-rendered.yaml || die "the render is not the generations Job"
    check_ingest_qdrant_key dist/generations-rendered.yaml generations
}

if [ "$DISPOSE_EXECUTE" = true ] && [ "${AIRGAP_DRYRUN:-0}" != "1" ]; then
    # Preflight render: the final one, after the reader stop, differs only
    # in --readers-stopped. A render problem refuses here, before any outage.
    render_generations_job "$@" --readers-stopped 2000-01-01T00:00:00Z
elif [ "$DISPOSE_EXECUTE" = true ]; then
    render_generations_job "$@" --readers-stopped "$(date -u +%Y-%m-%dT%H:%M:%SZ)"
else
    render_generations_job "$@"
fi
require_gateway_secret_keys embed-api-key context-llm-api-key
require_secret_keys "${PULL_SECRET:-}" .dockerconfigjson

# --- cluster preconditions -------------------------------------------------
# The scheduled site evaluation is a reader the agent stop does not see: its
# CronJob can start a pod at any time, a Job that has not finished can still
# start one, and a pod that has not ended (phase other than Succeeded or
# Failed) may be reading. Unreadable refuses too.
refuse_while_site_eval() {
    _se_unreadable="cannot read the scheduled site evaluation (cronjob/$SITE_EVAL_APP and the Jobs and pods labelled app=$SITE_EVAL_APP) in namespace $NAMESPACE, so a reader the agent stop does not reach cannot be ruled out; nothing deleted"
    _se_cronjob=$($KC -n "$NAMESPACE" get cronjob "$SITE_EVAL_APP" --ignore-not-found --request-timeout=30s -o name 2>/dev/null) ||
        die "$_se_unreadable"
    _se_jobs=$($KC -n "$NAMESPACE" get jobs -l "app=$SITE_EVAL_APP" --request-timeout=30s \
        -o jsonpath='{range .items[*]}{.metadata.name}{"|"}{range .status.conditions[*]}{.type}{"="}{.status}{","}{end}{"\n"}{end}' 2>/dev/null) ||
        die "$_se_unreadable"
    _se_pods=$($KC -n "$NAMESPACE" get pods -l "app=$SITE_EVAL_APP" --request-timeout=30s \
        -o jsonpath='{range .items[*]}{.status.phase}{"\n"}{end}' 2>/dev/null) ||
        die "$_se_unreadable"
    if [ -n "$_se_cronjob" ] ||
        printf '%s\n' "$_se_jobs" | grep -v -e '^$' -e 'Complete=True' -e 'Failed=True' | grep -q . ||
        printf '%s\n' "$_se_pods" | grep -v -e '^$' -e '^Succeeded$' -e '^Failed$' | grep -q .; then
        die "the scheduled site evaluation is on or still running in namespace $NAMESPACE (cronjob/$SITE_EVAL_APP exists, or a Job or pod labelled app=$SITE_EVAL_APP has not ended): its pod reads the corpus and the agent stop does not reach it. Deploy with SITE_EVAL_ENABLED unset or false, wait until $KC -n $NAMESPACE get cronjobs,jobs,pods -l app=$SITE_EVAL_APP shows nothing running, then rerun; nothing deleted"
    fi
    unset _se_unreadable _se_cronjob _se_jobs _se_pods
}

# Leaves JS_UID set to the Job judged (empty when there is none).
job_unfinished() {
    job_state "$1"
    case "$JS_STATE" in
        finished) return 1 ;;
        unfinished) return 0 ;;
        *) die "cannot read job/$1 in namespace $NAMESPACE; refusing" ;;
    esac
}

if [ "${AIRGAP_DRYRUN:-0}" = "1" ]; then
    echo "[dryrun] refuse while job/ingest or job/generations is unfinished; require pvc/ingest-work"
    if [ "$DISPOSE_EXECUTE" = true ]; then
        echo "[dryrun] refuse while cronjob/$SITE_EVAL_APP exists or a Job or pod labelled app=$SITE_EVAL_APP has not ended (here and again at the held-at-0 recheck)"
        echo "[dryrun] refuse unless deployment/$AGENT_DEPLOYMENT's agent container is this release's verified agent image (repository@digest read back from the registry) and every running replica runs it"
        echo "[dryrun] record the replica count on deployment/$AGENT_DEPLOYMENT ($PRIOR_KEY, $IMAGE_KEY) and scale it to 0 in one patch; wait up to ${AGENT_STOP_TIMEOUT}s until no $AGENT_SELECTOR pod is left"
        echo "[dryrun] render again with --readers-stopped <UTC time at which no agent pod was left>"
    fi
    echo "[dryrun] remove a finished earlier job/generations by a delete conditional on the uid judged finished ($KC delete --raw $(job_api_path generations) with DeleteOptions preconditions.uid, foreground), then wait up to 300s until it is gone"
    if [ "$DISPOSE_EXECUTE" = true ]; then
        echo "[dryrun] $KC create -f dist/generations-suspended.yaml -o jsonpath={.metadata.uid} (the Job with spec.suspend true; create-only: refused while any job/generations exists)"
        echo "[dryrun] read deployment/$AGENT_DEPLOYMENT again: when it is no longer held at 0 on the proven image with no agent pod, delete this run's Job (by its uid; it never started) and refuse"
        echo "[dryrun] $KC -n $NAMESPACE patch job generations --type=merge -p '{\"metadata\":{\"uid\":\"<this run's uid>\"},\"spec\":{\"suspend\":false}}' (starts the Job; refused for any other uid)"
    else
        echo "[dryrun] $KC create -f dist/generations-rendered.yaml -o jsonpath={.metadata.uid} (create-only: refused while any job/generations exists)"
    fi
    echo "[dryrun] $KC -n $NAMESPACE wait --for=condition=complete job/generations --timeout=${GENERATIONS_TIMEOUT}s"
    if [ "$DISPOSE_EXECUTE" = true ]; then
        echo "[dryrun] always afterwards: delete this run's job/generations (by its uid) if unfinished; while any other job/generations is unfinished the agent stays held; else put the recorded replica count back and remove the record in one patch conditional on the version read (at most $AGENT_PATCH_ATTEMPTS attempts), wait for the rollout"
    fi
    echo "[dryrun] rendered manifest kept at dist/generations-rendered.yaml"
    exit 0
fi
_work=$($KC -n "$NAMESPACE" get pvc ingest-work --ignore-not-found -o name) || die "cannot check the ingest-work PVC"
[ -n "$_work" ] || die "the ingest-work PVC does not exist in namespace $NAMESPACE: no ingest has run here, so there is no inventory, sidecar or publish lock to use (this launcher never creates it)"
unset _work
if job_unfinished ingest; then
    die "job/ingest exists in namespace $NAMESPACE and has not finished (or its pod is still running or terminating); run generations after the ingest ends"
fi
if job_unfinished generations; then
    case "$JR_CONDITIONS" in
        *Suspended=True*)
            die "an earlier job/generations in namespace $NAMESPACE is suspended: a disposal run created it and stopped before starting it, so it never ran. Delete it with: $KC -n $NAMESPACE delete job generations, then rerun" ;;
    esac
    die "an earlier job/generations in namespace $NAMESPACE has not finished; wait for it or reconcile it explicitly"
fi
_earlier_job=$JS_UID
[ "$DISPOSE_EXECUTE" = false ] || refuse_while_site_eval

if [ "$GEN_COMMAND" = dispose ] && [ "$DISPOSE_EXECUTE" = false ] && read_agent_state && [ -n "$AGENT_PRIOR" ] &&
    [ "$AGENT_REPLICAS" = 0 ]; then
    echo "::warning::deployment/$AGENT_DEPLOYMENT is held at 0 by an interrupted data disposal (recorded count $AGENT_PRIOR); rerun the disposal with --execute to finish it and restore the agent" >&2
fi

# Replace a finished earlier Job before any reader stop, so only the agent-pod
# wait, the render and the held-at-0 recheck sit between the stop and the create.
# The delete is conditional on the uid the check above judged finished: a Job
# another run created since keeps running and this run refuses.
if [ -n "$_earlier_job" ]; then
    if delete_job_by_uid "$_earlier_job"; then
        $KC -n "$NAMESPACE" wait --for=delete job/generations --timeout=300s --request-timeout=30s >/dev/null 2>&1 || true
    fi
    job_state generations
    if [ -n "$JS_UID" ] && [ "$JS_UID" != "$_earlier_job" ]; then
        die "another job/generations was created in namespace $NAMESPACE after the check (another run of this command?); it was not deleted and nothing changed. Wait for it to end, then rerun"
    fi
    [ "$JS_STATE" = finished ] && [ -z "$JS_UID" ] ||
        die "could not remove the earlier job/generations; delete it with: $KC -n $NAMESPACE delete job generations"
fi
unset _earlier_job

if [ "$DISPOSE_EXECUTE" = true ]; then
    _expected_agent=$(image_role_ref agent)
    _expected_agent="${_expected_agent%:*}@$IMAGE_DIGEST_AGENT"
    # The proof, the record and the stop are decided on one read and written
    # by a patch conditional on that read's version. A refused patch (a write
    # since, a status write included) reads and proves again.
    _attempt=1
    while :; do
        # --- the deployed agent must be this release's reader-aware agent -----
        _read=0
        read_agent_state || _read=$?
        [ "$_read" -ne 2 ] || die "deployment/$AGENT_DEPLOYMENT does not exist in namespace $NAMESPACE: there is no agent to prove; deploy the agent, then run the disposal with the launcher of the release it runs; nothing changed"
        [ "$_read" -eq 0 ] || die "cannot read deployment/$AGENT_DEPLOYMENT in namespace $NAMESPACE; nothing changed"
        unset _read
        [ "$AGENT_PAUSED" != true ] || die "deployment/$AGENT_DEPLOYMENT is paused; resume or finish its rollout first; nothing changed"
        [ "$AGENT_IMAGE" = "$_expected_agent" ] ||
            die "deployment/$AGENT_DEPLOYMENT runs ${AGENT_IMAGE:-no agent container}, not this release's agent $_expected_agent: the launcher must come from the release the agent runs (that release proves its agent refuses a build being retired); run the disposal with the launcher of the deployed release once its rollout is complete; nothing changed"
        if [ "$AGENT_REPLICAS" -gt 0 ]; then
            # Every current replica runs the verified digest (rollout complete).
            verify_running_images agent
        fi
        if [ -n "$AGENT_PRIOR" ] && [ "$AGENT_REPLICAS" != 0 ]; then
            echo "==> agent: the disposal record ($PRIOR_KEY=$AGENT_PRIOR) on deployment/$AGENT_DEPLOYMENT is stale (it runs $AGENT_REPLICAS replica(s)); recording the live count instead"
            AGENT_PRIOR=""
        fi
        if [ -n "$AGENT_PRIOR" ]; then
            replicas_ok "$AGENT_PRIOR" ||
                die "the $PRIOR_KEY record on deployment/$AGENT_DEPLOYMENT is not a replica count; check it and remove or fix it; nothing changed"
            _prior=$AGENT_PRIOR
            _kept=true
            echo "==> agent: an earlier disposal run recorded $_prior replica(s) on deployment/$AGENT_DEPLOYMENT; keeping that record"
        else
            _kept=false
            replicas_ok "$AGENT_REPLICAS" || die "deployment/$AGENT_DEPLOYMENT has an unusable replica count; nothing changed"
            _prior=$AGENT_REPLICAS
        fi
        # Record and stop in one patch, conditional on the version just read.
        if $KC -n "$NAMESPACE" patch deployment "$AGENT_DEPLOYMENT" --type=merge --request-timeout=30s -p \
            "{\"metadata\":{\"resourceVersion\":\"$AGENT_RV\",\"annotations\":{\"$PRIOR_KEY\":\"$_prior\",\"$IMAGE_KEY\":\"$_expected_agent\"}},\"spec\":{\"replicas\":0}}" >/dev/null 2>&1; then
            break
        fi
        [ "$_attempt" -lt "$AGENT_PATCH_ATTEMPTS" ] ||
            die "could not record the replica count and scale deployment/$AGENT_DEPLOYMENT to 0 (the patch was refused, or the Deployment changed before each of $AGENT_PATCH_ATTEMPTS attempts); rerun"
        _attempt=$((_attempt + 1))
        sleep 1
    done
    unset _attempt
    read_agent_state && [ "$AGENT_REPLICAS" = 0 ] && [ "$AGENT_PRIOR" = "$_prior" ] &&
        [ "$AGENT_RECORDED_IMAGE" = "$_expected_agent" ] ||
        die "deployment/$AGENT_DEPLOYMENT does not read back at 0 replicas with the record; rerun"
    if [ "$_kept" = true ]; then
        echo "==> agent: deployment/$AGENT_DEPLOYMENT is held at 0 with that record ($_prior replica(s) to restore)"
    else
        echo "==> agent: recorded $_prior replica(s) on deployment/$AGENT_DEPLOYMENT and scaled it to 0"
    fi
    _pods=$(agent_pods) || die "cannot list the agent pods"
    if [ -n "$_pods" ]; then
        $KC -n "$NAMESPACE" wait --for=delete pod -l "$AGENT_SELECTOR" --timeout="${AGENT_STOP_TIMEOUT}s" >/dev/null 2>&1 || true
        _pods=$(agent_pods) || die "cannot list the agent pods"
    fi
    [ -z "$_pods" ] || die "agent pods are still present ${AGENT_STOP_TIMEOUT}s after the scale to 0; nothing deleted"
    READERS_STOPPED=$(date -u +%Y-%m-%dT%H:%M:%SZ)
    echo "==> readers stopped: no $AGENT_SELECTOR pod is left at $READERS_STOPPED"
    unset _pods
    render_generations_job "$@" --readers-stopped "$READERS_STOPPED"
    # Nothing may have brought the agent back since the stop (a deploy, a
    # controller, a template edit): the Job runs only while it is still held
    # at 0 on the proven image.
    read_agent_state && [ "$AGENT_REPLICAS" = 0 ] && [ "$AGENT_PRIOR" = "$_prior" ] &&
        [ "$AGENT_RECORDED_IMAGE" = "$_expected_agent" ] && [ "$AGENT_IMAGE" = "$_expected_agent" ] ||
        die "deployment/$AGENT_DEPLOYMENT is no longer held at 0 on the proven image (something scaled or changed it); nothing deleted"
    _pods=$(agent_pods) || die "cannot list the agent pods"
    [ -z "$_pods" ] || die "an agent pod appeared after the stop; nothing deleted"
    refuse_while_site_eval
fi
# Create-only: refused while any job/generations exists (another run's
# included), so a run never adopts, replaces or later deletes a Job it did
# not create. The uid comes from the create call's own output.
_create_refused="could not create job/generations: a job/generations exists in namespace $NAMESPACE (another run of this command?), or the request was refused; nothing was deleted"
if [ "$DISPOSE_EXECUTE" = false ]; then
    _uid=$($KC create -f dist/generations-rendered.yaml -o 'jsonpath={.metadata.uid}' 2>/dev/null) || die "$_create_refused"
    watch_one_shot_job generations "$GENERATIONS_TIMEOUT" "sh scripts/airgap/generations.sh" collect "$_uid"
    exit 0
fi
# The Job is created suspended: it cannot start a pod until this run's
# final held-at-0 check passed and the start patch below names its uid.
awk 'BEGIN { n = 0 } { print } $0 == "spec:" && n == 0 { print "  suspend: true"; n = 1 } END { exit n == 1 ? 0 : 1 }' \
    dist/generations-rendered.yaml > dist/generations-suspended.yaml ||
    die "the generations render has no Job spec to suspend; nothing deleted"
# The create ignores INT, HUP and TERM (a Ctrl-C or a dropped session signals
# the whole process group): the client always returns the uid of a Job it
# created, and this script's trap runs only after the uid is assigned, so the
# exit deletes that Job. --request-timeout bounds the call.
OWN_JOB_UID=$(
    trap '' INT HUP TERM
    exec $KC create -f dist/generations-suspended.yaml -o 'jsonpath={.metadata.uid}' --request-timeout=30s 2>/dev/null
) || die "$_create_refused"
job_delete_options generations "$OWN_JOB_UID" >/dev/null || {
    OWN_JOB_UID=""
    die "job/generations was created but the create returned no usable uid, so this run cannot claim it; the agent stays held while it may delete"
}
# The final check: nothing binds the create to the recheck's read, so an
# agent scaled or changed in between ends the run here, and the exit deletes
# this run's Job (by its uid), which never started.
read_agent_state && [ "$AGENT_REPLICAS" = 0 ] && [ "$AGENT_PRIOR" = "$_prior" ] &&
    [ "$AGENT_RECORDED_IMAGE" = "$_expected_agent" ] && [ "$AGENT_IMAGE" = "$_expected_agent" ] ||
    die "deployment/$AGENT_DEPLOYMENT changed after the held-at-0 recheck (something scaled or changed it); the Job this run created never started and is deleted; rerun"
_pods=$(agent_pods) || die "cannot list the agent pods; the Job this run created never started and is deleted"
[ -z "$_pods" ] || die "an agent pod appeared after the held-at-0 recheck; the Job this run created never started and is deleted; rerun"
# Start the Job: a merge patch carrying this run's uid, which the server
# refuses for a Job of the same name with any other uid. Interrupts are
# ignored while it is in flight; an outcome that is not confirmed leaves the
# Job and the hold in place (dispose_finish).
START_UNKNOWN=true
_suspend=$(
    trap '' INT HUP TERM
    exec $KC -n "$NAMESPACE" patch job generations --type=merge --request-timeout=30s \
        -p "{\"metadata\":{\"uid\":\"$OWN_JOB_UID\"},\"spec\":{\"suspend\":false}}" -o 'jsonpath={.spec.suspend}' 2>/dev/null
) && [ "$_suspend" = false ] || die "could not start job/generations"
OWN_JOB_STARTED=true
START_UNKNOWN=false
unset _prior _kept _expected_agent _pods _create_refused _suspend
# The watcher sets its own traps and exits on a failure or a stop, so it
# runs in a child: this script's exit trap (the restore) stays in force.
# Until the watcher's pid is stored the traps only note a stop: dispose_finish would
# otherwise find WATCH_PID empty and neither stop nor wait for the watcher.
_stopped=""
trap '_stopped=130' INT
trap '_stopped=143' TERM
trap '_stopped=129' HUP
( watch_one_shot_job generations "$GENERATIONS_TIMEOUT" "sh scripts/airgap/generations.sh" collect "$OWN_JOB_UID" ) &
WATCH_PID=$!
trap 'exit 130' INT
trap 'exit 143' TERM
trap 'exit 129' HUP
[ -z "$_stopped" ] || exit "$_stopped"
_watch_rc=0
wait "$WATCH_PID" || _watch_rc=$?
WATCH_PID=""
exit "$_watch_rc"
