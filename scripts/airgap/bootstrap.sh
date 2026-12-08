#!/bin/sh
# SNEAKERNET BOOTSTRAP: verify the unpacked bundle, extract repo.bundle, set up the
# workspace. Run from the directory the tarball was extracted to: sh bootstrap.sh
# Idempotent; no internet access.

set -eu

echo "==> 1. Verifying bundle signature, then member checksums (SHA256SUMS)"
if [ ! -f SHA256SUMS ]; then
    echo "FAIL: SHA256SUMS not found in current directory. Extract tarball first." >&2
    exit 1
fi
command -v openssl >/dev/null 2>&1 || { echo "FAIL: openssl is required to verify the bundle signature." >&2; exit 1; }
for sigfile in sneakernet-signing.pub SHA256SUMS.sig; do
    if [ ! -f "$sigfile" ]; then
        echo "FAIL: $sigfile not found in current directory. Extract tarball first." >&2
        exit 1
    fi
done
openssl dgst -sha256 -verify sneakernet-signing.pub -signature SHA256SUMS.sig SHA256SUMS >/dev/null \
    || { echo "FAIL: SHA256SUMS signature verification failed — do not trust this bundle." >&2; exit 1; }
# Enforce the new bundle's complete inventory before any member is executed.
# A valid signature on an incomplete checksum list must not authorize a tool.
# This script reads MANIFEST.txt and SHA256SUMS itself (no checkout exists yet);
# every other stage asks scripts/airgap/release_facts.py, and a differential
# test requires the same verdict here: a line ends at a newline, every
# non-blank MANIFEST line is `key: value` and holds no control character
# (bytes 00 to 1F and 7F, and the UTF-8 bytes of U+0080 to U+009F, U+2028 and
# U+2029), and a checksum line is 64 lowercase hex, two spaces and one member
# name.
LC_ALL=C awk '$0 !~ /^[ \t\r\v\f]*$/ && (!index($0, ": ") || $0 ~ /[\000-\037\177]|\302[\200-\237]|\342\200[\250\251]/) { bad=1 } END { exit bad }' MANIFEST.txt \
    || { echo "FAIL: MANIFEST must name a full commit SHA." >&2; exit 1; }
PACKED_SHA=$(sed -n 's/^sha: //p' MANIFEST.txt)
[ "${#PACKED_SHA}" -eq 40 ] || { echo "FAIL: MANIFEST must name a full commit SHA." >&2; exit 1; }
case "$PACKED_SHA" in *[!0-9a-f]*) echo "FAIL: invalid MANIFEST SHA." >&2; exit 1;; esac
MEMBERS="bootstrap.sh repo.bundle reference-docs.tar.gz task_linux_amd64.tar.gz task-pin.txt task-LICENSE qdrant-image.tar openobserve-image.tar otelcol-image.tar app-ingest-$PACKED_SHA.tar app-agent-$PACKED_SHA.tar MANIFEST.txt PACKING_RECORD.txt sbom.json THIRD-PARTY-NOTICES.txt sneakernet-signing.pub"
[ ! -f oauth-proxy-image.tar ] || MEMBERS="$MEMBERS oauth-proxy-image.tar"
[ ! -f openwebui-image.tar ] || MEMBERS="$MEMBERS openwebui-image.tar"
[ ! -f openwebui-proxy-image.tar ] || MEMBERS="$MEMBERS openwebui-proxy-image.tar"
awk -v members="$MEMBERS" '
    BEGIN { n=split(members, names, " "); for (i=1; i<=n; i++) wanted[names[i]]=1 }
    NF != 2 || $0 != $1 "  " $2 || length($1) != 64 || $1 !~ /^[0-9a-f]+$/ || !($2 in wanted) || seen[$2]++ { bad=1 }
    END { for (name in wanted) if (!seen[name]) bad=1; exit bad }
' SHA256SUMS || { echo "FAIL: SHA256SUMS must contain exactly the required bundle members, including Task." >&2; exit 1; }
# Trust anchors (optional here, strict when set): inline twin of check_trusted_pub in
# common.sh (no clone to source yet). With neither set this is TOFU: members are bound
# together but the signer is unproven (later live stages require the anchor). When set:
# plain readable files outside the bundle, distinct keys, and the bundled key equal to the
# anchor for the origin MANIFEST.txt declares (read after SHA256SUMS authenticates it).
# Messages name variables, never paths.
if [ -n "${SNEAKERNET_TRUSTED_PUB:-}${SNEAKERNET_GAP_TRUSTED_PUB:-}" ]; then
    [ "$(awk '$2 == "MANIFEST.txt" { print $1 }' SHA256SUMS)" = "$(sha256sum MANIFEST.txt | awk '{ print $1 }')" ] || {
        echo "FAIL: MANIFEST.txt does not match its signed SHA256SUMS entry — do not trust this bundle." >&2; exit 1;
    }
    BUNDLE_REAL=$(pwd -P)
    ANCHOR_IDS=""
    for ANCHOR_PAIR in upstream:SNEAKERNET_TRUSTED_PUB gap:SNEAKERNET_GAP_TRUSTED_PUB; do
        ANCHOR_VAR=${ANCHOR_PAIR#*:}
        eval "ANCHOR=\${$ANCHOR_VAR:-}"
        [ -n "$ANCHOR" ] || continue
        { [ -f "$ANCHOR" ] && [ -r "$ANCHOR" ] && [ ! -L "$ANCHOR" ]; } || {
            echo "FAIL: release trust anchor $ANCHOR_VAR is not a readable plain file (not a link) — point it at the release signing public key obtained out of band." >&2; exit 1;
        }
        case "$ANCHOR" in */*) ANCHOR_DIR=${ANCHOR%/*}; [ -n "$ANCHOR_DIR" ] || ANCHOR_DIR=/ ;; *) ANCHOR_DIR=. ;; esac
        ANCHOR_DIR=$(cd -P -- "$ANCHOR_DIR" && pwd -P)
        case "${ANCHOR_DIR%/}/${ANCHOR##*/}" in "$BUNDLE_REAL"/*)
            echo "FAIL: release trust anchor $ANCHOR_VAR lies inside the bundle it would verify — an anchor never comes from the artifact it vouches for; keep it outside (/work/anchors on the bastion)." >&2; exit 1 ;;
        esac
        if openssl pkey -pubin -in "$ANCHOR" -noout 2>/dev/null; then
            ANCHOR_ID=$(openssl pkey -pubin -in "$ANCHOR" -outform DER | sha256sum | awk '{ print $1 }')
        else
            ANCHOR_ID=$(sha256sum < "$ANCHOR" | awk '{ print $1 }')
        fi
        for ANCHOR_PREV in $ANCHOR_IDS; do
            [ "${ANCHOR_PREV%%:*}" != "$ANCHOR_ID" ] || {
                echo "FAIL: release trust anchors ${ANCHOR_PREV#*:} and $ANCHOR_VAR hold the same key — the upstream and gap release keys must differ; fix the anchor files." >&2; exit 1;
            }
        done
        ANCHOR_IDS="$ANCHOR_IDS $ANCHOR_ID:$ANCHOR_VAR"
    done
    ORIGIN=$(awk '/^origin:/ { n++; v = $0 } END { if (n != 1) exit 1; print v }' MANIFEST.txt) || ORIGIN=""
    case "$ORIGIN" in
        "origin: upstream") ORIGIN=upstream; ANCHOR_VAR=SNEAKERNET_TRUSTED_PUB ;;
        "origin: gap") ORIGIN=gap; ANCHOR_VAR=SNEAKERNET_GAP_TRUSTED_PUB ;;
        *) echo "FAIL: MANIFEST.txt must declare exactly one release origin (origin: upstream or origin: gap) — do not trust this bundle." >&2; exit 1 ;;
    esac
    eval "ANCHOR=\${$ANCHOR_VAR:-}"
    [ -n "$ANCHOR" ] || {
        echo "FAIL: no release trust anchor is configured for the bundle's origin ($ORIGIN) — set $ANCHOR_VAR to the $ORIGIN release signing public key obtained out of band." >&2; exit 1;
    }
    cmp -s "$ANCHOR" sneakernet-signing.pub || {
        echo "FAIL: bundle pubkey does not match $ANCHOR_VAR, the release trust anchor for the bundle's origin ($ORIGIN) — untrusted bundle." >&2; exit 1;
    }
    awk -v origin="$ORIGIN" '
        /^gap_(base|issue|tag|tree):/ {
            k = substr($0, 1, index($0, ":") - 1)
            c[k]++
            if (substr($0, length(k) + 1, 2) != ": ") bad = 1
            v[k] = substr($0, length(k) + 3)
        }
        END {
            if (origin == "upstream") {
                if (c["gap_base"] || c["gap_issue"] || c["gap_tag"] || c["gap_tree"]) exit 1
                exit 0
            }
            if (origin == "gap") {
                if (bad) exit 1
                if (c["gap_base"] != 1 || c["gap_issue"] != 1 || c["gap_tag"] != 1 || c["gap_tree"] != 1) exit 1
                if (length(v["gap_base"]) != 40 || v["gap_base"] !~ /^[0-9a-f]+$/) exit 1
                if (length(v["gap_tree"]) != 40 || v["gap_tree"] !~ /^[0-9a-f]+$/) exit 1
                if (v["gap_issue"] !~ /^GL#[0-9]+$/) exit 1
                if (v["gap_tag"] !~ /^[A-Za-z0-9._\/-]+$/) exit 1
                exit 0
            }
            exit 0
        }
    ' MANIFEST.txt || {
        if [ "$ORIGIN" = upstream ]; then
            echo "FAIL: packed MANIFEST declares origin: upstream but carries gap release metadata (gap_base/gap_issue/gap_tag/gap_tree) — do not trust this bundle." >&2; exit 1;
        fi
        echo "FAIL: packed MANIFEST declares origin: gap but is missing or has malformed gap metadata (gap_base, gap_issue, gap_tag and gap_tree are each required once) — use a bundle packed by release.sh." >&2; exit 1;
    }
fi
sha256sum -c SHA256SUMS
# A gap bundle is never trust-on-first-use (ADR-0009 F2): with no anchor set,
# and now that SHA256SUMS has authenticated MANIFEST.txt, refuse origin: gap
# and refuse gap metadata on a non-gap MANIFEST.
if [ -z "${SNEAKERNET_TRUSTED_PUB:-}${SNEAKERNET_GAP_TRUSTED_PUB:-}" ]; then
    if grep -qx 'origin: gap' MANIFEST.txt; then
        echo "FAIL: no release trust anchor is configured for the bundle's origin (gap) — set SNEAKERNET_GAP_TRUSTED_PUB to the gap release signing public key obtained out of band." >&2; exit 1;
    fi
    if grep -Eq '^gap_(base|issue|tag|tree):' MANIFEST.txt; then
        echo "FAIL: packed MANIFEST declares origin: upstream but carries gap release metadata (gap_base/gap_issue/gap_tag/gap_tree) — do not trust this bundle." >&2; exit 1;
    fi
fi
BUNDLE_HEAD=$(git bundle list-heads repo.bundle HEAD | awk '{print $1}')
[ "$BUNDLE_HEAD" = "$PACKED_SHA" ] || { echo "FAIL: repo.bundle HEAD does not match MANIFEST SHA." >&2; exit 1; }
[ "$(uname -s)/$(uname -m)" = Linux/x86_64 ] || {
    echo "FAIL: unsupported platform; bundled Task covers linux-amd64 only." >&2; exit 1;
}

echo "==> 2. Setting up repository workspace"
DEST_DIR="${AIRGAP_WORKSPACE:-qdrant-pdf-rag}"

if [ ! -e "$DEST_DIR/.git" ]; then
    if [ ! -f repo.bundle ]; then
        echo "FAIL: repo.bundle not found in current directory." >&2
        exit 1
    fi
    echo "    Cloning repository from repo.bundle into ./$DEST_DIR..."
    git clone --quiet -- repo.bundle "$DEST_DIR"
else
    echo "    Repository ./$DEST_DIR already exists."
fi

WORKSPACE_SHA=$(git -C "$DEST_DIR" rev-parse HEAD)
[ "$WORKSPACE_SHA" = "$PACKED_SHA" ] || {
    echo "FAIL: workspace HEAD does not match MANIFEST SHA. Use a fresh AIRGAP_WORKSPACE, or deliberately checkout the approved bundle SHA before rerunning bootstrap." >&2
    exit 1
}
# Existing operator env/untracked artifacts stay intact. Refuse locally changed
# installer code rather than executing it under the bundle's verification claim.
for tool_file in task-artifact.sh install-task.sh task-pin.txt; do
    git -C "$DEST_DIR" show "$PACKED_SHA:scripts/tools/$tool_file" | cmp -s - "$DEST_DIR/scripts/tools/$tool_file" || {
        echo "FAIL: workspace tool scripts differ from the approved commit." >&2; exit 1;
    }
done
# Equal HEAD is not enough: any tracked staged/unstaged edit (scripts, charts,
# Taskfile) would run under the release claim. Untracked operator files stay.
git -C "$DEST_DIR" diff --quiet HEAD -- >/dev/null 2>&1 || {
    echo "FAIL: workspace has tracked changes against the approved commit; restore them (operator settings belong in the untracked airgap.env)." >&2; exit 1;
}
# `git diff` trusts the index: assume-unchanged and skip-worktree (incl. sparse
# checkout) files are never compared, so the flags themselves are refused.
# ls-files tags: H = normal, lowercase = assume-unchanged, S/s = skip-worktree.
WS_FLAGS=$(git -C "$DEST_DIR" ls-files -v -- ':/' 2>/dev/null) || {
    echo "FAIL: workspace index cannot be read; cannot prove no tracked file is hidden from the change check." >&2; exit 1;
}
printf '%s\n' "$WS_FLAGS" | awk 'NF && substr($0, 1, 2) != "H " { bad=1 } END { exit bad }' || {
    echo "FAIL: workspace hides tracked files from change detection (assume-unchanged, skip-worktree or sparse checkout); clear the flags (git update-index --no-assume-unchanged / --no-skip-worktree) and rerun." >&2; exit 1;
}
cmp -s task-pin.txt "$DEST_DIR/scripts/tools/task-pin.txt" || {
    echo "FAIL: bundled Task pin does not match the approved workspace." >&2; exit 1;
}
# A staging directory left by an interrupted run is never accepted and never
# silently deleted: promotion may be partial, and the operator decides cleanup.
STAGE="$DEST_DIR/dist/.bootstrap-staging"
if [ -e "$STAGE" ] || [ -L "$STAGE" ]; then
    echo "FAIL: interrupted bootstrap staging found at $STAGE; dist/ may contain partially promoted members. Do not use it until the complete bundle is reinstalled and verified. Remove only the staging directory (rm -rf '$STAGE') and rerun bootstrap.sh from the verified bundle." >&2
    exit 1
fi

echo "==> 3. Installing verified workspace-local Task (offline)"
BUNDLE_DIR=$(pwd)
. "$DEST_DIR/scripts/tools/task-artifact.sh"
task_read_pin "$DEST_DIR/scripts/tools/task-pin.txt"
task_check_manifest MANIFEST.txt
printf '%s  %s\n' "$TASK_LICENSE_SHA256" task-LICENSE | sha256sum -c - >/dev/null || task_fail "bundled Task license checksum mismatch"
sh "$DEST_DIR/scripts/tools/install-task.sh" --archive "$BUNDLE_DIR/task_linux_amd64.tar.gz"

echo "==> 4. Staging, verifying and committing sneakernet artifacts to ./$DEST_DIR/dist"
# Stage inside dist/ (same filesystem), verify the staged bytes against the signed
# checksum list, then move members into place. SHA256SUMS.sig, SHA256SUMS and
# MANIFEST.txt move LAST, in that order: an interruption leaves an old or incomplete
# bundle that consumers refuse, never a mixed one that verifies.
mkdir -p "$DEST_DIR/dist"
mkdir "$STAGE"
trap 'rm -rf "$STAGE"' EXIT
trap 'exit 1' HUP INT TERM
for item in $MEMBERS SHA256SUMS SHA256SUMS.sig; do
    cp "$item" "$STAGE/"
done
for item in SHA256SUMS SHA256SUMS.sig; do
    cmp -s "$item" "$STAGE/$item" || { echo "FAIL: staged $item differs from the bundle; dist/ was not modified." >&2; exit 1; }
done
(cd "$STAGE" && openssl dgst -sha256 -verify sneakernet-signing.pub -signature SHA256SUMS.sig SHA256SUMS >/dev/null && sha256sum -c SHA256SUMS >/dev/null) \
    || { echo "FAIL: staged artifacts failed verification (interrupted or corrupt copy); dist/ was not modified." >&2; exit 1; }
for item in $MEMBERS; do
    [ "$item" = MANIFEST.txt ] || mv -f "$STAGE/$item" "$DEST_DIR/dist/$item"
done
mv -f "$STAGE/SHA256SUMS.sig" "$DEST_DIR/dist/SHA256SUMS.sig"
mv -f "$STAGE/SHA256SUMS" "$DEST_DIR/dist/SHA256SUMS"
mv -f "$STAGE/MANIFEST.txt" "$DEST_DIR/dist/MANIFEST.txt"
rm -rf "$STAGE"
trap - EXIT HUP INT TERM
(cd "$DEST_DIR/dist" && sha256sum -c SHA256SUMS >/dev/null) \
    || { echo "FAIL: committed dist/ does not verify against SHA256SUMS; rerun bootstrap.sh." >&2; exit 1; }

echo "==> 5. Unpacking the reference docs to ./$DEST_DIR/dist/reference-docs (GH#1174)"
# Signed, but still untrusted: only regular files under reference-docs/ without absolute
# or .. paths, unpacked to fresh staging; every file must match FILES.sha256 and no
# unlisted file may exist before the new tree replaces the previous one.
DOCS_MEMBER="$DEST_DIR/dist/reference-docs.tar.gz"
DOCS_DEST="$DEST_DIR/dist/reference-docs"
DOCS_STAGE="$DEST_DIR/dist/.reference-docs-staging"
docs_fail() { echo "FAIL: reference docs: $1; the workspace and dist/ members are in place, only dist/reference-docs was not updated. Rerun bootstrap.sh from the verified bundle." >&2; exit 1; }
rm -rf "$DOCS_STAGE"
mkdir "$DOCS_STAGE"
trap 'rm -rf "$DOCS_STAGE"' EXIT
trap 'exit 1' HUP INT TERM
LC_ALL=C tar -tzvf "$DOCS_MEMBER" > "$DOCS_STAGE/types" 2>/dev/null && LC_ALL=C tar -tzf "$DOCS_MEMBER" > "$DOCS_STAGE/names" 2>/dev/null \
    || docs_fail "the member cannot be listed"
docs_types=$(awk 'substr($0, 1, 1) != "-"' "$DOCS_STAGE/types")
docs_names=$(awk '$0 !~ /^reference-docs\/./ || $0 ~ /(^|\/)\.\.(\/|$)/ || $0 ~ /\\/' "$DOCS_STAGE/names")
[ -z "$docs_types" ] || docs_fail "the member holds a link, directory or device entry"
[ -z "$docs_names" ] || docs_fail "the member holds a path outside reference-docs/ or a .. component"
(cd "$DOCS_STAGE" && tar -xzf ../reference-docs.tar.gz --no-same-owner --no-same-permissions) || docs_fail "the member cannot be unpacked"
[ -f "$DOCS_STAGE/reference-docs/FILES.sha256" ] && [ -f "$DOCS_STAGE/reference-docs/INDEX.md" ] || docs_fail "INDEX.md or FILES.sha256 is missing"
(cd "$DOCS_STAGE/reference-docs" && sha256sum --quiet --strict -c FILES.sha256 >/dev/null 2>&1) || docs_fail "a file does not match FILES.sha256"
(cd "$DOCS_STAGE/reference-docs" && LC_ALL=C find . -type f ! -path ./FILES.sha256 | sed 's#^\./##' | LC_ALL=C sort > ../found \
    && sed 's/^[0-9a-f]\{64\}  //' FILES.sha256 | LC_ALL=C sort > ../listed && cmp -s ../found ../listed) \
    || docs_fail "the unpacked files differ from the FILES.sha256 list"
[ -z "$(find "$DOCS_STAGE/reference-docs" ! -type f ! -type d)" ] || docs_fail "the member unpacked a non-regular file"
rm -rf "$DOCS_DEST"
mv "$DOCS_STAGE/reference-docs" "$DOCS_DEST"
rm -rf "$DOCS_STAGE"
trap - EXIT HUP INT TERM
echo "    Reference docs: $DOCS_DEST/INDEX.md ($(sed -n '$=' "$DOCS_DEST/FILES.sha256") files)"

echo "==> 6. Checking airgap.env"
if [ ! -f "$DEST_DIR/airgap.env" ]; then
    if [ -f "$DEST_DIR/airgap.env.example" ]; then
        cp "$DEST_DIR/airgap.env.example" "$DEST_DIR/airgap.env"
        echo "    Created $DEST_DIR/airgap.env from example."
        echo "    Please edit $DEST_DIR/airgap.env to specify your INTERNAL_REGISTRY, STORAGE_CLASS, etc."
    fi
else
    echo "    $DEST_DIR/airgap.env already present."
fi

echo ""
echo "SUCCESS: Sneakernet bootstrap completed successfully."
echo "Next step:"
echo "  cd \"$DEST_DIR\" && sh scripts/tools/run-task.sh airgap:validate"
