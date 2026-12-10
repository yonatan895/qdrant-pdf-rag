# Shared watcher for one-shot Jobs launched from the bastion (sourced by
# ingest.sh and generations.sh; needs common.sh, KC and NAMESPACE).
#
# watch_one_shot_job JOB TIMEOUT TASK MODE [UID]: waits for job/JOB, with quota fail-fast and
#   bounded removal of a refused Job. MODE follow streams pod logs (ingest); collect prints
#   the log once. Both end on the Job's Failed condition (retries spent or deadline
#   passed), not at TIMEOUT. UID is the Job the caller
#   created (from its create call); without it the uid is read by name. Returns 0 on
#   completion, exits non-zero otherwise. Cleanup never touches the cluster Job, except a
#   refused one, and that only by a delete conditional on its uid.
#
# Stops are recorded before they are signalled (one_shot_stop_requested below). Known
# limit: a TERM sent to the whole process group reaches an observer's own just-started
# client at the same moment as the observer; that client can drop it before any record
# exists, and the observer's stop of it can be dropped too, so the launcher then waits
# for that client to end by itself.

# The API path of job/$1 in NAMESPACE, for a delete with DeleteOptions.
job_api_path() {
    echo "/apis/batch/v1/namespaces/$NAMESPACE/jobs/$1"
}

# job_delete_options JOB UID: writes the DeleteOptions for a delete of job/JOB that the
# server refuses (Conflict) unless the Job of that name has uid UID, with foreground
# propagation (its pods go first), and prints the file's path. 1 for a uid that is not
# a Kubernetes uid. A delete by name alone could remove another run's Job of that name.
job_delete_options() {
    case "$2" in
        ""|*[!0123456789abcdef-]*) return 1 ;;
    esac
    printf '{"kind":"DeleteOptions","apiVersion":"v1","propagationPolicy":"Foreground","preconditions":{"uid":"%s"}}\n' \
        "$2" > "dist/$1-delete-options.json"
    echo "dist/$1-delete-options.json"
}

# Reads FailedCreate quota messages (never echoed: they carry cluster figures). Prints the
# INGEST_* keys the refused resources map to, "other" for unsized ones, nothing if none.
one_shot_quota_keys() {
    awk '
        /forbidden: failed quota: / { print "other"; next }
        /exceeded quota/ {
            line = $0
            if (!sub(/.*requested: /, "", line)) { print "other"; next }
            sub(/, used: .*/, "", line)
            n = split(line, parts, ",")
            for (i = 1; i <= n; i++) {
                res = parts[i]
                sub(/=.*/, "", res)
                gsub(/[ \t]/, "", res)
                if (res == "requests.cpu" || res == "cpu") print "INGEST_CPU_REQUEST"
                else if (res == "requests.memory" || res == "memory") print "INGEST_MEMORY_REQUEST"
                else if (res == "limits.cpu") print "INGEST_CPU_LIMIT"
                else if (res == "limits.memory") print "INGEST_MEMORY_LIMIT"
                else print "other"
            }
        }' "$1" | LC_ALL=C sort -u
}

# Fixed operator message for a quota refusal: resource names and keys only,
# never figures from the cluster.
report_one_shot_quota_refusal() {
    # $1 marker file, $2 Job name, $3 rerun task
    _keys=""
    _what=""
    for _key in INGEST_CPU_REQUEST INGEST_MEMORY_REQUEST INGEST_CPU_LIMIT INGEST_MEMORY_LIMIT; do
        grep -qx "$_key" "$1" || continue
        case "$_key" in
            INGEST_CPU_REQUEST) _label="CPU requests" ;;
            INGEST_MEMORY_REQUEST) _label="memory requests" ;;
            INGEST_CPU_LIMIT) _label="CPU limits" ;;
            INGEST_MEMORY_LIMIT) _label="memory limits" ;;
        esac
        _keys="${_keys:+$_keys, }$_key"
        _what="${_what:+$_what, }$_label"
    done
    echo "::error::the namespace ResourceQuota refused the $2 Job's pod (FailedCreate: exceeded quota); the Job never started" >&2
    if [ -n "$_keys" ]; then
        echo "::error::refused on $_what: lower $_keys in airgap.env (docs/deploy.md, site sizing keys) or free that quota in namespace $NAMESPACE, then rerun $3" >&2
    fi
    if grep -qx other "$1"; then
        echo "::error::refused on a quota resource the INGEST_* sizing keys do not set: free that quota in namespace $NAMESPACE, then rerun $3" >&2
    fi
    unset _keys _what _key _label
}

# reap_owned_child PID: end a child this shell started and return only when
# it is gone. The caller ignores TERM and INT first. One `wait` is not
# enough: under bash a stop that arrived while an earlier stop was being
# handled makes the next `wait` return at once (status above 128) with the
# child still alive, and the child would outlive the launcher.
# 127 means the shell no longer has that child; the loop then ends.
reap_owned_child() {
    kill "$1" 2>/dev/null || true
    while kill -0 "$1" 2>/dev/null; do
        _reap_rc=0
        wait "$1" 2>/dev/null || _reap_rc=$?
        [ "$_reap_rc" -ne 127 ] || break
    done
    unset _reap_rc
}

# A child of a shell that traps TERM starts with that shell's handler, and a TERM
# taken before the child has reset it is dropped (dash nearly always when the kill
# follows the fork at once; bash seldom): a stop sent by signal alone can be lost.
# So the watch records its stop (OSJ_STOP_RECORD, this launcher's own) before it
# signals anything, and each child it may stop reads the record once its own
# handlers are in place, before anything that blocks. The record is written with
# `command :` and removed with `|| true`: a dist/ that cannot be written then costs
# only this protection, never the shell (a failed redirection on the special builtin
# `:` would end it) or the exit code (a failed removal under set -e would).
# Named only by one_shot_stop_init, never taken from the environment.
OSJ_STOP_RECORD=""
one_shot_stop_requested() {
    [ -e "$OSJ_STOP_RECORD" ]
}

# one_shot_stop_init JOB: names this launcher's stop record for job/JOB and clears it.
# A launcher that runs the watch in a child calls it before the fork, so a stop it
# records while the child starts is never cleared by the child.
one_shot_stop_init() {
    OSJ_STOP_RECORD=dist/$1-stopping.$$
    rm -f "$OSJ_STOP_RECORD"
}

watch_one_shot_job() {
    _osj_job=$1
    _osj_timeout=$2
    _osj_task=$3
    _osj_mode=$4
    echo "==> Waiting for $_osj_job Job (timeout: ${_osj_timeout}s)..."
    LOGS_PID=""
    WAIT_PID=""
    QUOTA_PID=""
    FAILED_PID=""
    cancelled=0
    # Quota fail-fast: a full ResourceQuota leaves the controller retrying FailedCreate until
    # the timeout. Scoped to the new Job's UID (the name is reused and old events outlive
    # their Job); off when the UID or events cannot be read (the wait alone decides).
    QUOTA_MARKER=dist/$_osj_job-quota-refused
    FAILED_MARKER=dist/$_osj_job-failed
    rm -f "$QUOTA_MARKER" "$FAILED_MARKER"
    [ -n "$OSJ_STOP_RECORD" ] || one_shot_stop_init "$_osj_job"
    OSJ_JOB_UID=${5:-}
    if [ -z "$OSJ_JOB_UID" ]; then
        OSJ_JOB_UID=$($KC -n "$NAMESPACE" get job "$_osj_job" -o jsonpath='{.metadata.uid}' 2>/dev/null) || OSJ_JOB_UID=""
    fi
    stop_job_observers() {
        trap '' TERM INT
        if [ -n "$WAIT_PID$LOGS_PID$QUOTA_PID$FAILED_PID" ]; then
            command : 2>/dev/null > "$OSJ_STOP_RECORD" || true
        fi
        for observer_pid in "$WAIT_PID" "$LOGS_PID" "$QUOTA_PID" "$FAILED_PID"; do
            [ -n "$observer_pid" ] || continue
            kill "$observer_pid" 2>/dev/null || true
        done
        for observer_pid in "$WAIT_PID" "$LOGS_PID" "$QUOTA_PID" "$FAILED_PID"; do
            [ -n "$observer_pid" ] || continue
            reap_owned_child "$observer_pid"
        done
        WAIT_PID=""
        LOGS_PID=""
        QUOTA_PID=""
        FAILED_PID=""
        rm -f "$OSJ_STOP_RECORD" 2>/dev/null || true
    }
    exit_if_cancelled() {
        # A stop recorded by the launcher that runs this watch in a child is its TERM.
        if [ "$cancelled" -eq 0 ] && one_shot_stop_requested; then
            cancelled=143
        fi
        [ "$cancelled" -ne 0 ] || return 0
        echo "::warning::observer cancelled; job/$_osj_job in namespace $NAMESPACE may still be running. Reconcile it explicitly before replacing the writer." >&2
        exit "$cancelled"
    }
    # Flag first, then check after assigning each $!: cancellation during
    # child setup must not lose ownership of a just-created process.
    # The handler also stops the observers: a trap between the last check and `wait`
    # would otherwise block until the Job wait ends, losing the operator's Ctrl-C.
    interrupt_job_observers() {
        command : 2>/dev/null > "$OSJ_STOP_RECORD" || true
        for observer_pid in "$WAIT_PID" "$LOGS_PID" "$QUOTA_PID" "$FAILED_PID"; do
            [ -n "$observer_pid" ] || continue
            kill "$observer_pid" 2>/dev/null || true
        done
    }
    trap 'cancelled=143; interrupt_job_observers' TERM
    trap 'cancelled=130; interrupt_job_observers' INT
    trap stop_job_observers 0
    exit_if_cancelled
    # Follow each pod once, including a replacement after a Job retry. The
    # Job wait remains authoritative; this is only a log overlay. A short
    # Job (mode collect) is not followed: its log is printed once at the end.
    if [ "$_osj_mode" = follow ]; then
    (
        # A signal sets a flag rather than exiting between fork and assigning
        # $!: the exit handler can then always reap the owned stream.
        stopping=false
        stream_pid=""
        pod_rows_file=""
        # Same lost-wakeup guard as the parent: a stop that lands between a
        # check and `wait` also ends the blocking stream.
        trap 'stopping=true; if [ -n "$stream_pid" ]; then kill "$stream_pid" 2>/dev/null || true; fi' TERM INT
        trap 'trap "" TERM INT; if [ -n "$stream_pid" ]; then reap_owned_child "$stream_pid"; fi; if [ -n "$pod_rows_file" ]; then rm -f "$pod_rows_file"; fi' 0
        ! one_shot_stop_requested || exit 0
        pod_rows_file=$(mktemp)
        followed_pods=" "
        while [ "$stopping" = false ] && ! one_shot_stop_requested; do
            ( ! one_shot_stop_requested || exit 1
              exec $KC -n "$NAMESPACE" get pods -l "job-name=$_osj_job" \
                --sort-by=.metadata.creationTimestamp \
                -o jsonpath='{range .items[*]}{.metadata.name}{" "}{.status.phase}{"\n"}{end}' ) > "$pod_rows_file" 2>/dev/null &
            stream_pid=$!
            [ "$stopping" = false ] || break
            wait "$stream_pid" || true
            [ "$stopping" = false ] || break
            stream_pid=""
            while read -r pod_name pod_phase; do
                [ "$stopping" = false ] || break
                [ -n "$pod_name" ] || continue
                case "$followed_pods" in *" $pod_name "*) continue ;; esac
                case "$pod_phase" in Running|Succeeded|Failed) ;; *) continue ;; esac
                ( ! one_shot_stop_requested || exit 1; exec $KC -n "$NAMESPACE" logs -f "$pod_name" ) 2>/dev/null &
                stream_pid=$!
                [ "$stopping" = false ] || break
                wait "$stream_pid" || true
                [ "$stopping" = false ] || break
                stream_pid=""
                followed_pods="$followed_pods$pod_name "
            done < "$pod_rows_file"
            [ "$stopping" = false ] || break
            ( ! one_shot_stop_requested || exit 1; exec sleep 2 ) &
            stream_pid=$!
            [ "$stopping" = false ] || break
            wait "$stream_pid" || true
            [ "$stopping" = false ] || break
            stream_pid=""
        done
    ) &
    LOGS_PID=$!
    exit_if_cancelled
    fi
    ( ! one_shot_stop_requested || exit 1
      exec $KC -n "$NAMESPACE" wait --for=condition=complete "job/$_osj_job" --timeout="${_osj_timeout}s" ) &
    WAIT_PID=$!
    exit_if_cancelled
    # A failed Job never becomes complete, so the wait above would run to the
    # timeout: the Failed condition (set only once the Job's retries are spent or
    # its deadline passed) ends it here, in both modes. A chained deploy
    # (ingest && deploy) is then skipped at once, not after INGEST_TIMEOUT.
    (
        stopping=false
        probe_pid=""
        trap 'stopping=true; if [ -n "$probe_pid" ]; then kill "$probe_pid" 2>/dev/null || true; fi' TERM INT
        trap 'trap "" TERM INT; if [ -n "$probe_pid" ]; then reap_owned_child "$probe_pid"; fi' 0
        ! one_shot_stop_requested || exit 0
        # A stopped probe exits 1: only the client's 0 means the Job failed.
        ( ! one_shot_stop_requested || exit 1
          exec $KC -n "$NAMESPACE" wait --for=condition=failed "job/$_osj_job" --timeout="${_osj_timeout}s" ) >/dev/null 2>&1 &
        probe_pid=$!
        [ "$stopping" = false ] || exit 0
        probe_result=0
        wait "$probe_pid" || probe_result=$?
        # A stop leaves probe_pid set and exits: the exit handler ignores
        # TERM and INT before it kills and reaps the probe. The parent
        # stops its observers twice (signal handler, then exit handler);
        # a reap here could be interrupted by the second stop and the
        # probe would outlive the launcher.
        [ "$stopping" = false ] || exit 0
        probe_pid=""
        if [ "$probe_result" -eq 0 ]; then
            : > "$FAILED_MARKER"
            kill "$WAIT_PID" 2>/dev/null || true
        fi
    ) &
    FAILED_PID=$!
    exit_if_cancelled
    if [ -n "$OSJ_JOB_UID" ]; then
        # Started after WAIT_PID so it can end the wait. It acts only while
        # the Job has never had a pod: a refusal that a later pod overtook
        # must not stop a running ingest. Marker first, then the kill, so the
        # parent can tell this stop from a genuine wait failure.
        (
            stopping=false
            probe_pid=""
            probe_file=""
            trap 'stopping=true; if [ -n "$probe_pid" ]; then kill "$probe_pid" 2>/dev/null || true; fi' TERM INT
            trap 'trap "" TERM INT; if [ -n "$probe_pid" ]; then reap_owned_child "$probe_pid"; fi; if [ -n "$probe_file" ]; then rm -f "$probe_file"; fi' 0
            ! one_shot_stop_requested || exit 0
            probe_file=$(mktemp)
            while [ "$stopping" = false ] && ! one_shot_stop_requested; do
                ( ! one_shot_stop_requested || exit 1
                  exec $KC -n "$NAMESPACE" get events \
                    --field-selector "involvedObject.uid=$OSJ_JOB_UID,reason=FailedCreate" \
                    -o jsonpath='{range .items[*]}{.message}{"\n"}{end}' ) > "$probe_file" 2>/dev/null &
                probe_pid=$!
                [ "$stopping" = false ] || break
                wait "$probe_pid" || : > "$probe_file"
                [ "$stopping" = false ] || break
                probe_pid=""
                refused=$(one_shot_quota_keys "$probe_file")
                if [ -n "$refused" ]; then
                    # "Never had a pod" needs both views: the Job's counters
                    # lag pod creation and finished pods, and a
                    # pod list misses pods already removed. Any read failure
                    # counts as "a pod may exist".
                    pods_seen=""
                    ( ! one_shot_stop_requested || exit 1
                      exec $KC -n "$NAMESPACE" get job "$_osj_job" \
                        -o jsonpath='{.status.active}{" "}{.status.succeeded}{" "}{.status.failed}{" "}{.status.uncountedTerminatedPods}' ) > "$probe_file" 2>/dev/null &
                    probe_pid=$!
                    [ "$stopping" = false ] || break
                    if wait "$probe_pid"; then
                        pods_seen=$(tr -d ' 0{}\n' < "$probe_file")
                    else
                        pods_seen=unknown
                    fi
                    [ "$stopping" = false ] || break
                    probe_pid=""
                    # The pod list is read last: it is the freshest view, so
                    # only a pod created between it and the kill can be missed.
                    if [ -z "$pods_seen" ]; then
                        ( ! one_shot_stop_requested || exit 1
                          exec $KC -n "$NAMESPACE" get pods -l "batch.kubernetes.io/controller-uid=$OSJ_JOB_UID" \
                            -o name ) > "$probe_file" 2>/dev/null &
                        probe_pid=$!
                        [ "$stopping" = false ] || break
                        if wait "$probe_pid"; then
                            pods_seen=$(tr -d ' \n' < "$probe_file")
                        else
                            pods_seen=unknown
                        fi
                        [ "$stopping" = false ] || break
                        probe_pid=""
                    fi
                    if [ -z "$pods_seen" ]; then
                        printf '%s\n' "$refused" > "$QUOTA_MARKER"
                        kill "$WAIT_PID" 2>/dev/null || true
                        break
                    fi
                fi
                ( ! one_shot_stop_requested || exit 1; exec sleep 5 ) &
                probe_pid=$!
                [ "$stopping" = false ] || break
                wait "$probe_pid" || true
                [ "$stopping" = false ] || break
                probe_pid=""
            done
        ) &
        QUOTA_PID=$!
        exit_if_cancelled
    fi
    wait_result=0
    wait "$WAIT_PID" || wait_result=$?
    exit_if_cancelled
    WAIT_PID=""
    stop_job_observers
    if [ "$wait_result" -ne 0 ] && [ -s "$QUOTA_MARKER" ]; then
        report_one_shot_quota_refusal "$QUOTA_MARKER" "$_osj_job" "$_osj_task"
        rm -f "$QUOTA_MARKER"
        # A refused Job left behind could start when quota frees and publish unwatched, so
        # it is removed (a pod created since goes with it; the run still fails), by a delete
        # conditional on the uid whose events showed the refusal: another Job of the same
        # name is never removed. The delete and the wait for it run in the background so a
        # trap can end them (stop_job_observers left TERM/INT ignored, so they are re-armed
        # here); --request-timeout and --timeout bound them.
        DELETE_PID=""
        interrupt_refused_job_delete() {
            trap '' TERM INT
            if [ -n "$DELETE_PID" ]; then
                reap_owned_child "$DELETE_PID"
            fi
            echo "::error::interrupted while removing the refused $_osj_job Job; delete it with: $KC -n $NAMESPACE delete job $_osj_job" >&2
            exit "$1"
        }
        trap 'interrupt_refused_job_delete 143' TERM
        trap 'interrupt_refused_job_delete 130' INT
        delete_result=1
        if _osj_opts=$(job_delete_options "$_osj_job" "$OSJ_JOB_UID"); then
            # A stop this client drops is bounded by its timeouts (up to 30 s).
            $KC delete --raw "$(job_api_path "$_osj_job")" -f "$_osj_opts" --request-timeout=30s >/dev/null 2>&1 &
            DELETE_PID=$!
            delete_result=0
            wait "$DELETE_PID" || delete_result=$?
            DELETE_PID=""
        fi
        if [ "$delete_result" -eq 0 ]; then
            # A stop this client drops is bounded by its timeouts (up to 300 s).
            $KC -n "$NAMESPACE" wait --for=delete "job/$_osj_job" --timeout=300s --request-timeout=30s >/dev/null 2>&1 &
            DELETE_PID=$!
            wait "$DELETE_PID" || delete_result=$?
        fi
        trap '' TERM INT
        DELETE_PID=""
        if [ "$delete_result" -eq 0 ]; then
            echo "::error::the refused $_osj_job Job was removed; rerun $_osj_task after lowering INGEST_* or freeing quota" >&2
        else
            echo "::error::could not remove the refused $_osj_job Job; delete it with: $KC -n $NAMESPACE delete job $_osj_job" >&2
        fi
        exit 1
    fi
    rm -f "$FAILED_MARKER"
    if [ "$_osj_mode" = collect ]; then
        echo "==> Output of job/$_osj_job"
        $KC -n "$NAMESPACE" logs "job/$_osj_job" 2>/dev/null ||
            echo "::warning::job/$_osj_job has no readable log (no pod ran, or it was removed)" >&2
    fi
    if [ "$wait_result" -ne 0 ]; then
        echo "::error::$_osj_job Job did not complete successfully" >&2
        if [ "$_osj_mode" = follow ]; then
            $KC -n "$NAMESPACE" logs "job/$_osj_job" --tail=200 || true
        fi
        $KC -n "$NAMESPACE" get events --sort-by=.lastTimestamp | tail -30 || true
        exit 1
    fi
    return 0
}
