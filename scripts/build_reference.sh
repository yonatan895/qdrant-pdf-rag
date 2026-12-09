#!/bin/sh
# Usage: scripts/build_reference.sh <site-root>/reference
# Builds the whole project site into <site-root>, the parent of the given directory:
# the hand-written pages and assets from site/, the pages generated from the
# repository's own files (scripts/site_build.py), and the Sphinx API reference into
# <site-root>/reference. Then it checks the built site: links, anchors, assets, no
# load from another origin, well-formed pages. Generated output is never committed.
# Build into a scratch directory locally; CI passes site/reference and publishes site/.
# Needs Sphinx from site-src/reference/requirements.docs.lock.txt on PATH; warnings fail the build.
set -eu

if [ "$#" -ne 1 ] || [ -z "$1" ]; then
    echo "usage: $0 <site-root>/reference" >&2
    exit 2
fi
out=$1
root=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
src=$root/site-src/reference
site_root=$(dirname -- "$out")

if ! command -v sphinx-build >/dev/null 2>&1; then
    echo "sphinx-build not found; install site-src/reference/requirements.docs.lock.txt with --require-hashes" >&2
    exit 2
fi
if ! commit=$(git -C "$root" rev-parse HEAD 2>/dev/null) || ! date=$(git -C "$root" log -1 --format=%cs HEAD 2>/dev/null); then
    echo "build_reference: cannot read the commit of $root" >&2
    exit 2
fi

mkdir -p "$site_root"
python3 -I "$root/scripts/site_build.py" build --repo "$root" --root "$site_root" --commit "$commit" --date "$date"
# sphinx.ext.apidoc regenerates api/ from src/ on every build.
rm -rf "$src/api"
# Doctrees stay out of the published tree (site-src/reference/_build/ is ignored).
SITE_COMMIT=$commit sphinx-build -W --keep-going -b html -d "$src/_build/doctrees" "$src" "$out"
python3 -I "$root/scripts/site_build.py" check --root "$site_root"
