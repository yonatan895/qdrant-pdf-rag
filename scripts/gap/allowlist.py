#!/usr/bin/env python3
"""Gap release path allow-list and classifier (ADR-0009 §5; docs/runbooks/gap-release.md).

Verdicts for each path of `git diff --no-renames --name-only <gap_base> <tagged_sha>`:
allowed-no-layer, requires-layer-replacement (src/** or non-ignored scripts/**; see image_layers.py),
or refused. Patterns are root-anchored like CODEOWNERS so signing-closure scanners never open them
as files. Standard library only (runs under ``python3 -I``).
"""
from __future__ import annotations

import argparse
import fnmatch
import json
import posixpath
from collections.abc import Iterable, Sequence
from dataclasses import dataclass

# Fixed refusal messages: never print paths inside the
# refusal line; operators inspect individual paths via `release.sh classify`.
REFUSAL_MESSAGE = (
    "STOP: gap release refused: the tagged commit differs from its base "
    "upstream release in paths that are not on the gap release allow-list "
    "(they feed an image build step or a member copied from the base, or are "
    "not shown to be safe). Nothing was packed. List them with "
    '"release.sh classify --tag <tag>"; revert them on main through a merge '
    "request, or report the change upstream and release it from there."
)

# Exact top-level files allowed (root-anchored patterns, no image layer impact).
ALLOWED_TOP_LEVEL_FILES: frozenset[str] = frozenset({
    "/.gitlab-ci.yml",
    "/AGENTS.md",
    "/README.md",
    "/ROADMAP.md",
    "/Taskfile.yml",
    "/airgap.env.example",
})

ALLOWED_NO_LAYER_DIRS: frozenset[str] = frozenset({
    "/.claude",
    "/.gitlab",
    "/benchmarks",
    "/deploy",
    "/docs",
    "/evals",
    "/gap",
    "/taskfiles",
    "/tests",
})

# Subtrees allowed inside otherwise refused top-level directories.
ALLOWED_NO_LAYER_SUBTREES: tuple[str, ...] = (
    "/charts/mainframe-rag/",
)

# Refused inside the allowed chart subtree: a nested subchart or Chart.lock brings third-party chart
# code and image references with no licence or provenance record (a Chart.yaml `dependencies:` edit
# is not visible here, but cannot render offline without one).
CHART_SUBTREE_EXCLUSIONS: tuple[tuple[str, str], ...] = (
    ("/charts/mainframe-rag/charts", "nested or vendored subchart enters the deployed chart without licence or provenance record"),
    ("/charts/mainframe-rag/Chart.lock", "pins vendored chart dependencies"),
    ("/charts/mainframe-rag/*/Chart.lock", "pins vendored chart dependencies"),
    ("/charts/mainframe-rag/files/openwebui/docs_pipe.py", "Open WebUI integration inputs not shown safe for gap releases"),
    ("/charts/mainframe-rag/files/openwebui/rating_action.py", "Open WebUI integration inputs not shown safe for gap releases"),
)

# .agents/ is allowed except what feeds a member copied from the base (the
# reference-docs member and the licence records): the vendored skill trees,
# the Qdrant skills, and the provenance and pin files beside them.
AGENTS_DIR = "/.agents"
AGENTS_EXCLUSIONS: tuple[tuple[str, str], ...] = (
    ("/.agents/skills/qdrant-*", "feeds the copied reference-docs.tar.gz member and the licence records"),
    ("/.agents/vendor/*", "vendored third-party skills feed the licence records"),
    ("/.agents/*-provenance.md", "feeds the copied reference-docs.tar.gz member or the licence records"),
    ("/.agents/*.sha256", "pins a vendored third-party skill set"),
)

# Top-level directories whose files enter the app images' COPY layers
# (COPY src/ /app/src/ and COPY scripts/ /app/scripts/).
LAYER_DIRS: frozenset[str] = frozenset({"/src", "/scripts"})

# Refused inside /src/**: vendored assets are licence-tracked (licenses/inventory.json) and their
# licence records are copied from the base, so a changed asset would ship without its licence check.
SRC_EXCLUSIONS: tuple[tuple[str, str], ...] = (
    ("/src/mainframe_rag/webui/static/vendor/*", "vendored third-party asset: its licence record and notices are copied from the base"),
)

# Explicit exclusions inside /scripts/** that MUST be refused:
# each feeds an earlier Containerfile step or a copied bundle member.
SCRIPT_EXCLUSIONS: tuple[tuple[str, str], ...] = (
    ("/scripts/dependency_lock.py", "copied before and run by the image install step"),
    ("/scripts/tools/*-pin.txt", "pins the bundled Task member or the dev kit"),
    ("/scripts/airgap/reference-docs.json", "defines the copied reference-docs.tar.gz member"),
    ("/scripts/airgap/reference-docs*.paths", "defines the copied reference-docs.tar.gz member"),
)

# Paths under /scripts/ excluded from app image build context by .dockerignore:
# changing these does not alter the COPY scripts/ layer.
DOCKERIGNORED_SCRIPT_PATHS: frozenset[str] = frozenset({
    "/scripts/mock_vllm.py",
})
DOCKERIGNORED_SCRIPT_PREFIXES: tuple[str, ...] = (
    "/scripts/ci/",
    "/scripts/gateway/",
)

# Every refused (or partly refused, like /charts) top-level entry with its reason; tests require
# every tracked top-level entry to be decided here or in the allowed sets.
REFUSED_TOP_LEVEL: dict[str, str] = {
    "/.dockerignore": "Containerfile build context filter affects image layers",
    "/.gitattributes": "repository git metadata not shown safe for gap releases",
    "/.github": "connected-side GitHub workflows and templates",
    "/.gitignore": "repository git metadata not shown safe for gap releases",
    "/LICENSE": "feeds copied THIRD-PARTY-NOTICES.txt and reference-docs.tar.gz",
    "/LICENSE.mattpocock-skills": "feeds third-party license records",
    "/LICENSE.pstack-skills": "feeds third-party license records",
    "/LICENSE.qdrant-skills": "feeds copied reference-docs.tar.gz and license records",
    "/NOTICE.mattpocock-skills": "feeds third-party license records",
    "/NOTICE.pstack-skills": "feeds third-party license records",
    "/NOTICE.qdrant-skills": "feeds copied reference-docs.tar.gz and license records",
    "/bm25-weights.sha256": "input of the BM25 image build step",
    "/charts": "vendored charts outside charts/mainframe-rag/ (e.g. charts/qdrant-*.tgz) are bound in MANIFEST and SBOM",
    "/images": "Containerfiles and derived image build inputs",
    "/images.txt": "pins base, third-party and derived images copied from the base bundle",
    "/licenses": "feeds copied THIRD-PARTY-NOTICES.txt and license inventory",
    "/locks": "input of the image wheelhouse install step",
    "/observability": "not shown safe for gap releases; no gap use known",
    "/pyproject.toml": "packaging and build metadata",
    "/release-archive.txt": "connected-side release archive metadata",
    "/requirements.build.lock.txt": "input of the image build wheelhouse step",
    "/requirements.dev.lock.txt": "input of the dev kit image",
    "/requirements.lock.txt": "input of the image wheelhouse install step",
    "/site": "public static website, never deployed in the gap",
    "/site-src": "public static website sources, never deployed in the gap",
}

# Declared exceptions where a Containerfile COPY source or pack.sh input is
# intentionally allowed (with its mechanism/guard) rather than refused.
DECLARED_EXCEPTIONS: dict[str, str] = {
    "/src": "COPY src/ layer replaced deterministically by image_layers.py, with SRC_EXCLUSIONS refused",
    "/scripts": "COPY scripts/ layer replaced deterministically by image_layers.py, with SCRIPT_EXCLUSIONS refused",
    "/README.md": "copied reference-docs.tar.gz keeps base project docs unchanged per D7",
    "/AGENTS.md": "copied reference-docs.tar.gz keeps base project docs unchanged per D7",
    "/docs": "copied reference-docs.tar.gz keeps base project docs unchanged per D7",
}

TOP_LEVEL_DECIDED: frozenset[str] = frozenset(
    entry.lstrip("/")
    for entry in (
        ALLOWED_TOP_LEVEL_FILES | ALLOWED_NO_LAYER_DIRS | LAYER_DIRS | frozenset(REFUSED_TOP_LEVEL) | {AGENTS_DIR}
    )
)


@dataclass(frozen=True)
class PathClassification:
    path: str
    verdict: str  # "allowed-no-layer" | "requires-layer-replacement" | "refused"
    reason: str


@dataclass(frozen=True)
class ClassificationReport:
    no_layer: tuple[PathClassification, ...]
    layer_replacement: tuple[PathClassification, ...]
    refused: tuple[PathClassification, ...]

    @property
    def all_allowed(self) -> bool:
        return not self.refused

    @property
    def needs_layer_replacement(self) -> bool:
        return bool(self.layer_replacement)

    def to_dict(self) -> dict[str, object]:
        return {
            "all_allowed": self.all_allowed,
            "needs_layer_replacement": self.needs_layer_replacement,
            "no_layer": [{"path": c.path, "reason": c.reason} for c in self.no_layer],
            "layer_replacement": [{"path": c.path, "reason": c.reason} for c in self.layer_replacement],
            "refused": [{"path": c.path, "reason": c.reason} for c in self.refused],
        }


def _normalize(raw: str) -> str:
    if not raw or "\x00" in raw or "\\" in raw or raw.startswith("/"):
        return ""
    norm = posixpath.normpath(raw)
    if norm in (".", "..") or norm.startswith("../"):
        return ""
    return norm


def classify_path(raw_path: str) -> PathClassification:
    """Classify one repository-relative path against the gap release allow-list."""
    path = _normalize(raw_path)
    if not path:
        return PathClassification(raw_path, "refused", "invalid or unsafe path")
    anchored = "/" + path

    if "/" not in path:
        if anchored in ALLOWED_TOP_LEVEL_FILES:
            return PathClassification(path, "allowed-no-layer", "allowed top-level file (not in any image)")
        reason = REFUSED_TOP_LEVEL.get(anchored, "top-level path is not on the gap release allow-list")
        return PathClassification(path, "refused", reason)

    top, _, _rest = path.partition("/")
    anchored_top = "/" + top

    if anchored_top in ALLOWED_NO_LAYER_DIRS:
        return PathClassification(path, "allowed-no-layer", f"allowed directory {top}/ (not in any image)")

    if anchored_top == AGENTS_DIR:
        for pattern, reason in AGENTS_EXCLUSIONS:
            # fnmatch's * also matches "/", so a directory pattern covers its subtree.
            if fnmatch.fnmatchcase(anchored, pattern) or fnmatch.fnmatchcase(anchored, pattern + "/*"):
                return PathClassification(path, "refused", f"excluded .agents/ path: {reason}")
        return PathClassification(path, "allowed-no-layer", "allowed .agents/ path (not in any image or copied member)")

    for prefix in ALLOWED_NO_LAYER_SUBTREES:
        if anchored.startswith(prefix):
            for pattern, reason in CHART_SUBTREE_EXCLUSIONS:
                if fnmatch.fnmatchcase(anchored, pattern) or fnmatch.fnmatchcase(anchored, pattern + "/*"):
                    return PathClassification(path, "refused", f"excluded chart path: {reason}")
            return PathClassification(path, "allowed-no-layer", f"allowed subtree {prefix.lstrip('/')} (rendered from checkout)")

    if top == "src":
        for pattern, reason in SRC_EXCLUSIONS:
            if fnmatch.fnmatchcase(anchored, pattern):
                return PathClassification(path, "refused", f"excluded src/ path: {reason}")
        return PathClassification(path, "requires-layer-replacement", "enters app image COPY src/ layer (replaced)")

    if top == "scripts":
        for pattern, reason in SCRIPT_EXCLUSIONS:
            if fnmatch.fnmatchcase(anchored, pattern):
                return PathClassification(path, "refused", f"excluded scripts/ path: {reason}")
        if anchored in DOCKERIGNORED_SCRIPT_PATHS or any(anchored.startswith(p) for p in DOCKERIGNORED_SCRIPT_PREFIXES):
            return PathClassification(path, "allowed-no-layer", "excluded from image build context by .dockerignore")
        return PathClassification(
            path,
            "requires-layer-replacement",
            "enters app image COPY scripts/ layer (replaced)",
        )

    reason = REFUSED_TOP_LEVEL.get(anchored_top, f"top-level directory {top}/ is not on the gap release allow-list")
    return PathClassification(path, "refused", reason)


def classify_paths(paths: Iterable[str]) -> ClassificationReport:
    """Classify a set of repository-relative changed paths."""
    no_layer: list[PathClassification] = []
    layer_replacement: list[PathClassification] = []
    refused: list[PathClassification] = []
    for path in sorted(set(paths)):
        result = classify_path(path)
        if result.verdict == "allowed-no-layer":
            no_layer.append(result)
        elif result.verdict == "requires-layer-replacement":
            layer_replacement.append(result)
        else:
            refused.append(result)
    return ClassificationReport(
        no_layer=tuple(no_layer),
        layer_replacement=tuple(layer_replacement),
        refused=tuple(refused),
    )


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Classify changed paths against the gap release allow-list (D2).")
    parser.add_argument("--json", action="store_true", dest="as_json", help="emit JSON report")
    parser.add_argument("paths", nargs="*", help="repository-relative paths to classify")
    args = parser.parse_args(argv)
    report = classify_paths(args.paths)
    if args.as_json:
        print(json.dumps(report.to_dict(), indent=2, sort_keys=True))
    else:
        for item in (*report.no_layer, *report.layer_replacement, *report.refused):
            print(f"{item.verdict}\t{item.path}\t{item.reason}")
    return 0 if report.all_allowed else 1


if __name__ == "__main__":
    raise SystemExit(main())
