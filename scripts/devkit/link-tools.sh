#!/bin/sh
# Link the dev workspace image's pinned Task and Helm (ADR-0009 §8) into <checkout>/.tools/bin,
# re-verifying each binary's sha256 against task-pin.txt / helm-pin.txt so a checkout whose
# pins differ is refused. --task-archive FILE also caches a verified Task release archive in
# .tools/cache/ (the artifact tests and doctor read it). Nothing is downloaded; idempotent;
# messages never echo an argument.
#
# usage: sh scripts/devkit/link-tools.sh [--task-archive FILE] [--from DIR]
set -eu

ROOT=$(CDPATH= cd -- "$(dirname -- "$0")/../.." && pwd)
FROM=/usr/local/bin
TASK_ARCHIVE=""
die() { echo "link-tools: $1" >&2; exit 2; }
while [ $# -gt 0 ]; do
    case "$1" in
        --task-archive) TASK_ARCHIVE="${2:-}"; [ -n "$TASK_ARCHIVE" ] || die "--task-archive requires a file"; shift 2;;
        --from) FROM="${2:-}"; shift 2;;
        -h|--help) echo "usage: sh scripts/devkit/link-tools.sh [--task-archive FILE] [--from DIR]"; exit 0;;
        *) die "unsupported argument (see --help)";;
    esac
done
case "$FROM" in /*) ;; *) die "--from must be an absolute directory";; esac
[ "$(uname -s)/$(uname -m)" = Linux/x86_64 ] || die "unsupported platform; the tool pins cover linux-amd64 only"

. "$ROOT/scripts/tools/task-artifact.sh"
task_read_pin "$ROOT/scripts/tools/task-pin.txt"
HELM_BINARY_SHA256=$(sed -n 's/^binary-sha256: *//p' "$ROOT/scripts/tools/helm-pin.txt")
HELM_VERSION=$(sed -n 's/^version: *//p' "$ROOT/scripts/tools/helm-pin.txt")
printf '%s\n' "$HELM_BINARY_SHA256" | grep -Eqx '[0-9a-f]{64}' ||
    die "scripts/tools/helm-pin.txt has no valid binary-sha256; fix: git checkout -- scripts/tools/helm-pin.txt"
[ -n "$HELM_VERSION" ] || die "scripts/tools/helm-pin.txt has no version; fix: git checkout -- scripts/tools/helm-pin.txt"

KIT_FIX="run this in the dev kit image that scripts/tools/devkit-pin.txt names for this checkout"
digest() { sha256sum "$1" | awk '{print $1}'; }

# Check everything before writing anything, so every refusal leaves .tools/ as it was,
# except an archive that changes while it is copied (below, after the links).
verify() {  # name expected
    [ -f "$FROM/$1" ] && [ ! -L "$FROM/$1" ] && [ -x "$FROM/$1" ] ||
        die "the image has no executable $1; $KIT_FIX"
    [ "$(digest "$FROM/$1")" = "$2" ] ||
        die "the image's $1 does not match the binary-sha256 in scripts/tools/$1-pin.txt; $KIT_FIX"
}
verify task "$TASK_BINARY_SHA256"
verify helm "$HELM_BINARY_SHA256"
[ "$("$FROM/task" --version)" = "${TASK_VERSION#v}" ] || die "the image's task is not the pinned version; $KIT_FIX"
case "$("$FROM/helm" version --short)" in
    "$HELM_VERSION"|"$HELM_VERSION"+*) ;;
    *) die "the image's helm is not the pinned version; $KIT_FIX";;
esac
if [ -n "$TASK_ARCHIVE" ]; then
    [ -f "$TASK_ARCHIVE" ] || die "the --task-archive file is missing"
    [ "$(digest "$TASK_ARCHIVE")" = "$TASK_SHA256" ] ||
        die "the --task-archive file does not match the sha256 in scripts/tools/task-pin.txt"
fi

# Only this checkout's own .tools/: through a link it would replace another checkout's tools.
for dir in .tools .tools/bin .tools/cache; do
    [ ! -L "$ROOT/$dir" ] || die "$dir is a symlink; link-tools writes only a checkout-owned .tools/ (remove the link and rerun)"
done
BIN="$ROOT/.tools/bin"
for name in task helm; do
    [ ! -d "$BIN/$name" ] || [ -L "$BIN/$name" ] || die ".tools/bin/$name is a directory; remove it and rerun"
done
mkdir -p "$BIN"
link() {  # name
    target="$FROM/$1"
    if [ -L "$BIN/$1" ] && [ "$(readlink "$BIN/$1")" = "$target" ]; then
        echo "link-tools: .tools/bin/$1 already links the verified image $1"
        return
    fi
    # Atomic rename, never following a link, so a concurrent run-task.sh never sees a partial tool.
    tmp="$BIN/.$1.link.$$"
    rm -f "$tmp"
    ln -s "$target" "$tmp"
    mv -fT "$tmp" "$BIN/$1"
    echo "link-tools: linked .tools/bin/$1 to the verified image $1"
}
link task
link helm

if [ -n "$TASK_ARCHIVE" ]; then
    CACHE="$ROOT/.tools/cache"
    mkdir -p "$CACHE"
    if [ -f "$CACHE/$TASK_ASSET" ] && [ ! -L "$CACHE/$TASK_ASSET" ] && cmp -s "$TASK_ARCHIVE" "$CACHE/$TASK_ASSET"; then
        echo "link-tools: .tools/cache/$TASK_ASSET already holds the verified archive"
    else
        tmp="$CACHE/.$TASK_ASSET.$$"
        rm -f "$tmp"
        cp "$TASK_ARCHIVE" "$tmp"
        [ "$(digest "$tmp")" = "$TASK_SHA256" ] || { rm -f "$tmp"; die "the --task-archive file changed while it was copied"; }
        mv -fT "$tmp" "$CACHE/$TASK_ASSET"
        echo "link-tools: cached the verified $TASK_ASSET in .tools/cache"
    fi
fi
