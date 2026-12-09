"""The project site build (scripts/site_build.py): pages generated from the
repository's own files at build time, the shared shell of the hand-written
pages, and the checker that guards links, assets and loads from other origins."""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from scripts import site_build as sb

ROOT = Path(__file__).resolve().parents[1]
COMMIT_A = "0123456789abcdef0123456789abcdef01234567"
COMMIT_B = "fedcba9876543210fedcba9876543210fedcba98"
DATE = "2026-12-09"
SOURCES = (
    "site",
    "docs/adr",
    "docs/release-notes.md",
    "scripts/airgap/operator_keys.py",
    "scripts/airgap/tunables.py",
    "scripts/airgap/model_config.py",
    "src/mainframe_rag",
    "docs/agent.md",
    "tests/fixtures/openapi-chat-body.json",
)


def _repo_copy(tmp_path: Path) -> Path:
    """The build's inputs only, plus the records the results table names."""
    repo = tmp_path / "repo"
    for rel in SOURCES:
        src, dst = ROOT / rel, repo / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        if src.is_dir():
            shutil.copytree(src, dst, ignore=shutil.ignore_patterns("reference", "__pycache__", *sb.GENERATED))
        else:
            shutil.copyfile(src, dst)
    groups = json.loads((ROOT / sb.RESULTS).read_text(encoding="utf-8"))["groups"]
    for record in sorted({record for group in groups for record in group["records"]}):
        (repo / record).parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(ROOT / record, repo / record)
    return repo


def _build(repo: Path, root: Path, commit: str = COMMIT_A) -> Path:
    sb.build(repo, root, commit, DATE)
    # The Sphinx reference is built after these pages; the checker needs its entry page.
    (root / "reference").mkdir(exist_ok=True)
    (root / "reference" / "index.html").write_text("<!doctype html><title>ref</title>", encoding="utf-8")
    return root


def _fails(repo: Path, tmp_path: Path, message: str) -> None:
    """The build stops with exactly this message and leaves no output behind."""
    root = tmp_path / "out"
    with pytest.raises(sb.SiteError) as caught:
        sb.build(repo, root, COMMIT_A, DATE)
    assert str(caught.value) == message
    assert not root.exists()


def _results(repo: Path, change) -> None:
    path = repo / sb.RESULTS
    data = json.loads(path.read_text(encoding="utf-8"))
    path.write_text(change(data) if callable(change) else change, encoding="utf-8")


def _files(root: Path) -> dict[str, bytes]:
    return {p.relative_to(root).as_posix(): p.read_bytes() for p in sorted(root.rglob("*")) if p.is_file()}


def test_every_decision_record_has_a_status_and_a_decision():
    records = sorted(p.name[:4] for p in (ROOT / "docs/adr").glob("[0-9][0-9][0-9][0-9]-*.md") if p.name[:4] != "0000")
    decisions = sb.read_decisions(ROOT)
    assert [d.number for d in decisions] == records
    for d in decisions:
        assert d.title and d.status and d.decision, d.number
        assert len(d.status) <= 222 and len(d.decision) <= 362, d.number


def test_a_qualified_decision_label_is_read_and_a_proposed_record_does_not_read_as_decided(tmp_path):
    """`- **Decision** (a qualifier, over two lines):` is the same bullet as `- **Decision:**`,
    and the points of a record whose Status opens with "Proposed" are not called decided."""
    repo = tmp_path / "repo"
    (repo / "docs/adr").mkdir(parents=True)
    for number, status, label in (
            ("0001", "Proposed. Two points are decided.", "- **Decision** (each item as built and awaiting a\n  decision unless it says otherwise):"),
            ("0002", "accepted", "- **Decision** (as built):"),
            ("0003", "accepted", "- **Decision:**")):
        (repo / f"docs/adr/{number}-record.md").write_text(
            f"# ADR-{number}: A record\n\n- **Status:** {status}\n{label}\n"
            "  1. **First point** *(as built)*. Its text.\n  2. **Second point.** More text.\n- **Consequences:** none.\n",
            encoding="utf-8")
    one, two, three = sb.read_decisions(repo)
    assert one.decision == "Points: First point; Second point."
    assert two.decision == three.decision == "Decided points: First point; Second point."


def test_two_builds_of_one_commit_are_identical_and_differ_only_by_the_commit(tmp_path):
    repo = _repo_copy(tmp_path)
    first = _files(_build(repo, tmp_path / "one"))
    assert first == _files(_build(repo, tmp_path / "two"))
    other = _files(_build(repo, tmp_path / "three", COMMIT_B))
    assert first.keys() == other.keys()
    for name, data in first.items():
        assert data.replace(COMMIT_A.encode(), b"C").replace(COMMIT_A[:12].encode(), b"C") == \
            other[name].replace(COMMIT_B.encode(), b"C").replace(COMMIT_B[:12].encode(), b"C"), name
    for name in sb.GENERATED:
        assert COMMIT_A[:12] in first[name].decode() and "Generated at build time from" in first[name].decode()


@pytest.mark.parametrize(
    ("remove", "message"),
    [
        ("docs/adr", "docs/adr/ holds no decision records"),
        ("docs/release-notes.md", "docs/release-notes.md is missing"),
        ("scripts/airgap/operator_keys.py", "scripts/airgap/operator_keys.py is missing"),
        ("src/mainframe_rag/agent/app.py", "src/mainframe_rag/agent/app.py is missing"),
        ("tests/fixtures/openapi-chat-body.json", "tests/fixtures/openapi-chat-body.json is missing"),
        ("site/data/results.json", "site/data/results.json is missing"),
    ],
)
def test_a_missing_source_fails_with_a_fixed_message_and_writes_nothing(tmp_path, remove, message):
    repo = _repo_copy(tmp_path)
    target = repo / remove
    if target.is_dir():
        shutil.rmtree(target)
    else:
        target.unlink()
    root = tmp_path / "out"
    with pytest.raises(sb.SiteError) as caught:
        sb.build(repo, root, COMMIT_A, DATE)
    assert str(caught.value) == message
    assert not root.exists()


def test_a_chat_body_that_disagrees_with_the_published_schema_fails(tmp_path):
    repo = _repo_copy(tmp_path)
    fixture = repo / "tests/fixtures/openapi-chat-body.json"
    fixture.write_text(fixture.read_text().replace('"tool_research"', '"renamed_field"'))
    with pytest.raises(sb.SiteError, match="ChatRequest and tests/fixtures/openapi-chat-body.json disagree"):
        sb.read_api(repo)


def test_the_built_site_passes_the_checker_and_cites_no_issue(tmp_path):
    root = _build(_repo_copy(tmp_path), tmp_path / "site")
    problems, weights = sb.check(root)
    assert problems == []
    assert {"index.html", "decisions.html", "settings.html", "api.html", "releases.html"} <= weights.keys()
    for page in root.glob("*.html"):
        text = page.read_text(encoding="utf-8")
        assert not re.search(r"GH#\d|(?<![\w&])#\d{3,}\b|/(?:issues|pull)/\d", text), page.name
        assert "<!-- header:start -->" in text and COMMIT_A[:12] in text, page.name


def test_a_relative_root_and_an_in_place_build_pass_the_checker(tmp_path, monkeypatch):
    """CI runs `build_reference.sh site/reference` from the checkout: the root is the
    relative `site`, the repository's own site directory, stamped in place."""
    repo = _repo_copy(tmp_path)
    monkeypatch.chdir(repo)
    _build(Path("."), Path("site"))
    problems, _ = sb.check(Path("site"))
    assert problems == []
    stamped = (repo / "site" / "index.html").read_text(encoding="utf-8")
    assert COMMIT_A[:12] in stamped and sb.UNSTAMPED not in stamped
    assert all((repo / "site" / name).is_file() for name in sb.GENERATED)


def test_the_settings_page_shows_registry_literals_never_the_environment(tmp_path):
    repo = _repo_copy(tmp_path)
    keys, _ = sb.load_registry(repo)
    env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin")}
    env.update({key.name: f"CANARY{index}X" for index, key in enumerate(keys)})
    root = tmp_path / "site"
    subprocess.run(
        [sys.executable, "-I", str(ROOT / "scripts/site_build.py"), "build", "--repo", str(repo),
         "--root", str(root), "--commit", COMMIT_A, "--date", DATE],
        check=True, env=env, capture_output=True,
    )
    page = (root / "settings.html").read_text(encoding="utf-8")
    assert "CANARY" not in page
    for key in keys:
        assert f'id="{key.name}"' in page
        if key.key_type == "secret-ref" or key.sensitive:
            row = page.split(f'id="{key.name}"', 1)[1].split("</tr>", 1)[0]
            assert "not shown" in row, key.name


def test_hand_written_pages_carry_the_shared_header_and_footer():
    for path in sorted((ROOT / "site").glob("*.html")):
        if path.name in sb.GENERATED:
            continue
        text = path.read_text(encoding="utf-8")
        page = re.search(r'<body data-page="([a-z]+)">', text).group(1)
        assert f"<!-- header:start -->\n{sb.header(page)}\n<!-- header:end -->" in text, path.name
        assert f"<!-- footer:start -->\n{sb.footer(sb.UNSTAMPED)}\n<!-- footer:end -->" in text, path.name


def test_markdown_is_escaped_and_links_point_at_the_build_commit():
    n = "9" + "000"  # built here so this file holds no literal citation
    html = sb.markdown(
        "Text <script>x</script> and [deploy](deploy.md#stage) and [an issue]"
        f"(https://github.com/o/r/issues/{n}).\n\n- one\n  - nested `a<b>`\n",
        "docs/release-notes.md", "abc1234",
    )
    assert "<script>" not in html and "&lt;script&gt;" in html
    assert '<a href="https://github.com/yonatan895/qdrant-pdf-rag/blob/abc1234/docs/deploy.md#stage">deploy</a>' in html
    assert "an issue" in html and "/issues/" not in html
    assert "<ul><li>one\n<ul><li>nested <code>a&lt;b&gt;</code></li></ul></li></ul>" in html


def test_issue_references_are_stripped_from_generated_text():
    n = "9" + "001"  # built here so this file holds no literal citation
    assert sb.strip_refs(f"2026-10-30 GH#{n} Deploy refuses") == "2026-10-30 Deploy refuses"
    assert sb.strip_refs(f"the holdout (#{n}) is exposed") == "the holdout is exposed"
    assert sb.strip_refs(f"for issue #{n}'s last criterion") == "for the last criterion"
    # A parenthesis that holds a reference goes whole, so no empty "()" or dangling text is left.
    assert sb.strip_refs(f"the audit tag (a release that contains `#{n}`). With reads on") == \
        "the audit tag. With reads on"
    assert sb.strip_refs("ADR-0009 section 9 and #/components") == "ADR-0009 section 9 and #/components"


def test_the_checker_reports_remote_loads_missing_assets_and_anchors(tmp_path):
    (tmp_path / "css").mkdir()
    (tmp_path / "css" / "a.css").write_text("@import 'https://cdn.example/x.css'; b { background: url(missing.png); }")
    (tmp_path / "index.html").write_text(
        '<!doctype html><html><head><link rel="stylesheet" href="css/a.css">'
        '<script src="https://cdn.example/x.js"></script></head><body id="top">'
        '<a href="index.html#top">ok</a><a href="#nowhere">bad anchor</a><a href="gone.html">gone</a>'
        '<a href="https://example.org/">navigation is allowed</a><img src="img/none.png" alt=""><p></div></body></html>'
    )
    problems, weights = sb.check(tmp_path)
    joined = "\n".join(problems)
    for expected in ("loads from another origin: https://cdn.example/x.js", "missing asset img/none.png",
                     "missing anchor #nowhere", "broken link gone.html", "not well-formed",
                     "css/a.css: loads from another origin: https://cdn.example/x.css", "css/a.css: missing asset missing.png"):
        assert expected in joined
    assert "example.org" not in joined and "index.html#top" not in joined
    assert weights["index.html"] > 0


def _dump(data: dict) -> str:
    return json.dumps(data)


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ("{", "is not valid JSON"),
        (lambda d: _dump({"groups": {}}), "is not a list of record groups"),
        (lambda d: _dump({"groups": []}), "is empty"),
        (lambda d: _dump({"groups": [{**d["groups"][0], "date": ""}]}), "has a group without date"),
        (lambda d: _dump({"groups": [{**d["groups"][0], "records": []}]}), "has a group without records"),
        (lambda d: _dump({"groups": [{**d["groups"][0], "records": ["docs/records/none.md"]}]}),
         "names a record that is not in the repository"),
        (lambda d: _dump({"groups": [{**d["groups"][0], "rows": []}]}), "has a group without rows"),
        (lambda d: _dump({"groups": [{**d["groups"][0], "rows": ["0.7"]}]}), "has a row that is not an object"),
        (lambda d: _dump({"groups": [{**d["groups"][0], "limits": "one run"}]}),
         "has a group whose limits are not a list of text"),
    ],
)
def test_malformed_results_fail_with_a_fixed_message_and_write_nothing(tmp_path, change, message):
    repo = _repo_copy(tmp_path)
    _results(repo, change)
    _fails(repo, tmp_path, f"{sb.RESULTS} {message}")


def test_the_evaluation_page_without_results_markers_fails(tmp_path):
    repo = _repo_copy(tmp_path)
    page = repo / "site/evaluation.html"
    page.write_text(re.sub(r"<!-- results:start -->.*?<!-- results:end -->", "", page.read_text(encoding="utf-8"),
                           flags=re.DOTALL), encoding="utf-8")
    _fails(repo, tmp_path, "site/evaluation.html has no results markers")
    page.unlink()
    _fails(repo, tmp_path, f"{sb.RESULTS} has nowhere to go: no page holds the results markers")


def test_every_results_group_shows_its_conditions_and_limits(tmp_path):
    root = _build(_repo_copy(tmp_path), tmp_path / "site")
    page = (root / "evaluation.html").read_text(encoding="utf-8")
    for group in json.loads((ROOT / sb.RESULTS).read_text(encoding="utf-8"))["groups"]:
        block = page.split(f'id="{group["id"]}"', 1)[1].split("</section>", 1)[0]
        for fact in ("Date", "Commit", "Set", "Profile", "Venue"):
            assert f"<dt>{fact}</dt>" in block, (group["id"], fact)
        assert all(f"<code>{record}</code>" in block for record in group["records"]), group["id"]
        assert block.count("<li>") == len(group["limits"]) > 0, group["id"]


def test_an_unparsable_application_fails_with_a_fixed_message(tmp_path):
    repo = _repo_copy(tmp_path)
    (repo / sb.APP).write_text("def broken(:\n", encoding="utf-8")
    _fails(repo, tmp_path, f"{sb.APP} cannot be parsed")


@pytest.mark.parametrize("content", ["not json", '{"schemas": {}}'])
def test_a_fixture_without_a_chat_schema_fails(tmp_path, content):
    repo = _repo_copy(tmp_path)
    (repo / sb.FIXTURE).write_text(content, encoding="utf-8")
    _fails(repo, tmp_path, f"{sb.FIXTURE} has no readable ChatRequest schema")


def test_an_undescribed_router_fails(tmp_path):
    repo = _repo_copy(tmp_path)
    app = repo / sb.APP
    app.write_text(app.read_text(encoding="utf-8") + "\napp.include_router(other_router)\n", encoding="utf-8")
    _fails(repo, tmp_path, f"{sb.APP} includes a router the API page does not describe: other_router")


@pytest.mark.parametrize(
    ("old", "new", "message"),
    [
        ("## 1. Endpoints", "## 1. Routes", "docs/agent.md has no section 1. Endpoints"),
        ("No LLM involved.", "No model involved.", "docs/agent.md no longer says the phrase quoted for POST /v1/search"),
        ("- `GET /healthz`", "- `GET /ready`", "docs/agent.md does not describe GET /healthz"),
    ],
)
def test_a_moved_or_reworded_owner_fails(tmp_path, old, new, message):
    repo = _repo_copy(tmp_path)
    doc = repo / "docs/agent.md"
    text = doc.read_text(encoding="utf-8")
    assert old in text
    doc.write_text(text.replace(old, new), encoding="utf-8")
    _fails(repo, tmp_path, message)


def test_the_api_page_has_a_summary_for_every_route_and_names_what_it_leaves_out(tmp_path):
    root = _build(_repo_copy(tmp_path), tmp_path / "site")
    page = (root / "api.html").read_text(encoding="utf-8")
    routes = page.split('<table class="routes', 1)[1].split("</tbody>", 1)[0]
    cells = re.findall(r"</a></td><td>(.*?)</td></tr>", routes)
    assert cells and all(re.sub(r"<[^>]+>", "", cell).strip() for cell in cells)
    assert "Not listed here" in page and "<code>/openapi.json</code>" in page
    assert "<code>/ui</code>" not in page
    routes_found, models, _ = sb.read_api(ROOT)
    assert models["UiFeedbackRequest"][1] == "src/mainframe_rag/feedback/rating.py"
    assert models["UiFeedbackRequest"][0]
    assert "Defined in <code>src/mainframe_rag/feedback/rating.py</code>" in page
    assert len(cells) == len(routes_found)
