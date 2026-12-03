import ast
import os
import re
import subprocess
import tomllib
from fnmatch import fnmatch
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SKIP = {".venv", "venv", ".git", "output", "wheelhouse", "bundles"}


def test_repo_contains_no_pdf_or_adobe_catalogs():
    bad = []
    for p in ROOT.rglob("*"):
        if any(part in SKIP for part in p.parts):
            continue
        if p.suffix.lower() in {".pdf", ".pdx", ".idx"}:
            bad.append(p.relative_to(ROOT).as_posix())
    assert bad == [], f"binaries must not be committed: {bad}"


def _litellm_import_files(paths: list[Path], root: Path) -> list[str]:
    """Root-relative paths of files importing litellm (strings/URLs do not count)."""
    bad = []
    for p in paths:
        tree = ast.parse(p.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            imported = (
                [a.name for a in node.names]
                if isinstance(node, ast.Import)
                else [node.module or ""] if isinstance(node, ast.ImportFrom) else []
            )
            if any(name.split(".")[0] == "litellm" for name in imported):
                bad.append(str(p.relative_to(root)))
                break
    return bad


def _declares_litellm(deps: list[str]) -> list[str]:
    return [
        dep
        for dep in deps
        if re.split(r"[<>=!\[]", dep.strip())[0].strip().lower() == "litellm"
    ]


def test_litellm_is_only_imported_by_the_gateway_only_hooks():
    # scripts/gateway is excluded from product images; no product dependency or lock pin.
    scanned = [
        *(ROOT / "src").rglob("*.py"),
        *(ROOT / "scripts").rglob("*.py"),
        *(ROOT / "tests").rglob("*.py"),
    ]
    bad_files = _litellm_import_files(scanned, ROOT)
    assert sorted(bad_files) == ['scripts/gateway/scoped_passthrough.py',
                                 'scripts/gateway/strict_finish.py',
                                 'scripts/gateway/trace_privacy.py'], f"unexpected LiteLLM imports: {bad_files}"
    assert 'scripts/gateway' in (ROOT / '.dockerignore').read_text().splitlines()

    pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    project = pyproject["project"]
    declared = _declares_litellm(project["dependencies"])
    assert declared == [], f"litellm must not return to pyproject dependencies: {declared}"

    bad_extras = {
        name: found
        for name, deps in project.get("optional-dependencies", {}).items()
        if (found := _declares_litellm(deps))
    }
    assert bad_extras == {}, f"litellm must not return to pyproject extras: {bad_extras}"

    lock = (ROOT / "requirements.lock.txt").read_text(encoding="utf-8")
    pins = [
        line for line in lock.splitlines() if line.strip().lower().startswith("litellm")
    ]
    assert pins == [], f"litellm must not return to the lockfile: {pins}"




def _site_layer_paths_on_github(root: Path, env: dict[str, str]) -> list[str]:
    """gap/ and .gitlab/ belong only to the GitLab fork (ADR-0009); upstream never tracks them."""
    if env.get("GITHUB_ACTIONS") != "true":
        return []
    return [name for name in ("gap", ".gitlab") if (root / name).exists()]


def test_github_never_tracks_the_gap_site_layer(tmp_path):
    assert _site_layer_paths_on_github(ROOT, dict(os.environ)) == []
    (tmp_path / "gap").mkdir()
    (tmp_path / ".gitlab").mkdir()
    assert _site_layer_paths_on_github(tmp_path, {"GITHUB_ACTIONS": "true"}) == ["gap", ".gitlab"]
    assert _site_layer_paths_on_github(tmp_path, {}) == []


def _exe_mode_violations(root: Path) -> list[str]:
    """Ruff EXE001/EXE002 over the CI ruff scope, from the git index: ruff skips its
    EXE checks on WSL/Windows."""
    from scripts.local_verify import CI_LINT_SCRIPTS

    out = subprocess.run(
        ["git", "ls-files", "-s", "-z"], cwd=root, check=True, capture_output=True
    ).stdout.decode()
    bad = []
    for entry in filter(None, out.split("\0")):
        meta, path = entry.split("\t", 1)
        mode = meta.split()[0]
        if mode not in {"100644", "100755"} or not path.endswith(".py"):
            continue
        if not (path.startswith(("src/", "tests/")) or path in CI_LINT_SCRIPTS):
            continue
        if not (root / path).is_file():
            continue
        shebang = (root / path).read_bytes().startswith(b"#!")
        if shebang and mode != "100755":
            bad.append(f"{path}: shebang but mode {mode} (EXE001)")
        elif mode == "100755" and not shebang:
            bad.append(f"{path}: mode 100755 without shebang (EXE002)")
    return bad


def test_ci_lint_scope_shebang_and_exec_bit_agree_in_the_git_index():
    assert _exe_mode_violations(ROOT) == []


def test_exe_mode_check_flags_both_directions_in_a_fixture_repo(tmp_path):
    def git(*args: str) -> None:
        subprocess.run(["git", *args], cwd=tmp_path, check=True, capture_output=True)

    git("init", "-q")
    (tmp_path / "scripts").mkdir()
    (tmp_path / "tests").mkdir()
    (tmp_path / "scripts" / "review_tooling.py").write_text("#!/usr/bin/env python3\nx = 1\n")
    (tmp_path / "tests" / "test_plain.py").write_text("x = 1\n")
    (tmp_path / "tests" / "test_ok.py").write_text("#!/usr/bin/env python3\n")
    (tmp_path / "scripts" / "outside_scope.py").write_text("#!/usr/bin/env python3\n")
    git("add", ".")
    # Index modes are set explicitly: the working tree's exec bits are irrelevant.
    git("update-index", "--chmod=-x", "scripts/review_tooling.py")
    git("update-index", "--chmod=+x", "tests/test_plain.py", "tests/test_ok.py")
    assert _exe_mode_violations(tmp_path) == [
        "scripts/review_tooling.py: shebang but mode 100644 (EXE001)",
        "tests/test_plain.py: mode 100755 without shebang (EXE002)",
    ]


# ---------------------------------------------------------------- citations
# Committed text describes behavior and points at ADRs and owner docs, never at
# tracker numbers. Dated records keep theirs.

CITATION = re.compile(
    r"(?<![&{\w])#\d{3,5}(?!\w)"          # #NNNN (not &#8250;, ${#v}, colour hex)
    r"|(?<=\w)#\d{3,5}(?!\w)"             # GH#NNNN
    r"|\b(?:issues|pull)/\d+"             # issue and pull links
    r"|\b[Ii]ssues? \d+|\bPRs? \d+"       # "issue NNNN", "PR NN"
)
# Spans that look like citations and are not: each pattern names its reason.
NOT_CITATION = (
    re.compile(r"refs/pull/\d+/merge"),                        # a GitHub merge ref
    re.compile(r"\bprojects/\d+/issues/\d+"),                  # GitLab API path
    re.compile(r"\brepos/[\w.-]+/[\w.-]+/issues/\d+"),         # GitHub REST API path
    re.compile(r"\b(?:Verifier|Catalogue anchors) PR \d+:"),  # workflow display title
    re.compile(r"--[\w-]+:\s*#[0-9A-Fa-f]{3,8}\b"),            # CSS custom property colour
    re.compile(r"#\d+-[a-z][\w-]*"),                          # numbered heading anchor
)
CITATION_SCOPE = ("src/", "scripts/", "tests/", "charts/", "docs/", "AGENTS.md", "airgap.env.example")
# Dated records and vendored or generated data keep the references they were written with.
CITATION_EXCLUDED = (
    "docs/records/*", "docs/release-notes.md", "tests/fixtures/*", "*.json",
    "src/mainframe_rag/webui/static/vendor/*",
)
# Byte-pinned or byte-digested files: an edit changes a recorded identity.
CITATION_PINNED = {
    **dict.fromkeys(("src/mainframe_rag/regexes.py", *(f"src/mainframe_rag/ingest/{m}.py" for m in (
        "ibm_pdf", "chrome", "chunk", "classify", "walk", "identity", "payload"))),
        "payload rule module: its bytes are the rules version"),
    **dict.fromkeys(("src/mainframe_rag/ingest/run_ingest.py", "src/mainframe_rag/ingest/bounds.py",
                     *(f"src/mainframe_rag/retrieve/{m}.py" for m in ("query", "rewrite", "split", "filters", "screen"))),
                    "Colab recipe source, hashed into the recipe identity"),
    "scripts/fetch_bm25_weights.py": "hashed with the pinned BM25 weights",
    **dict.fromkeys(("tests/conftest.py", "tests/ci_shard.py", "scripts/unit_evidence.py",
                     "scripts/prepare_python.py", "scripts/dependency_lock.py", "scripts/agent_doctor.py"),
                    "unit-evidence input"),
    **dict.fromkeys(("scripts/review_tooling.py", "scripts/ci_evidence.py", "scripts/tools/run-task.sh",
                     "scripts/check_hazard_sensitivity.py"), "digested by the review and evidence tooling"),
    "scripts/tools/*-pin.txt": "tool pin record",
    "charts/mainframe-rag/files/openwebui/rating_action.py": "byte copy of the Action pinned by ACTION_SHA256",
    "charts/mainframe-rag/files/openwebui/proxy.nginx.conf": "pinned proxy configuration",
    "charts/mainframe-rag/templates/openwebui-proxy-configmap.yaml": "pinned proxy configuration",
}
# Single lines that must keep their bytes: (path, line pattern, reason).
CITATION_LINES = (
    ("charts/mainframe-rag/templates/_helpers.tpl", r"# Pasted images \(|# The repository rating Action",
     "text that replace removes from the pinned proxy.nginx.conf, so it must equal those lines"),
    ("tests/test_helm_chart_contracts.py", r"# Pasted images \(|# The repository rating Action",
     "pins the _helpers.tpl lines that mirror the pinned proxy.nginx.conf"),
    ("scripts/colab_runtime.py", r"^\"\"\"Private #\d+ inline producer body",
     "POOLING_PROBE source: its sha256 is the producer identity in Colab receipts"),
    ("scripts/build_golden_corpus.py", r'^\s+"DOC-03": ',
     "adjudication note written into the golden corpus; the builder rewrites the holdout pin"),
    ("tests/test_license_inventory.py", r"issuecomment-\d+",
     "asserts the approval references the licence inventory records"),
    ("tests/test_review_tooling.py", r"'owner'\), '#\d+'\)",
     "a deferred finding's owner is an issue reference in the review tooling's schema"),
    ("tests/test_devkit_kit.py", r"issue #\d+ comment \d+ matches a credential pattern",
     "the issue snapshot tool names the issue it snapshots"),
)


def _citations(line: str) -> list[str]:
    spared = [m.span() for p in NOT_CITATION for m in p.finditer(line)]
    return [m.group() for m in CITATION.finditer(line)
            if not any(a <= m.start() and m.end() <= b for a, b in spared)]


def _tracked(root: Path, *scope: str) -> list[str]:
    out = subprocess.run(["git", "ls-files", "-z", "--", *scope], cwd=root, check=True, capture_output=True)
    return [p for p in out.stdout.decode().split("\0") if p]


def _citation_violations(root: Path) -> list[str]:
    lines = [(path, re.compile(pattern)) for path, pattern, _ in CITATION_LINES]
    bad = []
    for path in _tracked(root, *CITATION_SCOPE):
        if any(fnmatch(path, g) for g in (*CITATION_EXCLUDED, *CITATION_PINNED)):
            continue
        try:
            text = (root / path).read_text(encoding="utf-8")
        except (UnicodeDecodeError, FileNotFoundError):
            continue
        for number, line in enumerate(text.splitlines(), 1):
            found = _citations(line)
            if found and not any(p == path and rx.search(line) for p, rx in lines):
                bad.append(f"{path}:{number}: {', '.join(found)}")
    return bad


def test_committed_text_cites_no_issue_or_pull_request_numbers():
    assert _citation_violations(ROOT) == []


def test_citation_pattern_separates_citations_from_lookalikes():
    n = "1" + "234"  # built here so this file holds no literal citation
    for text in (f"(#{n})", f"GH#{n} F1", f"issues/{n}", f"pull/{n}", f"issue {n}", f"Issues {n}", f"PR {n}"):
        assert _citations(text), text
    for text in ("${#var}", "x=${#parts[@]}", "--border: #334155;", "--accent: #0284c7;", "--bg: #000000;",
                 "&#8250;_", "&#9679; &#8230;", "refs/pull/3/merge", "/api/v4/projects/7/issues/5/notes",
                 "repos/synthetic/repository/issues/3/comments", "Verifier PR 3: approve", "#15", "ADR-0012 D3",
                 "[section 3.10](#310-managing-collections--real-world-ingest)"):
        assert not _citations(text), text


def test_spec_models_cite_no_commits():
    # Broken flags and expected violations describe defects in words (tests/specs/__init__.py).
    sha = re.compile(r"\b(?=[0-9a-f]*[a-f])(?=[0-9a-f]*[0-9])[0-9a-f]{7,40}\b")
    bad = [f"{path}:{n}" for path in _tracked(ROOT, "tests/specs/")
           for n, line in enumerate((ROOT / path).read_text(encoding="utf-8").splitlines(), 1) if sha.search(line)]
    assert bad == []


def test_citation_allow_lists_name_tracked_files():
    tracked = _tracked(ROOT)
    for pattern in (*CITATION_PINNED, *(path for path, _, _ in CITATION_LINES)):
        assert any(fnmatch(path, pattern) for path in tracked), pattern
