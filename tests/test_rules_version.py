"""Extraction-rules versioning: computed, gating both skip layers, failing closed on mismatch."""

import json
from pathlib import Path

import pytest

from mainframe_rag.ingest.inventory import InventoryRecord, should_skip
from mainframe_rag.ingest.qdrant_io import upsert_chunks
from mainframe_rag.ingest.rules_version import (
    extraction_rules_version,
    hash_rule_files,
    rule_module_paths,
)
from tests.helpers_builder import staging_builder  # noqa: F401 — fixture

pytestmark = pytest.mark.usefixtures("staging_builder")


def test_version_is_stable_and_covers_all_payload_producers() -> None:
    v1 = extraction_rules_version()
    assert v1 == extraction_rules_version()
    int(v1, 16)
    names = {p.name for p in rule_module_paths()}
    assert names == {
        "regexes.py", "ibm_pdf.py", "chrome.py", "chunk.py", "classify.py",
        "walk.py", "identity.py", "payload.py", "text_doc.py", "embed_text.py",
    }


RULES_VERSION_PIN = "1a25424d7a378d97"


def test_rules_version_changes_only_deliberately() -> None:
    assert extraction_rules_version() == RULES_VERSION_PIN, (
        "a rule module changed: every stored corpus now needs a re-embed. Revert the "
        "edit or move non-extraction code out of the rule modules; update the pin only "
        "under an approved extraction change."
    )


def _package_imports(path) -> set[str]:
    import ast

    found: set[str] = set()
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.ImportFrom) and node.module and node.module.startswith("mainframe_rag"):
            found.add(node.module)
        elif isinstance(node, ast.Import):
            found.update(a.name for a in node.names if a.name.startswith("mainframe_rag"))
    return found


def test_rule_modules_import_only_rule_modules() -> None:
    import importlib.util

    rules = {p.resolve() for p in rule_module_paths()}
    escapes = []
    for path in sorted(rules):
        for module in sorted(_package_imports(path)):
            spec = importlib.util.find_spec(module)
            origin = spec.origin if spec is not None else None
            if origin is None or Path(origin).resolve() not in rules:
                escapes.append(f"{path.name} imports {module}")
    assert escapes == [], escapes


def test_stored_payload_is_owned_by_a_rule_module(monkeypatch) -> None:
    import inspect
    from types import SimpleNamespace

    from mainframe_rag.ingest import context, payload
    from mainframe_rag.ingest.payload import normalize_context, point_payload

    hashed = {p.resolve() for p in rule_module_paths()}
    assert Path(inspect.getfile(point_payload)).resolve() in hashed
    assert Path(inspect.getfile(normalize_context)).resolve() in hashed
    # context.normalize_context must stay a bare deferred delegation to the hashed recipe:
    # anything else changes stored prefixes without moving rules_v.
    import ast
    import textwrap

    wrapper = ast.parse(textwrap.dedent(inspect.getsource(context.normalize_context))).body[0]
    assert isinstance(wrapper, ast.FunctionDef) and ast.get_docstring(wrapper)
    wrapper.body = wrapper.body[1:]  # the docstring is free text
    delegation = ast.parse(
        "def normalize_context(text: str, max_chars: int) -> str:\n"
        "    from mainframe_rag.ingest import payload\n"
        "    return payload.normalize_context(text, max_chars)\n"
    ).body[0]
    assert ast.dump(wrapper) == ast.dump(delegation)
    client, parsed, chunk = _upsert_one({"c1": "situating gist"})
    seen: list[str] = []

    def recording(text: str, max_chars: int) -> str:
        seen.append(text)
        return normalize_context(text, max_chars)

    monkeypatch.setattr(payload, "normalize_context", recording)
    reply = SimpleNamespace(raise_for_status=lambda: None,
                            json=lambda: {"choices": [{"message": {"content": " via  client "}}]})
    http = SimpleNamespace(post=lambda *a, **k: reply)
    from mainframe_rag.config import Settings

    settings = Settings(_env_file=None, context_llm_base_url="http://ctx.internal/v1", context_llm_model="m")
    llm = context.ContextLLMClient(settings, client=http)
    assert llm.complete([]) == "via client"
    model = SimpleNamespace(model="m", complete=lambda messages: " via  generate ")
    full, _ = context.generate_contexts([chunk], doc_sha256="a" * 64, product=None, version=None,
                                        title="t", client=model, cache={}, max_chars=50)
    assert full == {"c1": "via generate"}
    assert seen == [" via  client ", " via  generate "]
    assert client.points[0].payload == point_payload(
        parsed, chunk, extraction_rules_version(), "situating gist"
    )
    assert client.points[0].payload["context"] == "situating gist"
    assert client.points[0].payload["rules_v"] == extraction_rules_version()


# The embedded string's recipe as it was before it moved into a rule module, kept here so the move
# is proven byte-identical: header (product, version, doc id), title, heading path, the optional
# contextual prefix and the body, empty parts dropped, joined by newlines.
def _embed_text_as_before(product, version, doc_id, title, heading_path, body, context=None) -> str:
    header = " ".join(p for p in (product, version, doc_id) if p)
    return "\n".join(p for p in (header, title, heading_path, context, body) if p)


def test_the_embedded_string_is_owned_by_a_rule_module_and_unchanged_by_the_move(tmp_path) -> None:
    """Old against new through the real parse and chunk step on generated documents (PDF member
    library and manual, Hebrew Markdown, plain-text member): every chunk's string, on both legs
    and with or without a context, is byte-identical to the recipe as it was."""
    import inspect

    from mainframe_rag.ingest import embed, embed_text
    from tests.helpers_generated_documents import generated_documents

    hashed = {p.resolve() for p in rule_module_paths()}
    assert Path(inspect.getfile(embed_text.build_embed_text)).resolve() in hashed
    assert Path(inspect.getfile(embed_text.chunk_embed_text)).resolve() in hashed
    # What embed_batch calls, and the dense string the stored digest covers.
    assert embed.dense_embed_input is embed_text.dense_embed_input
    assert embed.sparse_embed_input is embed_text.sparse_embed_input
    compared = 0
    for parsed, chunks in generated_documents(tmp_path).values():
        for chunk in chunks:
            for context in (None, "", "a situating gist"):
                for product, version in ((parsed.product, parsed.version), (None, None), ("p", None)):
                    assert embed_text.chunk_embed_text(chunk, product, version, parsed.title, context) == (
                        _embed_text_as_before(product, version, chunk.doc_id, parsed.title,
                                              chunk.heading_path, chunk.text, context))
                    compared += 1
    assert compared > 100
    for heading in ("", "H"):
        assert embed_text.build_embed_text(None, "", "D", "", heading, "") == _embed_text_as_before(
            None, "", "D", "", heading, "")


def test_hash_changes_when_rules_change(tmp_path) -> None:
    a = tmp_path / "regexes.py"
    a.write_text("MSG_RE = 1\n")
    h1 = hash_rule_files((a,))
    a.write_text("MSG_RE = 2\n")
    assert hash_rule_files((a,)) != h1
    # The file name is folded in: same bytes under another name differ.
    b = tmp_path / "other.py"
    b.write_text("MSG_RE = 1\n")
    assert hash_rule_files((b,)) != h1


def test_should_skip_gates_on_rules_version() -> None:
    rec = InventoryRecord(path="x.pdf", sha256="a" * 64, status="upserted", rules_version="v1")
    assert should_skip(rec, "a" * 64, rules_version="v1") is True
    assert should_skip(rec, "a" * 64, rules_version="v2") is False
    # Pre-versioning records carry no field and never skip.
    old = InventoryRecord(path="x.pdf", sha256="a" * 64, status="upserted")
    assert should_skip(old, "a" * 64, rules_version="v1") is False
    assert should_skip(rec, "b" * 64, rules_version="v1") is False
    assert should_skip(rec, "a" * 64, rules_version="v1", force_reingest=True) is False
    assert should_skip(rec, "a" * 64, rules_version="v1", force_reingest=False) is True


def test_should_skip_treats_latest_skipped_like_upserted() -> None:
    skipped = InventoryRecord(path="x.pdf", sha256="a" * 64, status="skipped", rules_version="v1")
    upserted = InventoryRecord(path="x.pdf", sha256="a" * 64, status="upserted", rules_version="v1")
    assert should_skip(skipped, "a" * 64, rules_version="v1") is True
    assert should_skip(upserted, "a" * 64, rules_version="v1") is True
    assert should_skip(skipped, "a" * 64, rules_version="v2") is False
    assert should_skip(skipped, "b" * 64, rules_version="v1") is False
    old = InventoryRecord(path="x.pdf", sha256="a" * 64, status="skipped")
    assert should_skip(old, "a" * 64, rules_version="v1") is False
    assert should_skip(skipped, "a" * 64, rules_version="v1", force_reingest=True) is False
    for status in ("pending", "error", "empty", "retired"):
        rec = InventoryRecord(path="x.pdf", sha256="a" * 64, status=status, rules_version="v1")
        assert should_skip(rec, "a" * 64, rules_version="v1") is False
    dry = InventoryRecord(path="x.pdf", sha256="a" * 64, status="dry", rules_version="v1")
    assert should_skip(dry, "a" * 64, rules_version="v1") is False
    assert should_skip(dry, "a" * 64, rules_version="v1", allow_dry=True) is True


def _upsert_one(contexts=None):
    from types import SimpleNamespace

    from mainframe_rag.ingest.ibm_pdf import ParsedDoc

    class FakeClient:
        def __init__(self) -> None:
            self.points: list = []

        def upsert(self, collection, *, points, wait=True):
            self.points.extend(points)
            return SimpleNamespace()

    parsed = ParsedDoc(
        path=Path("x.pdf"), sha256="a" * 64, doc_id="SA22-0000-00", title="t",
        product="p", version="1", vendor="v", page_count=1,
    )
    from mainframe_rag.ingest.chunk import Chunk

    chunk = Chunk(
        chunk_id="c1", doc_id="SA22-0000-00", heading_path="h",
        page_start=0, page_label="1", chunk_type="narrative",
        text="t", message_ids=[], members=[], ordinal=0,
    )
    settings = _settings()
    client = FakeClient()
    upsert_chunks(client, settings, parsed, [chunk], [([0.0] * 8, ([0], [1.0]))], contexts)
    return client, parsed, chunk


def _settings():
    from mainframe_rag.config import Settings

    return Settings(_env_file=None)


def _walked_source_rev(path) -> str:
    from mainframe_rag.ingest.ibm_pdf import parse_pdf
    from mainframe_rag.ingest.identity import source_rev_key

    parsed = parse_pdf(path)
    return source_rev_key(parsed.vendor, parsed.product, parsed.version, parsed.sha256)


def _seed_stale_doc(fake, collection, doc_id, sha, rules_v, source_rev, n=3):
    """Store real points: the fake's seeded sampling marker models only the startup-gate sample."""
    from qdrant_client import models

    fake._points.setdefault(collection, []).extend([
        models.PointStruct(
            id=f"stale-{i}",
            vector={"dense": [0.1] * 256,
                    "bm25": models.SparseVector(indices=[1], values=[1.0])},
            payload={"doc_id": doc_id, "sha256": sha, "source_rev": source_rev,
                     "rules_v": rules_v, "text": f"stale payload {i}"},
        )
        for i in range(n)
    ])


def _main_collection():
    from mainframe_rag.config import Settings as _Settings

    return _Settings(_env_file=None).qdrant_collection


def _seed_current_manifest(fake) -> None:
    """Without a current manifest the preflight refuses before the rules gate is reached."""
    from mainframe_rag.config import Settings as _Settings
    from mainframe_rag.ingest.completion import completion_collection_name
    from mainframe_rag.ingest.representation import write_manifest

    settings = _Settings(_env_file=None, embed_mode="hash")
    write_manifest(
        fake, completion_collection_name(settings), settings,
        extraction_rules_version(),
    )
def test_reingest_flag_reextracts_matching_sha(tmp_path, synthetic_pdf, monkeypatch, capsys):
    from mainframe_rag.ingest import run_ingest
    from mainframe_rag.ingest.ibm_pdf import sha256_file
    from tests.test_run_ingest import _FakeQdrant

    monkeypatch.setenv("EMBED_MODE", "hash")
    monkeypatch.delenv("DENSE_DIM", raising=False)
    fake = _FakeQdrant(stored_sha=sha256_file(synthetic_pdf), stored_rules_v="0123456789abcdef")
    _seed_current_manifest(fake)
    _seed_stale_doc(fake, _main_collection(), "SA22-0000-00",
                    sha256_file(synthetic_pdf), "0123456789abcdef",
                    _walked_source_rev(synthetic_pdf))
    monkeypatch.setattr(run_ingest, "_get_qdrant", lambda settings: fake)
    rc = run_ingest.main([
        "--src", str(synthetic_pdf.parent),
        "--progress", str(tmp_path / "inv.jsonl"), "--workers", "1",
        "--reingest",
    ])
    assert rc == 0
    assert fake.deletes >= 1
    assert fake.upserts, "the doc must be re-upserted, not skipped"
    done = [l for l in capsys.readouterr().err.splitlines() if l.strip().startswith("{")]
    assert any(json.loads(l).get("action") == "done" for l in done)


def test_manifest_records_rules_version(tmp_path, monkeypatch) -> None:
    from mainframe_rag.config import Settings
    from mainframe_rag.manifest import write_run_manifest

    monkeypatch.chdir(tmp_path)
    manifest = write_run_manifest(
        "eval", Settings(_env_file=None, embed_mode="hash"), {"n": 1},
        runs_dir=tmp_path / "runs",
    )
    assert manifest["extraction_rules_version"] == extraction_rules_version()
    line = json.loads((tmp_path / "runs" / "eval_runs.jsonl").read_text().splitlines()[0])
    assert line["extraction_rules_version"] == manifest["extraction_rules_version"]


def test_qdrant_skip_gates_on_rules_version(tmp_path, synthetic_pdf, monkeypatch, capsys) -> None:
    from mainframe_rag.ingest import run_ingest
    from mainframe_rag.ingest.ibm_pdf import sha256_file
    from tests.test_run_ingest import _FakeQdrant

    monkeypatch.setenv("EMBED_MODE", "hash")
    monkeypatch.delenv("DENSE_DIM", raising=False)
    sha = sha256_file(synthetic_pdf)

    # Mixed collection, as an interrupted stamp run leaves it: the startup sample reads current,
    # the doc is rules-stale, and the current manifest lets the rules gate fire.
    fake = _FakeQdrant(stored_sha=sha, stored_rules_v="",
                       sample_rules_v=extraction_rules_version())
    _seed_current_manifest(fake)
    _seed_stale_doc(fake, _main_collection(), "SA22-0000-00", sha, "",
                    _walked_source_rev(synthetic_pdf))
    # A current-rules point from another doc makes the unfiltered startup sample read current.
    _seed_stale_doc(fake, _main_collection(), "OTHER-DOC", "f" * 64,
                    extraction_rules_version(), "|||" + "f" * 64)
    # Order matters: the gate samples the first stored point.
    fake._points[_main_collection()].reverse()
    monkeypatch.setattr(run_ingest, "_get_qdrant", lambda settings: fake)
    assert run_ingest.main([
        "--src", str(synthetic_pdf.parent),
        "--progress", str(tmp_path / "inv.jsonl"), "--workers", "1",
    ]) == 0
    assert fake.deletes >= 1 and fake.upserts, "stale sha-equal doc must re-upsert"
