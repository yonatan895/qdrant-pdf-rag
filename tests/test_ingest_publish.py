"""Alias-publication regressions.

Ingest swaps the alias to a versioned staging generation only after every
document verifies; PublishFake models alias + snapshot semantics.
"""

from __future__ import annotations

import gc
import json
import os
import re
from itertools import permutations
from pathlib import Path
from types import SimpleNamespace

import pytest
from qdrant_client import models

from mainframe_rag.config import Settings
from mainframe_rag.ingest.publish import (
    corpus_fingerprint,
    generation_fingerprint,
    staging_name_for,
    verify_all_complete,
    verify_staging_distribution,
    verify_staging_placement,
)
from tests.helpers_ingest_local import PointStore, parsed_doc
from tests.helpers_ingest_local import settings as _settings

ALIAS = "mainframe_manuals"


@pytest.fixture(autouse=True)
def _parse_in_threads(monkeypatch):
    """Parse in threads: a spawned pool costs ~0.9 s per `run_ingest.main`;
    tests/test_run_ingest.py and tests/test_ingest_robustness.py cover it."""
    from concurrent.futures import ThreadPoolExecutor

    from mainframe_rag.ingest import run_ingest

    monkeypatch.setattr(
        run_ingest, "ProcessPoolExecutor",
        lambda max_workers, mp_context, **_: ThreadPoolExecutor(max_workers=max_workers),
    )


class PublishFake(PointStore):

    def __init__(self, dim: int = 256):
        super().__init__(dim, exists=False)
        self.snapshots: dict[str, dict[str, list]] = {}
        self.fail_swap: str | None = None  # "raise" | "reject"
        self.fail_snapshot = False
        self.fail_recover = False
        self.drop_recovered = 0
        self._snap_counter = 0
        self.alias_calls: list[list] = []

    # -- aliases ------------------------------------------------------
    def update_collection_aliases(self, ops):
        self.alias_calls.append(list(ops))
        if self.fail_swap == "raise":
            raise RuntimeError("injected swap failure")
        if self.fail_swap == "reject":
            return False
        staged: list[tuple] = []
        for op in ops:
            delete = getattr(op, "delete_alias", None)
            create = getattr(op, "create_alias", None)
            if delete is not None:
                if delete.alias_name not in self.aliases:
                    raise RuntimeError(f"alias {delete.alias_name!r} missing")
                staged.append(("delete", delete.alias_name))
            elif create is not None:
                staged.append(("create", create.alias_name, create.collection_name))
            else:
                raise AssertionError(f"unexpected alias op: {op!r}")
        for item in staged:  # atomic: validated first, applied after
            if item[0] == "delete":
                del self.aliases[item[1]]
            else:
                self.aliases[item[1]] = item[2]
        return True

    # -- snapshots -----------------------------------------------------
    def create_snapshot(self, collection, *, wait=True):
        if self.fail_snapshot:
            raise RuntimeError("injected snapshot failure")
        self._snap_counter += 1
        name = f"{collection}-snap{self._snap_counter}.snapshot"
        self.snapshots.setdefault(collection, {})[name] = list(self.collections[collection])
        return SimpleNamespace(name=name)

    def recover_snapshot(self, collection, location, *, priority=None, wait=True):
        if self.fail_recover:
            raise RuntimeError("injected recover failure")
        parts = location.split("/")
        src, snap = parts[-2], parts[-1]
        points = list(self.snapshots[src][snap])
        if self.drop_recovered:
            points = points[self.drop_recovered :]
        self.collections[collection] = points
        return True

    def alias_target_points(self, alias):
        return list(self.collections.get(self.aliases.get(alias, ""), []))


def _publish_env(monkeypatch):
    monkeypatch.delenv("DENSE_QUANTIZATION", raising=False)
    monkeypatch.setenv("EMBED_MODE", "hash")
    monkeypatch.setenv("ALLOW_HASH_MODE", "true")
    monkeypatch.setenv("INGEST_ALIAS_PUBLISH", "true")
    monkeypatch.delenv("DENSE_DIM", raising=False)


def _build_doc(directory: Path, stem: str) -> Path:
    from scripts.make_synthetic_pdf import build

    out = directory / f"{stem}.pdf"
    build(out)
    return out


def _run_main(monkeypatch, corpus: Path, progress: Path, *extra: str) -> int:
    from mainframe_rag.ingest import run_ingest

    return run_ingest.main(
        ["--src", str(corpus), "--progress", str(progress), "--workers", "1", *extra]
    )


def _fresh_publish(tmp_path, monkeypatch, store=None):
    """Publication harness: hash env, storage double, empty corpus, inventory
    path. Returns (fake, corpus, progress); a test may pre-seed the store."""
    from mainframe_rag.ingest import run_ingest

    _publish_env(monkeypatch)
    fake = store if store is not None else PublishFake()
    monkeypatch.setattr(run_ingest, "_get_qdrant", lambda settings: fake)
    corpus = tmp_path / "corpus"
    corpus.mkdir()
    return fake, corpus, tmp_path / "inv.jsonl"


def _gen_collections(fake: PublishFake) -> list[str]:
    return sorted(n for n in fake.collections if "__gen" in n and not n.endswith("__completions"))


def _published_one(tmp_path, monkeypatch, store=None):
    fake, corpus, progress = _fresh_publish(tmp_path, monkeypatch, store=store)
    _build_doc_with_id(corpus, "doc_a", DOC_A)
    assert _run_main(monkeypatch, corpus, progress) == 0
    return fake, corpus, progress


def _published_pair(tmp_path, monkeypatch):
    fake, corpus, progress = _fresh_publish(tmp_path, monkeypatch)
    _two_doc_corpus(corpus)
    assert _run_main(monkeypatch, corpus, progress) == 0
    return fake, corpus, progress


def test_publish_lock_for_a_renamed_alias_also_takes_the_legacy_lock_and_refuses_legacy_state(tmp_path):
    """An older release locks `publish-<sanitized>.lock` and records
    `publish-<sanitized>.json`; the old writer is excluded by that lock. A charset
    alias keeps one lock file with its unchanged name."""
    import fcntl

    from mainframe_rag.ingest.completion import acquire_publish_lock, release_run_lock

    progress = tmp_path / "inv.jsonl"
    legacy_lock = tmp_path / "publish-a_b.lock"
    with open(legacy_lock, "w") as old_holder:
        fcntl.flock(old_holder.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        with pytest.raises(RuntimeError, match="another publish"):
            acquire_publish_lock(progress, "a b")
    handle = acquire_publish_lock(progress, "a b")
    with open(legacy_lock, "w") as other, pytest.raises(OSError):
        fcntl.flock(other.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    release_run_lock(handle)
    with open(legacy_lock, "w") as other:
        fcntl.flock(other.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)

    (tmp_path / "publish-a_b.json").write_text("{}")
    with pytest.raises(RuntimeError, match="legacy publish state"):
        acquire_publish_lock(progress, "a b")

    plain = tmp_path / "plain"
    plain_progress = plain / "inv.jsonl"
    release_run_lock(acquire_publish_lock(plain_progress, ALIAS))
    assert sorted(p.name for p in plain.glob("publish-*")) == [f"publish-{ALIAS}.lock"]


def test_aliases_that_sanitize_to_one_lock_name_do_not_share_publish_state(tmp_path):
    """`a b` and `a_b` sanitize to one lock stem yet get their own lock and sidecar; a
    plain alias keeps its existing file names."""
    from mainframe_rag.ingest.completion import publish_lock_path
    from mainframe_rag.ingest.publish import (
        publish_state_path,
        read_publish_state,
        write_publish_state,
    )

    progress = tmp_path / "inv.jsonl"
    assert publish_lock_path(progress, ALIAS) == tmp_path / f"publish-{ALIAS}.lock"
    assert publish_state_path(progress, ALIAS) == tmp_path / f"publish-{ALIAS}.json"
    assert publish_lock_path(progress, "a b") != publish_lock_path(progress, "a_b")
    assert publish_state_path(progress, "a b") != publish_state_path(progress, "a_b")
    write_publish_state(progress, "a b", "staging-1", "g" * 16, "c" * 12)
    assert read_publish_state(progress, "a_b") is None
    assert read_publish_state(progress, "a b")["staging"] == "staging-1"


# ---------------------------------------------------------------- naming
def test_publication_identity_addresses_distinct_generations():
    from mainframe_rag.ingest.rules_version import extraction_rules_version

    name = staging_name_for(ALIAS, "a" * 16, "b" * 12)
    assert re.fullmatch(r"mainframe_manuals__gen[0-9a-f]{28}", name)
    assert staging_name_for(ALIAS, "a" * 16, "b" * 12) == name
    assert staging_name_for(ALIAS, "c" * 16, "b" * 12) != name

    entries = [("b.pdf", "1" * 64), ("a.pdf", "2" * 64)]
    assert corpus_fingerprint(entries) == corpus_fingerprint(list(reversed(entries)))
    assert corpus_fingerprint(entries) != corpus_fingerprint([("a.pdf", "2" * 64)])
    assert re.fullmatch(r"[0-9a-f]{12}", corpus_fingerprint(entries))

    settings = _settings()
    rules_v = extraction_rules_version()
    base = generation_fingerprint(settings, rules_v, "||")
    assert generation_fingerprint(settings, rules_v, "||") == base
    assert generation_fingerprint(settings, rules_v, "|Solaris|") != base
    assert generation_fingerprint(settings, "0" * 16, "||") != base
    # The operator revision addresses a distinct staging
    # generation, so a revision-only change can never reconverge live.
    assert generation_fingerprint(_settings(embed_model_revision="rev-2"), rules_v, "||") != base
    assert generation_fingerprint(_settings(dense_query_prefix="OTHER:"), rules_v, "||") == base


# ---------------------------------------------------------------- publish
def test_first_publish_creates_alias_and_clean_rerun_is_noop(tmp_path, monkeypatch):

    fake, corpus, progress = _fresh_publish(tmp_path, monkeypatch)
    _build_doc(corpus, "SA22-0000-00_first")
    assert _run_main(monkeypatch, corpus, progress) == 0

    gens = _gen_collections(fake)
    assert len(gens) == 1, f"one staging generation expected, got {gens}"
    assert fake.aliases.get(ALIAS) == gens[0]
    assert gens[0] != ALIAS
    points = fake.alias_target_points(ALIAS)
    assert points, "alias must serve the published generation"
    assert {p.payload["doc_id"] for p in points} == {"SA22-0000-00"}
    assert f"{gens[0]}__completions" in fake.collections

    n_collections = len(fake.collections)
    assert _run_main(monkeypatch, corpus, progress) == 0
    assert fake.aliases[ALIAS] == gens[0], "steady state must not flip the alias"
    assert len(fake.collections) == n_collections, "no new staging on a clean rerun"

    # A named staging generation is cloned from live, not rebuilt: live's
    # contract is re-keyed into the clone.
    from mainframe_rag.ingest.publish import ensure_staging
    from mainframe_rag.ingest.representation import read_manifest

    candidate = "mainframe_manuals__gen00112233445566778899"
    assert ensure_staging(fake, _settings(), _staging_settings(candidate), gens[0]) == "cloned"
    assert read_manifest(fake, f"{candidate}__completions") is not None


def test_refresh_publishes_new_generation_keeps_old_and_rolls_back(tmp_path, monkeypatch):
    from mainframe_rag.ingest.qdrant_io import swap_alias_to
    from mainframe_rag.ingest.representation import read_manifest

    fake, corpus, progress = _fresh_publish(tmp_path, monkeypatch)
    _build_doc(corpus, "SA22-0000-00_first")
    assert _run_main(monkeypatch, corpus, progress) == 0
    gen1 = fake.aliases[ALIAS]

    _build_doc(corpus, "SA22-0000-01_second")
    assert _run_main(monkeypatch, corpus, progress) == 0
    gen2 = fake.aliases[ALIAS]
    assert gen2 != gen1, "changed corpus must address a new generation"
    live_docs = {p.payload["doc_id"] for p in fake.alias_target_points(ALIAS)}
    assert live_docs == {"SA22-0000-00", "SA22-0000-01"}
    assert gen1 in fake.collections
    assert {p.payload["doc_id"] for p in fake.collections[gen1]} == {"SA22-0000-00"}
    assert f"{gen1}__completions" in fake.collections
    # The new staging inherited live's contract through the clone + re-key:
    # the fake honors the real retrieve projection default,
    # so this passes only because rekey_manifest requests vectors explicitly.
    assert read_manifest(fake, f"{gen2}__completions") is not None

    # Operator rollback: re-point the alias at the kept previous generation.
    swap_alias_to(fake, _settings(), gen1, gen2)
    assert fake.aliases[ALIAS] == gen1
    assert {p.payload["doc_id"] for p in fake.alias_target_points(ALIAS)} == {"SA22-0000-00"}


def _staging_settings(collection: str) -> Settings:
    return _settings(qdrant_collection=collection)


def test_incomplete_staging_metadata_is_repaired_or_refused_never_published(tmp_path, monkeypatch):
    """A crash after the data clone or before the re-key is repaired by re-transferring
    live's contract; a source without its manifest vector fails loudly."""
    from mainframe_rag.ingest import run_ingest
    from mainframe_rag.ingest.publish import ensure_staging
    from mainframe_rag.ingest.representation import read_manifest

    class _NoVectorStore(PublishFake):
        omit_vectors = False

        def retrieve(self, collection, ids, *, with_payload=True, with_vectors=False):
            if not self.omit_vectors:
                return super().retrieve(collection, ids, with_payload=with_payload, with_vectors=with_vectors)
            wanted = {str(i) for i in ids}
            return [
                SimpleNamespace(id=p.id, payload=p.payload, vector=None)
                for p in self.collections.get(self._physical(collection), [])
                if str(p.id) in wanted
            ]

    _publish_env(monkeypatch)
    fake = _NoVectorStore()
    monkeypatch.setattr(run_ingest, "_get_qdrant", lambda settings: fake)
    corpus = tmp_path / "corpus"
    corpus.mkdir()
    _build_doc(corpus, "SA22-0000-00_first")
    assert _run_main(monkeypatch, corpus, tmp_path / "inv.jsonl") == 0
    live = fake.aliases[ALIAS]
    live_points = list(fake.collections[live])
    live_completions = list(fake.collections[f"{live}__completions"])
    contract = read_manifest(fake, f"{live}__completions")
    assert contract is not None

    def assert_live_untouched():
        assert fake.aliases[ALIAS] == live, "preparation never moves the alias"
        assert fake.collections[live] == live_points, "live data untouched"
        assert fake.collections[f"{live}__completions"] == live_completions, "live metadata untouched"

    # Crash after the data clone but before the completions clone.
    staging = "mainframe_manuals__genDEADBEEF0123456789ab"
    fake.collections[staging] = list(live_points)
    assert ensure_staging(fake, _settings(), _staging_settings(staging), live) == "repaired"
    assert read_manifest(fake, f"{staging}__completions") == contract
    assert_live_untouched()

    # Metadata cloned but the re-key never ran: the copied manifest point still
    # carries the live id, so staging reads no manifest until it is re-keyed.
    staging = "mainframe_manuals__genFEDCBA9876543210abcd"
    fake.collections[staging] = list(live_points)
    fake.collections[f"{staging}__completions"] = list(live_completions)
    assert ensure_staging(fake, _settings(), _staging_settings(staging), live) == "repaired"
    assert read_manifest(fake, f"{staging}__completions") == contract
    assert_live_untouched()

    # A source that cannot yield its manifest vector fails preparation.
    fake.omit_vectors = True
    with pytest.raises(RuntimeError, match="staging metadata transfer failed"):
        ensure_staging(
            fake, _settings(), _staging_settings("mainframe_manuals__gen00112233445566778899"), live
        )
    assert_live_untouched()


def test_swap_rejection_raises_without_applying(monkeypatch):
    from mainframe_rag.ingest import run_ingest
    from mainframe_rag.ingest.qdrant_io import swap_alias_to

    _publish_env(monkeypatch)
    fake = PublishFake()
    monkeypatch.setattr(run_ingest, "_get_qdrant", lambda settings: fake)
    fake.collections["g1"] = []
    fake.aliases[ALIAS] = "g1"
    fake.fail_swap = "reject"
    with pytest.raises(RuntimeError, match="rejected"):
        swap_alias_to(fake, _settings(), "g2", "g1")
    assert fake.aliases[ALIAS] == "g1"


def test_swap_refuses_when_the_alias_left_its_predecessor(monkeypatch):
    """The alias is re-read right before the atomic call; no alias operation is sent."""
    from mainframe_rag.ingest.qdrant_io import swap_alias_to

    fake = PublishFake()
    for name in ("g1", "g2", "g3"):
        fake.collections[name] = []
    fake.aliases[ALIAS] = "g3"
    with pytest.raises(RuntimeError, match="moved during publication"):
        swap_alias_to(fake, _settings(), "g2", "g1")
    with pytest.raises(RuntimeError, match="moved during publication"):
        swap_alias_to(fake, _settings(), "g2", None)
    assert fake.aliases[ALIAS] == "g3"
    assert fake.alias_calls == []




class _CreateRejectingFake(PublishFake):
    """Rejects, atomically per call like the server, any alias call that links
    `reject_target`; delete-only calls apply, so a split delete-then-create strands
    the alias."""

    reject_target = "g2"

    def update_collection_aliases(self, ops):
        for op in ops:
            create = getattr(op, "create_alias", None)
            if create is not None and create.collection_name == self.reject_target:
                self.alias_calls.append(list(ops))
                raise RuntimeError("injected create-half rejection")
        return super().update_collection_aliases(ops)


def test_alias_swap_is_one_atomic_call_old_alias_serves_when_create_is_rejected(monkeypatch):
    """Delete+create ride one alias call; refusing the create half
    leaves the previous generation serving, never a missing alias."""
    from mainframe_rag.ingest.qdrant_io import swap_alias_to

    fake = _CreateRejectingFake()
    fake.collections["g1"] = []
    fake.collections["g2"] = []
    fake.aliases[ALIAS] = "g1"
    with pytest.raises(RuntimeError, match="create-half rejection"):
        swap_alias_to(fake, _settings(), "g2", "g1")
    assert fake.aliases.get(ALIAS) == "g1", "alias must still serve the old generation"
    assert len(fake.alias_calls) == 1
    kinds = sorted(
        "delete" if getattr(op, "delete_alias", None) is not None else "create"
        for op in fake.alias_calls[0]
    )
    assert kinds == ["create", "delete"], "delete and create travel in the same call"


def test_failed_safety_snapshot_refuses_cutover_and_keeps_old_alias(monkeypatch):
    """No alias operation is sent."""
    from mainframe_rag.ingest.qdrant_io import swap_alias_to

    fake = PublishFake()
    fake.collections["g1"] = []
    fake.collections["g2"] = []
    fake.aliases[ALIAS] = "g1"
    fake.fail_snapshot = True
    with pytest.raises(RuntimeError, match="snapshot failure"):
        swap_alias_to(fake, _settings(), "g2", "g1")
    assert fake.aliases[ALIAS] == "g1"
    assert fake.alias_calls == [], "no alias operation after a failed snapshot"

    fake.fail_snapshot = False
    summary = swap_alias_to(fake, _settings(), "g2", "g1")
    assert fake.aliases[ALIAS] == "g2" and summary["safety_snapshot"]


@pytest.mark.parametrize("which", [0, 1])
def test_existing_immutable_build_alias_is_never_rebound(which):
    """Data and completions build aliases alike are refused before any write."""
    import uuid

    from mainframe_rag.ingest.build import build_aliases
    from mainframe_rag.ingest.qdrant_io import swap_alias_to

    build_id = str(uuid.uuid4())
    fake = PublishFake()
    for name in ("g1", "g2", "elsewhere"):
        fake.collections[name] = []
    fake.aliases[ALIAS] = "g1"
    victim = build_aliases(ALIAS, build_id)[which]
    fake.aliases[victim] = "elsewhere"
    with pytest.raises(RuntimeError, match="immutable build alias already exists"):
        swap_alias_to(fake, _settings(), "g2", "g1", build_id=build_id)
    assert fake.aliases[victim] == "elsewhere"
    assert fake.aliases[ALIAS] == "g1"
    assert fake.alias_calls == []
    assert fake.snapshots == {}, "refusal precedes the safety snapshot"


@pytest.mark.parametrize("case", ["limit", "empty-corpus", "revision-collision"])
def test_publish_refusals_precede_any_allocation(tmp_path, monkeypatch, case):
    from scripts.make_synthetic_pdf import build as make_pdf


    fake, corpus, _progress = _fresh_publish(tmp_path, monkeypatch)
    extra: tuple[str, ...] = ()
    if case == "limit":
        _build_doc(corpus, "SA22-0000-00_first")
        extra, match = ("--limit", "1"), "refuses --limit"
    elif case == "empty-corpus":
        match = "empty corpus"
    else:
        # Two distinct byte-streams sharing one printed doc_id.
        for sub, title in (("a", "Edition one"), ("b", "Edition two")):
            (corpus / sub).mkdir()
            make_pdf(corpus / sub / "dup.pdf", doc_id="SA22-0000-00", title=title)
        match = "revision collision"
    with pytest.raises(RuntimeError, match=match):
        _run_main(monkeypatch, corpus, tmp_path / "inv.jsonl", *extra)
    assert fake.aliases == {}
    assert not any("__gen" in c for c in fake.collections)


def test_verify_failure_blocks_swap(tmp_path, monkeypatch):
    from mainframe_rag.ingest import run_ingest

    _publish_env(monkeypatch)
    fake = PublishFake()
    monkeypatch.setattr(run_ingest, "_get_qdrant", lambda settings: fake)
    monkeypatch.setattr(run_ingest, "verify_all_complete", lambda *a, **k: ["ghost.pdf"])
    corpus = tmp_path / "corpus"
    corpus.mkdir()
    _build_doc(corpus, "SA22-0000-00_first")
    with pytest.raises(RuntimeError, match="alias untouched"):
        _run_main(monkeypatch, corpus, tmp_path / "inv.jsonl")
    assert fake.aliases == {}, "unverified staging never swaps"


def test_verify_all_complete_matrix(monkeypatch):
    from mainframe_rag.ingest import run_ingest
    from mainframe_rag.ingest.identity import source_rev_key
    from mainframe_rag.ingest.inventory import InventoryRecord
    from mainframe_rag.ingest.representation import STATE_COMMITTED, write_manifest
    from mainframe_rag.ingest.rules_version import extraction_rules_version
    from mainframe_rag.ingest.run_ingest import _DocLocks, _upsert_one
    from tests.test_ingest_completion import _chunks, _vectors

    _publish_env(monkeypatch)
    fake = PublishFake()
    monkeypatch.setattr(run_ingest, "_get_qdrant", lambda s: fake)

    rules_v = extraction_rules_version()
    staging = _settings(qdrant_collection="stg", batch_size=16)
    write_manifest(fake, "stg__completions", staging, rules_v, state=STATE_COMMITTED)
    fake.collections["stg"] = []
    chunks = _chunks(doc_id="D1", n=3)
    _upsert_one(
        parsed_doc("D1", "a" * 64),
        chunks,
        _vectors(3),
        staging,
        _DocLocks(),
        None,
        False,
        src_labels="||",
    )

    inv: dict[str, InventoryRecord] = {
        "ok.pdf": InventoryRecord(
            path="ok.pdf",
            sha256="a" * 64,
            doc_id="D1",
            status="upserted",
            rules_version=rules_v,
            source_rev=source_rev_key("v", "p", "1", "a" * 64),
        ),
        "missing.pdf": InventoryRecord(
            path="missing.pdf",
            sha256="b" * 64,
            doc_id="D2",
            status="upserted",
            rules_version=rules_v,
        ),
        "stale.pdf": InventoryRecord(
            path="stale.pdf",
            sha256="c" * 64,
            doc_id="D1",
            status="upserted",
            rules_version="0" * 16,
        ),
        "err.pdf": InventoryRecord(
            path="err.pdf", sha256="d" * 64, doc_id="D3", status="error", rules_version=rules_v
        ),
        # Legacy record: matching content and generation, but no revision
        # stamp — publication cannot prove which revision, so it blocks.
        "legacy.pdf": InventoryRecord(
            path="legacy.pdf",
            sha256="a" * 64,
            doc_id="D1",
            status="upserted",
            rules_version=rules_v,
        ),
    }
    inv["unstored.pdf"] = InventoryRecord(
        path="unstored.pdf",
        sha256="f" * 64,
        doc_id="D4",
        status="upserted",
        rules_version=rules_v,
        source_rev=source_rev_key("v", "p", "1", "f" * 64),
    )
    problems = verify_all_complete(
        fake,
        staging,
        [
            ("unstored.pdf", "f" * 64),
            ("ok.pdf", "a" * 64),
            ("missing.pdf", "b" * 64),
            ("stale.pdf", "c" * 64),
            ("err.pdf", "d" * 64),
            ("ghost.pdf", "e" * 64),
            ("legacy.pdf", "a" * 64),
        ],
        inv,
        rules_v,
        "||",
    )
    assert sorted(problems) == [
        "err.pdf", "ghost.pdf", "legacy.pdf", "missing.pdf", "stale.pdf", "unstored.pdf",
    ]


def _seed_manifest_point(fake, staging, **payload):
    from mainframe_rag.ingest.representation import manifest_point_id

    completions = f"{staging.qdrant_collection}__completions"
    fake.collections[completions] = [
        SimpleNamespace(id=manifest_point_id(completions), payload=payload)
    ]


@pytest.mark.parametrize(
    "case",
    ["missing", "wrong-record-type", "manifest-not-dict", "manifest-bad-schema", "state-not-string",
     "retrieve-raises"],
)
def test_verify_all_complete_refuses_unreadable_manifest_on_populated_staging(case):
    from mainframe_rag.ingest.representation import STATE_COMMITTED, build_manifest
    from mainframe_rag.ingest.rules_version import extraction_rules_version

    fake = PublishFake()
    staging = _settings(qdrant_collection="stg-unreadable")
    rules_v = extraction_rules_version()
    good = build_manifest(staging, rules_v).model_dump(mode="json")
    record = {"record_type": "representation-manifest", "manifest": good, "state": STATE_COMMITTED}
    if case == "wrong-record-type":
        _seed_manifest_point(fake, staging, **{**record, "record_type": "completion-marker"})
    elif case == "manifest-not-dict":
        _seed_manifest_point(fake, staging, **{**record, "manifest": "not a dict"})
    elif case == "manifest-bad-schema":
        _seed_manifest_point(fake, staging, **{**record, "manifest": {"bad": "schema"}})
    elif case == "state-not-string":
        _seed_manifest_point(fake, staging, **{**record, "state": 123})
    elif case == "retrieve-raises":
        fake.collections["stg-unreadable__completions"] = []

        def exploding(*args, **kwargs):
            raise RuntimeError("Database connection timed out")

        fake.retrieve = exploding
    problems = verify_all_complete(fake, staging, [("doc.pdf", "a" * 64)], {}, rules_v, "||")
    assert "stg-unreadable: missing or unreadable metadata manifest" in problems
    if case == "missing":
        # Empty bootstrap (no walked documents) is the one permitted absence.
        assert verify_all_complete(fake, staging, [], {}, rules_v, "||") == []


@pytest.mark.parametrize("state", ["pending", "COMMITTED"])
def test_verify_all_complete_refuses_a_non_committed_contract(state):
    """Publication certifies a committed generation, never an unfinished
    re-embed; the comparison is exact (no case folding), and
    the block holds even with nothing walked."""
    from mainframe_rag.ingest.representation import write_manifest
    from mainframe_rag.ingest.rules_version import extraction_rules_version

    rules_v = extraction_rules_version()
    fake = PublishFake()
    staging = _settings(qdrant_collection="stg-states")
    write_manifest(fake, "stg-states__completions", staging, rules_v, state=state)
    problems = verify_all_complete(fake, staging, [("doc.pdf", "a" * 64)], {}, rules_v, "||")
    assert f"stg-states: contract {state!r}" in problems
    assert verify_all_complete(fake, staging, [], {}, rules_v, "||") == [f"stg-states: contract {state!r}"]


@pytest.mark.parametrize(
    ("settings_kw", "manifest_kw", "fields"),
    [
        ({}, {"rules": "old_rules_v_1234"}, "extraction_rules"),
        (
            {"bm25_model": "bm25_v1", "bm25_weights_revision": "rev1"},
            {"bm25_model": "bm25_v2", "bm25_weights_revision": "rev2"},
            "sparse_model, sparse_weights_revision",
        ),
        (
            {"embed_mode": "vllm", "embed_model": "model-a", "embed_model_revision": "rev1", "dense_dim": 512},
            {"embed_model": "model-b", "dense_dim": 768, "rules": "other_rules_v"},
            "extraction_rules, embed_model, dense_dim",
        ),
    ],
)
def test_verify_all_complete_refuses_representation_drift(settings_kw, manifest_kw, fields):
    """The refusal names each drifted re-embed coordinate."""
    from mainframe_rag.ingest.representation import write_manifest
    from mainframe_rag.ingest.rules_version import extraction_rules_version

    rules_v = extraction_rules_version()
    fake = PublishFake()
    staging = _settings(qdrant_collection="stg-drift", **settings_kw)
    manifest_kw = dict(manifest_kw)
    rules = manifest_kw.pop("rules", rules_v)
    write_manifest(
        fake, "stg-drift__completions", staging.model_copy(update=manifest_kw), rules, state="committed"
    )
    problems = verify_all_complete(fake, staging, [("doc.pdf", "a" * 64)], {}, rules_v, "||")
    assert any(f"stg-drift: representation drift on {fields}" in p for p in problems)


def test_verify_all_complete_ignores_record_only_prefix_drift():
    from mainframe_rag.ingest.representation import write_manifest
    from mainframe_rag.ingest.rules_version import extraction_rules_version

    rules_v = extraction_rules_version()
    fake = PublishFake()
    staging = _settings(qdrant_collection="stg-record-only", dense_query_prefix="PREFIX_A: ")
    write_manifest(
        fake, "stg-record-only__completions",
        staging.model_copy(update={"dense_query_prefix": "PREFIX_B: "}), rules_v, state="committed",
    )
    assert verify_all_complete(fake, staging, [], {}, rules_v, "||") == []


def test_dangling_alias_publishes_fresh(tmp_path, monkeypatch):
    from mainframe_rag.ingest import run_ingest

    _publish_env(monkeypatch)
    fake = PublishFake()
    monkeypatch.setattr(run_ingest, "_get_qdrant", lambda settings: fake)
    fake.aliases[ALIAS] = "ghost-collection"
    corpus = tmp_path / "corpus"
    corpus.mkdir()
    _build_doc(corpus, "SA22-0000-00_first")
    assert _run_main(monkeypatch, corpus, tmp_path / "inv.jsonl") == 0
    gen = fake.aliases[ALIAS]
    assert gen != "ghost-collection" and gen in fake.collections
    assert {p.payload["doc_id"] for p in fake.alias_target_points(ALIAS)} == {"SA22-0000-00"}


def _live_manifest_revision(fake, live):
    from mainframe_rag.ingest.representation import read_manifest

    return read_manifest(fake, f"{live}__completions")


def test_publish_force_same_contract_repairs_distinct_generation(tmp_path, monkeypatch):
    """A forced same-contract rebuild never mutates the serving generation: `--reingest` builds a
    distinct resumable repair generation and swaps; the old physical keeps its points and manifest
    for rollback, with no self-swap snapshot."""
    from mainframe_rag.ingest.completion import completion_collection_for
    from mainframe_rag.ingest.representation import read_manifest_record

    fake, corpus, progress = _published_one(tmp_path, monkeypatch)
    live = fake.aliases[ALIAS]
    points_before = [(p.id, dict(p.payload or {})) for p in fake.collections[live]]
    manifest_before = read_manifest_record(fake, completion_collection_for(live))

    assert _run_main(monkeypatch, corpus, progress, "--reingest") == 0
    repaired = fake.aliases[ALIAS]
    assert repaired != live, "a forced repair must publish a distinct generation"
    assert repaired.endswith("_1"), f"expected a resumable repair build, got {repaired}"
    assert [(p.id, dict(p.payload or {})) for p in fake.collections[live]] == points_before, (
        "the serving generation must be byte-identical after a repair"
    )
    assert read_manifest_record(fake, completion_collection_for(live)) == manifest_before, (
        "the old generation keeps its own contract for rollback"
    )
    assert fake.snapshots.get(live), "superseded generation keeps a safety snapshot"
    assert {p.payload["doc_id"] for p in fake.alias_target_points(ALIAS)} == {DOC_A}


def test_forced_repair_never_touches_live_during_build(tmp_path, monkeypatch):
    """While the repair builds, the alias, live points and serving gate stay on the
    original generation; only the post-verify swap moves the alias."""
    import asyncio

    from mainframe_rag.ingest import run_ingest
    from mainframe_rag.ingest.representation import resolve_serving_generation
    from mainframe_rag.ingest.rules_version import extraction_rules_version
    from mainframe_rag.ports import AsyncReaderAdapter

    fake, corpus, progress = _published_one(tmp_path, monkeypatch)
    live = fake.aliases[ALIAS]
    live_points = [p.id for p in fake.collections[live]]

    observed: dict = {}
    real_inner = run_ingest._run_impl

    def observing_inner(*args, **kwargs):
        if kwargs.get("staging") is None:
            return real_inner(*args, **kwargs)
        observed["alias_target"] = fake.aliases[ALIAS]
        observed["live_points"] = [p.id for p in fake.collections[live]]
        observed["reader"] = asyncio.run(
            resolve_serving_generation(
                AsyncReaderAdapter(fake), _settings(qdrant_collection=ALIAS),
                extraction_rules_version(),
            )
        )
        return real_inner(*args, **kwargs)

    monkeypatch.setattr(run_ingest, "_run_impl", observing_inner)
    assert _run_main(monkeypatch, corpus, progress, "--reingest") == 0
    assert observed["alias_target"] == live, "the alias never moves before the verified swap"
    assert observed["live_points"] == live_points, "the live physical is not mutated mid-build"
    physical, outcome, _ = observed["reader"]
    assert (physical, outcome) == (live, "compatible"), (
        "an active reader keeps a validated compatible generation during the repair"
    )
    assert fake.aliases[ALIAS] != live, "the repair swapped only after verification"


def test_interrupted_same_contract_repair_resumes_recorded_build(tmp_path, monkeypatch):
    """A crash mid-repair resumes the recorded repair generation (distinct
    from live) instead of allocating another suffix; live stays unchanged
    throughout."""
    import json

    from mainframe_rag.ingest import run_ingest
    from mainframe_rag.ingest.publish import publish_state_path

    fake, corpus, progress = _published_one(tmp_path, monkeypatch)
    live = fake.aliases[ALIAS]
    points_before = [(p.id, dict(p.payload or {})) for p in fake.collections[live]]

    real_inner = run_ingest._run_impl

    def dying_inner(*args, **kwargs):
        if kwargs.get("staging") is None:
            return real_inner(*args, **kwargs)
        raise RuntimeError("injected mid-repair crash")

    monkeypatch.setattr(run_ingest, "_run_impl", dying_inner)
    with pytest.raises(RuntimeError, match="injected mid-repair crash"):
        _run_main(monkeypatch, corpus, progress, "--reingest")
    assert fake.aliases[ALIAS] == live
    state_path = publish_state_path(progress, ALIAS)
    staging = json.loads(state_path.read_text())["staging"]
    assert staging.endswith("_1") and staging in fake.collections
    assert [(p.id, dict(p.payload or {})) for p in fake.collections[live]] == points_before

    monkeypatch.setattr(run_ingest, "_run_impl", real_inner)
    assert _run_main(monkeypatch, corpus, progress, "--reingest") == 0
    assert fake.aliases[ALIAS] == staging
    assert not state_path.exists()
    assert _gen_collections(fake) == sorted([live, staging])


def _live_form_store(live_form: str):
    """The store double of the upgrade-path tests: one whose live form reads unknown (no
    quantization in the reported config) or one that reports INT8 as the server does; with the
    dense quantization key unset both take the same path."""
    return None if live_form == "unknown" else _QuantizationFake()


@pytest.mark.parametrize("live_form", ["unknown", "scalar_int8"])
def test_a_held_build_stops_before_the_switch_and_the_run_without_the_hold_switches(tmp_path, monkeypatch, live_form):
    """INGEST_HOLD_BEFORE_SWITCH: the build is sealed and stays recorded, and nothing that
    serves moves (alias, live points, no safety snapshot); a second held run builds nothing;
    the same run without the hold builds nothing either, snapshots live and switches to
    exactly the held content."""
    import json

    from mainframe_rag.ingest import run_ingest
    from mainframe_rag.ingest.publish import publish_state_path

    fake, corpus, progress = _published_one(tmp_path, monkeypatch, store=_live_form_store(live_form))
    live = fake.aliases[ALIAS]
    points_before = [(p.id, dict(p.payload or {})) for p in fake.collections[live]]
    builds: list[str] = []
    real_inner = run_ingest._run_impl

    def counting_inner(*args, **kwargs):
        if kwargs.get("staging") is not None:
            builds.append(kwargs["staging"].staging)
        return real_inner(*args, **kwargs)

    monkeypatch.setattr(run_ingest, "_run_impl", counting_inner)
    monkeypatch.setenv("INGEST_HOLD_BEFORE_SWITCH", "true")
    assert _run_main(monkeypatch, corpus, progress, "--reingest") == 0
    state_path = publish_state_path(progress, ALIAS)
    staging = json.loads(state_path.read_text())["staging"]
    assert builds == [staging] and staging != live
    assert fake.aliases[ALIAS] == live and fake.snapshots == {}
    assert [(p.id, dict(p.payload or {})) for p in fake.collections[live]] == points_before
    held = [(p.id, dict(p.payload or {}), p.vector) for p in fake.collections[staging]]
    assert held

    assert _run_main(monkeypatch, corpus, progress, "--reingest") == 0
    assert builds == [staging], "a second held run resumes the sealed build without building"
    assert fake.aliases[ALIAS] == live and fake.snapshots == {}

    monkeypatch.delenv("INGEST_HOLD_BEFORE_SWITCH")
    assert _run_main(monkeypatch, corpus, progress, "--reingest") == 0
    assert builds == [staging], "the switch builds nothing"
    assert fake.aliases[ALIAS] == staging
    assert list(fake.snapshots) == [live]
    assert [(p.id, dict(p.payload or {}), p.vector) for p in fake.collections[staging]] == held
    assert not state_path.exists()
    # The next ordinary run: steady state, nothing built, nothing allocated.
    names = sorted(fake.collections)
    assert _run_main(monkeypatch, corpus, progress) == 0
    assert builds == [staging] and fake.aliases[ALIAS] == staging
    assert sorted(fake.collections) == names


def _counting_builds(monkeypatch) -> list[str]:
    from mainframe_rag.ingest import run_ingest

    builds: list[str] = []
    real_inner = run_ingest._run_impl

    def counting_inner(*args, **kwargs):
        if kwargs.get("staging") is not None:
            builds.append(kwargs["staging"].staging)
        return real_inner(*args, **kwargs)

    monkeypatch.setattr(run_ingest, "_run_impl", counting_inner)
    return builds


def _upserted(progress: Path) -> list[str]:
    import json

    return [json.loads(line)["doc_id"] for line in progress.read_text().splitlines()
            if line.strip() and json.loads(line).get("status") == "upserted"]


@pytest.mark.parametrize("live_form", ["unknown", "scalar_int8"])
@pytest.mark.parametrize("killed", [None, "before_the_record", "before_the_sidecar_cleanup"])
def test_a_forced_rerun_after_its_build_published_builds_nothing_until_an_ordinary_run(
        tmp_path, monkeypatch, killed, live_form):
    """INGEST_REINGEST left set after the re-embed published (the same command rerun after a
    kill between the switch and the deploy, at either window after the switch): the rerun
    re-certifies what serves and builds, embeds and allocates nothing, however often it runs.
    The first ordinary run ends that; a --reingest after it is a deliberate re-embed again."""
    from mainframe_rag.ingest import publish as publish_mod
    from mainframe_rag.ingest import run_ingest

    fake, corpus, progress = _published_one(tmp_path, monkeypatch, store=_live_form_store(live_form))
    builds = _counting_builds(monkeypatch)
    if killed is not None:
        target = "write_forced_record" if killed == "before_the_record" else "clear_publish_state"
        real = getattr(run_ingest, target, None)

        def killed_once(*args, **kwargs):
            monkeypatch.setattr(run_ingest, target, real)
            raise RuntimeError("injected kill after the switch")

        monkeypatch.setattr(run_ingest, target, killed_once, raising=False)
        with pytest.raises(RuntimeError, match="injected kill"):
            _run_main(monkeypatch, corpus, progress, "--reingest")
    else:
        assert _run_main(monkeypatch, corpus, progress, "--reingest") == 0
    forced = fake.aliases[ALIAS]
    assert builds == [forced]
    names = sorted(fake.collections)
    points = [(p.id, dict(p.payload or {}), p.vector) for p in fake.collections[forced]]
    embedded = len(_upserted(progress))
    for _ in range(2):
        assert _run_main(monkeypatch, corpus, progress, "--reingest") == 0
        assert builds == [forced], "a rerun re-embedded what this re-embed already published"
        assert fake.aliases[ALIAS] == forced and sorted(fake.collections) == names
        assert [(p.id, dict(p.payload or {}), p.vector) for p in fake.collections[forced]] == points
        assert len(_upserted(progress)) == embedded
    assert not publish_mod.publish_state_path(progress, ALIAS).exists()
    # The next ordinary run: nothing built.
    assert _run_main(monkeypatch, corpus, progress) == 0
    assert builds == [forced] and fake.aliases[ALIAS] == forced
    # After it, --reingest is a deliberate re-embed again.
    assert _run_main(monkeypatch, corpus, progress, "--reingest") == 0
    assert len(builds) == 2 and fake.aliases[ALIAS] != forced


def test_a_forced_rerun_with_a_changed_corpus_after_its_build_published_refuses(tmp_path, monkeypatch):
    """INGEST_REINGEST still set and a document added after the re-embed published: refused
    before any write; the ordinary run then embeds the added document only."""
    fake, corpus, progress = _published_one(tmp_path, monkeypatch)
    assert _run_main(monkeypatch, corpus, progress, "--reingest") == 0
    forced = fake.aliases[ALIAS]
    names = sorted(fake.collections)
    embedded = _upserted(progress)
    _build_doc_with_id(corpus, "doc_b", DOC_B)
    with pytest.raises(RuntimeError, match=(
            f"INGEST_REINGEST .--reingest. is still set, and the re-embed it asked for is published "
            f"as {forced!r}")):
        _run_main(monkeypatch, corpus, progress, "--reingest")
    assert fake.aliases[ALIAS] == forced and sorted(fake.collections) == names
    assert _upserted(progress) == embedded
    assert _run_main(monkeypatch, corpus, progress) == 0
    assert _upserted(progress)[len(embedded):] == [DOC_B]


def test_a_held_build_refuses_a_changed_corpus_with_nothing_published(tmp_path, monkeypatch):
    fake, corpus, progress = _published_one(tmp_path, monkeypatch)
    live = fake.aliases[ALIAS]
    monkeypatch.setenv("INGEST_HOLD_BEFORE_SWITCH", "true")
    assert _run_main(monkeypatch, corpus, progress, "--reingest") == 0
    names = sorted(fake.collections)
    monkeypatch.delenv("INGEST_HOLD_BEFORE_SWITCH")
    _build_doc_with_id(corpus, "doc_b", DOC_B)
    with pytest.raises(RuntimeError, match="for different inputs"):
        _run_main(monkeypatch, corpus, progress, "--reingest")
    assert fake.aliases[ALIAS] == live and fake.snapshots == {}
    assert sorted(fake.collections) == names


def test_subsequent_ordinary_run_recognizes_repair_steady_state(tmp_path, monkeypatch):
    """After a forced repair, an ordinary rerun of the same inputs matches live by
    gen_fp and corpus_fp, re-verifies read-only and allocates no staging."""

    fake, corpus, progress = _fresh_publish(tmp_path, monkeypatch)
    _build_doc_with_id(corpus, "doc_a", DOC_A)

    assert _run_main(monkeypatch, corpus, progress) == 0
    initial = fake.aliases[ALIAS]

    assert _run_main(monkeypatch, corpus, progress, "--reingest") == 0
    repaired = fake.aliases[ALIAS]
    assert repaired != initial
    assert repaired.endswith("_1")
    gens_after_repair = _gen_collections(fake)
    points_after_repair = [(p.id, dict(p.payload or {})) for p in fake.collections[repaired]]

    assert _run_main(monkeypatch, corpus, progress) == 0
    assert fake.aliases[ALIAS] == repaired
    assert _gen_collections(fake) == gens_after_repair, (
        "steady-state run must not allocate new generation"
    )
    assert [
        (p.id, dict(p.payload or {})) for p in fake.collections[repaired]
    ] == points_after_repair

    # Second subsequent ordinary run: must also perform zero allocations, no writes
    assert _run_main(monkeypatch, corpus, progress) == 0
    assert fake.aliases[ALIAS] == repaired
    assert _gen_collections(fake) == gens_after_repair, (
        "second ordinary run must not allocate new generation"
    )
    assert [
        (p.id, dict(p.payload or {})) for p in fake.collections[repaired]
    ] == points_after_repair

    # A new-format build cannot lose its binding and silently become legacy.
    from mainframe_rag.ingest.publish import completion_collection_for, delete_publication_metadata

    repaired_completions = completion_collection_for(repaired)
    from copy import deepcopy

    saved_controls = deepcopy(fake.collections[repaired_completions])
    delete_publication_metadata(fake, repaired_completions)
    damaged = deepcopy(fake.collections)
    with pytest.raises(RuntimeError, match="live build controls"):
        _run_main(monkeypatch, corpus, progress)
    assert fake.aliases[ALIAS] == repaired
    assert fake.collections == damaged
    fake.collections[repaired_completions] = saved_controls
    assert _run_main(monkeypatch, corpus, progress) == 0

    # A changed corpus derives a new generation.
    _build_doc_with_id(corpus, "doc_b", DOC_B)
    assert _run_main(monkeypatch, corpus, progress) == 0
    new_corpus_gen = fake.aliases[ALIAS]
    assert new_corpus_gen != repaired
    assert new_corpus_gen in _gen_collections(fake)

    # A model-revision change changes gen_fp, so live is
    # not recognized as steady state and a new generation is derived.
    monkeypatch.setenv("EMBED_MODEL_REVISION", "rev-new")
    assert _run_main(monkeypatch, corpus, progress, "--reingest") == 0
    assert fake.aliases[ALIAS] != new_corpus_gen


def test_publication_receipt_not_accumulated_across_clones():
    """_transfer_staging_metadata removes any inherited receipt from staging
    while preserving completions and the re-keyed manifest."""
    from mainframe_rag.ingest.publish import (
        _PUBLICATION_METADATA_PREFIX,
        _transfer_staging_metadata,
        completion_collection_for,
        completion_collection_name,
        publication_metadata_point_id,
        read_publication_metadata,
    )
    from mainframe_rag.ingest.representation import commit_manifest, read_manifest_record

    fake = PublishFake()
    settings = Settings(qdrant_url="http://localhost:6333", qdrant_collection="col1")
    live = "col1__gen1"
    live_completions = completion_collection_for(live)
    fake.collections[live] = []
    fake.collections[live_completions] = []
    commit_manifest(fake, live_completions, settings, "rules-1")
    live_manifest = read_manifest_record(fake, live_completions)
    fake.collections[live_completions].append(SimpleNamespace(
        id="doc-marker-1",
        payload={"doc_id": "DOC1", "rules_version": "rules-1",
                 "target_collection": live_completions},
    ))

    def receipts(name):
        return [
            p for p in fake.collections.get(name, [])
            if (p.payload or {}).get("record_type") == _PUBLICATION_METADATA_PREFIX
        ]

    def place_receipt(completions, physical, gen_fp, corpus_fp, build_id):
        # A bound (schema-1) receipt, placed directly: this test is about
        # transfer, not about sealing real content.
        fake.collections.setdefault(completions, []).append(SimpleNamespace(
            id=publication_metadata_point_id(completions),
            payload={"record_type": _PUBLICATION_METADATA_PREFIX,
                     "target_collection": completions, "build_schema": 1,
                     "build_id": build_id, "logical_alias": "col1",
                     "data_collection": physical, "gen_fp": gen_fp,
                     "corpus_fp": corpus_fp},
        ))

    def transfer(target, source):
        target_settings = settings.model_copy(update={"qdrant_collection": target})
        _transfer_staging_metadata(fake, settings, target_settings, source)
        return completion_collection_name(target_settings)

    place_receipt(live_completions, live, "gen1", "corp1", "11111111-1111-4111-8111-111111111111")
    assert read_publication_metadata(fake, live_completions) == ("gen1", "corp1")

    # Preparation preserves completions and the re-keyed manifest, never the
    # ancestral receipt; publication places exactly its own receipt.
    staging1 = transfer("col1__gen2", live)
    assert read_manifest_record(fake, staging1) == live_manifest
    assert any(p.payload.get("doc_id") == "DOC1" for p in fake.collections[staging1])
    assert receipts(staging1) == []
    place_receipt(staging1, "col1__gen2", "gen2", "corp2", "22222222-2222-4222-8222-222222222222")
    [own] = receipts(staging1)
    assert str(own.id) == publication_metadata_point_id(staging1)

    # Repeated cloning accumulates neither predecessor's receipt.
    staging2 = transfer("col1__gen3", "col1__gen2")
    assert receipts(staging2) == []
    assert read_manifest_record(fake, staging2) is not None
    assert any(p.payload.get("doc_id") == "DOC1" for p in fake.collections[staging2])
    place_receipt(staging2, "col1__gen3", "gen3", "corp3", "33333333-3333-4333-8333-333333333333")
    [own] = receipts(staging2)
    assert str(own.id) == publication_metadata_point_id(staging2)


def test_revision_only_change_fails_unforced_and_migrates_when_forced(tmp_path, monkeypatch):
    """A revision-only change derives a distinct staging: unforced it fails in preflight
    leaving live untouched; forced it re-embeds and swaps, keeping the old generation
    and manifest."""
    from mainframe_rag.ingest.representation import STATE_COMMITTED, read_manifest_record

    fake, corpus, progress = _fresh_publish(tmp_path, monkeypatch)
    _build_doc(corpus, "SA22-0000-00_first")
    assert _run_main(monkeypatch, corpus, progress) == 0
    old = fake.aliases[ALIAS]
    points_before = list(fake.collections[old])
    assert _live_manifest_revision(fake, old).embed_model_revision == ""

    monkeypatch.setenv("EMBED_MODEL_REVISION", "rev-2")
    with pytest.raises(RuntimeError, match="representation drift on embed_model_revision"):
        _run_main(monkeypatch, corpus, progress)
    assert fake.aliases[ALIAS] == old, "failed run moves no alias"
    assert fake.collections[old] == points_before, "failed run touches no live point"
    assert _live_manifest_revision(fake, old).embed_model_revision == "", "failed run commits no manifest"

    assert _run_main(monkeypatch, corpus, progress, "--reingest") == 0
    new = fake.aliases[ALIAS]
    assert new != old, "a representation change must publish a distinct generation"
    assert old in fake.collections, "old physical retained for rollback"
    assert _live_manifest_revision(fake, old).embed_model_revision == "", (
        "old generation keeps its own contract"
    )
    assert fake.collections[old] == points_before, "old generation keeps its points"
    assert _live_manifest_revision(fake, new).embed_model_revision == "rev-2"
    record = read_manifest_record(fake, f"{new}__completions")
    assert record is not None and record.state == STATE_COMMITTED
    assert {p.payload["doc_id"] for p in fake.alias_target_points(ALIAS)} == {"SA22-0000-00"}


@pytest.mark.parametrize("mode", ["dropped", "pending"])
def test_publish_unusable_manifest_prevents_alias_cutover(tmp_path, monkeypatch, mode):
    """The staging manifest is dropped or left pending at the publication gate."""
    from mainframe_rag.ingest import run_ingest
    from mainframe_rag.ingest.representation import STATE_PENDING, manifest_point_id, write_manifest

    fake, corpus, _progress = _fresh_publish(tmp_path, monkeypatch)
    _build_doc(corpus, "SA22-0000-00_first")
    orig_commit = run_ingest.commit_manifest

    def _unusable_commit(client, completions_collection, settings, rules_v):
        if mode == "pending":
            return write_manifest(client, completions_collection, settings, rules_v, state=STATE_PENDING)
        orig_commit(client, completions_collection, settings, rules_v)
        mp_id = manifest_point_id(completions_collection)
        fake.collections[completions_collection] = [
            p for p in fake.collections.get(completions_collection, []) if str(p.id) != mp_id
        ]
        return ""

    monkeypatch.setattr(run_ingest, "commit_manifest", _unusable_commit)
    match = {"dropped": "missing or unreadable metadata manifest", "pending": "contract 'pending'"}[mode]
    with pytest.raises(RuntimeError, match=match):
        _run_main(monkeypatch, corpus, tmp_path / "inv.jsonl")
    assert fake.aliases == {}, "alias cutover must be refused"


@pytest.mark.parametrize("damage", ["dropped", "pending"])
def test_steady_state_reverification_refuses_unusable_live_manifest(tmp_path, monkeypatch, damage):
    """A gone or pending live manifest fails the read-only rerun closed; a contract-less
    live is unversioned data that --reingest refuses too."""
    from copy import deepcopy

    from mainframe_rag.ingest.representation import (
        STATE_PENDING,
        manifest_point_id,
        write_manifest,
    )
    from mainframe_rag.ingest.rules_version import extraction_rules_version

    fake, corpus, progress = _published_one(tmp_path, monkeypatch)
    live = fake.aliases[ALIAS]
    live_points = [p.id for p in fake.collections[live]]
    completions = f"{live}__completions"
    if damage == "dropped":
        mp_id = manifest_point_id(completions)
        fake.collections[completions] = [p for p in fake.collections[completions] if str(p.id) != mp_id]
        match = "predates the representation manifest"
    else:
        write_manifest(
            fake, completions, _settings(qdrant_collection=live), extraction_rules_version(),
            state=STATE_PENDING,
        )
        match = "unfinished representation migration"
    before = deepcopy(fake.collections), dict(fake.aliases)
    with pytest.raises(RuntimeError, match=match):
        _run_main(monkeypatch, corpus, progress)
    assert (fake.collections, fake.aliases) == before, "the refusal mutates nothing"

    if damage == "dropped":
        # A contract-less live is unversioned data: --reingest refuses too and
        # never migrates it into a new generation.
        with pytest.raises(RuntimeError, match=match):
            _run_main(monkeypatch, corpus, progress, "--reingest")
        assert fake.aliases[ALIAS] == live
        assert [p.id for p in fake.collections[live]] == live_points


# ------------------------------------------------- intended set


def _build_doc_with_id(directory: Path, stem: str, doc_id: str) -> Path:
    from scripts.make_synthetic_pdf import build as make_pdf

    out = directory / f"{stem}.pdf"
    make_pdf(out, doc_id=doc_id)
    return out


DOC_A = "SA22-0000-00"
DOC_B = "SA22-0000-01"


def _two_doc_corpus(directory: Path):
    a = _build_doc_with_id(directory, "doc_a", DOC_A)
    b = _build_doc_with_id(directory, "doc_b", DOC_B)
    return a, b


def _live_doc_ids(fake: PublishFake):
    return {p.payload["doc_id"] for p in fake.alias_target_points(ALIAS)}


def test_partial_walk_refuses_and_preserves_unretired_doc(tmp_path, monkeypatch):
    """Without an approved removal, a partial walk refuses cutover for an ordinary run
    and a forced repair alike; live is untouched."""

    fake, corpus, progress = _fresh_publish(tmp_path, monkeypatch)
    _, b_path = _two_doc_corpus(corpus)
    assert _run_main(monkeypatch, corpus, progress) == 0
    live_before = fake.aliases[ALIAS]
    points_before = [(p.id, dict(p.payload or {})) for p in fake.collections[live_before]]
    assert _live_doc_ids(fake) == {DOC_A, DOC_B}

    held = tmp_path / "doc_b.pdf.held"
    b_path.rename(held)
    for extra in ((), ("--reingest",)):
        with pytest.raises(RuntimeError, match="unmarked residue"):
            _run_main(monkeypatch, corpus, progress, *extra)
        assert fake.aliases[ALIAS] == live_before
        assert [(p.id, dict(p.payload or {})) for p in fake.collections[live_before]] == points_before
        assert _live_doc_ids(fake) == {DOC_A, DOC_B}


@pytest.mark.parametrize("case", ["unknown-doc", "walked-revision", "replaced-revision"])
def test_retire_refusals_mutate_nothing(tmp_path, monkeypatch, case):
    """A typo (no approved history) and a retirement
    contradicting the walked corpus (a named revision still present, or any
    revision of the document still walked) fail before any mutation."""
    from scripts.make_synthetic_pdf import build as make_pdf

    from mainframe_rag.ingest.inventory import load_inventory
    from mainframe_rag.ingest.publish import publish_state_path

    fake, corpus, progress = _fresh_publish(tmp_path, monkeypatch)
    a_path, _ = _two_doc_corpus(corpus)
    assert _run_main(monkeypatch, corpus, progress) == 0
    rev_a = load_inventory(progress)[str(a_path)].source_rev
    assert rev_a is not None
    if case == "unknown-doc":
        flag, match = "SA99-9999-99", "no approved history"
    elif case == "walked-revision":
        flag, match = f"{DOC_A}@{rev_a}", "still present in the walked corpus"
    else:
        make_pdf(a_path, doc_id=DOC_A, title="Synthetic Doc A Rev 2")
        flag, match = DOC_A, "still present in the walked corpus"
    sidecar = publish_state_path(progress, ALIAS)
    before = _resolution_snapshot(fake, progress, sidecar)
    with pytest.raises(RuntimeError, match=match):
        _run_main(monkeypatch, corpus, progress, "--retire-doc", flag)
    assert _resolution_snapshot(fake, progress, sidecar) == before


def test_unmarked_legacy_residue_blocks_cutover_without_deletion(tmp_path, monkeypatch):
    from mainframe_rag.ingest.completion import source_labels
    from mainframe_rag.ingest.inventory import load_inventory
    from mainframe_rag.ingest.publish import verify_all_complete
    from mainframe_rag.ingest.rules_version import extraction_rules_version

    fake, corpus, progress = _fresh_publish(tmp_path, monkeypatch)
    a_path = _build_doc_with_id(corpus, "doc_a", DOC_A)
    assert _run_main(monkeypatch, corpus, progress) == 0
    live = fake.aliases[ALIAS]

    from types import SimpleNamespace

    fake.collections[live].append(
        SimpleNamespace(id="legacy-stray", payload={"doc_id": "SA99-0000-00", "text": "old"})
    )
    staging_settings = _settings(qdrant_collection=live)
    inventory = load_inventory(progress)
    problems = verify_all_complete(
        fake,
        staging_settings,
        [(str(a_path), inventory[str(a_path)].sha256)],
        inventory,
        extraction_rules_version(),
        source_labels(None, None, None),
    )
    assert any("unmarked residue" in p for p in problems)
    assert any(getattr(p, "id", None) == "legacy-stray" for p in fake.collections[live])


# ------------------------------------------------- writer lifecycle


def test_concurrent_publish_same_alias_serializes(tmp_path, monkeypatch):
    """The second publisher fails closed on the target lock while the first holds it."""
    import threading

    from mainframe_rag.ingest import run_ingest

    _fake, corpus, progress = _fresh_publish(tmp_path, monkeypatch)
    _build_doc_with_id(corpus, "doc_a", DOC_A)
    assert _run_main(monkeypatch, corpus, progress) == 0

    # Changed corpus so the contended runs take the distinct-staging path
    # (identical inputs would steady-state re-verify without building).
    _build_doc_with_id(corpus, "doc_b", DOC_B)

    entered = threading.Event()
    release = threading.Event()
    real_inner = run_ingest._run_impl

    def slow_inner(*args, **kwargs):
        if kwargs.get("staging") is None:
            return real_inner(*args, **kwargs)
        entered.set()
        assert release.wait(timeout=60)
        return real_inner(*args, **kwargs)

    monkeypatch.setattr(run_ingest, "_run_impl", slow_inner)
    outcomes: list = []

    def run_publisher():
        try:
            outcomes.append(_run_main(monkeypatch, corpus, progress))
        except Exception as exc:  # noqa: BLE001 — recorded, asserted below
            outcomes.append(exc)

    thread_a = threading.Thread(target=run_publisher)
    thread_a.start()
    assert entered.wait(timeout=60)
    thread_b = threading.Thread(target=run_publisher)
    thread_b.start()
    thread_b.join(timeout=60)
    release.set()
    thread_a.join(timeout=60)

    assert len(outcomes) == 2
    codes = sorted(0 if o == 0 else 1 for o in outcomes)
    assert codes == [0, 1]
    failure = next(o for o in outcomes if o != 0)
    assert "another publish" in str(failure)


def test_overtaken_publisher_refuses_stale_cutover(tmp_path, monkeypatch):
    """A publisher overtaken after verification (lock-bypass
    writer, e.g. another host) refuses instead of switching the alias back
    to its older candidate."""
    import threading

    from mainframe_rag.ingest import run_ingest
    from mainframe_rag.ingest.publish import verify_all_complete as real_verify
    from mainframe_rag.ingest.qdrant_io import swap_alias_to

    fake, corpus, progress = _published_one(tmp_path, monkeypatch)
    live_before = fake.aliases[ALIAS]
    _build_doc_with_id(corpus, "doc_b", DOC_B)

    paused = threading.Event()
    release = threading.Event()

    def pausing_verify(*args, **kwargs):
        problems = real_verify(*args, **kwargs)
        paused.set()
        assert release.wait(timeout=60)
        return problems

    monkeypatch.setattr(run_ingest, "verify_all_complete", pausing_verify)
    errors: list = []

    def run_publisher():
        try:
            _run_main(monkeypatch, corpus, progress)
        except Exception as exc:  # noqa: BLE001 — asserted below
            errors.append(exc)

    thread_a = threading.Thread(target=run_publisher)
    thread_a.start()
    assert paused.wait(timeout=60)
    # Lock-bypass writer cuts over a newer generation mid-flight.
    fake.create_collection("G2manual")
    swap_alias_to(fake, _settings(qdrant_collection=ALIAS), "G2manual", live_before)
    release.set()
    thread_a.join(timeout=60)

    assert len(errors) == 1
    assert "moved during publication" in str(errors[0])
    assert fake.aliases[ALIAS] == "G2manual"


def test_stale_publisher_cannot_revert_a_newer_publication(tmp_path, monkeypatch):
    """Publisher A (lock-bypass setup) passes its pre-swap recheck, then B publishes a
    newer generation; A must refuse at the swap and B keeps serving."""
    import shutil
    import threading

    from mainframe_rag.ingest import run_ingest

    _publish_env(monkeypatch)
    fake = PublishFake()
    monkeypatch.setattr(run_ingest, "_get_qdrant", lambda settings: fake)
    corpus_a = tmp_path / "corpus_a"
    corpus_a.mkdir()
    _build_doc_with_id(corpus_a, "doc_a", DOC_A)
    progress_a = tmp_path / "a" / "inv.jsonl"
    progress_a.parent.mkdir()
    assert _run_main(monkeypatch, corpus_a, progress_a) == 0
    live_before = fake.aliases[ALIAS]
    _build_doc_with_id(corpus_a, "doc_b", DOC_B)
    corpus_b = tmp_path / "corpus_b"
    corpus_b.mkdir()
    for name in ("doc_a.pdf", "doc_b.pdf"):  # B walks the same bytes plus one more
        shutil.copyfile(corpus_a / name, corpus_b / name)
    _build_doc_with_id(corpus_b, "doc_c", "SA22-0000-02")
    progress_b = tmp_path / "b" / "inv.jsonl"
    progress_b.parent.mkdir()

    paused = threading.Event()
    release = threading.Event()
    real_catalog = run_ingest.build_source_catalog
    calls: list = []

    def pausing_catalog(*args, **kwargs):
        calls.append(threading.current_thread().name)
        if len(calls) == 1:  # publisher A only: after its recheck, before the swap
            paused.set()
            assert release.wait(timeout=60)
        return real_catalog(*args, **kwargs)

    monkeypatch.setattr(run_ingest, "build_source_catalog", pausing_catalog)
    errors: list = []

    def run_publisher_a():
        try:
            errors.append(_run_main(monkeypatch, corpus_a, progress_a))
        except Exception as exc:  # noqa: BLE001 — asserted below
            errors.append(exc)

    thread_a = threading.Thread(target=run_publisher_a, name="publisher-a")
    thread_a.start()
    try:
        assert paused.wait(timeout=60)
        assert fake.aliases[ALIAS] == live_before, "A has passed its recheck, not swapped"
        assert _run_main(monkeypatch, corpus_b, progress_b) == 0
        newer = fake.aliases[ALIAS]
        assert newer != live_before
        assert _live_doc_ids(fake) == {DOC_A, DOC_B, "SA22-0000-02"}
    finally:
        release.set()
        thread_a.join(timeout=60)

    assert len(errors) == 1 and isinstance(errors[0], RuntimeError), errors
    assert "moved during publication" in str(errors[0])
    assert fake.aliases[ALIAS] == newer, "the newer publication keeps serving"
    assert _live_doc_ids(fake) == {DOC_A, DOC_B, "SA22-0000-02"}


def test_revisit_retained_generation_never_mutated(tmp_path, monkeypatch):
    """Republishing an older input set allocates a new
    staging generation; the retained published generation (points and
    manifest) is never mutated, even as workspace."""
    from mainframe_rag.ingest import run_ingest
    from mainframe_rag.ingest.completion import completion_collection_for
    from mainframe_rag.ingest.representation import read_manifest_record

    _publish_env(monkeypatch)
    fake = PublishFake()
    monkeypatch.setattr(run_ingest, "_get_qdrant", lambda settings: fake)
    dir_a = tmp_path / "corpus_a"
    dir_a.mkdir()
    _build_doc_with_id(dir_a, "doc_a", DOC_A)
    dir_b = tmp_path / "corpus_b"
    dir_b.mkdir()
    _build_doc_with_id(dir_b, "doc_b", DOC_B)
    progress = tmp_path / "inv.jsonl"

    assert _run_main(monkeypatch, dir_a, progress) == 0
    gen_a = fake.aliases[ALIAS]
    points_before = [(p.id, dict(p.payload or {})) for p in fake.collections[gen_a]]
    manifest_before = read_manifest_record(fake, completion_collection_for(gen_a))

    assert _run_main(monkeypatch, dir_b, progress, "--retire-doc", DOC_A) == 0
    gen_b = fake.aliases[ALIAS]
    assert gen_b != gen_a
    assert _live_doc_ids(fake) == {DOC_B}

    assert _run_main(monkeypatch, dir_a, progress, "--retire-doc", DOC_B) == 0
    gen_a2 = fake.aliases[ALIAS]
    assert gen_a2 != gen_a
    assert [(p.id, dict(p.payload or {})) for p in fake.collections[gen_a]] == points_before
    assert read_manifest_record(fake, completion_collection_for(gen_a)) == manifest_before
    assert _live_doc_ids(fake) == {DOC_A}


@pytest.mark.parametrize("requested", [{None}, {"rev1"}], ids=["whole", "named"])
def test_plan_retire_deletes_refuses_revision_less_approved_history(requested):
    """Approved history without a source revision is unsupported pre-revision
    data: both whole-document and named retirement refuse before any delete,
    while ordinary named history still plans exactly."""
    from mainframe_rag.ingest.completion import plan_retire_deletes

    with pytest.raises(RuntimeError, match="pre-revision data is unsupported"):
        plan_retire_deletes({"DOC": {"rev1", None}}, {"DOC": requested})
    assert plan_retire_deletes({"DOC": {"rev1"}}, {"DOC": {None}}) == {
        "DOC": {"revs": {"rev1"}, "whole": True}
    }








def test_audit_names_gap_for_unexpected_remnants(monkeypatch):
    """The retired-doc audit names the operator path for each remnant
    shape — unexpected revisions (re-plan) vs revision-less residue
    (unsupported pre-revision data)."""
    from mainframe_rag.ingest.inventory import InventoryRecord
    from mainframe_rag.ingest.publish import audit_unmarked_residue

    _publish_env(monkeypatch)
    fake = PublishFake()
    staging = _settings(qdrant_collection="stg")
    fake.collections["stg"] = [
        SimpleNamespace(id="r2", payload={"doc_id": "D-NAMED", "source_rev": "rev2"}),
        SimpleNamespace(id="leg", payload={"doc_id": "D-LEGACY"}),
    ]
    inv: dict[str, InventoryRecord] = {}
    named = audit_unmarked_residue(
        fake,
        staging,
        [],
        inv,
        "r" * 16,
        retired=frozenset({"D-NAMED"}),
        retire_plan={"D-NAMED": {"revs": {"rev1"}, "whole": False}},
    )
    assert len(named) == 1 and "rev2" in named[0] and "re-plan" in named[0]

    fake.collections["stg"] = [
        SimpleNamespace(id="leg", payload={"doc_id": "D-LEGACY"}),
    ]
    manual = audit_unmarked_residue(
        fake,
        staging,
        [],
        inv,
        "r" * 16,
        retired=frozenset({"D-LEGACY"}),
        retire_plan={"D-LEGACY": {"revs": {"rev1"}, "whole": True}},
    )
    assert len(manual) == 1 and "pre-revision data is unsupported" in manual[0]


def test_retire_plan_validated_under_target_lock(tmp_path, monkeypatch):
    """Retirement planning reads the freshest inventory under the
    target lock — an approval revoked before lock acquisition fails closed
    instead of publishing from a stale plan."""
    from mainframe_rag.ingest import run_ingest
    from mainframe_rag.ingest.inventory import load_inventory

    fake, corpus, progress = _fresh_publish(tmp_path, monkeypatch)
    a_path, _ = _two_doc_corpus(corpus)
    assert _run_main(monkeypatch, corpus, progress) == 0
    live_before = fake.aliases[ALIAS]
    gens_before = _gen_collections(fake)
    a_path.unlink()

    real_acquire = run_ingest.acquire_publish_lock

    def revoking_acquire(progress_path, alias):
        lines = [line for line in progress.read_text().splitlines() if DOC_A not in line]
        progress.write_text("\n".join(lines) + ("\n" if lines else ""))
        assert DOC_A not in {rec.doc_id for rec in load_inventory(progress).values()}
        return real_acquire(progress_path, alias)

    monkeypatch.setattr(run_ingest, "acquire_publish_lock", revoking_acquire)
    with pytest.raises(RuntimeError, match="no approved history"):
        _run_main(monkeypatch, corpus, progress, "--retire-doc", DOC_A)
    assert fake.aliases[ALIAS] == live_before
    assert _gen_collections(fake) == gens_before, "stale plan builds nothing"


def _revision_less_case(tmp_path, monkeypatch):

    fake, corpus, progress = _published_one(tmp_path, monkeypatch)
    live = fake.aliases[ALIAS]
    return fake, corpus, progress, live

def test_walked_doc_revision_less_point_refuses_without_deletion(tmp_path, monkeypatch):
    """Sharing a walked doc_id is
    not attributed coverage. A point without a source revision refuses the
    steady-state re-verify, is preserved, and the alias does not move."""
    fake, corpus, progress, live = _revision_less_case(tmp_path, monkeypatch)
    stray = SimpleNamespace(id="stray-a", payload={"doc_id": DOC_A, "text": "pre-361B"})
    fake.collections[live].append(stray)
    with pytest.raises(RuntimeError, match="unmarked residue"):
        _run_main(monkeypatch, corpus, progress)
    assert fake.aliases[ALIAS] == live, "refusal moves no alias"
    assert any(getattr(q, "id", None) == "stray-a" for q in fake.collections[live]), (
        "unknown residue is preserved, never deleted"
    )

def test_pre_publication_layout_refuses_without_mutation(tmp_path, monkeypatch):
    """A physical collection carrying the configured name with no alias (the
    pre-publication layout) is unsupported: the run refuses before any
    write, the flat collection is untouched and no staging appears."""
    from mainframe_rag.ingest import run_ingest

    _publish_env(monkeypatch)
    fake = PublishFake()
    monkeypatch.setattr(run_ingest, "_get_qdrant", lambda settings: fake)
    flat = [SimpleNamespace(id="flat-a", payload={"doc_id": DOC_A, "text": "pre-publication"})]
    fake.collections[ALIAS] = list(flat)
    corpus = tmp_path / "corpus"
    corpus.mkdir()
    _build_doc_with_id(corpus, "doc_a", DOC_A)
    with pytest.raises(RuntimeError, match="pre-publication layout is no longer supported"):
        _run_main(monkeypatch, corpus, tmp_path / "inv.jsonl")
    assert fake.collections == {ALIAS: flat}, "refusal writes nothing"
    assert fake.aliases == {}


def test_unbound_live_generation_refuses_without_mutation(tmp_path, monkeypatch):
    """A live generation with no control record or build aliases is unsupported: the run
    refuses instead of backfilling a receipt."""
    from mainframe_rag.ingest.publish import publication_metadata_point_id

    fake, corpus, progress, live = _revision_less_case(tmp_path, monkeypatch)
    control = live + "__completions"
    receipt = publication_metadata_point_id(control)
    fake.collections[control] = [q for q in fake.collections[control] if str(q.id) != receipt]
    fake.aliases = {ALIAS: live}
    before = {name: [q.id for q in points] for name, points in fake.collections.items()}
    with pytest.raises(RuntimeError, match="has no build binding"):
        _run_main(monkeypatch, corpus, progress)
    assert fake.aliases == {ALIAS: live}, "refusal moves no alias"
    assert {name: [q.id for q in points] for name, points in fake.collections.items()} == before


def test_pre_build_publication_record_is_refused():
    from mainframe_rag.ingest.publish import decode_publication_record

    control = "corpus__gen0__completions"
    with pytest.raises(RuntimeError, match="pre-build publication record: unsupported"):
        decode_publication_record(
            {"record_type": "publication-metadata", "target_collection": control}, control
        )


def test_publish_migration_with_explicit_retire_single_run(tmp_path, monkeypatch):
    """A representation migration plus an approved removal commits and swaps in one run;
    the removal precedes the gating verification."""
    from mainframe_rag.ingest.representation import STATE_COMMITTED, read_manifest_record

    fake, corpus, progress = _fresh_publish(tmp_path, monkeypatch)
    a_path, _ = _two_doc_corpus(corpus)
    assert _run_main(monkeypatch, corpus, progress) == 0
    live = fake.aliases[ALIAS]

    a_path.unlink()
    monkeypatch.setenv("EMBED_MODEL_REVISION", "rev-B")
    assert _run_main(monkeypatch, corpus, progress, "--retire-doc", DOC_A, "--reingest") == 0
    new = fake.aliases[ALIAS]
    assert new != live
    assert _live_doc_ids(fake) == {DOC_B}
    assert {p.payload["doc_id"] for p in fake.collections[live]} == {DOC_A, DOC_B}
    record = read_manifest_record(fake, f"{new}__completions")
    assert record is not None and record.state == STATE_COMMITTED
    assert record.manifest.embed_model_revision == "rev-B"


def test_publish_migration_retire_unapproved_stray_refuses(tmp_path, monkeypatch):
    """The commit-time excusal of an approved removal is bounded: a stray
    revision under the retired doc survives the approved named-revision
    removal, and the post-removal audit refuses the swap (re-plan path)."""

    fake, corpus, progress = _fresh_publish(tmp_path, monkeypatch)
    a_path, _ = _two_doc_corpus(corpus)
    assert _run_main(monkeypatch, corpus, progress) == 0
    live = fake.aliases[ALIAS]
    fake.collections[live].append(
        SimpleNamespace(
            id="stray-a",
            payload={"doc_id": DOC_A, "sha256": "f" * 64, "source_rev": "rev-old"},
        )
    )

    a_path.unlink()
    monkeypatch.setenv("EMBED_MODEL_REVISION", "rev-B")
    with pytest.raises(RuntimeError, match="still present"):
        _run_main(monkeypatch, corpus, progress, "--retire-doc", DOC_A, "--reingest")
    assert fake.aliases[ALIAS] == live, "refusal moves no alias"
    assert any(getattr(p, "id", None) == "stray-a" for p in fake.collections[live])


def test_zero_point_marker_does_not_block_migration(tmp_path, monkeypatch):
    """A completion marker whose revision has no stored points certifies no vector; a
    migration still commits without control-collection edits."""
    import uuid as uuid_mod

    from mainframe_rag.ingest.representation import STATE_COMMITTED, read_manifest_record

    fake, corpus, progress = _published_pair(tmp_path, monkeypatch)
    live = fake.aliases[ALIAS]
    controls = fake.collections[f"{live}__completions"]
    marker = next(p for p in controls if (p.payload or {}).get("doc_id") == DOC_A)
    orphan_rev = "ibm|zos|2.5|" + "e" * 64
    controls.append(models.PointStruct(
        id=str(uuid_mod.uuid4()), vector=marker.vector,
        payload={**marker.payload, "source_rev": orphan_rev, "sha256": "e" * 64},
    ))
    assert orphan_rev not in _revisions_in(fake, live), "the marker certifies no point"

    monkeypatch.setenv("EMBED_MODEL_REVISION", "rev-2")
    assert _run_main(monkeypatch, corpus, progress, "--reingest") == 0
    new = fake.aliases[ALIAS]
    assert new != live
    record = read_manifest_record(fake, f"{new}__completions")
    assert record is not None and record.state == STATE_COMMITTED
    assert record.manifest.embed_model_revision == "rev-2"
    assert _live_doc_ids(fake) == {DOC_A, DOC_B}










def test_retire_revision_a_while_retaining_and_walking_revision_b_succeeds(tmp_path, monkeypatch):
    """Explicit retirement of revision A (DOC@REV_A)
    removes REV_A while preserving sibling revision B (DOC@REV_B) across
    planning, walked-document checks, deletion, completion invalidation, and cutover."""
    from scripts.make_synthetic_pdf import build as make_pdf

    from mainframe_rag.ingest.completion import completion_collection_for
    from mainframe_rag.ingest.inventory import load_inventory

    fake, corpus, progress = _fresh_publish(tmp_path, monkeypatch)

    a_path = corpus / "doc_a.pdf"
    make_pdf(a_path, doc_id=DOC_A, title="Synthetic Doc A Rev 1")
    _build_doc_with_id(corpus, "doc_b", DOC_B)
    assert _run_main(monkeypatch, corpus, progress) == 0
    live_1 = fake.aliases[ALIAS]
    inv_1 = load_inventory(progress)
    rev_a = inv_1[str(a_path)].source_rev
    assert rev_a is not None

    make_pdf(a_path, doc_id=DOC_A, title="Synthetic Doc A Rev 2 (Updated)")
    assert _run_main(monkeypatch, corpus, progress, "--retire-doc", f"{DOC_A}@{rev_a}") == 0
    live_2 = fake.aliases[ALIAS]
    assert live_2 != live_1
    inv_2 = load_inventory(progress)
    rev_b = inv_2[str(a_path)].source_rev
    assert rev_b is not None and rev_b != rev_a

    live_points = fake.collections[live_2]
    revs_in_live = {
        (p.payload.get("doc_id"), p.payload.get("source_rev"))
        for p in live_points
        if p.payload.get("doc_id") == DOC_A
    }
    assert (DOC_A, rev_b) in revs_in_live
    assert (DOC_A, rev_a) not in revs_in_live

    comp_coll = completion_collection_for(live_2)
    comp_points = fake.collections.get(comp_coll, [])
    comp_revs = {
        (p.payload.get("doc_id"), p.payload.get("source_rev"))
        for p in comp_points
        if (p.payload or {}).get("doc_id") == DOC_A
    }
    assert (DOC_A, rev_b) in comp_revs
    assert (DOC_A, rev_a) not in comp_revs

    assert any(
        (p.payload or {}).get("doc_id") == DOC_A and (p.payload or {}).get("source_rev") == rev_a
        for p in fake.collections[live_1]
    )

    # The next ordinary run verifies rev_b in steady state without re-embedding
    assert _run_main(monkeypatch, corpus, progress) == 0
    assert fake.aliases[ALIAS] == live_2


def _resolution_snapshot(fake: PublishFake, progress: Path, sidecar: Path):
    """Everything a publication refusal must leave byte-identical: points
    and payloads per collection, aliases and alias operations, snapshots,
    the inventory and the publish sidecar."""
    return (
        {
            name: [(getattr(p, "id", None), dict(getattr(p, "payload", None) or {})) for p in points]
            for name, points in fake.collections.items()
        },
        dict(fake.aliases),
        len(fake.alias_calls),
        sorted(fake.snapshots),
        progress.read_bytes() if progress.exists() else None,
        sidecar.read_bytes() if sidecar.exists() else None,
    )


@pytest.mark.parametrize(
    "case",
    ["foreign_sidecar", "old_format_sidecar", "retirement_mismatch", "rebound_live"],
)
def test_publication_resolution_refusal_writes_nothing(tmp_path, monkeypatch, case):
    """Refusals while resolving predecessor, build identity, retirement plan and staging
    target leave storage, aliases, inventory and sidecar unchanged."""
    import json

    from mainframe_rag.ingest.publish import (
        publish_state_path,
        read_publication_metadata,
        write_publish_state,
    )

    fake, corpus, progress = _published_pair(tmp_path, monkeypatch)
    live = fake.aliases[ALIAS]
    fingerprints = read_publication_metadata(fake, live + "__completions")
    assert fingerprints is not None
    gen_fp, corp_fp = fingerprints
    sidecar = publish_state_path(progress, ALIAS)
    extra: tuple[str, ...] = ()
    if case == "foreign_sidecar":
        write_publish_state(progress, ALIAS, "foreign-candidate", "f" * 16, "c" * 12, previous=live)
        match = "different inputs"
    elif case == "old_format_sidecar":
        sidecar.write_text(json.dumps({
            "version": 1, "alias": ALIAS, "staging": "old-candidate",
            "gen_fp": gen_fp, "corpus_fp": corp_fp,
        }))
        match = "old-format"
    elif case == "retirement_mismatch":
        write_publish_state(
            progress, ALIAS, "recorded-candidate", gen_fp, corp_fp, retire_docs=(DOC_B,), previous=live
        )
        match = "different retirements"
    else:
        # A sidecar naming the live generation under another build identity.
        write_publish_state(progress, ALIAS, live, gen_fp, corp_fp, previous=None)
        match = "does not match its recorded identity"
    before = _resolution_snapshot(fake, progress, sidecar)
    with pytest.raises(RuntimeError, match=match):
        _run_main(monkeypatch, corpus, progress, *extra)
    assert _resolution_snapshot(fake, progress, sidecar) == before, f"{case}: refusal wrote state"




def test_retire_retry_recovers_its_plan_and_refuses_a_changed_request(tmp_path, monkeypatch):
    """After an interrupted run, a changed retirement fails closed; the identical
    command recovers the plan from the publish_state sidecar."""
    from scripts.make_synthetic_pdf import build as make_pdf

    from mainframe_rag.ingest import run_ingest
    from mainframe_rag.ingest.inventory import load_inventory

    fake, corpus, progress = _fresh_publish(tmp_path, monkeypatch)

    a_path = corpus / "doc_a.pdf"
    make_pdf(a_path, doc_id=DOC_A, title="Synthetic Doc A Rev 1")
    _build_doc_with_id(corpus, "doc_b", DOC_B)
    assert _run_main(monkeypatch, corpus, progress) == 0
    live_1 = fake.aliases[ALIAS]
    inv_1 = load_inventory(progress)
    rev_a = inv_1[str(a_path)].source_rev

    make_pdf(a_path, doc_id=DOC_A, title="Synthetic Doc A Rev 2")

    # Simulate interruption after document upsert/inventory append, before cutover
    real_apply = run_ingest.apply_approved_removals
    failed_once = False

    def fail_after_append(*args, **kwargs):
        nonlocal failed_once
        if not failed_once:
            failed_once = True
            raise RuntimeError("simulated crash after inventory append before swap")
        return real_apply(*args, **kwargs)

    monkeypatch.setattr(run_ingest, "apply_approved_removals", fail_after_append)
    with pytest.raises(RuntimeError, match="simulated crash"):
        _run_main(monkeypatch, corpus, progress, "--retire-doc", f"{DOC_A}@{rev_a}")

    inv_interrupted = load_inventory(progress)
    assert inv_interrupted[str(a_path)].source_rev != rev_a

    assert fake.aliases[ALIAS] == live_1
    assert any((p.payload or {}).get("source_rev") == rev_a for p in fake.collections[live_1])

    # A different retirement request is refused.
    with pytest.raises(RuntimeError, match="refusing a build the current inputs cannot explain"):
        _run_main(monkeypatch, corpus, progress, "--retire-doc", DOC_B)
    assert fake.aliases[ALIAS] == live_1

    # Retry the IDENTICAL command: recovers retire_plan from publish_state sidecar
    assert _run_main(monkeypatch, corpus, progress, "--retire-doc", f"{DOC_A}@{rev_a}") == 0
    live_2 = fake.aliases[ALIAS]
    assert live_2 != live_1
    assert not any((p.payload or {}).get("source_rev") == rev_a for p in fake.collections[live_2])


DOC_C = "SA22-0000-02"


def _crash_at_cutover(monkeypatch, run_ingest, *, after: bool):
    """Interrupt the first cutover just before (`after=False`) or just after
    the alias swap; later swaps run normally."""
    original_swap = run_ingest.swap_alias_to
    state = {"armed": True}

    def interrupted(*args, **kwargs):
        if state["armed"]:
            state["armed"] = False
            if after:
                original_swap(*args, **kwargs)
            raise RuntimeError("interrupted cutover")
        return original_swap(*args, **kwargs)

    monkeypatch.setattr(run_ingest, "swap_alias_to", interrupted)


def test_post_cutover_retry_refuses_a_changed_retirement_request(tmp_path, monkeypatch):
    """After the alias swapped, a retry that adds, replaces or
    drops a retirement is refused exactly like the pre-swap request, mutating
    nothing; the identical request then completes."""
    from mainframe_rag.ingest import run_ingest
    from mainframe_rag.ingest.publish import publish_state_path

    fake, corpus, progress = _fresh_publish(tmp_path, monkeypatch)
    a, _b = _two_doc_corpus(corpus)
    assert _run_main(monkeypatch, corpus, progress) == 0
    a.unlink()
    _crash_at_cutover(monkeypatch, run_ingest, after=True)
    with pytest.raises(RuntimeError, match="interrupted cutover"):
        _run_main(monkeypatch, corpus, progress, "--retire-doc", DOC_A)
    current = fake.aliases[ALIAS]
    sidecar = publish_state_path(progress, ALIAS)
    saved = (sidecar.read_bytes(), progress.read_bytes())
    for changed in (
        ("--retire-doc", DOC_A, "--retire-doc", DOC_B),  # adds a walked doc
        ("--retire-doc", DOC_B),  # replaces
        (),  # drops
    ):
        with pytest.raises(RuntimeError, match="different retirements"):
            _run_main(monkeypatch, corpus, progress, *changed)
        assert (sidecar.read_bytes(), progress.read_bytes()) == saved
        assert fake.aliases[ALIAS] == current
    assert DOC_B in _live_doc_ids(fake)
    assert _run_main(monkeypatch, corpus, progress, "--retire-doc", DOC_A) == 0
    assert not sidecar.exists()
    assert _live_doc_ids(fake) == {DOC_B}


@pytest.mark.parametrize("after_swap", [False, True], ids=["pre-swap", "post-swap"])
def test_retry_with_reordered_or_repeated_retire_flags_resumes(tmp_path, monkeypatch, after_swap):
    """Retirement scope is a set. The same documents in another
    argument order, or repeated, resume the recorded build instead of being
    refused as different retirements."""
    from mainframe_rag.ingest import run_ingest

    fake, corpus, progress = _fresh_publish(tmp_path, monkeypatch)
    a, b = _two_doc_corpus(corpus)
    _build_doc_with_id(corpus, "doc_c", DOC_C)
    assert _run_main(monkeypatch, corpus, progress) == 0
    a.unlink()
    b.unlink()
    _crash_at_cutover(monkeypatch, run_ingest, after=after_swap)
    with pytest.raises(RuntimeError, match="interrupted cutover"):
        _run_main(monkeypatch, corpus, progress, "--retire-doc", DOC_A, "--retire-doc", DOC_B)
    assert _run_main(
        monkeypatch, corpus, progress,
        "--retire-doc", DOC_B, "--retire-doc", DOC_A, "--retire-doc", DOC_B,
    ) == 0
    assert _live_doc_ids(fake) == {DOC_C}


def test_refused_doc_id_file_does_not_abort_a_retirement_publication(tmp_path, monkeypatch):
    """The retire-conflict walk skips a walked file whose doc_id is
    refused (no key exists to retire) instead of aborting the publication."""
    import json

    from scripts.make_synthetic_pdf import build_plain


    fake, corpus, progress = _fresh_publish(tmp_path, monkeypatch)
    _a, b = _two_doc_corpus(corpus)
    assert _run_main(monkeypatch, corpus, progress) == 0
    b.unlink()
    build_plain(corpus / "hid\u202eden.pdf")
    # The refused file is an error record, so the run exits 1 without
    # publishing; the retirement walk itself must not raise.
    assert _run_main(monkeypatch, corpus, progress, "--retire-doc", DOC_B) == 1
    records = [json.loads(line) for line in progress.read_text().splitlines() if line.strip()]
    assert [r["error_type"] for r in records if r["status"] == "error"] == ["DocIdRefused"]
    assert _live_doc_ids(fake) == {DOC_A, DOC_B}


def test_conflict_preflight_same_bytes_changed_label_replaces_old_revision(tmp_path, monkeypatch):
    """Same bytes + changed explicit label can replace/retire the old revision;
    conflict preflight derives intended revision from current parsed labels rather than
    historical inventory record."""
    from scripts.make_synthetic_pdf import build as make_pdf

    from mainframe_rag.ingest.inventory import load_inventory

    fake, corpus, progress = _fresh_publish(tmp_path, monkeypatch)

    a_path = corpus / "doc_a.pdf"
    make_pdf(a_path, doc_id=DOC_A, title="Doc A Initial Content")
    _build_doc_with_id(corpus, "doc_b", DOC_B)

    assert (
        _run_main(
            monkeypatch, corpus, progress, "--vendor", "ibm", "--product", "zos", "--version", "3.1"
        )
        == 0
    )
    live_1 = fake.aliases[ALIAS]
    inv_1 = load_inventory(progress)
    rev_3_1 = inv_1[str(a_path)].source_rev
    assert rev_3_1 and "3.1" in rev_3_1

    # Same bytes, new version 3.2, retiring 3.1.
    assert (
        _run_main(
            monkeypatch,
            corpus,
            progress,
            "--vendor",
            "ibm",
            "--product",
            "zos",
            "--version",
            "3.2",
            "--retire-doc",
            f"{DOC_A}@{rev_3_1}",
        )
        == 0
    )
    live_2 = fake.aliases[ALIAS]
    assert live_2 != live_1
    inv_2 = load_inventory(progress)
    rev_3_2 = inv_2[str(a_path)].source_rev
    assert rev_3_2 and "3.2" in rev_3_2
    assert not any((p.payload or {}).get("source_rev") == rev_3_1 for p in fake.collections[live_2])


def _revisions_in(fake: PublishFake, physical: str) -> set:
    return {(p.payload or {}).get("source_rev") for p in fake.collections.get(physical, [])}


def _marker_revisions_in(fake: PublishFake, physical: str) -> set:
    return {
        (p.payload or {}).get("source_rev")
        for p in fake.collections.get(f"{physical}__completions", [])
        if (p.payload or {}).get("doc_id")
    }


def test_duplicate_relabel_never_drops_a_committed_sibling_revision(tmp_path, monkeypatch):
    """A byte-identical copy elsewhere wins the duplicate election; the published
    revision is refused as residue, never swept, and only --retire-doc removes it."""
    import shutil

    from mainframe_rag.ingest import run_ingest
    from mainframe_rag.ingest.inventory import load_inventory
    from mainframe_rag.ingest.publish import publish_state_path

    _publish_env(monkeypatch)
    fake = PublishFake()
    monkeypatch.setattr(run_ingest, "_get_qdrant", lambda settings: fake)
    corpus = tmp_path / "corpus"
    progress = tmp_path / "inv.jsonl"
    old_path = corpus / "ibm" / "zos" / "2.5" / "SA22-0000-00_alpha.pdf"
    _build_doc_with_id(old_path.parent, old_path.stem, DOC_A)
    assert _run_main(monkeypatch, corpus, progress) == 0
    live_1 = fake.aliases[ALIAS]
    rev_old = load_inventory(progress)[str(old_path)].source_rev
    assert rev_old and "|2.5|" in rev_old
    points_before = [(p.id, dict(p.payload or {})) for p in fake.collections[live_1]]

    new_path = corpus / "0ibm" / "zos" / "3.0" / "SA22-0000-00_alpha.pdf"
    new_path.parent.mkdir(parents=True)
    shutil.copyfile(old_path, new_path)
    with pytest.raises(RuntimeError, match="unmarked residue"):
        _run_main(monkeypatch, corpus, progress)
    assert fake.aliases[ALIAS] == live_1, "a refusal moves no alias"
    assert [(p.id, dict(p.payload or {})) for p in fake.collections[live_1]] == points_before
    rev_new = load_inventory(progress)[str(new_path)].source_rev
    assert rev_new and rev_new != rev_old
    staging = next(g for g in _gen_collections(fake) if g != live_1)
    assert _revisions_in(fake, staging) == {rev_old, rev_new}, "sibling kept, never swept"

    # Documented path through: abandon the refused build, retire explicitly.
    publish_state_path(progress, ALIAS).unlink()
    assert _run_main(monkeypatch, corpus, progress, "--retire-doc", f"{DOC_A}@{rev_old}") == 0
    live_2 = fake.aliases[ALIAS]
    assert live_2 not in (live_1, staging)
    assert _revisions_in(fake, live_2) == {rev_new}
    assert _marker_revisions_in(fake, live_2) == {rev_new}, "no orphaned marker"
    assert _revisions_in(fake, live_1) == {rev_old}, "superseded generation retained"
    # The next ordinary run is steady state.
    assert _run_main(monkeypatch, corpus, progress) == 0
    assert fake.aliases[ALIAS] == live_2


def test_relabel_after_inventory_loss_recovers_by_republishing_original_labels(tmp_path, monkeypatch):
    """With the inventory lost, recovery is: abandon the refused build, republish
    (forced) under the original labels to rebuild the inventory, then relabel."""
    from mainframe_rag.ingest.inventory import load_inventory
    from mainframe_rag.ingest.publish import publish_state_path

    fake, corpus, progress = _fresh_publish(tmp_path, monkeypatch)
    path = _build_doc_with_id(corpus, "doc_a", DOC_A)
    original = ("--vendor", "ibm", "--product", "zos", "--version", "2.5")
    relabel = ("--vendor", "ibm", "--product", "zos", "--version", "3.0")
    assert _run_main(monkeypatch, corpus, progress, *original) == 0
    live_1 = fake.aliases[ALIAS]
    rev_old = load_inventory(progress)[str(path)].source_rev
    progress.unlink()  # the inventory is lost

    with pytest.raises(RuntimeError, match="unmarked residue"):
        _run_main(monkeypatch, corpus, progress, *relabel)
    publish_state_path(progress, ALIAS).unlink()  # abandon the refused build
    with pytest.raises(RuntimeError, match="unapproved revision"):
        _run_main(monkeypatch, corpus, progress, *relabel, "--retire-doc", f"{DOC_A}@{rev_old}")
    assert fake.aliases[ALIAS] == live_1, "refusals move no alias"

    assert _run_main(monkeypatch, corpus, progress, *original, "--reingest") == 0
    assert load_inventory(progress)[str(path)].source_rev == rev_old, "inventory rebuilt"
    live_2 = fake.aliases[ALIAS]
    assert _revisions_in(fake, live_2) == {rev_old}

    assert _run_main(monkeypatch, corpus, progress, *relabel) == 0
    live_3 = fake.aliases[ALIAS]
    rev_new = load_inventory(progress)[str(path)].source_rev
    assert rev_new != rev_old
    assert _revisions_in(fake, live_3) == {rev_new}
    assert _marker_revisions_in(fake, live_3) == {rev_new}, "no orphaned marker"
    assert _revisions_in(fake, live_1) == {rev_old}, "superseded generation retained"
    assert _run_main(monkeypatch, corpus, progress, *relabel) == 0
    assert fake.aliases[ALIAS] == live_3, "the next ordinary run is steady state"


def _lost_inventory_relabel(tmp_path, monkeypatch, fake):
    """Publish DOC_A under version 2.5, lose the progress file, then relabel to
    3.0: the refused build is abandoned. Returns (corpus, progress, path,
    relabel args, live, old revision)."""
    from mainframe_rag.ingest import run_ingest
    from mainframe_rag.ingest.inventory import load_inventory
    from mainframe_rag.ingest.publish import publish_state_path

    _publish_env(monkeypatch)
    monkeypatch.setattr(run_ingest, "_get_qdrant", lambda settings: fake)
    corpus = tmp_path / "corpus"
    corpus.mkdir()
    progress = tmp_path / "inv.jsonl"
    path = _build_doc_with_id(corpus, "doc_a", DOC_A)
    labels = ("--vendor", "ibm", "--product", "zos")
    assert _run_main(monkeypatch, corpus, progress, *labels, "--version", "2.5") == 0
    live = fake.aliases[ALIAS]
    rev_old = load_inventory(progress)[str(path)].source_rev
    progress.unlink()  # the inventory is lost
    relabel = (*labels, "--version", "3.0")
    with pytest.raises(RuntimeError, match="unmarked residue"):
        _run_main(monkeypatch, corpus, progress, *relabel)
    publish_state_path(progress, ALIAS).unlink()  # abandon the refused build
    return corpus, progress, path, relabel, live, rev_old


def test_authorize_from_catalog_retires_a_published_revision_after_inventory_loss(tmp_path, monkeypatch, capsys):
    """With the inventory lost, `--authorize-from-catalog` lets --retire-doc name a
    revision the live sealed catalog lists and verifies; without it the run refuses."""
    from mainframe_rag.ingest.inventory import load_inventory

    fake = PublishFake()
    corpus, progress, path, relabel, live_1, rev_old = _lost_inventory_relabel(
        tmp_path, monkeypatch, fake
    )
    retire = ("--retire-doc", f"{DOC_A}@{rev_old}")
    with pytest.raises(RuntimeError, match="unapproved revision"):
        _run_main(monkeypatch, corpus, progress, *relabel, *retire)
    assert fake.aliases[ALIAS] == live_1, "without the flag the inventory is the only authority"

    capsys.readouterr()
    assert _run_main(monkeypatch, corpus, progress, *relabel, *retire, "--authorize-from-catalog") == 0
    lines = [line for line in capsys.readouterr().err.splitlines() if "retire_authorized_from_catalog" in line]
    assert len(lines) == 1 and rev_old in lines[0], "the catalog approval is logged, ids only"
    live_2 = fake.aliases[ALIAS]
    assert live_2 != live_1
    rev_new = load_inventory(progress)[str(path)].source_rev
    assert _revisions_in(fake, live_2) == {rev_new}
    assert _marker_revisions_in(fake, live_2) == {rev_new}, "no orphaned marker"
    assert _revisions_in(fake, live_1) == {rev_old}, "superseded generation retained"

    assert _run_main(monkeypatch, corpus, progress, *relabel) == 0
    assert fake.aliases[ALIAS] == live_2, "the next ordinary run is steady state"
    assert rev_old not in _revisions_in(fake, live_2), "the retired revision stays retired"


@pytest.mark.parametrize("case", ["without_retire_doc", "not_in_catalog", "uncommitted"])
def test_authorize_from_catalog_refusals_mutate_nothing(tmp_path, monkeypatch, case):
    """No --retire-doc, an unlisted revision, or a listed one that no longer verifies
    each refuse with a fixed message and stable code, before any build."""
    fake = PublishFake()
    corpus, progress, _, relabel, live, rev_old = _lost_inventory_relabel(
        tmp_path, monkeypatch, fake
    )
    if case == "without_retire_doc":
        extra: tuple[str, ...] = ()
        code = "retire_catalog_requires_retire_doc"
    elif case == "not_in_catalog":
        extra = ("--retire-doc", f"{DOC_A}@ibm|zos|2.5|{'f' * 64}")
        code = "retire_not_in_catalog"
    else:
        extra = ("--retire-doc", f"{DOC_A}@{rev_old}")
        code = "retire_not_committed"
        damaged = next(p for p in fake.collections[live] if p.payload["source_rev"] == rev_old)
        fake.collections[live].remove(damaged)
    gens_before = _gen_collections(fake)
    with pytest.raises(RuntimeError) as excinfo:
        _run_main(monkeypatch, corpus, progress, *relabel, *extra, "--authorize-from-catalog")
    assert getattr(excinfo.value, "code", None) == code
    assert str(excinfo.value).startswith(f"{code}: ")
    assert "/" not in str(excinfo.value).split("(")[0], "fixed text, ids only"
    assert fake.aliases[ALIAS] == live
    assert _gen_collections(fake) == gens_before, "a refusal builds nothing"


def test_authorize_from_catalog_logs_nothing_when_the_inventory_approves(tmp_path, monkeypatch, capsys):
    """`retire_authorized_from_catalog` is logged only when the catalog, not the
    inventory, approved the revision."""

    fake, corpus, progress = _fresh_publish(tmp_path, monkeypatch)
    _, b_path = _two_doc_corpus(corpus)
    assert _run_main(monkeypatch, corpus, progress) == 0
    b_path.unlink()
    capsys.readouterr()
    assert _run_main(monkeypatch, corpus, progress, "--retire-doc", DOC_B,
                     "--authorize-from-catalog") == 0
    err = capsys.readouterr().err
    assert '"action":"publish"' in err, "the run's own log lines are captured"
    assert _live_doc_ids(fake) == {DOC_A}
    assert "retire_authorized_from_catalog" not in err


def test_same_path_reissue_with_a_new_form_number_cuts_over_by_lineage(tmp_path, monkeypatch):
    """The path's inventory lineage names the replaced revision even under a new form
    number; no --retire-doc is needed."""
    from scripts.make_synthetic_pdf import build as make_pdf

    from mainframe_rag.ingest.inventory import load_inventory

    fake, corpus, progress = _fresh_publish(tmp_path, monkeypatch)
    manual = corpus / "manual.pdf"
    make_pdf(manual, doc_id="GX28-1234-00", title="Original Issue")
    _build_doc_with_id(corpus, "doc_b", DOC_B)
    assert _run_main(monkeypatch, corpus, progress) == 0
    live_1 = fake.aliases[ALIAS]
    old = load_inventory(progress)[str(manual)]
    assert old.doc_id == "GX28-1234-00" and old.source_rev

    make_pdf(manual, doc_id="SC33-5678-00", title="Reissued Manual")
    assert _run_main(monkeypatch, corpus, progress) == 0
    live_2 = fake.aliases[ALIAS]
    assert live_2 != live_1
    new = load_inventory(progress)[str(manual)]
    assert new.doc_id == "SC33-5678-00" and new.source_rev != old.source_rev
    assert _live_doc_ids(fake) == {"SC33-5678-00", DOC_B}
    assert old.source_rev not in _revisions_in(fake, live_2)
    assert old.source_rev not in _marker_revisions_in(fake, live_2), "no orphaned marker"
    assert old.source_rev in _revisions_in(fake, live_1), "superseded generation retained"
    assert _run_main(monkeypatch, corpus, progress) == 0
    assert fake.aliases[ALIAS] == live_2, "the next ordinary run is steady state"


# --- Refresh lineage over every complete revision of a path -----------------
#
# A changed document's first attempt can leave a latest record that names the
# new revision or nothing (error, empty, dry, or a republish after a hand
# rollback). The old revision, inherited from live, must still be replaced by
# the NEXT ORDINARY run: lineage covers every revision a complete record of the
# path stamped, plus the latest record's.


def _published_then_edited(tmp_path, monkeypatch):
    """Publish DOC_A at revision A, then change the file's bytes (same doc id).
    Returns (fake, corpus, progress, path, revision A, live generation)."""
    from scripts.make_synthetic_pdf import build as make_pdf

    from mainframe_rag.ingest.inventory import load_inventory

    fake, corpus, progress = _published_one(tmp_path, monkeypatch)
    path = corpus / "doc_a.pdf"
    rev_a = load_inventory(progress)[str(path)].source_rev
    assert rev_a and _revisions_in(fake, fake.aliases[ALIAS]) == {rev_a}
    make_pdf(path, doc_id=DOC_A, title="Revised Reference")
    return fake, corpus, progress, path, rev_a, fake.aliases[ALIAS]


def _next_ordinary_run_cuts_over(monkeypatch, fake, corpus, progress, path, rev_old, live_old):
    """The next ordinary run publishes the walked revision alone: the old
    revision's points and markers are gone from the new live generation, the
    superseded generation is retained, and one more run is steady state."""
    from mainframe_rag.ingest.inventory import load_inventory

    assert _run_main(monkeypatch, corpus, progress) == 0
    live = fake.aliases[ALIAS]
    assert live != live_old
    rev_new = load_inventory(progress)[str(path)].source_rev
    assert rev_new and rev_new != rev_old
    assert _revisions_in(fake, live) == {rev_new}, "the old revision's points are gone"
    assert _marker_revisions_in(fake, live) == {rev_new}, "no orphaned marker"
    assert rev_old in _revisions_in(fake, live_old), "superseded generation retained"
    assert _run_main(monkeypatch, corpus, progress) == 0
    assert fake.aliases[ALIAS] == live, "the next ordinary run is steady state"
    return live


def test_failed_embed_of_a_changed_document_keeps_its_lineage(tmp_path, monkeypatch):
    """The changed document's embed fails (e.g. a gateway timeout), so
    its latest record is `error` with no source revision. The next ordinary
    run still replaces the published revision and cuts over."""
    from mainframe_rag.ingest import run_ingest
    from mainframe_rag.ingest.inventory import load_inventory

    fake, corpus, progress, path, rev_a, live_1 = _published_then_edited(tmp_path, monkeypatch)

    def failing_embed(*args, **kwargs):
        raise RuntimeError("injected embed failure")

    with monkeypatch.context() as m:
        m.setattr(run_ingest, "embed_batch", failing_embed)
        assert _run_main(monkeypatch, corpus, progress) == 1
    failed = load_inventory(progress)[str(path)]
    assert failed.status == "error" and failed.source_rev is None
    assert fake.aliases[ALIAS] == live_1
    _next_ordinary_run_cuts_over(monkeypatch, fake, corpus, progress, path, rev_a, live_1)


def test_storage_failure_before_the_lineage_delete_keeps_the_lineage(tmp_path, monkeypatch):
    """A storage failure in the refresh, before the lineage
    delete, records `error` stamped with the NEW revision. The next ordinary
    run still replaces the published revision and cuts over."""
    from mainframe_rag.ingest import run_ingest
    from mainframe_rag.ingest.inventory import load_inventory

    fake, corpus, progress, path, rev_a, live_1 = _published_then_edited(tmp_path, monkeypatch)

    def failing_delete(*args, **kwargs):
        raise RuntimeError("injected storage failure")

    with monkeypatch.context() as m:
        m.setattr(run_ingest, "delete_completion", failing_delete)
        assert _run_main(monkeypatch, corpus, progress) == 1
    failed = load_inventory(progress)[str(path)]
    assert failed.status == "error" and failed.source_rev not in (None, rev_a)
    assert fake.aliases[ALIAS] == live_1
    _next_ordinary_run_cuts_over(monkeypatch, fake, corpus, progress, path, rev_a, live_1)


def test_empty_revision_then_a_fixed_file_keeps_the_lineage(tmp_path, monkeypatch):
    """The changed file is empty (no text), so its latest
    record is `empty`. The operator abandons the refused build and fixes the
    file; the next ordinary run replaces the published revision."""
    import pymupdf

    from mainframe_rag.ingest.inventory import load_inventory
    from mainframe_rag.ingest.publish import publish_state_path

    fake, corpus, progress, path, rev_a, live_1 = _published_then_edited(tmp_path, monkeypatch)
    blank = pymupdf.open()
    blank.new_page()
    blank.save(path)
    blank.close()
    assert _run_main(monkeypatch, corpus, progress) == 1
    empty = load_inventory(progress)[str(path)]
    assert empty.status == "empty" and empty.source_rev not in (None, rev_a)
    assert fake.aliases[ALIAS] == live_1
    publish_state_path(progress, ALIAS).unlink()  # abandon the refused build

    from scripts.make_synthetic_pdf import build as make_pdf

    make_pdf(path, doc_id=DOC_A, title="Fixed Reference")
    _next_ordinary_run_cuts_over(monkeypatch, fake, corpus, progress, path, rev_a, live_1)


def test_dry_run_with_the_same_progress_file_keeps_the_lineage(tmp_path, monkeypatch):
    """A --dry-run sharing the progress file records `dry`
    for the changed document. The next real run replaces the published
    revision and cuts over."""
    from mainframe_rag.ingest.inventory import load_inventory

    fake, corpus, progress, path, rev_a, live_1 = _published_then_edited(tmp_path, monkeypatch)
    assert _run_main(monkeypatch, corpus, progress, "--dry-run") == 0
    dry = load_inventory(progress)[str(path)]
    assert dry.status == "dry" and dry.source_rev not in (None, rev_a)
    assert fake.aliases[ALIAS] == live_1
    _next_ordinary_run_cuts_over(monkeypatch, fake, corpus, progress, path, rev_a, live_1)


def test_republish_after_a_hand_rollback_keeps_the_lineage(tmp_path, monkeypatch):
    """Revision B is published, then the operator swaps the
    alias back to A's generation by hand. The latest record names B, but the
    next build clones A's generation: the ordinary run replaces A again."""
    from mainframe_rag.ingest.inventory import load_inventory
    from mainframe_rag.ingest.qdrant_io import swap_alias_to

    fake, corpus, progress, path, rev_a, live_1 = _published_then_edited(tmp_path, monkeypatch)
    assert _run_main(monkeypatch, corpus, progress) == 0
    live_2 = fake.aliases[ALIAS]
    rev_b = load_inventory(progress)[str(path)].source_rev
    assert live_2 != live_1 and _revisions_in(fake, live_2) == {rev_b}
    swap_alias_to(fake, _settings(qdrant_collection=ALIAS), live_1, live_2)
    assert fake.aliases[ALIAS] == live_1
    live_3 = _next_ordinary_run_cuts_over(monkeypatch, fake, corpus, progress, path, rev_a, live_1)
    assert live_3 != live_2, "a fresh generation, never the rolled-back one rebound"


def test_unreadable_changed_file_keeps_the_lineage(tmp_path, monkeypatch):
    """The changed file cannot be read on the first attempt, so its latest
    record is `error` with no source revision. Once readable, the next
    ordinary run replaces the published revision and cuts over."""
    from mainframe_rag.ingest.inventory import load_inventory

    fake, corpus, progress, path, rev_a, live_1 = _published_then_edited(tmp_path, monkeypatch)
    path.chmod(0)
    try:
        assert _run_main(monkeypatch, corpus, progress) == 1
    finally:
        path.chmod(0o644)
    failed = load_inventory(progress)[str(path)]
    assert failed.status == "error" and failed.source_rev is None
    assert fake.aliases[ALIAS] == live_1
    _next_ordinary_run_cuts_over(monkeypatch, fake, corpus, progress, path, rev_a, live_1)


def test_failed_lineage_delete_keeps_the_lineage(tmp_path, monkeypatch):
    """Deleting the old revision's points raises before anything is deleted,
    so the record is `error` stamped with the new revision. The next ordinary
    run replaces the published revision and cuts over."""
    from mainframe_rag.ingest import run_ingest
    from mainframe_rag.ingest.inventory import load_inventory

    fake, corpus, progress, path, rev_a, live_1 = _published_then_edited(tmp_path, monkeypatch)

    def failing_delete(*args, **kwargs):
        raise RuntimeError("injected storage failure")

    with monkeypatch.context() as m:
        m.setattr(run_ingest, "delete_by_revision", failing_delete)
        assert _run_main(monkeypatch, corpus, progress) == 1
    failed = load_inventory(progress)[str(path)]
    assert failed.status == "error" and failed.source_rev not in (None, rev_a)
    assert fake.aliases[ALIAS] == live_1
    _next_ordinary_run_cuts_over(monkeypatch, fake, corpus, progress, path, rev_a, live_1)


def test_double_fault_across_an_abandoned_build_keeps_the_lineage(tmp_path, monkeypatch):
    """B's upsert writes part of its points and fails; the file then changes
    again, the operator abandons the refused build, and C's embed fails too.
    The next ordinary run still replaces the published revision A with C."""
    from scripts.make_synthetic_pdf import build as make_pdf

    from mainframe_rag.ingest import run_ingest
    from mainframe_rag.ingest.inventory import load_inventory
    from mainframe_rag.ingest.publish import publish_state_path

    fake, corpus, progress, path, rev_a, live_1 = _published_then_edited(tmp_path, monkeypatch)
    real_upsert = run_ingest.upsert_chunks

    def partial_upsert(client, settings, parsed, chunks, vectors, *args, **kwargs):
        real_upsert(client, settings, parsed, chunks[:2], vectors[:2], *args, **kwargs)
        raise RuntimeError("injected partial upsert")

    def failing_embed(*args, **kwargs):
        raise RuntimeError("injected embed failure")

    with monkeypatch.context() as m:
        m.setattr(run_ingest, "upsert_chunks", partial_upsert)
        assert _run_main(monkeypatch, corpus, progress) == 1
    make_pdf(path, doc_id=DOC_A, title="Third Reference")
    with pytest.raises(RuntimeError, match="for different inputs"):
        _run_main(monkeypatch, corpus, progress)
    assert fake.aliases[ALIAS] == live_1
    publish_state_path(progress, ALIAS).unlink()  # abandon the refused build
    with monkeypatch.context() as m:
        m.setattr(run_ingest, "embed_batch", failing_embed)
        assert _run_main(monkeypatch, corpus, progress) == 1
    failed = load_inventory(progress)[str(path)]
    assert failed.status == "error" and failed.source_rev is None
    assert fake.aliases[ALIAS] == live_1
    _next_ordinary_run_cuts_over(monkeypatch, fake, corpus, progress, path, rev_a, live_1)


def test_a_build_refused_under_latest_only_lineage_recovers_by_abandoning_it(tmp_path, monkeypatch):
    """A build refused under the older latest-record-only lineage still refuses on a
    plain rerun; removing the publish sidecar is the recovery."""
    from mainframe_rag.ingest import run_ingest
    from mainframe_rag.ingest.publish import publish_state_path

    fake, corpus, progress, path, rev_a, live_1 = _published_then_edited(tmp_path, monkeypatch)

    def failing_embed(*args, **kwargs):
        raise RuntimeError("injected embed failure")

    with monkeypatch.context() as m:
        m.setattr(run_ingest, "complete_revision_history", lambda progress: {})  # latest record only
        with monkeypatch.context() as m2:
            m2.setattr(run_ingest, "embed_batch", failing_embed)
            assert _run_main(monkeypatch, corpus, progress) == 1
        with pytest.raises(RuntimeError, match="unmarked residue"):
            _run_main(monkeypatch, corpus, progress)
    with pytest.raises(RuntimeError, match="unmarked residue"):
        _run_main(monkeypatch, corpus, progress)
    assert fake.aliases[ALIAS] == live_1
    publish_state_path(progress, ALIAS).unlink()
    _next_ordinary_run_cuts_over(monkeypatch, fake, corpus, progress, path, rev_a, live_1)


def test_lineage_never_takes_a_revision_another_path_serves(tmp_path, monkeypatch):
    """Path q serves path p's old bytes (revision A); when p changes again, p's history
    must not delete q's revision A."""
    import shutil

    from scripts.make_synthetic_pdf import build as make_pdf

    from mainframe_rag.ingest.inventory import load_inventory

    fake, corpus, progress = _published_one(tmp_path, monkeypatch)
    path = corpus / "doc_a.pdf"
    rev_a = load_inventory(progress)[str(path)].source_rev
    a_bytes = tmp_path / "a-copy.pdf"
    shutil.copyfile(path, a_bytes)  # the original revision's exact bytes
    make_pdf(path, doc_id=DOC_A, title="Revised Reference")
    assert _run_main(monkeypatch, corpus, progress) == 0  # p publishes B
    rev_b = load_inventory(progress)[str(path)].source_rev
    other = corpus / f"{DOC_B}_copy.pdf"
    shutil.copyfile(a_bytes, other)
    assert _run_main(monkeypatch, corpus, progress) == 0  # q publishes A
    q = load_inventory(progress)[str(other)]
    assert q.source_rev == rev_a and q.doc_id == DOC_B
    live_q = fake.aliases[ALIAS]
    assert _revisions_in(fake, live_q) == {rev_a, rev_b}

    make_pdf(path, doc_id=DOC_A, title="Third Reference")
    assert _run_main(monkeypatch, corpus, progress) == 0
    live = fake.aliases[ALIAS]
    rev_c = load_inventory(progress)[str(path)].source_rev
    assert rev_c not in (rev_a, rev_b)
    assert _revisions_in(fake, live) == {rev_a, rev_c}, "q's revision A is never p's lineage"
    assert _marker_revisions_in(fake, live) == {rev_a, rev_c}
    assert _run_main(monkeypatch, corpus, progress) == 0
    assert fake.aliases[ALIAS] == live


def test_stale_completion_markers_revision_scoped_exclusion():
    """stale_completion_markers excuses only the retired revision,
    not retained sibling revisions of the same document."""
    from mainframe_rag.ingest.completion import stale_completion_markers

    fake = PublishFake()
    settings = _settings(qdrant_collection="coll")
    completions = "coll__completions"
    fake.collections[completions] = [
        SimpleNamespace(
            id="p1",
            payload={"doc_id": "DOC_A", "source_rev": "rev1", "manifest_digest": "old"},
        ),
        SimpleNamespace(
            id="p2",
            payload={"doc_id": "DOC_A", "source_rev": "rev2", "manifest_digest": "old"},
        ),
    ]
    retire_plan = {"DOC_A": {"revs": {"rev1"}, "whole": False}}
    count, labels = stale_completion_markers(
        fake,
        settings,
        "new_digest",
        exclude_doc_ids=frozenset({"DOC_A"}),
        retire_plan=retire_plan,
    )
    assert count == 1
    assert "DOC_A@rev2" in labels

    retire_plan_whole = {"DOC_A": {"revs": {"rev1", "rev2"}, "whole": True}}
    count_whole, labels_whole = stale_completion_markers(
        fake,
        settings,
        "new_digest",
        exclude_doc_ids=frozenset({"DOC_A"}),
        retire_plan=retire_plan_whole,
    )
    assert count_whole == 0
    assert labels_whole == []


@pytest.mark.parametrize(
    ("changed_representation", "damage"),
    [(False, damage) for damage in (None, "text", "point", "marker", "marker_digest")]
    + [(True, None)],
)
def test_forced_build_retry_keeps_verified_document_checkpoint(tmp_path, monkeypatch, changed_representation, damage):
    import json

    from mainframe_rag.ingest import run_ingest
    from mainframe_rag.ingest.publish import publish_state_path

    _publish_env(monkeypatch)
    monkeypatch.setenv("INGEST_UPSERT_STREAMS", "1")
    fake = PublishFake()
    monkeypatch.setattr(run_ingest, "_get_qdrant", lambda settings: fake)
    corpus = tmp_path / "corpus"
    corpus.mkdir()
    progress = tmp_path / "inv.jsonl"
    _two_doc_corpus(corpus)
    assert _run_main(monkeypatch, corpus, progress) == 0
    live = fake.aliases[ALIAS]
    live_before = [p.model_dump() for p in fake.collections[live]]
    if changed_representation:
        monkeypatch.setenv("EMBED_MODEL_REVISION", "new-synthetic-revision")

    original_parse = run_ingest._parse_one
    parsed = []

    def capture_parse(args):
        parsed.append(Path(args[0]).stem)
        return original_parse(args)

    original_upsert = run_ingest._upsert_one
    upserted = []

    def failing_upsert(doc, *args, **kwargs):
        if doc.doc_id == DOC_B:
            raise RuntimeError("synthetic connection interruption")
        upserted.append(doc.doc_id)
        return original_upsert(doc, *args, **kwargs)

    monkeypatch.setattr(run_ingest, "_parse_one", capture_parse)
    monkeypatch.setattr(run_ingest, "_upsert_one", failing_upsert)
    assert _run_main(monkeypatch, corpus, progress, "--reingest") == 1
    assert sorted(parsed) == ["doc_a", "doc_b"]  # New forced build must redo both.
    assert upserted == [DOC_A]
    assert fake.aliases[ALIAS] == live
    assert [p.model_dump() for p in fake.collections[live]] == live_before
    state_path = publish_state_path(progress, ALIAS)
    staging = json.loads(state_path.read_text())["staging"]
    checkpoint = [p.model_dump() for p in fake.collections[staging] if p.payload.get("doc_id") == DOC_A]
    if damage == "text":
        next(p for p in fake.collections[staging] if p.payload.get("doc_id") == DOC_A).payload["text"] = "Corrupt stored text"
    elif damage == "point":
        point = next(p for p in fake.collections[staging] if p.payload.get("doc_id") == DOC_A)
        fake.collections[staging].remove(point)
    elif damage in ("marker", "marker_digest", "wrong_target"):
        markers = fake.collections[staging + "__completions"]
        marker = next(p for p in markers if p.payload.get("doc_id") == DOC_A and p.payload.get("target_collection") == staging)
        if damage == "marker":
            markers.remove(marker)
        elif damage == "marker_digest":
            marker.payload["manifest_digest"] = "stale-contract"
        else:
            marker.payload["target_collection"] = live
    parsed.clear()

    def capture_upsert(doc, *args, **kwargs):
        upserted.append(doc.doc_id)
        return original_upsert(doc, *args, **kwargs)

    upserted.clear()
    monkeypatch.setattr(run_ingest, "_upsert_one", capture_upsert)
    assert _run_main(monkeypatch, corpus, progress, "--reingest") == 0
    assert sorted(parsed) == (["doc_a", "doc_b"] if damage else ["doc_b"])
    assert sorted(upserted) == ([DOC_A, DOC_B] if damage else [DOC_B])
    assert fake.aliases[ALIAS] == staging and not state_path.exists()
    if damage is None:
        assert [p.model_dump() for p in fake.collections[staging] if p.payload.get("doc_id") == DOC_A] == checkpoint
    assert [p.model_dump() for p in fake.collections[live]] == live_before
    parsed.clear()
    upserted.clear()
    assert _run_main(monkeypatch, corpus, progress) == 0
    assert parsed == upserted == []  # The next ordinary operation is read-only.
    assert _run_main(monkeypatch, corpus, progress, "--reingest") == 0
    assert sorted(parsed) == ["doc_a", "doc_b"]  # A new deliberate repair still rebuilds all.


def test_interrupted_first_build_resumes_only_under_explicit_reingest(tmp_path, monkeypatch):
    """A plain retry of an interrupted first build refuses before any parse or write;
    --reingest reuses the verified checkpoint and publishes once."""
    import json

    from mainframe_rag.ingest import run_ingest
    from mainframe_rag.ingest.publish import publish_state_path

    _publish_env(monkeypatch)
    monkeypatch.setenv("INGEST_UPSERT_STREAMS", "1")
    fake = PublishFake()
    monkeypatch.setattr(run_ingest, "_get_qdrant", lambda settings: fake)
    corpus = tmp_path / "corpus"
    corpus.mkdir()
    progress = tmp_path / "inv.jsonl"
    _two_doc_corpus(corpus)

    original_parse = run_ingest._parse_one
    original_upsert = run_ingest._upsert_one
    parsed: list[str] = []
    upserted: list[str] = []

    def capture_parse(args):
        parsed.append(Path(args[0]).stem)
        return original_parse(args)

    def failing_upsert(doc, *args, **kwargs):
        if doc.doc_id == DOC_B:
            raise RuntimeError("synthetic connection interruption")
        upserted.append(doc.doc_id)
        return original_upsert(doc, *args, **kwargs)

    monkeypatch.setattr(run_ingest, "_parse_one", capture_parse)
    monkeypatch.setattr(run_ingest, "_upsert_one", failing_upsert)
    assert _run_main(monkeypatch, corpus, progress) == 1
    assert ALIAS not in fake.aliases  # No partial corpus is ever published.
    state_path = publish_state_path(progress, ALIAS)
    staging = json.loads(state_path.read_text())["staging"]
    checkpoint = [p.model_dump() for p in fake.collections[staging] if p.payload.get("doc_id") == DOC_A]
    assert checkpoint and upserted == [DOC_A]

    def capture_upsert(doc, *args, **kwargs):
        upserted.append(doc.doc_id)
        return original_upsert(doc, *args, **kwargs)

    monkeypatch.setattr(run_ingest, "_upsert_one", capture_upsert)
    stored = {name: [p.model_dump() for p in points] for name, points in fake.collections.items()}
    parsed.clear()
    upserted.clear()
    with pytest.raises(RuntimeError, match="unfinished representation migration"):
        _run_main(monkeypatch, corpus, progress)
    assert parsed == upserted == []
    assert {name: [p.model_dump() for p in points] for name, points in fake.collections.items()} == stored
    assert ALIAS not in fake.aliases

    assert _run_main(monkeypatch, corpus, progress, "--reingest") == 0
    assert parsed == ["doc_b"] and upserted == [DOC_B]
    assert fake.aliases[ALIAS] == staging and not state_path.exists()
    assert [p.model_dump() for p in fake.collections[staging] if p.payload.get("doc_id") == DOC_A] == checkpoint
    parsed.clear()
    upserted.clear()
    assert _run_main(monkeypatch, corpus, progress) == 0
    assert parsed == upserted == []


@pytest.mark.parametrize("after_commit", [False, True])
def test_forced_retry_after_all_checkpoints_does_no_embedding(tmp_path, monkeypatch, after_commit):

    from mainframe_rag.ingest import run_ingest

    fake, corpus, progress = _published_pair(tmp_path, monkeypatch)
    live = fake.aliases[ALIAS]
    monkeypatch.setenv("EMBED_MODEL_REVISION", "new-synthetic-revision")
    real_commit = run_ingest._commit_migration_representation

    def interrupted_commit(*args, **kwargs):
        if after_commit:
            real_commit(*args, **kwargs)
        raise RuntimeError("synthetic crash around commit")

    monkeypatch.setattr(run_ingest, "_commit_migration_representation", interrupted_commit)
    with pytest.raises(RuntimeError, match="synthetic crash around commit"):
        _run_main(monkeypatch, corpus, progress, "--reingest")
    assert fake.aliases[ALIAS] == live
    monkeypatch.setattr(run_ingest, "_commit_migration_representation", real_commit)

    def no_more_embedding(*args, **kwargs):
        raise AssertionError("all documents already have durable verified checkpoints")

    monkeypatch.setattr(run_ingest, "_parse_one", no_more_embedding)
    assert _run_main(monkeypatch, corpus, progress, "--reingest") == 0
    assert fake.aliases[ALIAS] != live
    assert _run_main(monkeypatch, corpus, progress) == 0


# ------------------------------------------- staging distribution gate
class _DistFake:

    def __init__(self, params_by_collection=None, missing=(), get_error=None):
        self.params_by_collection = dict(params_by_collection or {})
        self.missing = set(missing)
        self.get_error = get_error

    def collection_exists(self, name):
        return name not in self.missing

    def get_collection(self, name):
        if self.get_error is not None:
            raise self.get_error
        if name not in self.params_by_collection:
            raise RuntimeError(f"collection {name} not found")
        params = self.params_by_collection[name]
        return SimpleNamespace(config=SimpleNamespace(params=params))


def _dist_settings(staging="genA", **overrides):
    kw = {
        "embed_mode": "hash",
        "qdrant_collection": staging,
        "qdrant_shard_number": 6,
        "qdrant_replication_factor": 3,
        "qdrant_write_consistency_factor": 2,
        "_env_file": None,
    }
    kw.update(overrides)
    return Settings(**kw)


def _dist_params(shards=6, rf=3, w=2):
    return SimpleNamespace(
        shard_number=shards, replication_factor=rf, write_consistency_factor=w
    )


def test_staging_distribution_gate_passes_only_the_selected_policy():
    staging = "genA"
    # No policy: passthrough, even with nothing stored.
    assert verify_staging_distribution(_DistFake(missing=(staging, f"{staging}__completions")), _settings()) == []
    matching = _DistFake({staging: _dist_params(), f"{staging}__completions": _dist_params()})
    assert verify_staging_distribution(matching, _dist_settings(staging)) == []
    # A partial explicit selection gates only its keys; unselected keys, even
    # wildly different, do not block.
    odd = _DistFake({
        staging: _dist_params(shards=99, rf=3, w=2),
        f"{staging}__completions": _dist_params(shards=99, rf=3, w=2),
    })
    partial = _settings(qdrant_collection=staging, qdrant_replication_factor=3, _env_file=None)
    assert verify_staging_distribution(odd, partial) == []


def _unreadable_dist_fake():
    fake = _DistFake(get_error=RuntimeError("config read failed"))
    fake.collection_exists = lambda _name: True  # type: ignore[method-assign]
    return fake


@pytest.mark.parametrize(
    "case",
    ["false-ha-corpus", "control-only", "unknown-values", "missing-collection", "unreadable-collection", "wrong-shard-layout"],
)
def test_staging_distribution_gate_refuses_mismatched_or_unverifiable_layouts(case):
    """Three peers mean nothing with one copy; the paired control collection
    gates cutover too; unlike the lenient ingest check, publication never
    certifies an unknown topology; refusals name the migration class."""
    staging = "genA"
    controls = f"{staging}__completions"
    one_copy = _dist_settings(staging, qdrant_write_consistency_factor=1)
    unknown = SimpleNamespace(shard_number=None, replication_factor=None, write_consistency_factor=None)
    fake, settings, needles = {
        "false-ha-corpus": (
            _DistFake({staging: _dist_params(6, 1, 1), controls: _dist_params()}),
            one_copy, ["replication_factor=1", "snapshot-gated", staging]),
        "control-only": (
            _DistFake({staging: _dist_params(), controls: _dist_params(6, 1, 1)}),
            one_copy, [controls, "replication_factor=1"]),
        "unknown-values": (
            _DistFake({staging: unknown, controls: _dist_params()}),
            _dist_settings(staging), ["unknown/unreadable"]),
        "missing-collection": (
            _DistFake({controls: _dist_params()}, missing=(staging,)),
            _dist_settings(staging), ["absent"]),
        "unreadable-collection": (
            _unreadable_dist_fake(), _dist_settings(staging), ["unreadable"]),
        "wrong-shard-layout": (
            _DistFake({staging: _dist_params(shards=3), controls: _dist_params(shards=3)}),
            _dist_settings(), ["shard-layout change", "rebuilt generation"]),
    }[case]
    text = "\n".join(verify_staging_distribution(fake, settings))
    assert text
    for needle in needles:
        assert needle in text, needle


class _PlacementFake:
    """Per-endpoint client double for the ACTIVE-copy gate: cluster_status
    plus collection_cluster_info, with failure injection per method."""

    def __init__(
        self,
        *,
        peer_id,
        members=(101, 202, 303),
        consensus="working",
        status_error=None,
        infos=None,
        info_error=None,
    ):
        self._peer_id = peer_id
        self._members = members
        self._consensus = consensus
        self._status_error = status_error
        self._infos = dict(infos or {})
        self._info_error = info_error

    def cluster_status(self):
        if self._status_error is not None:
            raise self._status_error
        return SimpleNamespace(
            status="enabled",
            peer_id=self._peer_id,
            peers={str(p): SimpleNamespace(uri=f"http://peer{p}:6335") for p in self._members},
            consensus_thread_status=SimpleNamespace(
                consensus_thread_status=self._consensus
            ),
        )

    def collection_cluster_info(self, name):
        if self._info_error is not None:
            raise self._info_error
        return self._infos[name]


def _placement_info(peer_id, shard_count, local_states, *, transfers=()):

    return models.CollectionClusterInfo(
        peer_id=peer_id,
        shard_count=shard_count,
        local_shards=[
            models.LocalShardInfo(
                shard_id=shard_id, points_count=10, state=models.ReplicaState[state]
            )
            for shard_id, state in local_states
        ],
        remote_shards=[],
        shard_transfers=[
            models.ShardTransferInfo(shard_id=shard_id, **{"from": src}, to=dst, sync=False)
            for shard_id, src, dst in transfers
        ],
    )


def _healthy_placement_map(staging="genA", peers=(101, 202, 303)):
    from mainframe_rag.ingest.completion import completion_collection_for

    control = completion_collection_for(staging)
    mapping = {}
    for index, peer in enumerate(peers):
        infos = {
            name: _placement_info(
                peer, 6, [(shard, "ACTIVE") for shard in range(6)]
            )
            for name in (staging, control)
        }
        mapping[f"http://peer{index}:6333"] = _PlacementFake(peer_id=peer, infos=infos)
    return mapping


def _placement_settings(staging="genA", **overrides):
    kw = {
        "embed_mode": "hash",
        "qdrant_collection": staging,
        "qdrant_shard_number": 6,
        "qdrant_replication_factor": 3,
        "qdrant_write_consistency_factor": 2,
        "_env_file": None,
    }
    kw.update(overrides)
    return Settings(**kw)


def test_staging_placement_gate_passes_healthy_and_single_node_profiles():
    assert Settings(_env_file=None).qdrant_peer_endpoints() == ()
    parsed = Settings(_env_file=None, qdrant_peer_urls="http://a:6333, http://b:6333 ,,")
    assert parsed.qdrant_peer_endpoints() == ("http://a:6333", "http://b:6333")
    assert verify_staging_placement({}, _settings()) == []
    assert verify_staging_placement(_healthy_placement_map(), _placement_settings()) == []

    class _Standalone:
        def cluster_status(self):
            return SimpleNamespace(status="disabled")

        def collection_cluster_info(self, name):
            return _placement_info(999, 1, [(0, "ACTIVE")])

    # The explicit 1/1/1 profile judges its single ACTIVE copy through its one
    # endpoint — a standalone server reports no cluster peer id.
    single = _settings(
        qdrant_collection="genA", qdrant_shard_number=1, qdrant_replication_factor=1,
        qdrant_write_consistency_factor=1,
    )
    assert verify_staging_placement({"http://127.0.0.1:6333": _Standalone()}, single) == []

    class _Down:
        def cluster_status(self):
            raise ConnectionError("refused")

        def collection_cluster_info(self, name):
            raise ConnectionError("refused")

    problems = verify_staging_placement({"http://127.0.0.1:6333": _Down()}, single)
    assert any("unreachable" in p for p in problems)


@pytest.mark.parametrize(
    "case",
    ["partial-policy", "no-endpoints", "too-few-endpoints", "unreachable-peer", "duplicate-peer",
     "transfer-in-progress", "under-replicated-shard"],
)
def test_staging_placement_gate_refuses_unverifiable_or_degraded_copies(case):
    """Without the full policy tuple, with zero observations, or with a dead peer,
    Service posing as a copy, running transfer or stale replica, cutover waits."""
    healthy = _healthy_placement_map()
    urls = list(healthy)
    infos = dict(healthy[urls[0]]._infos)
    mapping, settings, needles = healthy, _placement_settings("genA"), []
    if case == "partial-policy":
        settings = _settings(qdrant_collection="genA", qdrant_replication_factor=3)
        needles = ["partial policy"]
    elif case == "no-endpoints":
        mapping, needles = {}, ["QDRANT_PEER_URLS", "entry endpoint"]
    elif case == "too-few-endpoints":
        mapping, needles = {urls[0]: healthy[urls[0]]}, ["cannot hold replication_factor=3"]
    elif case == "unreachable-peer":
        mapping[urls[2]] = _PlacementFake(
            peer_id=None, status_error=ConnectionError("refused"), info_error=ConnectionError("refused"))
        needles = ["degraded"]
    elif case == "duplicate-peer":
        mapping[urls[2]] = _PlacementFake(peer_id=101, infos=infos)
        needles = ["distinct peer id"]
    elif case == "transfer-in-progress":
        infos["genA"] = _placement_info(
            101, 6, [(shard, "ACTIVE") for shard in range(6)], transfers=[(0, 101, 202)])
        mapping[urls[0]] = _PlacementFake(peer_id=101, infos=infos)
        needles = ["recovering"]
    else:
        infos["genA"] = _placement_info(101, 6, [(s_, "ACTIVE") for s_ in range(1, 6)] + [(0, "DEAD")])
        mapping[urls[0]] = _PlacementFake(peer_id=101, infos=infos)
        needles = ["genA"]
    text = "\n".join(verify_staging_placement(mapping, settings))
    assert text
    for needle in needles:
        assert needle in text, needle
    if case == "under-replicated-shard":
        assert "degraded" in text or "2/3" in text


@pytest.mark.parametrize("fault", ["before", "after"])
@pytest.mark.parametrize(
    "operations",
    tuple(permutations(("change", "repair", "retire"))),
)
def test_bounded_publication_lifecycle_traces(tmp_path, monkeypatch, operations, fault):
    from tests.helpers_publication_lifecycle import exercise_publication_trace

    exercise_publication_trace(tmp_path, monkeypatch, PublishFake(), operations, fault, ALIAS)


@pytest.mark.parametrize(
    ("operation", "gate"),
    [
        ("repair", gate)
        for gate in (
            "check_ingest_compatible", "verify_all_complete", "read_build_binding",
        )
    ]
    + [("retire", "verify_all_complete")],
)
def test_failed_post_cutover_revalidation_preserves_finalization(
    tmp_path, monkeypatch, operation, gate
):
    from mainframe_rag.ingest import run_ingest
    from mainframe_rag.ingest.publish import publish_state_path
    from tests.helpers_publication_lifecycle import _records

    fake, corpus, progress = _fresh_publish(tmp_path, monkeypatch)
    _, removed = _two_doc_corpus(corpus)
    assert _run_main(monkeypatch, corpus, progress) == 0
    old = fake.aliases[ALIAS]
    retained = (_records(fake, old), _records(fake, old + "__completions"))
    extra = ("--reingest",)
    if operation == "retire":
        removed.unlink()
        extra = ("--retire-doc", DOC_B)

    original_swap = run_ingest.swap_alias_to

    def after_cutover(*args, **kwargs):
        original_swap(*args, **kwargs)
        raise RuntimeError("interrupted finalization")

    with monkeypatch.context() as patch:
        patch.setattr(run_ingest, "swap_alias_to", after_cutover)
        with pytest.raises(RuntimeError, match="interrupted finalization"):
            _run_main(monkeypatch, corpus, progress, *extra)
    current = fake.aliases[ALIAS]
    assert current != old
    state_path = publish_state_path(progress, ALIAS)
    saved_state = state_path.read_bytes()
    saved_progress = progress.read_bytes()
    published = (_records(fake, current), _records(fake, current + "__completions"))

    def unavailable(*args, **kwargs):
        raise RuntimeError("unavailable certification evidence")

    with monkeypatch.context() as patch:
        patch.setattr(run_ingest, gate, unavailable)
        with pytest.raises(RuntimeError, match="unavailable certification evidence"):
            _run_main(monkeypatch, corpus, progress, *extra)
    assert state_path.exists(), "failed revalidation consumed the recovery sidecar"
    assert state_path.read_bytes() == saved_state
    assert progress.read_bytes() == saved_progress, "failed revalidation committed retirement"
    assert fake.aliases[ALIAS] == current
    assert (_records(fake, current), _records(fake, current + "__completions")) == published

    assert _run_main(monkeypatch, corpus, progress, *extra) == 0
    assert not state_path.exists()
    for _ in range(2):
        assert _run_main(monkeypatch, corpus, progress) == 0
        assert fake.aliases[ALIAS] == current
        assert (_records(fake, current), _records(fake, current + "__completions")) == published
        assert (_records(fake, old), _records(fake, old + "__completions")) == retained


@pytest.mark.parametrize("damage", ["version_bool", "plan_list", "revs_string", "old_legacy_field", "missing_whole", "extra_entry_field", "empty_selection", "request_number", "plan_extra_doc", "duplicate_key",
    "request_empty", "entry_scalar", "whole_widened", "partial_widened"])
def test_corrupt_publish_record_refuses_without_rewriting(tmp_path, damage):
    import json

    from mainframe_rag.ingest.publish import (
        publish_state_path,
        read_publish_state,
        write_publish_state,
    )

    progress = tmp_path / "progress.jsonl"
    write_publish_state(
        progress, ALIAS, ALIAS + "__genbuild", "build", "corpus",
        retire_plan={"Manual Alpha": {"revs": {"rev-1"}, "whole": False}},
        retire_docs=("Manual Alpha@rev-1",),
    )
    path = publish_state_path(progress, ALIAS)
    record = json.loads(path.read_text())
    entry = record["retire_plan"]["Manual Alpha"]
    if damage == "version_bool":
        record["version"] = True
    elif damage == "version_float":
        record["version"] = 1.0
    elif damage == "plan_list":
        record["retire_plan"] = []
    elif damage == "entry_scalar":
        record["retire_plan"]["Manual Alpha"] = "discard me"
    elif damage == "revs_string":
        entry["revs"] = "rev-1"
    elif damage == "revs_nested":
        entry["revs"] = [["rev-1"]]
    elif damage == "revs_number":
        entry["revs"] = [1]
    elif damage == "old_legacy_field":
        entry["legacy"] = False  # a sidecar from before revision-less support was removed
    elif damage == "whole_number":
        entry["whole"] = 1
    elif damage == "missing_whole":
        del entry["whole"]
    elif damage == "extra_entry_field":
        entry["all_revisions"] = True
    elif damage == "empty_doc":
        record["retire_plan"][""] = record["retire_plan"].pop("Manual Alpha")
    elif damage == "empty_selection":
        entry["revs"] = []
    elif damage == "requests_string":
        record["retire_docs"] = "Manual Alpha@rev-1"
    elif damage == "request_number":
        record["retire_docs"] = [1]
    elif damage == "request_empty":
        record["retire_docs"] = ["Manual Alpha@"]
    elif damage == "plan_extra_doc":
        record["retire_plan"]["Unrequested"] = dict(entry)
    elif damage == "partial_widened":
        entry["revs"] = ["rev-1", "rev-2"]
    elif damage == "whole_widened":
        entry["whole"] = True
    raw = json.dumps(record)
    if damage == "duplicate_key":
        raw = raw.replace('"whole": false', '"whole": false, "whole": true')
    path.write_text(raw)
    with pytest.raises(RuntimeError, match="publish state"):
        read_publish_state(progress, ALIAS)
    assert path.read_text() == raw, damage



@pytest.mark.parametrize(
    ("version", "fields"), [(1, "both"), (2, "both"), (2, "neither")]
)
def test_valid_publish_record_preserves_supported_optional_fields(tmp_path, version, fields):
    from mainframe_rag.ingest.publish import read_publish_state, write_publish_state

    plan = {
        "Manual Alpha": {"revs": {"rev-1", "rev-2"}, "whole": True},
        "Manual Beta": {"revs": {"rev-3"}, "whole": False},
    }
    flags = (" Manual Alpha ", "Manual Beta@rev-3")
    kwargs = {}
    if fields in ("plan", "both"):
        kwargs["retire_plan"] = plan
    if fields in ("requests", "both"):
        kwargs["retire_docs"] = flags
    progress = tmp_path / "progress.jsonl"
    write_publish_state(progress, ALIAS, ALIAS + "__genbuild", "build", "corpus", **kwargs)
    if version == 1:
        import json

        from mainframe_rag.ingest.publish import publish_state_path

        path = publish_state_path(progress, ALIAS)
        record = json.loads(path.read_text())
        record["version"] = 1
        del record["build_id"], record["previous"]
        path.write_text(json.dumps(record))
    result = read_publish_state(progress, ALIAS)
    assert result["version"] == version
    assert result["staging"] == ALIAS + "__genbuild"
    if "retire_plan" in kwargs:
        assert result["retire_plan"] == plan
    else:
        assert "retire_plan" not in result
    if "retire_docs" in kwargs:
        assert result["retire_docs"] == list(flags)
    else:
        assert "retire_docs" not in result



def _exercise_corrupt_retirement_retry(tmp_path, monkeypatch, client, alias):
    import json

    from mainframe_rag.ingest import run_ingest
    from mainframe_rag.ingest.publish import publish_state_path
    from tests.helpers_publication_lifecycle import TEXTS, _records, _write_source

    corpus = tmp_path / "corpus"
    corpus.mkdir()
    for name, text in TEXTS.items():
        _write_source(corpus, name, text)
    progress = tmp_path / "progress.jsonl"
    _publish_env(monkeypatch)
    monkeypatch.setenv("QDRANT_COLLECTION", alias)
    monkeypatch.setenv("DENSE_DIM", "256")
    monkeypatch.setenv("EMBED_MODEL_REVISION", "")
    monkeypatch.setattr(run_ingest, "_get_qdrant", lambda settings: client)

    def run(*args):
        return _run_main(monkeypatch, corpus, progress, *args)

    def target():
        return next(a.collection_name for a in client.get_aliases().aliases if a.alias_name == alias)

    assert run() == 0
    live = target()
    (corpus / "beta.pdf").unlink()

    def interrupt(*args, **kwargs):
        raise RuntimeError("interrupted before retirement deletion")

    with monkeypatch.context() as patch:
        patch.setattr(run_ingest, "apply_approved_removals", interrupt)
        with pytest.raises(RuntimeError, match="interrupted before retirement deletion"):
            run("--retire-doc", "beta")
    state_path = publish_state_path(progress, alias)
    valid = state_path.read_bytes()
    state = json.loads(valid)
    staging = state["staging"]
    collections = (live, live + "__completions", staging, staging + "__completions")
    before = {name: _records(client, name) for name in collections}
    progress_before = progress.read_bytes()
    state["retire_plan"]["beta"]["whole"] = "false"
    state_path.write_text(json.dumps(state))
    corrupt = state_path.read_bytes()
    with pytest.raises(RuntimeError, match="invalid retirement authorization in publish state"):
        run("--retire-doc", "beta")
    assert target() == live
    assert state_path.read_bytes() == corrupt
    assert progress.read_bytes() == progress_before
    assert {name: _records(client, name) for name in collections} == before

    # Restoring the original record is an explicit test recovery, never a parser fallback.
    state_path.write_bytes(valid)
    assert run("--retire-doc", "beta") == 0
    assert target() == staging
    assert not state_path.exists()
    published = (_records(client, staging), _records(client, staging + "__completions"))
    assert [(p["doc_id"], p["text"]) for p, _ in published[0].values()] == [("alpha", TEXTS["alpha"])]
    for _ in range(2):
        assert run() == 0
        assert target() == staging
        assert (_records(client, staging), _records(client, staging + "__completions")) == published
        assert _records(client, live) == before[live]
        assert _records(client, live + "__completions") == before[live + "__completions"]


def test_corrupt_retirement_retry_preserves_stored_state(tmp_path, monkeypatch):
    _exercise_corrupt_retirement_retry(tmp_path, monkeypatch, PublishFake(), ALIAS)


def _exercise_build_uuid_recovery(tmp_path, monkeypatch, fake, alias):
    import json
    import uuid

    from mainframe_rag.ingest import run_ingest
    from mainframe_rag.ingest.publish import publish_state_path
    from tests.helpers_publication_lifecycle import _records

    _publish_env(monkeypatch)
    monkeypatch.setenv("QDRANT_COLLECTION", alias)
    monkeypatch.setenv("DENSE_DIM", "256")
    monkeypatch.setenv("EMBED_MODEL_REVISION", "")
    monkeypatch.setattr(run_ingest, "_get_qdrant", lambda settings: fake)
    corpus = tmp_path / "corpus"
    corpus.mkdir()
    progress = tmp_path / "inventory.jsonl"
    _build_doc_with_id(corpus, "doc_a", DOC_A)
    sidecar = publish_state_path(progress, alias)
    create = fake.create_collection
    allocated = []

    def require_allocation(*args, **kwargs):
        state = json.loads(sidecar.read_text())
        assert state["version"] == 2
        assert str(uuid.UUID(state["build_id"])) == state["build_id"]
        allocated.append(state["build_id"])
        return create(*args, **kwargs)

    monkeypatch.setattr(fake, "create_collection", require_allocation)
    swap = run_ingest.swap_alias_to
    def fail_swap(*args, **kwargs):
        raise RuntimeError("injected swap failure")
    monkeypatch.setattr(run_ingest, "swap_alias_to", fail_swap)
    with pytest.raises(RuntimeError, match="injected swap failure"):
        _run_main(monkeypatch, corpus, progress)
    state = json.loads(sidecar.read_text())
    build_id = state["build_id"]
    physical = state["staging"]
    assert allocated and set(allocated) == {build_id}
    def aliases():
        return {a.alias_name: a.collection_name for a in fake.get_aliases().aliases}

    assert not any(name == alias or name.startswith(alias + "__build_") for name in aliases())
    frozen = (_records(fake, physical), _records(fake, physical + "__completions"))
    receipts = [p for p, _ in frozen[1].values() if p.get("record_type") == "publication-metadata"]
    assert len(receipts) == 1
    assert receipts[0]["build_id"] == build_id
    assert receipts[0]["build_schema"] == 3
    assert receipts[0]["data_collection"] == physical
    assert receipts[0]["logical_alias"] == alias

    monkeypatch.setattr(run_ingest, "swap_alias_to", swap)
    with monkeypatch.context() as patch:
        def refuse_mutation(*args, **kwargs):
            pytest.fail("sealed retry or ordinary read-only run mutated stored points")
        for method in ("create_collection", "upsert", "delete", "recover_snapshot"):
            patch.setattr(fake, method, refuse_mutation)
        for extra in (("--reingest",), (), ()):
            assert _run_main(monkeypatch, corpus, progress, *extra) == 0
            assert not sidecar.exists()
            assert (_records(fake, physical), _records(fake, physical + "__completions")) == frozen
    assert {name: target for name, target in aliases().items()
            if name == alias or name.startswith(alias + "__build_")} == {
        alias: physical,
        f"{alias}__build_{build_id}": physical,
        f"{alias}__build_{build_id}__completions": physical + "__completions",
    }
    assert _run_main(monkeypatch, corpus, progress, "--reingest") == 0
    successor = aliases()[alias]
    assert successor != physical
    assert (_records(fake, physical), _records(fake, physical + "__completions")) == frozen
    successor_receipts = [p for p, _ in _records(fake, successor + "__completions").values()
                          if p.get("record_type") == "publication-metadata"]
    assert len(successor_receipts) == 1
    assert successor_receipts[0]["build_id"] != build_id
    assert aliases()[f"{alias}__build_{build_id}"] == physical


def test_build_uuid_precedes_writes_and_sealed_retry_is_read_only(tmp_path, monkeypatch):
    _exercise_build_uuid_recovery(tmp_path, monkeypatch, PublishFake(), ALIAS)


@pytest.mark.parametrize(
    ("damage", "match"),
    [
        ("version", None),
        ("uuid", None),
        ("predecessor", None),
        ("build-control", None),
        ("partial-alias", None),
        ("missing-control", None),
        ("lost-document", "seal|build control"),
        ("sparse", "seal|build control"),
        ("control", "seal|build control"),
        ("seal-missing", "seal|build control"),
        ("seal-schema", "seal|build control"),
    ],
)
def test_sealed_candidate_damage_refuses_retry_without_mutation(
    tmp_path, monkeypatch, damage, match
):
    """Damage to a sealed unfinished build (sidecar, receipt id, build-alias binding,
    stored points, doc control or content seal) is refused before any mutation."""
    import json
    from copy import deepcopy

    from mainframe_rag.ingest.publish import publication_metadata_point_id, publish_state_path

    fake, corpus, progress = _fresh_publish(tmp_path, monkeypatch)
    _two_doc_corpus(corpus)
    sidecar = publish_state_path(progress, ALIAS)
    fake.fail_swap = "raise"
    with pytest.raises(RuntimeError, match="injected swap failure"):
        _run_main(monkeypatch, corpus, progress)
    state = json.loads(sidecar.read_text())
    physical = state["staging"]
    control = physical + "__completions"
    data_alias = ALIAS + "__build_" + state["build_id"]
    receipt = next(p for p in fake.collections[control]
                   if str(p.id) == publication_metadata_point_id(control))
    if damage == "version":
        state["version"] = 99
    elif damage == "uuid":
        state["build_id"] = "00000000-0000-0000-0000-000000000000"
    elif damage == "predecessor":
        state["previous"] = "unobserved-predecessor"
    elif damage == "build-control":
        receipt.payload["build_id"] = "12345678-1234-4234-8234-123456789abc"
    elif damage == "partial-alias":
        fake.aliases[data_alias] = physical
    elif damage == "missing-control":
        fake.aliases[data_alias] = physical
        fake.collections[control].remove(receipt)
    elif damage == "lost-document":
        for name in (physical, control):
            fake.collections[name] = [
                p for p in fake.collections[name] if p.payload.get("doc_id") != DOC_A
            ]
    elif damage == "sparse":
        fake.collections[physical][0].vector["bm25"].values[0] += 0.5
    elif damage == "control":
        next(p for p in fake.collections[control]
             if p.payload.get("doc_id") == DOC_A).payload["finished_at"] += 1
    elif damage == "seal-missing":
        del receipt.payload["content_seal"]
    else:
        receipt.payload["content_seal"]["schema"] = 999
    sidecar.write_text(json.dumps(state))
    before = deepcopy(fake.collections), dict(fake.aliases), sidecar.read_bytes(), progress.read_bytes()
    fake.fail_swap = None
    with pytest.raises(RuntimeError, match=match):
        _run_main(monkeypatch, corpus, progress, "--reingest")
    assert (fake.collections, fake.aliases, sidecar.read_bytes(), progress.read_bytes()) == before, damage


@pytest.mark.parametrize("target_kind", ["physical", "retained", "build-alias"])
def test_publication_refuses_a_generation_targeted_by_name(tmp_path, monkeypatch, target_kind):
    """QDRANT_COLLECTION naming a generation's physical collection (or a build alias) is a
    misconfiguration, never a legacy layout: migrating it would delete the collection its alias
    still serves. The refusal mutates nothing; the next ordinary publication still succeeds."""
    from copy import deepcopy


    fake, corpus, progress = _published_one(tmp_path, monkeypatch)
    physical = fake.aliases[ALIAS]
    target = physical
    if target_kind == "retained":
        assert _run_main(monkeypatch, corpus, progress, "--reingest") == 0
        assert fake.aliases[ALIAS] != physical, "the first build is now retained"
    elif target_kind == "build-alias":
        target = next(name for name, value in fake.aliases.items()
                      if name != ALIAS and value == physical)
    before = deepcopy(fake.collections), dict(fake.aliases), progress.read_bytes()
    monkeypatch.setenv("QDRANT_COLLECTION", target)
    with pytest.raises(
        RuntimeError, match=None if target_kind == "build-alias" else "publish through its logical alias"
    ):
        _run_main(monkeypatch, corpus, progress, "--reingest")
    assert (fake.collections, fake.aliases, progress.read_bytes()) == before
    monkeypatch.setenv("QDRANT_COLLECTION", ALIAS)
    assert _run_main(monkeypatch, corpus, progress) == 0
    assert fake.aliases[ALIAS] in fake.collections




def test_new_allocation_never_reuses_orphan_controls():
    from copy import deepcopy

    from mainframe_rag.ingest.publish import _fresh_staging_candidate, resolve_publish_staging

    fake = PublishFake()
    settings = Settings(_env_file=None, qdrant_collection=ALIAS, embed_mode="hash")
    base = staging_name_for(ALIAS, "recipe", "corpus")
    # Controls alone reserve a physical name, even if its data was lost.
    fake.collections[base + "__completions"] = []
    fake.collections[base + "_1__completions"] = []
    before = deepcopy(fake.collections)
    with pytest.raises(RuntimeError, match="unrecorded unfinished build"):
        resolve_publish_staging(fake, settings, gen_fp="recipe", corpus_fp="corpus",
                                live=None, force_reingest=False, state=None)
    assert _fresh_staging_candidate(fake, base, None) == base + "_2"
    assert fake.collections == before




def test_a_retired_control_reserves_its_name_and_is_never_called_unfinished():
    """After data disposal only the control collection and its
    tombstone remain under the name. A build whose derived name collides gets
    a suffix; the 'remove it explicitly' refusal must never point at it."""
    from copy import deepcopy

    from mainframe_rag.ingest.publish import resolve_publish_staging
    from mainframe_rag.ingest.retirement import tombstone_point_id

    fake = PublishFake()
    settings = Settings(_env_file=None, qdrant_collection=ALIAS, embed_mode="hash")
    base = staging_name_for(ALIAS, "recipe", "corpus")
    control = base + "__completions"
    # No readable manifest on purpose: the tombstone alone decides.
    fake.collections[control] = [SimpleNamespace(id=tombstone_point_id(control), payload={"state": "retired"})]
    before = deepcopy(fake.collections)
    assert resolve_publish_staging(fake, settings, gen_fp="recipe", corpus_fp="corpus",
                                   live=None, force_reingest=False, state=None) == (base + "_1", False)
    assert fake.collections == before


@pytest.mark.parametrize("record", ["tombstone", "own-receipt"])
def test_staging_preparation_never_removes_a_published_or_retired_control(record):
    """The one delete of a control collection in publication
    refuses a control that holds its own receipt or a retirement tombstone."""
    from copy import deepcopy

    from mainframe_rag.ingest.publish import (
        _transfer_staging_metadata,
        completion_collection_for,
        publication_metadata_point_id,
    )
    from mainframe_rag.ingest.representation import commit_manifest
    from mainframe_rag.ingest.retirement import tombstone_point_id

    fake = PublishFake()
    settings = Settings(qdrant_url="http://localhost:6333", qdrant_collection="col1")
    live, target = "col1__gen1", "col1__gen2"
    fake.collections[live] = []
    fake.collections[completion_collection_for(live)] = []
    commit_manifest(fake, completion_collection_for(live), settings, "rules-1")
    control = completion_collection_for(target)
    point_id = tombstone_point_id(control) if record == "tombstone" else publication_metadata_point_id(control)
    fake.collections[control] = [SimpleNamespace(id=point_id, payload={"record_type": "x"})]
    before = deepcopy(fake.collections)
    with pytest.raises(RuntimeError, match="never removed or rebuilt as staging"):
        _transfer_staging_metadata(fake, settings, settings.model_copy(update={"qdrant_collection": target}), live)
    assert fake.collections == before


def _exercise_retained_content_seal(tmp_path, monkeypatch, client, alias, damage):

    from mainframe_rag.ingest import run_ingest
    from mainframe_rag.ingest.publish import verify_publication_seal
    from tests.helpers_publication_lifecycle import TEXTS, _records, _write_source

    _publish_env(monkeypatch)
    monkeypatch.setenv("QDRANT_COLLECTION", alias)
    monkeypatch.setenv("DENSE_DIM", "256")
    monkeypatch.setenv("EMBED_MODEL_REVISION", "")
    monkeypatch.setattr(run_ingest, "_get_qdrant", lambda settings: client)
    corpus = tmp_path / "corpus"
    corpus.mkdir()
    progress = tmp_path / "inventory.jsonl"
    for name, text in TEXTS.items():
        _write_source(corpus, name, text)
    def target():
        return next(a.collection_name for a in client.get_aliases().aliases if a.alias_name == alias)

    assert _run_main(monkeypatch, corpus, progress) == 0
    retained = target()
    control = retained + "__completions"
    original = _records(client, retained)
    assert sorted((p["doc_id"], p["text"]) for p, _ in original.values()) == sorted(TEXTS.items())
    assert verify_publication_seal(client, control) is True
    assert _run_main(monkeypatch, corpus, progress, "--reingest") == 0
    current = target()
    assert current != retained
    assert _records(client, retained) == original
    assert verify_publication_seal(client, control) is True
    current_before = (_records(client, current), _records(client, current + "__completions"))
    receipt_before = {i: value for i, value in _records(client, control).items()
                      if value[0].get("record_type") == "publication-metadata"}
    if damage == "lost-document":
        # Remove a whole intended member AND its completion. Surviving markers
        # cannot establish what is missing; the retained seal can.
        for collection in (retained, control):
            ids = [i for i, (payload, _) in _records(client, collection).items() if payload.get("doc_id") == "beta"]
            assert ids
            client.delete(collection, points_selector=models.PointIdsList(points=ids), wait=True)
        assert [(p["doc_id"], p["text"]) for p, _ in _records(client, retained).values()] == [("alpha", TEXTS["alpha"])]
    else:
        point_id, (payload, vector) = next(iter(original.items()))
        vector = dict(vector)
        if damage == "dense":
            vector["dense"] = [1.0] + [0.0] * 255
        else:
            assert damage == "sparse"
            vector["bm25"] = models.SparseVector(indices=[2147483646], values=[9.0])
        client.upsert(retained, points=[models.PointStruct(id=point_id, payload=payload, vector=vector)], wait=True)
        observed = _records(client, retained)
        assert {i: p for i, (p, _) in observed.items()} == {i: p for i, (p, _) in original.items()}
        assert observed[point_id][1]["dense" if damage == "dense" else "bm25"] != original[point_id][1]["dense" if damage == "dense" else "bm25"]
    damaged = (_records(client, retained), _records(client, control))
    assert {i: value for i, value in damaged[1].items()
            if value[0].get("record_type") == "publication-metadata"} == receipt_before
    with pytest.raises(RuntimeError, match="does not match its seal"):
        verify_publication_seal(client, control)
    assert (_records(client, retained), _records(client, control)) == damaged
    for _ in range(2):
        assert _run_main(monkeypatch, corpus, progress) == 0
        assert target() == current
        assert (_records(client, current), _records(client, current + "__completions")) == current_before
        assert (_records(client, retained), _records(client, control)) == damaged


@pytest.mark.parametrize("damage", ["lost-document", "sparse"])
def test_retained_seal_detects_stored_content_loss(tmp_path, monkeypatch, damage):
    _exercise_retained_content_seal(tmp_path, monkeypatch, PublishFake(), ALIAS, damage)


def test_content_seal_canonical_projection_and_pagination():
    import hashlib
    import json
    import uuid

    from mainframe_rag.ingest.seal import capture_content_seal

    data_id = "12345678-1234-4234-8234-123456789abc"
    point = models.Record(id=data_id, payload={"text": "Alpha\nβ", "n": 2},
                          vector={"dense": [0.25, -0.5], "bm25": models.SparseVector(indices=[3], values=[1.5])})
    fake = PublishFake()
    fake.collections = {"physical": [point], "physical__completions": []}
    args = {"build_id": data_id, "alias": "corpus | x", "physical": "physical", "gen_fp": "g", "corpus_fp": "c", "receipt_id": "receipt"}
    seal = capture_content_seal(fake, **args)
    # Independent literal serialization: catches omission of vectors, payload,
    # identity, whitespace, Unicode or the whole binding from the certificate.
    literal = b'["12345678-1234-4234-8234-123456789abc",{"n":2,"text":"Alpha\\n\\u03b2"},{"bm25":{"indices":[3],"values":[1.5]},"dense":[0.25,-0.5]}]'
    prefix = b'["build-content-seal",1,["12345678-1234-4234-8234-123456789abc","corpus | x","physical","g","c"],"data",1]'
    assert seal["data"] == {"count": 1, "sha256": hashlib.sha256(prefix + hashlib.sha256(literal).digest()).hexdigest()}
    # More than one page; traversal and object-key order do not change the root.
    fake.collections["physical"] = [point.model_copy(update={"id": str(uuid.UUID(int=n+1))}) for n in range(300)]
    many = capture_content_seal(fake, **args)
    assert many["data"]["count"] == 300
    fake.collections["physical"].reverse()
    for p in fake.collections["physical"]:
        p.payload = json.loads('{"n":2,"text":"Alpha\\nβ"}')
    assert capture_content_seal(fake, **args) == many
    assert capture_content_seal(fake, **{**args, "build_id": "another"}) != many


@pytest.mark.parametrize("damage", ["projection", "nonfinite", "duplicate", "offset-loop"])
def test_content_seal_refuses_incomplete_scan(damage):

    from mainframe_rag.ingest.seal import capture_content_seal

    point = SimpleNamespace(id="12345678-1234-4234-8234-123456789abc", payload={"text": "Original"}, vector={"dense": [0.25], "bm25": models.SparseVector(indices=[1], values=[1.0])})
    fake = PublishFake()
    fake.collections = {"physical": [point], "physical__completions": []}
    if damage == "projection":
        point.vector = None
    elif damage == "nonfinite":
        point.vector["dense"][0] = float("nan")
    elif damage == "duplicate":
        fake.collections["physical"].append(point)
    else:
        fake.scroll = lambda *a, **kw: ([point], "never-progresses")
    with pytest.raises(ValueError):
        capture_content_seal(fake, build_id="b", alias="a", physical="physical", gen_fp="g", corpus_fp="c", receipt_id="receipt")



def test_completed_binding_without_seal_is_not_retroactively_certified(tmp_path, monkeypatch):
    from copy import deepcopy

    from mainframe_rag.ingest.publish import verify_publication_seal

    fake, corpus, progress = _published_one(tmp_path, monkeypatch)
    physical = fake.aliases[ALIAS]
    control = physical + "__completions"
    receipt = next(p for p in fake.collections[control] if p.payload.get("record_type") == "publication-metadata")
    receipt.payload["build_schema"] = 1
    del receipt.payload["content_seal"]
    del receipt.payload["source_catalog"]  # a real schema-1 receipt never had one
    before = deepcopy(fake.collections), dict(fake.aliases)
    assert verify_publication_seal(fake, control) is False
    assert _run_main(monkeypatch, corpus, progress) == 0
    assert (fake.collections, fake.aliases) == before
    assert _run_main(monkeypatch, corpus, progress, "--reingest") == 0
    assert fake.aliases[ALIAS] != physical
    assert verify_publication_seal(fake, fake.aliases[ALIAS] + "__completions") is True
    assert fake.collections[physical] == before[0][physical]
    assert fake.collections[control] == before[0][control]


@pytest.mark.parametrize("damage", ["missing-receipt", "corrupt-seal"])
def test_publication_verifies_receipt_readback_before_cutover(tmp_path, monkeypatch, damage):
    from mainframe_rag.ingest import run_ingest

    _publish_env(monkeypatch)
    fake = PublishFake()
    monkeypatch.setattr(run_ingest, "_get_qdrant", lambda settings: fake)
    upsert = fake.upsert
    def lose_receipt(collection, *, points, wait=True):
        if any(p.payload.get("record_type") == "publication-metadata" for p in points):
            if damage == "missing-receipt":
                return SimpleNamespace()
            points[0].payload["content_seal"]["data"]["sha256"] = "0" * 64
        return upsert(collection, points=points, wait=wait)
    monkeypatch.setattr(fake, "upsert", lose_receipt)
    corpus = tmp_path / "corpus"
    corpus.mkdir()
    progress = tmp_path / "inv.jsonl"
    _build_doc_with_id(corpus, "doc_a", DOC_A)
    with pytest.raises(RuntimeError, match="seal"):
        _run_main(monkeypatch, corpus, progress)
    assert not fake.aliases and not fake.alias_calls


def test_unfinished_schema_one_sealed_build_requires_its_old_release(tmp_path, monkeypatch):
    import json
    from copy import deepcopy

    from mainframe_rag.ingest.publish import publish_state_path

    fake, corpus, progress = _fresh_publish(tmp_path, monkeypatch)
    _build_doc_with_id(corpus, "doc_a", DOC_A)
    fake.fail_swap = "raise"
    with pytest.raises(RuntimeError, match="injected swap failure"):
        _run_main(monkeypatch, corpus, progress)
    sidecar = publish_state_path(progress, ALIAS)
    control = json.loads(sidecar.read_text())["staging"] + "__completions"
    receipt = next(p for p in fake.collections[control] if p.payload.get("record_type") == "publication-metadata")
    receipt.payload["build_schema"] = 1
    del receipt.payload["content_seal"]
    del receipt.payload["source_catalog"]  # a real schema-1 receipt never had one
    before = deepcopy(fake.collections), sidecar.read_bytes(), progress.read_bytes()
    fake.fail_swap = None
    with pytest.raises(RuntimeError, match="old-format"):
        _run_main(monkeypatch, corpus, progress)
    assert (fake.collections, sidecar.read_bytes(), progress.read_bytes()) == before
    assert not fake.aliases


# ------------------------------------------------ distributed recovery guard
class _TopologyFake(PublishFake):

    def __init__(self, shard_number=1, replication_factor=1):
        super().__init__()
        self.layout = (shard_number, replication_factor)

    def get_collection(self, name):
        info = super().get_collection(name)
        info.config.params.shard_number, info.config.params.replication_factor = self.layout
        return info


def _seed_live_pair(fake, live="mainframe_manuals__genLIVE"):

    fake.collections[live] = [
        models.PointStruct(
            id="00000000-0000-0000-0000-000000000001",
            vector={"dense": [0.0] * 256, "bm25": models.SparseVector(indices=[0], values=[1.0])},
            payload={"doc_id": "D", "text": "kept"},
        )
    ]
    fake.collections[f"{live}__completions"] = []
    fake.aliases[ALIAS] = live
    return live


def _point_records(fake, name):
    return [(str(p.id), dict(p.payload or {}), getattr(p, "vector", None)) for p in fake.collections[name]]


class _RecordingTopologyFake(_TopologyFake):

    def __init__(self, *layout):
        super().__init__(*layout)
        self.created: dict[str, dict] = {}
        self.mutations: list[str] = []

    def create_collection(self, name, **kwargs):
        self.created[name] = kwargs
        self.mutations.append("create")
        return super().create_collection(name, **kwargs)

    def create_snapshot(self, *args, **kwargs):
        self.mutations.append("snapshot")
        return super().create_snapshot(*args, **kwargs)

    def recover_snapshot(self, *args, **kwargs):
        self.mutations.append("recover")
        return super().recover_snapshot(*args, **kwargs)

    def delete_collection(self, *args, **kwargs):
        self.mutations.append("delete")
        return super().delete_collection(*args, **kwargs)


@pytest.mark.parametrize("layout", [(6, 3), (None, 1), ("missing", "6")])
def test_clone_copies_any_source_topology_exactly_through_the_api(layout):
    """Staging preparation copies points (ids, named vectors,
    payloads) through scroll/upsert, so distributed sources are copied
    shard-complete; no node-local snapshot is taken and live is unchanged."""
    from mainframe_rag.ingest.qdrant_io import clone_collection

    fake = _RecordingTopologyFake(*layout)
    live = _seed_live_pair(fake)
    before = _point_records(fake, live)
    clone_collection(fake, _settings(), live, "mainframe_manuals__genNEW")
    assert _point_records(fake, "mainframe_manuals__genNEW") == before
    assert _point_records(fake, live) == before and fake.aliases[ALIAS] == live
    assert fake.snapshots == {} and "snapshot" not in fake.mutations and "delete" not in fake.mutations


def test_clone_creates_staging_with_the_selected_distribution_policy():
    from mainframe_rag.ingest.qdrant_io import clone_collection

    fake = _RecordingTopologyFake(1, 1)
    live = _seed_live_pair(fake)
    settings = _settings(
        qdrant_shard_number=6, qdrant_replication_factor=3, qdrant_write_consistency_factor=2
    )
    clone_collection(fake, settings, live, "mainframe_manuals__genNEW")
    created = fake.created["mainframe_manuals__genNEW"]
    assert (created["shard_number"], created["replication_factor"], created["write_consistency_factor"]) == (6, 3, 2)
    assert created["vectors_config"]["dense"].size == 256


@pytest.mark.parametrize("case", ["unreadable-source", "existing-target"])
def test_clone_refuses_before_any_write(case):
    from mainframe_rag.ingest.qdrant_io import clone_collection

    class _Unreadable(_RecordingTopologyFake):
        def get_collection(self, name):
            raise ConnectionError("peer down")

    fake = _Unreadable() if case == "unreadable-source" else _RecordingTopologyFake(1, 1)
    live = _seed_live_pair(fake)
    if case == "existing-target":
        fake.collections["mainframe_manuals__genNEW"] = []
    with pytest.raises(
        (ConnectionError, RuntimeError), match="peer down" if case == "unreadable-source" else "already exists"
    ):
        clone_collection(fake, _settings(), live, "mainframe_manuals__genNEW")
    assert fake.mutations == []
    if case == "unreadable-source":
        assert "mainframe_manuals__genNEW" not in fake.collections


def test_clone_refuses_a_partial_copy():
    from mainframe_rag.ingest.qdrant_io import clone_collection

    class _Lossy(_RecordingTopologyFake):
        def upsert(self, collection, *, points, wait=True):
            if collection == "mainframe_manuals__genNEW":
                points = points[1:]
            return super().upsert(collection, points=points, wait=wait)

    fake = _Lossy(6, 3)
    live = _seed_live_pair(fake)
    with pytest.raises(RuntimeError, match="unverified: 0 of 1 point ids"):
        clone_collection(fake, _settings(), live, "mainframe_manuals__genNEW")
    assert _point_records(fake, live) and fake.aliases[ALIAS] == live


@pytest.mark.parametrize(
    ("field", "value"),
    [("shard_number", v) for v in (None, 0, "missing")]
    + [("replication_factor", None)],
)
def test_unknown_topology_legacy_migration_never_deletes_the_squatter(tmp_path, monkeypatch, field, value):
    """A legacy squatter of unknown topology is never snapshotted or deleted; the walked
    case is test_legacy_migration_refuses_distributed_squatter_before_any_delete."""
    from mainframe_rag.ingest import run_ingest

    class UnknownTopology(_RecordingTopologyFake):
        def get_collection(self, name):
            info = super().get_collection(name)
            if value == "missing":
                delattr(info.config.params, field)
            else:
                setattr(info.config.params, field, value)
            return info

    fake = UnknownTopology()
    live = _seed_live_pair(fake, live=ALIAS)
    fake.aliases.clear()
    before = _point_records(fake, live)
    _publish_env(monkeypatch)
    monkeypatch.setattr(run_ingest, "_get_qdrant", lambda settings: fake)
    corpus = tmp_path / "corpus"
    corpus.mkdir()
    _build_doc(corpus, "SA22-0000-00_first")
    with pytest.raises(RuntimeError):
        _run_main(monkeypatch, corpus, tmp_path / "inv.jsonl", "--reingest")
    assert "delete" not in fake.mutations and fake.snapshots == {}
    assert _point_records(fake, live) == before and ALIAS not in fake.aliases







@pytest.fixture(scope="module", autouse=True)
def _publication_typecheck(request, tmp_path_factory):
    """Starts the mypy run for test_publication_checks_are_read_only_by_type at module
    start so its ~7 s cold start overlaps other tests; only when selected."""
    if not any(item.name == "test_publication_checks_are_read_only_by_type" for item in request.session.items):
        yield None
        return
    import subprocess
    import sys

    tmp_path = tmp_path_factory.mktemp("publication_typecheck")
    command = [sys.executable, "-m", "mypy", "--strict", "--follow-imports=silent", "--no-incremental"]
    imports = """
import qdrant_client

from mainframe_rag.config import Settings
from mainframe_rag.ingest.publish import (
    audit_unmarked_residue,
    ensure_staging,
    resolve_publish_staging,
    verify_staging_distribution,
)
from mainframe_rag.ingest.qdrant_io import delete_by_revision, swap_alias_to
from mainframe_rag.ingest.representation import check_ingest_compatible
from mainframe_rag.ingest.run_ingest import (
    _certify_live,
    _placement_clients,
    _recertify_live,
    _resolve_publication,
)
from mainframe_rag.ports import QdrantReader
from pathlib import Path
"""
    good = tmp_path / "good.py"
    good.write_text(imports + """

def checks(r: QdrantReader, real: qdrant_client.QdrantClient, s: Settings) -> None:
    verify_staging_distribution(r, s)
    audit_unmarked_residue(r, s, [], {}, "rules")
    check_ingest_compatible(r, s, "c__completions", "rules")
    resolve_publish_staging(real, s, gen_fp="g", corpus_fp="c", live=None,
                            force_reingest=False, state=None)
    res = _resolve_publication(r, Path("src"), Path("progress"), s, vendor=None, product=None,
                               version=None, force_reingest=False, prewalked=[],
                               retire_docs=None, rules_v="rules")
    _certify_live(res, r, Path("progress"), s, s, prewalked=[], rules_v="rules")
""")

    bad = tmp_path / "bad.py"
    bad.write_text(imports + """

def writes(r: QdrantReader, s: Settings) -> None:
    ensure_staging(r, s, s, None)
    delete_by_revision(r, s, "rev")
    swap_alias_to(r, s, "staging", None)
    res = _resolve_publication(r, Path("src"), Path("progress"), s, vendor=None, product=None,
                               version=None, force_reingest=False, prewalked=[],
                               retire_docs=None, rules_v="rules")
    _recertify_live(res, r, Path("progress"), s, prewalked=[], rules_v="rules")
    with _placement_clients(s, r) as placement:
        if placement is not None:
            for peer in placement.values():
                peer.delete_collection("staging")
""")
    process = subprocess.Popen([*command, str(good), str(bad)], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        yield process, good
    finally:
        if process.poll() is None:
            process.kill()
            process.communicate()


def test_publication_checks_are_read_only_by_type(_publication_typecheck):
    """qa:typecheck proves resolution and verification helpers take `QdrantReader` and
    every mutating helper rejects one; receipt backfill is the one writer step."""
    import subprocess

    process, good = _publication_typecheck
    stdout, stderr = process.communicate()
    rejected = subprocess.CompletedProcess(process.args, process.returncode, stdout, stderr)
    assert rejected.returncode == 1, rejected.stdout + rejected.stderr
    assert str(good) not in rejected.stdout + rejected.stderr, rejected.stdout + rejected.stderr
    for name in ("ensure_staging", "delete_by_revision", "swap_alias_to"):
        assert (f'Argument 1 to "{name}" has incompatible type "QdrantReader"; '
                'expected "QdrantPoints"') in rejected.stdout
    assert ('Argument 2 to "_recertify_live" has incompatible type "QdrantReader"; '
            'expected "QdrantPoints"') in rejected.stdout
    # The placement map: the explicit 1/1/1 profile yields
    # the publisher's own client, so its handles must be readers too.
    assert '"QdrantReader" has no attribute "delete_collection"' in rejected.stdout
    assert "Found 5 errors" in rejected.stdout


def test_sealed_build_cannot_serve_until_published():
    """Published and retained builds pass the same check."""
    from mainframe_rag.ingest.build import BuildBinding, build_aliases, require_published_binding

    build_id = "0b0d3b0e-5d4e-4a43-9a40-3f1d2f6a7c11"
    data, control = build_aliases("corpus", build_id)
    binding = BuildBinding(build_id, "corpus", data, "gen-fp", "corpus-fp")
    with pytest.raises(ValueError, match="unpublished build cannot serve"):
        require_published_binding(binding, "corpus", data, {})
    retained = {data: data, control: data + "__completions"}
    require_published_binding(binding, "corpus", data, retained)
    require_published_binding(binding, "corpus", data, {**retained, "corpus": data})


# ------------------------------------------------ source catalog
def _marker(physical, doc_id, sha, rev, expected, *, target=None):
    from mainframe_rag.ingest.completion import CompletionRecord

    return CompletionRecord(
        doc_id=doc_id, sha256=sha, rules_v="rules", target_collection=target or physical,
        generation_id=f"{sha}|gen|", expected_chunks=expected, chunk_ids_digest="c", content_digest="d",
        manifest_digest="m", source_rev=rev,
    ).model_dump()


def _chunk(i, rev, doc_id, sha, title, product, version, start, end, label):
    return SimpleNamespace(id=f"00000000-0000-4000-8000-{i:012d}", vector=None, payload={
        "source_rev": rev, "doc_id": doc_id, "sha256": sha, "title": title, "product": product,
        "version": version, "page_start": start, "page_end": end, "page_label": label,
        "text": f"SENTINEL manual text {i}", "heading_path": "SENTINEL heading",
    })


class _ProjectionFake(PublishFake):
    """Records each scroll's payload projection, and projects like the server."""

    def __init__(self):
        super().__init__()
        self.projections: list[tuple[str, object]] = []

    def scroll(self, collection, *, scroll_filter=None, limit=10, with_payload=None, with_vectors=False,
               offset=None):
        self.projections.append((collection, with_payload))
        page, nxt = super().scroll(collection, scroll_filter=scroll_filter, limit=limit,
                                   with_payload=with_payload, offset=offset)
        if isinstance(with_payload, list):
            page = [SimpleNamespace(id=p.id, vector=None,
                                    payload={k: v for k, v in (p.payload or {}).items() if k in with_payload})
                    for p in page]
        return page, nxt


def _catalog_store():
    """Three published revisions (two share a doc_id), an inherited ancestor
    marker and the manifest point; independent literal page facts."""
    phys = "corpus__gen_catalog"
    sha_a, sha_b, sha_c = "a" * 64, "b" * 64, "c" * 64
    r1, r2, r3 = f"ibm|z/os|2.5|{sha_a}", f"ibm|z/os|3.1|{sha_b}", f"||4.5|{sha_c}"
    fake = _ProjectionFake()
    fake.collections[phys] = [
        _chunk(1, r1, "SC27-1", sha_a, "Guide", "z/OS", "2.5", 0, 0, "i"),
        _chunk(2, r1, "SC27-1", sha_a, "Guide", "z/OS", "2.5", 1, 2, "ii–1"),
        _chunk(3, r1, "SC27-1", sha_a, "Guide", "z/OS", "2.5", 5, 5, "4"),
        _chunk(4, r2, "SC27-1", sha_b, "Guide", "z/OS", "3.1", 3, 3, ""),
        _chunk(5, r2, "SC27-1", sha_b, "Guide", "z/OS", "3.1", 3, 4, ""),
        _chunk(6, r3, "GC31-2", sha_c, "Codes", None, "4.5", 10, 12, "A-1–A-3"),
    ]
    fake.collections[phys + "__completions"] = [
        SimpleNamespace(id="m1", vector=None, payload=_marker(phys, "SC27-1", sha_a, r1, 3)),
        SimpleNamespace(id="m2", vector=None, payload=_marker(phys, "SC27-1", sha_b, r2, 2)),
        SimpleNamespace(id="m3", vector=None, payload=_marker(phys, "GC31-2", sha_c, r3, 1)),
        SimpleNamespace(id="m4", vector=None, payload=_marker(phys, "OLD-1", "d" * 64, "x|y|z|" + "d" * 64, 9,
                                                              target="corpus__gen_ancestor")),
        SimpleNamespace(id="man", vector=None, payload={"record_type": "representation-manifest"}),
    ]
    expected = [
        {"source_revision": r1, "source_sha256": sha_a, "doc_id": "SC27-1", "title": "Guide", "product": "z/OS",
         "version": "2.5", "chunk_count": 3, "pages": {"first": 0, "last": 5},
         "page_labels": {"first": "i", "last": "4"}, "indexed_pages": 4},
        {"source_revision": r2, "source_sha256": sha_b, "doc_id": "SC27-1", "title": "Guide", "product": "z/OS",
         "version": "3.1", "chunk_count": 2, "pages": {"first": 3, "last": 4},
         "page_labels": {"first": None, "last": None}, "indexed_pages": 2},
        {"source_revision": r3, "source_sha256": sha_c, "doc_id": "GC31-2", "title": "Codes", "product": None,
         "version": "4.5", "chunk_count": 1, "pages": {"first": 10, "last": 12},
         "page_labels": {"first": "A-1", "last": "A-3"}, "indexed_pages": 3},
    ]
    return fake, phys, expected


def test_source_catalog_entries_are_exact_and_read_labels_and_pages_only():
    """One entry per bound revision (not inherited markers) with extent, end labels and
    text pages; the scan projects only identity and page fields, never text."""
    from mainframe_rag.ingest.catalog import DATA_FIELDS, build_source_catalog

    fake, phys, expected = _catalog_store()
    entries = build_source_catalog(fake, phys)
    assert entries == expected
    data_scans = [proj for coll, proj in fake.projections if coll == phys]
    assert data_scans and all(proj == list(DATA_FIELDS) for proj in data_scans)
    assert "SENTINEL" not in repr(entries)


@pytest.mark.parametrize("damage", [
    "marker-without-data", "data-without-marker", "count", "doc-id", "label-disagrees",
    "page-span", "duplicate-marker", "no-markers", "sha",
])
def test_source_catalog_refuses_a_build_it_cannot_account_for(damage):
    from mainframe_rag.ingest.catalog import SourceCatalogError, build_source_catalog

    fake, phys, _ = _catalog_store()
    data, control = fake.collections[phys], fake.collections[phys + "__completions"]
    if damage == "marker-without-data":
        fake.collections[phys] = [p for p in data if p.payload["doc_id"] != "GC31-2"]
    elif damage == "data-without-marker":
        fake.collections[phys + "__completions"] = [p for p in control if p.id != "m3"]
    elif damage == "count":
        control[0].payload["expected_chunks"] = 4
    elif damage == "doc-id":
        data[0].payload["doc_id"] = "SC27-9"
    elif damage == "label-disagrees":
        data[1].payload["version"] = "2.4"
    elif damage == "page-span":
        data[2].payload["page_end"] = 4
    elif damage == "duplicate-marker":
        control.append(SimpleNamespace(id="m1b", vector=None, payload=dict(control[0].payload)))
    elif damage == "no-markers":
        fake.collections[phys + "__completions"] = control[3:]
    elif damage == "sha":
        control[2].payload["sha256"] = "e" * 64
    with pytest.raises(SourceCatalogError):
        build_source_catalog(fake, phys)


def test_receipt_schemas_bind_the_source_catalog_summary():
    """Schema 3 requires an exact catalog summary; schema 1 and 2 receipts
    still decode (their builds serve without a catalog) and cannot carry one."""
    from mainframe_rag.ingest.build import decode_build_binding
    from mainframe_rag.ingest.catalog import catalog_summary

    control = "corpus__gen_x__completions"
    seal = {"schema": 1, "data": {"count": 1, "sha256": "a" * 64}, "control": {"count": 2, "sha256": "b" * 64}}
    base = {"record_type": "publication-metadata", "target_collection": control, "build_schema": 3,
            "build_id": "12345678-1234-4234-8234-123456789abc", "logical_alias": "corpus",
            "data_collection": "corpus__gen_x", "gen_fp": "g", "corpus_fp": "c", "content_seal": seal}
    summary = catalog_summary(_catalog_store()[2])
    assert decode_build_binding({**base, "source_catalog": summary}, control).physical == "corpus__gen_x"
    for bad in (None, {**summary, "count": 0}, {**summary, "sha256": "x"}, {**summary, "schema": 2},
                {**summary, "extra": 1}):
        payload = {**base, "source_catalog": bad} if bad is not None else dict(base)
        with pytest.raises(ValueError):
            decode_build_binding(payload, control)
    assert decode_build_binding({**base, "build_schema": 2}, control).build_id == base["build_id"]
    with pytest.raises(ValueError, match="schema 3"):
        decode_build_binding({**base, "build_schema": 2, "source_catalog": summary}, control)


def _catalog_entries(fake, physical):
    from mainframe_rag.ingest.catalog import read_source_catalog

    return read_source_catalog(fake, physical + "__completions")


def test_publication_seals_its_source_catalog_and_the_next_runs_keep_it_exact(tmp_path, monkeypatch):
    """Entries are written before a schema-3 receipt and sealed; reruns re-certify
    read-only, tampering is refused, and retired documents drop out."""
    from copy import deepcopy

    from mainframe_rag.ingest.catalog import (
        CATALOG_RECORD_TYPE,
        build_source_catalog,
        catalog_summary,
    )
    from mainframe_rag.ingest.completion import stale_completion_markers
    from mainframe_rag.ingest.publish import read_publication_record

    fake, corpus, progress = _published_one(tmp_path, monkeypatch)
    first = fake.aliases[ALIAS]
    entries = _catalog_entries(fake, first)
    assert [e["doc_id"] for e in entries] == [DOC_A]
    assert entries == build_source_catalog(fake, first)
    markers = [p.payload for p in fake.collections[first + "__completions"]
               if p.payload.get("target_collection") == first and "record_type" not in p.payload]
    assert entries[0]["chunk_count"] == markers[0]["expected_chunks"]
    assert entries[0]["source_revision"] == markers[0]["source_rev"]
    receipt = read_publication_record(fake, first + "__completions")
    assert receipt["build_schema"] == 3 and receipt["source_catalog"] == catalog_summary(entries)
    # Entries never look like completion markers to the control readers.
    entry_points = [p for p in fake.collections[first + "__completions"]
                    if p.payload.get("record_type") == CATALOG_RECORD_TYPE]
    assert len(entry_points) == 1 and "doc_id" not in entry_points[0].payload
    settings = _settings(qdrant_collection=first)
    assert stale_completion_markers(fake, settings, receipt["gen_fp"])[0] == 1  # only the real marker

    before = deepcopy(fake.collections), dict(fake.aliases)
    assert _run_main(monkeypatch, corpus, progress) == 0
    assert (fake.collections, fake.aliases) == before

    entry_points[0].payload["entry"]["title"] = "tampered"
    with pytest.raises(RuntimeError):
        _run_main(monkeypatch, corpus, progress)
    entry_points[0].payload["entry"] = deepcopy(entries[0])

    _build_doc_with_id(corpus, "doc_b", DOC_B)
    assert _run_main(monkeypatch, corpus, progress) == 0
    second = fake.aliases[ALIAS]
    assert second != first
    assert sorted(e["doc_id"] for e in _catalog_entries(fake, second)) == [DOC_A, DOC_B]
    assert _catalog_entries(fake, first) == entries  # the retained build is untouched

    (corpus / "doc_a.pdf").unlink()
    assert _run_main(monkeypatch, corpus, progress, "--retire-doc", DOC_A) == 0
    third = fake.aliases[ALIAS]
    assert [e["doc_id"] for e in _catalog_entries(fake, third)] == [DOC_B]


@pytest.mark.parametrize("damage", ["lost-entry", "altered-entry"])
def test_a_catalog_that_does_not_read_back_is_never_sealed(tmp_path, monkeypatch, damage):
    from mainframe_rag.ingest import run_ingest
    from mainframe_rag.ingest.catalog import CATALOG_RECORD_TYPE

    _publish_env(monkeypatch)
    fake = PublishFake()
    monkeypatch.setattr(run_ingest, "_get_qdrant", lambda settings: fake)
    upsert = fake.upsert

    def damaged(collection, *, points, wait=True):
        if any((p.payload or {}).get("record_type") == CATALOG_RECORD_TYPE for p in points):
            if damage == "lost-entry":
                return SimpleNamespace()
            points[0].payload["entry"]["indexed_pages"] += 1
        return upsert(collection, points=points, wait=wait)

    monkeypatch.setattr(fake, "upsert", damaged)
    corpus = tmp_path / "corpus"
    corpus.mkdir()
    _build_doc_with_id(corpus, "doc_a", DOC_A)
    with pytest.raises(RuntimeError, match="source catalog"):
        _run_main(monkeypatch, corpus, tmp_path / "inventory.jsonl")
    assert not fake.aliases and not fake.alias_calls
    # Checked before the receipt, so the damage was never sealed: an
    # ordinary retry rewrites the entries and publishes them exactly.
    monkeypatch.setattr(fake, "upsert", upsert)
    assert _run_main(monkeypatch, corpus, tmp_path / "inventory.jsonl") == 0
    published = fake.aliases[ALIAS]
    from mainframe_rag.ingest.catalog import build_source_catalog

    assert _catalog_entries(fake, published) == build_source_catalog(fake, published)


def test_interrupted_catalog_publication_resumes_with_identical_entries(tmp_path, monkeypatch):
    """A crash before the receipt leaves the alias untouched and the retry rebuilds
    identical entries; a sealed schema-2 candidate is refused without mutation."""
    import json
    from copy import deepcopy

    from mainframe_rag.ingest import run_ingest
    from mainframe_rag.ingest.publish import publish_state_path

    fake, corpus, progress = _fresh_publish(tmp_path, monkeypatch)
    _build_doc_with_id(corpus, "doc_a", DOC_A)
    with monkeypatch.context() as patch:
        def crash(*args, **kwargs):
            raise RuntimeError("injected crash before the receipt")
        patch.setattr(run_ingest, "write_publication_metadata", crash)
        with pytest.raises(RuntimeError, match="injected crash"):
            _run_main(monkeypatch, corpus, progress)
    staging = json.loads(publish_state_path(progress, ALIAS).read_text())["staging"]
    written = _catalog_entries(fake, staging)
    assert written and not fake.aliases
    assert _run_main(monkeypatch, corpus, progress) == 0
    assert fake.aliases[ALIAS] == staging
    assert _catalog_entries(fake, staging) == written

    fake = PublishFake()  # a separate store: an older release's interrupted, sealed build
    monkeypatch.setattr(run_ingest, "_get_qdrant", lambda settings: fake)
    other = tmp_path / "other"
    other.mkdir()
    _build_doc_with_id(other, "doc_b", DOC_B)
    progress_b = tmp_path / "inventory_b.jsonl"
    fake.fail_swap = "raise"
    with pytest.raises(RuntimeError, match="injected swap failure"):
        _run_main(monkeypatch, other, progress_b)
    sidecar = publish_state_path(progress_b, ALIAS)
    control = json.loads(sidecar.read_text())["staging"] + "__completions"
    receipt = next(p for p in fake.collections[control] if p.payload.get("record_type") == "publication-metadata")
    receipt.payload["build_schema"] = 2
    del receipt.payload["source_catalog"]
    before = deepcopy(fake.collections), dict(fake.aliases), sidecar.read_bytes()
    fake.fail_swap = None
    with pytest.raises(RuntimeError, match="old-format"):
        _run_main(monkeypatch, other, progress_b)
    assert (fake.collections, fake.aliases, sidecar.read_bytes()) == before


# ------------------------------------------------ corpus confinement
def _nothing_written(fake: PublishFake, progress: Path) -> bool:
    return not fake.collections and not fake.aliases and not progress.exists()


@pytest.mark.parametrize("shape", ["file", "chain", "relative", "relative-deep"])
def test_out_of_root_link_variants_are_refused_and_outside_bytes_never_served(
    tmp_path, monkeypatch, shape
):
    """A file symlink, a link chain and relative `../` targets resolving outside the
    root are a typed planning refusal before any write."""
    from mainframe_rag.ingest.corpus_scan import OutOfRootLinkError

    fake, corpus, progress = _fresh_publish(tmp_path, monkeypatch)
    _build_doc_with_id(corpus, "normal", DOC_A)
    outside = tmp_path / "outside"
    outside.mkdir()
    secret = _build_doc_with_id(outside, "confidential", DOC_B)
    if shape == "file":
        link = corpus / "linked.pdf"
        link.symlink_to(secret)
    elif shape == "chain":
        (corpus / "l2.pdf").symlink_to(secret)
        link = corpus / "l1.pdf"
        link.symlink_to("l2.pdf")
    elif shape == "relative":
        link = corpus / "l1.pdf"
        link.symlink_to("../outside/confidential.pdf")
    else:
        (corpus / "a" / "b").mkdir(parents=True)
        link = corpus / "a" / "b" / "l1.pdf"
        link.symlink_to("../../../outside/confidential.pdf")
    with pytest.raises(OutOfRootLinkError, match=link.name):
        _run_main(monkeypatch, corpus, progress)
    assert _nothing_written(fake, progress)


def test_in_root_file_symlink_and_symlinked_directory_policy(tmp_path, monkeypatch):
    """Policy: a file symlink resolving inside the root is walked; a
    symlinked directory is never traversed (its PDFs are not the corpus),
    in-root or not, and the skip is logged with a fixed action."""
    from mainframe_rag.ingest.corpus_scan import confined_documents

    corpus = tmp_path / "corpus"
    (corpus / "real").mkdir(parents=True)
    pdf = _build_doc_with_id(corpus / "real", "a", DOC_A)
    (corpus / "alias.pdf").symlink_to(pdf)
    outside = tmp_path / "outside"
    outside.mkdir()
    _build_doc_with_id(outside, "o", DOC_B)
    (corpus / "linkdir").symlink_to(outside, target_is_directory=True)
    (corpus / "samedir").symlink_to(corpus / "real", target_is_directory=True)
    assert [p.name for p in confined_documents(corpus)] == ["alias.pdf", "a.pdf"]


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores file modes")
@pytest.mark.parametrize("mode", [0o000, 0o444, 0o311])
def test_unreadable_subtree_fails_closed_before_any_write(tmp_path, monkeypatch, mode):
    """A directory with mode 0o000, 0o444 or 0o311 makes the walk partial: publication
    refuses with a typed error and writes nothing."""
    from mainframe_rag.ingest.corpus_scan import UnreadableSubtreeError

    fake, corpus, progress = _fresh_publish(tmp_path, monkeypatch)
    _build_doc_with_id(corpus, "a", DOC_A)
    hidden = corpus / "hidden"
    hidden.mkdir()
    _build_doc_with_id(hidden, "b", DOC_B)
    hidden.chmod(mode)
    try:
        with pytest.raises(UnreadableSubtreeError, match="hidden"):
            _run_main(monkeypatch, corpus, progress)
        assert _nothing_written(fake, progress)
    finally:
        hidden.chmod(0o755)


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores file modes")
def test_unreadable_file_is_a_fixed_error_record_and_the_run_continues(tmp_path, monkeypatch):
    """One unreadable PDF becomes a per-file `error` record with a
    fixed type/message; readable siblings are still planned and recorded; the
    run exits nonzero and publishes nothing."""
    from mainframe_rag.ingest.corpus_scan import UNREADABLE_FILE_MESSAGE
    from mainframe_rag.ingest.inventory import load_inventory

    fake, corpus, progress = _fresh_publish(tmp_path, monkeypatch)
    good = _build_doc_with_id(corpus, "good", DOC_A)
    bad = _build_doc_with_id(corpus, "bad", DOC_B)
    bad.chmod(0)
    try:
        assert _run_main(monkeypatch, corpus, progress) == 1
    finally:
        bad.chmod(0o644)
    inv = load_inventory(progress)
    assert inv[str(bad)].status == "error"
    assert inv[str(bad)].error_type == "UnreadableFile"
    assert inv[str(bad)].error == UNREADABLE_FILE_MESSAGE
    assert str(corpus) not in (inv[str(bad)].error or "")
    assert inv[str(good)].status == "upserted"
    assert ALIAS not in fake.aliases  # no cutover over a failed corpus


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores file modes")
def test_corpus_of_only_unreadable_files_records_each_and_exits_nonzero(tmp_path, monkeypatch):
    from mainframe_rag.ingest.inventory import load_inventory

    fake, corpus, progress = _fresh_publish(tmp_path, monkeypatch)
    bad = [_build_doc_with_id(corpus, "x", DOC_A), _build_doc_with_id(corpus, "y", DOC_B)]
    for b in bad:
        b.chmod(0)
    try:
        assert _run_main(monkeypatch, corpus, progress) == 1
    finally:
        for b in bad:
            b.chmod(0o644)
    inv = load_inventory(progress)
    assert {inv[str(b)].error_type for b in bad} == {"UnreadableFile"}
    assert all(inv[str(b)].status == "error" for b in bad)
    assert not fake.aliases and not fake.collections


def _parse_task(corpus: Path, path: Path, sha: str):
    from mainframe_rag.ingest import run_ingest

    return run_ingest.ParseTask(str(path), None, None, None, str(corpus), sha, False, None)


@pytest.mark.parametrize(
    ("damage", "error_type", "message"),
    [
        ("moved", "WalkedFileMovedError",
         "walked_file_outside_root: walked file no longer resolves inside the corpus root"),
        ("changed", "WalkedFileChangedError",
         "walked_file_changed: walked file changed after the corpus scan"),
    ],
)
def test_walked_file_damage_after_the_scan_is_refused_at_parse_time(
    tmp_path, monkeypatch, damage, error_type, message
):
    """TOCTOU: a path that became a symlink to an outside file, or whose
    bytes differ from the walk-time digest, is refused with its fixed record
    after the worker read it — never parsed, chunked or served."""
    from mainframe_rag.ingest import run_ingest
    from mainframe_rag.ingest.ibm_pdf import sha256_file

    _publish_env(monkeypatch)
    corpus = tmp_path / "corpus"
    corpus.mkdir()
    pdf = _build_doc_with_id(corpus, "a", DOC_A)
    sha = sha256_file(pdf)
    if damage == "moved":
        outside = tmp_path / "outside"
        outside.mkdir()
        secret = _build_doc_with_id(outside, "o", DOC_B)
        pdf.unlink()
        pdf.symlink_to(secret)

        def forbidden(*args, **kwargs):
            raise AssertionError("outside bytes were parsed")

        monkeypatch.setattr(run_ingest, "parse_walked", forbidden)
    else:
        _build_doc_with_id(corpus, "a", DOC_B)  # same path, different bytes
    record, _, chunks, vectors, _ = run_ingest._parse_one(_parse_task(corpus, pdf, sha))
    assert record.status == "error" and record.error_type == error_type
    assert record.error == message
    assert chunks == [] and vectors == []


def test_swap_and_restore_during_parse_never_feeds_foreign_bytes_to_the_parser(tmp_path, monkeypatch):
    """The path is swapped and restored while the parser runs, so a digest re-read would
    pass; the worker parses a private copy of the verified bytes."""
    from mainframe_rag.ingest import run_ingest
    from mainframe_rag.ingest.ibm_pdf import sha256_file

    _publish_env(monkeypatch)
    corpus = tmp_path / "corpus"
    corpus.mkdir()
    pdf = _build_doc_with_id(corpus, "a", DOC_A)
    sha = sha256_file(pdf)
    original = pdf.read_bytes()
    foreign = _build_doc_with_id(tmp_path, "foreign", DOC_B).read_bytes()
    real_parse = run_ingest.parse_walked
    seen = []

    def swapping_parse(path, *args, **kwargs):
        seen.append(Path(path))
        pdf.write_bytes(foreign)
        try:
            return real_parse(path, *args, **kwargs)
        finally:
            pdf.write_bytes(original)

    monkeypatch.setattr(run_ingest, "parse_walked", swapping_parse)
    record, parsed, chunks, _vectors, _ = run_ingest._parse_one(_parse_task(corpus, pdf, sha))
    assert record.status != "error", record.error
    assert record.path == str(pdf)
    assert seen and seen[0] != pdf
    assert parsed.doc_id == DOC_A
    assert chunks


def test_in_root_symlink_keeps_target_labels_and_identity_through_the_private_copy(
    tmp_path, monkeypatch
):
    """Labels come from the symlink target and the stem from the link name, so doc_id,
    labels and source_rev equal parse_pdf(<live lexical path>)."""
    from mainframe_rag.ingest import run_ingest
    from mainframe_rag.ingest.ibm_pdf import parse_pdf, sha256_file

    _publish_env(monkeypatch)
    corpus = tmp_path / "corpus"
    (corpus / "misc" / "Precisely" / "x").mkdir(parents=True)
    (corpus / "IBM" / "zOS" / "2.5").mkdir(parents=True)
    target = _build_doc_with_id(corpus / "misc" / "Precisely" / "x", "b", DOC_A)
    link = corpus / "IBM" / "zOS" / "2.5" / "a.pdf"
    link.symlink_to(target)
    sha = sha256_file(link)
    expected = parse_pdf(link, corpus_root=corpus, sha256=sha)
    assert expected.product != "zOS"  # the guard is only meaningful if target labels differ
    record, parsed, _chunks, _vectors, _ = run_ingest._parse_one(_parse_task(corpus, link, sha))
    assert record.status != "error", record.error
    assert record.path == str(link)
    assert (parsed.doc_id, parsed.vendor, parsed.product, parsed.version) == (
        expected.doc_id,
        expected.vendor,
        expected.product,
        expected.version,
    )
    assert record.source_rev == run_ingest.walked_source_rev(expected)


# ------------------------------------------------ publish I/O dedup
class _CountingPublishFake(PublishFake):

    def __init__(self, dim: int = 256):
        super().__init__(dim)
        self.scroll_calls: list[tuple[str, object, int, object, bool]] = []
        self.retrieve_calls: list[tuple[str, int, bool]] = []
        self.exists_calls: list[str] = []
        self.upsert_waits: list[tuple[str, int, bool]] = []

    def reset_counts(self) -> None:
        self.scroll_calls.clear()
        self.retrieve_calls.clear()
        self.exists_calls.clear()
        self.upsert_waits.clear()

    def collection_exists(self, name):
        self.exists_calls.append(name)
        return super().collection_exists(name)

    def scroll(
        self,
        collection,
        *,
        scroll_filter=None,
        limit=10,
        with_payload=None,
        with_vectors=False,
        offset=None,
    ):
        self.scroll_calls.append((collection, scroll_filter, limit, with_payload, with_vectors))
        return super().scroll(
            collection,
            scroll_filter=scroll_filter,
            limit=limit,
            with_payload=with_payload,
            with_vectors=with_vectors,
            offset=offset,
        )

    def retrieve(self, collection, ids, *, with_payload=True, with_vectors=False):
        self.retrieve_calls.append((collection, len(ids), with_vectors))
        return super().retrieve(
            collection, ids, with_payload=with_payload, with_vectors=with_vectors
        )

    def upsert(self, collection, *, points, wait=True):
        self.upsert_waits.append((collection, len(points), wait))
        return super().upsert(collection, points=points, wait=wait)


def test_build_and_cut_over_single_seal_and_bounded_verification_scans(tmp_path, monkeypatch):
    """The content seal is captured once and one verification scan serves commit,
    verify_all_complete and the catalog, within ingest_scan_page_size."""
    from mainframe_rag.ingest import publish, run_ingest, seal
    from mainframe_rag.ingest.publish import verify_publication_seal

    fake, corpus, progress = _fresh_publish(tmp_path, monkeypatch, store=_CountingPublishFake())
    monkeypatch.setenv("INGEST_SCAN_PAGE_SIZE", "500")
    doc_ids = [f"SA22-900{i}-00" for i in range(5)]
    for i, doc_id in enumerate(doc_ids):
        _build_doc_with_id(corpus, f"doc_{i}", doc_id)

    seal_calls = 0
    real_capture = seal.capture_content_seal

    def counting_capture(*args, **kwargs):
        nonlocal seal_calls
        seal_calls += 1
        return real_capture(*args, **kwargs)

    monkeypatch.setattr(publish, "capture_content_seal", counting_capture)

    # Reset counters right as migration commit starts so we measure the
    # post-upsert commit + verify_all_complete + catalog + seal phase cleanly.
    real_commit = run_ingest._commit_migration_representation

    def observing_commit(*args, **kwargs):
        fake.reset_counts()
        return real_commit(*args, **kwargs)

    monkeypatch.setattr(run_ingest, "_commit_migration_representation", observing_commit)

    assert _run_main(monkeypatch, corpus, progress) == 0
    published = fake.aliases[ALIAS]
    controls = published + "__completions"

    # Single content-seal capture under the publish lock (not back-to-back twice).
    assert seal_calls == 1
    data_vector_retrieves = [c for c in fake.retrieve_calls if c[0] == published and c[2]]
    assert len(data_vector_retrieves) == 1

    # Bounded scroll counts across commit + verify_all_complete + build_source_catalog + seal:
    # No N+1 per-document scrolls.
    data_scrolls = [c for c in fake.scroll_calls if c[0] == published]
    assert len(data_scrolls) <= 2, f"expected <=2 data scrolls, got {len(data_scrolls)}: {data_scrolls}"
    assert all(c[2] == 500 for c in data_scrolls), f"expected page_size=500, got {[c[2] for c in data_scrolls]}"

    control_scrolls = [c for c in fake.scroll_calls if c[0] == controls]
    assert len(control_scrolls) <= 5, f"expected bounded control scrolls, got {len(control_scrolls)}: {control_scrolls}"
    assert all(c[2] == 500 for c in control_scrolls), f"expected page_size=500, got {[c[2] for c in control_scrolls]}"

    # Next ordinary operation #1: steady-state no-op rerun succeeds read-only with bounded scans.
    seal_calls = 0
    fake.reset_counts()
    assert _run_main(monkeypatch, corpus, progress) == 0
    assert fake.aliases[ALIAS] == published
    assert fake.upsert_waits == [], "steady-state rerun must be zero-write"
    assert seal_calls == 1, "steady-state rerun must still independently verify the content seal"
    steady_data_scrolls = [c for c in fake.scroll_calls if c[0] == published]
    assert len(steady_data_scrolls) <= 2, f"expected <=2 steady data scrolls, got {len(steady_data_scrolls)}"
    steady_control_scrolls = [c for c in fake.scroll_calls if c[0] == controls]
    assert len(steady_control_scrolls) <= 3, f"expected <=3 steady control scrolls, got {len(steady_control_scrolls)}"

    # Next ordinary operation #2: serving gate + search over the published alias succeeds.
    import asyncio

    from mainframe_rag.ingest.representation import resolve_serving_generation
    from mainframe_rag.ingest.rules_version import extraction_rules_version
    from mainframe_rag.ports import AsyncReaderAdapter

    assert verify_publication_seal(fake, controls) is True
    physical, outcome, _ = asyncio.run(
        resolve_serving_generation(
            AsyncReaderAdapter(fake), _settings(qdrant_collection=ALIAS), extraction_rules_version()
        )
    )
    assert (physical, outcome) == (published, "compatible")
    served_docs = {(p.payload or {}).get("doc_id") for p in fake.alias_target_points(ALIAS)}
    assert served_docs == set(doc_ids)


@pytest.mark.parametrize("tamper", ["content-seal", "catalog-summary", "build-id", "collection-point"])
def test_publish_tampered_receipt_and_point_fail_closed(tmp_path, monkeypatch, tamper):
    """Readback rejects altered receipt fields before cutover (including mutation during
    upsert); the steady-state seal check catches tampered points."""
    fake, corpus, progress = _fresh_publish(tmp_path, monkeypatch)
    _build_doc_with_id(corpus, "doc_a", DOC_A)

    if tamper in ("content-seal", "catalog-summary", "build-id"):
        real_upsert = fake.upsert

        def corrupt_receipt(collection, *, points, wait=True):
            if any((p.payload or {}).get("record_type") == "publication-metadata" for p in points):
                if tamper == "content-seal":
                    points[0].payload["content_seal"]["data"]["sha256"] = "0" * 64
                elif tamper == "catalog-summary":
                    points[0].payload["source_catalog"]["sha256"] = "0" * 64
                else:
                    points[0].payload["build_id"] = "00000000-0000-4000-8000-000000000000"
            return real_upsert(collection, points=points, wait=wait)

        monkeypatch.setattr(fake, "upsert", corrupt_receipt)
        with pytest.raises(RuntimeError):
            _run_main(monkeypatch, corpus, progress)
        assert not fake.aliases and not fake.alias_calls
    else:
        assert _run_main(monkeypatch, corpus, progress) == 0
        published = fake.aliases[ALIAS]
        target_pt = fake.collections[published][0]
        target_pt.vector["dense"] = [1.0] + [0.0] * 255
        with pytest.raises(RuntimeError, match="seal"):
            _run_main(monkeypatch, corpus, progress)


@pytest.mark.parametrize("trailing_empty_page", [False, True])
def test_clone_collection_pipelines_upserts_and_avoids_second_source_scan(trailing_empty_page):
    """Under the explicit 1/1/1 policy clone_collection upserts intermediate pages with wait=False,
    ends with a wait=True barrier (even on an empty trailing page), and verifies
    dst IDs against the IDs observed during copy without re-scrolling src."""
    from mainframe_rag.ingest.qdrant_io import clone_collection

    class _CloneCountingFake(_CountingPublishFake):
        def scroll(
            self,
            collection,
            *,
            scroll_filter=None,
            limit=10,
            with_payload=None,
            with_vectors=False,
            offset=None,
        ):
            self.scroll_calls.append((collection, scroll_filter, limit, with_payload, with_vectors))
            stored = self._filtered(collection, scroll_filter)
            start = int(offset) if offset is not None else 0
            page = stored[start : start + limit]
            if trailing_empty_page and collection == "src_col" and page and start + limit == len(stored):
                # Simulate a server returning a non-None offset at an exact page boundary.
                return page, str(start + limit)
            nxt = str(start + limit) if start + limit < len(stored) else None
            return page, nxt

    fake = _CloneCountingFake()
    count = 200 if trailing_empty_page else 250
    fake.collections["src_col"] = [
        models.PointStruct(
            id=f"00000000-0000-0000-0000-{i:012d}",
            vector={"dense": [0.0] * 256, "bm25": models.SparseVector(indices=[0], values=[1.0])},
            payload={"doc_id": "D", "text": f"p{i}"},
        )
        for i in range(count)
    ]
    settings = _settings(
        ingest_scan_page_size=100,
        qdrant_shard_number=1,
        qdrant_replication_factor=1,
        qdrant_write_consistency_factor=1,
    )
    clone_collection(fake, settings, "src_col", "dst_col")

    assert len(fake.collections["dst_col"]) == count
    dst_upserts = [(n, w) for col, n, w in fake.upsert_waits if col == "dst_col"]
    assert len(dst_upserts) >= 2
    assert dst_upserts[-1][1] is True, f"final upsert must be synchronous barrier: {dst_upserts}"
    assert any(w is False for _, w in dst_upserts[:-1]), f"intermediate pages must pipeline with wait=False: {dst_upserts}"

    # No second ID-only scan of src_col after copying (only the copy scrolls with vectors).
    src_id_only_scrolls = [c for c in fake.scroll_calls if c[0] == "src_col" and not c[4]]
    assert src_id_only_scrolls == [], f"unexpected post-copy src ID scan: {src_id_only_scrolls}"
    dst_id_scrolls = [c for c in fake.scroll_calls if c[0] == "dst_col" and not c[4]]
    assert dst_id_scrolls, "dst ID verification scan must still run"


@pytest.mark.parametrize(
    "policy",
    [
        # The production tuple.
        {"qdrant_shard_number": 6, "qdrant_replication_factor": 3, "qdrant_write_consistency_factor": 2},
        # No policy selected: the server default creates the target, and on a
        # multi-peer cluster that default is one shard per peer. 1/1/1 is never
        # inferred from unset values (docs/deploy.md, collection policy).
        {},
        # A partial tuple is not the explicit 1/1/1 claim either.
        {"qdrant_shard_number": 1},
    ],
    ids=["6/3/2", "unset", "partial"],
)
@pytest.mark.parametrize(
    ("count", "trailing_empty_page"),
    [
        (201, False),  # 3 pages: 100, 100, 1-point final page -> only 1 of 6 shards touched last
        (200, True),   # 2 pages + empty trailing page -> single-point barrier touches only 1 of 6 shards
    ],
)
def test_clone_collection_6_3_2_flushes_every_shard_synchronously(count, trailing_empty_page, policy):
    """Unless the explicit 1/1/1 tuple is selected, every cloned page uses wait=True so
    all shards flush before dst ID verification."""
    from mainframe_rag.ingest.qdrant_io import clone_collection

    class _ShardedCloneFake(_CountingPublishFake):
        """Models Qdrant per-shard visibility: wait=False buffers per shard;
        wait=True flushes ONLY the shards touched by that call's points."""

        def __init__(self, shards: int = 6):
            super().__init__()
            self.shards = shards
            self.unflushed: dict[str, dict[int, list]] = {}

        def _shard_of(self, point_id: object) -> int:
            return int(str(point_id).rsplit("-", 1)[-1]) % self.shards

        def scroll(
            self,
            collection,
            *,
            scroll_filter=None,
            limit=10,
            with_payload=None,
            with_vectors=False,
            offset=None,
        ):
            self.scroll_calls.append((collection, scroll_filter, limit, with_payload, with_vectors))
            stored = self._filtered(collection, scroll_filter)
            start = int(offset) if offset is not None else 0
            page = stored[start : start + limit]
            if trailing_empty_page and collection == "src_col" and page and start + limit == len(stored):
                return page, str(start + limit)
            nxt = str(start + limit) if start + limit < len(stored) else None
            return page, nxt

        def upsert(self, collection, *, points, wait=True):
            self.upsert_waits.append((collection, len(points), wait))
            if collection != "dst_col":
                return super().upsert(collection, points=points, wait=wait)
            buf = self.unflushed.setdefault(collection, {})
            touched: set[int] = set()
            for pt in points:
                sh = self._shard_of(pt.id)
                touched.add(sh)
                buf.setdefault(sh, []).append(pt)
            if wait:
                to_commit = []
                for sh in sorted(touched):
                    to_commit.extend(buf.pop(sh, []))
                if to_commit:
                    super().upsert(collection, points=to_commit, wait=True)
            return SimpleNamespace()

    fake = _ShardedCloneFake(shards=6)
    fake.collections["src_col"] = [
        models.PointStruct(
            id=f"00000000-0000-0000-0000-{i:012d}",
            vector={"dense": [0.0] * 256, "bm25": models.SparseVector(indices=[0], values=[1.0])},
            payload={"doc_id": "D", "text": f"p{i}"},
        )
        for i in range(count)
    ]
    settings = _settings(ingest_scan_page_size=100, **policy)
    clone_collection(fake, settings, "src_col", "dst_col")

    assert len(fake.collections["dst_col"]) == count
    assert not fake.unflushed.get("dst_col"), f"unflushed shards remained: {fake.unflushed}"
    dst_upserts = [(n, w) for col, n, w in fake.upsert_waits if col == "dst_col"]
    assert len(dst_upserts) >= 2
    assert all(w is True for _, w in dst_upserts), (
        f"multi-shard/replicated clone must use wait=True on every page: {dst_upserts}"
    )
    src_id_only_scrolls = [c for c in fake.scroll_calls if c[0] == "src_col" and not c[4]]
    assert src_id_only_scrolls == [], f"unexpected post-copy src ID scan: {src_id_only_scrolls}"





# ------------------------------------------------- carry forward
DOC_D = "SA22-0000-03"


def _capture_parses(monkeypatch) -> list[str]:
    from mainframe_rag.ingest import run_ingest

    parsed: list[str] = []
    original = run_ingest._parse_one

    def capture(args):
        parsed.append(Path(args[0]).stem)
        return original(args)

    monkeypatch.setattr(run_ingest, "_parse_one", capture)
    return parsed


def _doc_markers(fake: PublishFake, physical: str, doc_id: str) -> list[dict]:
    return [
        p.payload for p in fake.collections.get(physical + "__completions", [])
        if (p.payload or {}).get("doc_id") == doc_id
    ]


def _doc_points(fake: PublishFake, physical: str, doc_id: str) -> list[dict]:
    return sorted(
        (p.model_dump() for p in fake.collections[physical] if p.payload.get("doc_id") == doc_id),
        key=lambda d: str(d["id"]),
    )


def _assert_carried(fake: PublishFake, physical: str, doc_id: str, ancestor: str) -> None:
    markers = _doc_markers(fake, physical, doc_id)
    assert [(m["target_collection"], m.get("carried_from")) for m in markers] == [(physical, ancestor)]


def _bypass_seal_guard(monkeypatch) -> None:
    from mainframe_rag.ingest import run_ingest

    monkeypatch.setattr(run_ingest, "clone_matches_live_seal", lambda *a, **k: True)


def test_carry_addition_embeds_only_the_new_document_and_chains(tmp_path, monkeypatch):
    """Unchanged documents carry live's bytes with one staging-bound marker each;
    carries chain across builds and --reingest rebuilds everything."""
    from mainframe_rag.ingest.publish import verify_build_catalog, verify_publication_seal

    fake, corpus, progress = _published_pair(tmp_path, monkeypatch)
    gen1 = fake.aliases[ALIAS]
    assert all("carried_from" not in m for d in (DOC_A, DOC_B) for m in _doc_markers(fake, gen1, d))
    old_points = {d: _doc_points(fake, gen1, d) for d in (DOC_A, DOC_B)}
    gen1_before = [p.model_dump() for p in fake.collections[gen1]]
    parsed = _capture_parses(monkeypatch)

    _build_doc_with_id(corpus, "doc_c", DOC_C)
    assert _run_main(monkeypatch, corpus, progress) == 0
    gen2 = fake.aliases[ALIAS]
    assert gen2 != gen1 and parsed == ["doc_c"]
    for doc in (DOC_A, DOC_B):
        assert _doc_points(fake, gen2, doc) == old_points[doc]
        _assert_carried(fake, gen2, doc, gen1)
    assert [m.get("carried_from") for m in _doc_markers(fake, gen2, DOC_C)] == [None]
    # The stored input digest rides every point, carried or new, and never enters a marker.
    assert all(len(p.payload["dense_input_sha256"]) == 64 for p in fake.collections[gen2])
    assert not any("dense_input_sha256" in m for d in (DOC_A, DOC_B, DOC_C) for m in _doc_markers(fake, gen2, d))
    assert [p.model_dump() for p in fake.collections[gen1]] == gen1_before
    assert verify_publication_seal(fake, gen2 + "__completions")
    assert verify_build_catalog(fake, gen2 + "__completions")
    assert len(_catalog_entries(fake, gen2)) == 3

    assert _run_main(monkeypatch, corpus, progress) == 0
    assert fake.aliases[ALIAS] == gen2 and parsed == ["doc_c"]

    _build_doc_with_id(corpus, "doc_d", DOC_D)
    assert _run_main(monkeypatch, corpus, progress) == 0
    gen3 = fake.aliases[ALIAS]
    assert gen3 not in (gen1, gen2) and parsed == ["doc_c", "doc_d"]
    for doc in (DOC_A, DOC_B, DOC_C):
        _assert_carried(fake, gen3, doc, gen2)
    assert verify_publication_seal(fake, gen3 + "__completions")
    assert len(_catalog_entries(fake, gen3)) == 4

    parsed.clear()
    assert _run_main(monkeypatch, corpus, progress, "--reingest") == 0
    gen4 = fake.aliases[ALIAS]
    assert gen4 != gen3 and sorted(parsed) == ["doc_a", "doc_b", "doc_c", "doc_d"]
    assert all(m.get("carried_from") is None
               for d in (DOC_A, DOC_B, DOC_C, DOC_D) for m in _doc_markers(fake, gen4, d))


def test_carry_is_disabled_when_the_clone_differs_from_lives_seal(tmp_path, monkeypatch):
    """The seal guard: a live vector edited after publication (not visible to
    the text digests) leaves the clone unequal to live's sealed content, so
    nothing is carried and the edited document is re-embedded, healing it."""
    fake, corpus, progress = _published_pair(tmp_path, monkeypatch)
    gen1 = fake.aliases[ALIAS]
    original = _doc_points(fake, gen1, DOC_A)
    point = next(p for p in fake.collections[gen1] if p.payload.get("doc_id") == DOC_A)
    point.vector["dense"] = [-x for x in point.vector["dense"]]
    parsed = _capture_parses(monkeypatch)
    _build_doc_with_id(corpus, "doc_c", DOC_C)
    assert _run_main(monkeypatch, corpus, progress) == 0
    gen2 = fake.aliases[ALIAS]
    assert sorted(parsed) == ["doc_a", "doc_b", "doc_c"]
    assert _doc_points(fake, gen2, DOC_A) == original
    assert all(m.get("carried_from") is None for m in _doc_markers(fake, gen2, DOC_A))


@pytest.mark.parametrize("corpus_size", ["pair", "one"])
@pytest.mark.parametrize("damage", ["text", "missing", "surplus"])
def test_carry_refuses_cloned_points_that_do_not_verify(tmp_path, monkeypatch, damage, corpus_size):
    """Seal guard bypassed: cloned points must verify against the ancestor marker on
    both the batched and per-document paths, before any marker write."""
    from mainframe_rag.ingest import run_ingest

    published = _published_pair if corpus_size == "pair" else _published_one
    fake, corpus, progress = published(tmp_path, monkeypatch)
    gen1 = fake.aliases[ALIAS]
    original = _doc_points(fake, gen1, DOC_A)
    points = fake.collections[gen1]
    first = next(p for p in points if p.payload.get("doc_id") == DOC_A)
    if damage == "text":
        first.payload["text"] = "Corrupt stored text"
    elif damage == "missing":
        points.remove(first)
    else:
        points.append(first.model_copy(update={"id": "00000000-0000-4000-8000-0000000013a2"}))
    _bypass_seal_guard(monkeypatch)
    written: list[tuple[str, str | None]] = []
    original_write = run_ingest.write_completion

    def recording_write(client, settings, **kwargs):
        written.append((kwargs["doc_id"], kwargs.get("carried_from")))
        return original_write(client, settings, **kwargs)

    monkeypatch.setattr(run_ingest, "write_completion", recording_write)
    parsed = _capture_parses(monkeypatch)
    _build_doc_with_id(corpus, "doc_c", DOC_C)
    assert _run_main(monkeypatch, corpus, progress) == 0
    gen2 = fake.aliases[ALIAS]
    assert sorted(parsed) == ["doc_a", "doc_c"]
    assert (DOC_A, gen1) not in written
    assert _doc_points(fake, gen2, DOC_A) == original
    if corpus_size == "pair":
        assert (DOC_B, gen1) in written
        _assert_carried(fake, gen2, DOC_B, gen1)


@pytest.mark.parametrize("field, value", [
    ("sha256", "f" * 64),
    ("rules_v", "0" * 16),
    ("generation_id", "stale-generation"),
    ("manifest_digest", "stale-contract"),
    ("embed_model", "another-model"),
    ("dense_dim", 7),
    ("target_collection", "mainframe_manuals__genTHIRD"),
])
def test_carry_refuses_an_ancestor_marker_that_differs_in_any_identity_field(
        tmp_path, monkeypatch, field, value):
    """Live's marker for one document is
    edited in a single field (a third-collection target included);
    that document re-embeds, the untouched one is carried."""
    fake, corpus, progress = _published_pair(tmp_path, monkeypatch)
    gen1 = fake.aliases[ALIAS]
    marker = next(p for p in fake.collections[gen1 + "__completions"]
                  if (p.payload or {}).get("doc_id") == DOC_A)
    marker.payload[field] = value
    parsed = _capture_parses(monkeypatch)
    _build_doc_with_id(corpus, "doc_c", DOC_C)
    assert _run_main(monkeypatch, corpus, progress) == 0
    gen2 = fake.aliases[ALIAS]
    assert sorted(parsed) == ["doc_a", "doc_c"]
    _assert_carried(fake, gen2, DOC_B, gen1)


def test_carry_refuses_under_changed_source_labels(tmp_path, monkeypatch):
    _fake, corpus, progress = _published_pair(tmp_path, monkeypatch)
    parsed = _capture_parses(monkeypatch)
    _build_doc_with_id(corpus, "doc_c", DOC_C)
    assert _run_main(monkeypatch, corpus, progress, "--product", "OtherProduct") == 0
    assert sorted(parsed) == ["doc_a", "doc_b", "doc_c"]


def test_carry_refuses_when_the_inventory_binding_differs(tmp_path, monkeypatch):
    """The inventory line's generation binding is an
    independent witness. A mismatch with the ancestor marker re-embeds."""
    from mainframe_rag.ingest.inventory import append_record, load_inventory

    _fake, corpus, progress = _published_pair(tmp_path, monkeypatch)
    record = next(r for r in load_inventory(progress).values() if r.doc_id == DOC_A)
    append_record(progress, record.model_copy(update={"content_digest": "0" * 64}))
    parsed = _capture_parses(monkeypatch)
    _build_doc_with_id(corpus, "doc_c", DOC_C)
    assert _run_main(monkeypatch, corpus, progress) == 0
    assert sorted(parsed) == ["doc_a", "doc_c"]


@pytest.mark.parametrize("resume", [False, True])
def test_record_only_drift_re_embeds_instead_of_carrying(tmp_path, monkeypatch, resume):
    """A query prefix change carries nothing (strict manifest digest), even on a resume
    where the staging contract already reads current."""
    from mainframe_rag.ingest import run_ingest

    _fake, corpus, progress = _published_pair(tmp_path, monkeypatch)
    monkeypatch.setenv("DENSE_QUERY_PREFIX", "Another synthetic prefix: ")
    parsed = _capture_parses(monkeypatch)
    _build_doc_with_id(corpus, "doc_c", DOC_C)
    if resume:
        original_execute = run_ingest._execute

        def crash(*args, **kwargs):
            raise RuntimeError("synthetic crash after the build opened")

        monkeypatch.setattr(run_ingest, "_execute", crash)
        with pytest.raises(RuntimeError, match="synthetic crash"):
            _run_main(monkeypatch, corpus, progress)
        monkeypatch.setattr(run_ingest, "_execute", original_execute)
        assert parsed == []
    assert _run_main(monkeypatch, corpus, progress) == 0
    assert sorted(parsed) == ["doc_a", "doc_b", "doc_c"]


def test_forced_attempt_keeps_its_build_forced_on_an_unforced_retry(tmp_path, monkeypatch):
    """A build whose attempt ran --reingest and was
    interrupted before any document ran is still forced when retried without
    the flag, so nothing is carried (seal guard bypassed)."""
    import json

    from mainframe_rag.ingest import run_ingest
    from mainframe_rag.ingest.publish import publish_state_path

    _fake, corpus, progress = _published_pair(tmp_path, monkeypatch)
    _bypass_seal_guard(monkeypatch)
    _build_doc_with_id(corpus, "doc_c", DOC_C)
    original_execute = run_ingest._execute

    def crash(*args, **kwargs):
        raise RuntimeError("synthetic crash before any document")

    monkeypatch.setattr(run_ingest, "_execute", crash)
    with pytest.raises(RuntimeError, match="synthetic crash"):
        _run_main(monkeypatch, corpus, progress, "--reingest")
    assert json.loads(publish_state_path(progress, ALIAS).read_text())["forced"] is True
    monkeypatch.setattr(run_ingest, "_execute", original_execute)
    parsed = _capture_parses(monkeypatch)
    assert _run_main(monkeypatch, corpus, progress) == 0
    assert sorted(parsed) == ["doc_a", "doc_b", "doc_c"]


def test_forced_retry_after_a_carry_re_embeds_the_carried_documents(tmp_path, monkeypatch):
    """A forced checkpoint resume never accepts a carried marker: an
    unforced attempt that carried and then failed, retried with --reingest,
    re-embeds the carried documents too."""
    import json

    from mainframe_rag.ingest import run_ingest
    from mainframe_rag.ingest.publish import publish_state_path

    fake, corpus, progress = _published_pair(tmp_path, monkeypatch)
    gen1 = fake.aliases[ALIAS]
    _build_doc_with_id(corpus, "doc_c", DOC_C)
    original_upsert = run_ingest._upsert_one

    def failing_upsert(doc, *args, **kwargs):
        if doc.doc_id == DOC_C:
            raise RuntimeError("synthetic connection interruption")
        return original_upsert(doc, *args, **kwargs)

    monkeypatch.setattr(run_ingest, "_upsert_one", failing_upsert)
    assert _run_main(monkeypatch, corpus, progress) == 1
    staging = json.loads(publish_state_path(progress, ALIAS).read_text())["staging"]
    _assert_carried(fake, staging, DOC_A, gen1)
    monkeypatch.setattr(run_ingest, "_upsert_one", original_upsert)
    parsed = _capture_parses(monkeypatch)
    assert _run_main(monkeypatch, corpus, progress, "--reingest") == 0
    assert sorted(parsed) == ["doc_a", "doc_b", "doc_c"]
    assert fake.aliases[ALIAS] == staging


def test_crash_between_carry_write_and_cleanup_converges(tmp_path, monkeypatch):
    """A crash after a carried marker is written but before the ancestor's is removed
    converges: the rerun publishes and the next addition removes it."""
    from mainframe_rag.ingest import run_ingest

    fake, corpus, progress = _published_pair(tmp_path, monkeypatch)
    gen1 = fake.aliases[ALIAS]
    original_cleanup = run_ingest.delete_superseded_completions

    def crash(*args, **kwargs):
        raise RuntimeError("synthetic crash before cleanup")

    monkeypatch.setattr(run_ingest, "delete_superseded_completions", crash)
    parsed = _capture_parses(monkeypatch)
    _build_doc_with_id(corpus, "doc_c", DOC_C)
    with pytest.raises(RuntimeError, match="synthetic crash before cleanup"):
        _run_main(monkeypatch, corpus, progress)
    monkeypatch.setattr(run_ingest, "delete_superseded_completions", original_cleanup)
    assert parsed == [] and fake.aliases[ALIAS] == gen1
    assert _run_main(monkeypatch, corpus, progress) == 0
    gen2 = fake.aliases[ALIAS]
    assert gen2 != gen1 and parsed == ["doc_c"]
    leftovers = [m for d in (DOC_A, DOC_B) for m in _doc_markers(fake, gen2, d)
                 if m["target_collection"] == gen1]
    assert len(leftovers) == 1
    assert len(_catalog_entries(fake, gen2)) == 3
    _build_doc_with_id(corpus, "doc_d", DOC_D)
    assert _run_main(monkeypatch, corpus, progress) == 0
    gen3 = fake.aliases[ALIAS]
    assert parsed == ["doc_c", "doc_d"]
    for doc in (DOC_A, DOC_B, DOC_C):
        _assert_carried(fake, gen3, doc, gen2)


def test_sidecar_without_forced_flag_never_carries(tmp_path, monkeypatch):
    """A recorded build from an older release has no `forced` field: it reads
    as forced, so its retry embeds every document."""
    import json

    from mainframe_rag.ingest import run_ingest
    from mainframe_rag.ingest.publish import publish_state_path

    _fake, corpus, progress = _published_pair(tmp_path, monkeypatch)
    original_ensure = run_ingest.ensure_staging

    def crash(*args, **kwargs):
        raise RuntimeError("synthetic crash after the sidecar")

    monkeypatch.setattr(run_ingest, "ensure_staging", crash)
    _build_doc_with_id(corpus, "doc_c", DOC_C)
    with pytest.raises(RuntimeError, match="synthetic crash"):
        _run_main(monkeypatch, corpus, progress)
    monkeypatch.setattr(run_ingest, "ensure_staging", original_ensure)
    path = publish_state_path(progress, ALIAS)
    state = json.loads(path.read_text())
    assert state.pop("forced") is False
    path.write_text(json.dumps(state, sort_keys=True))
    parsed = _capture_parses(monkeypatch)
    assert _run_main(monkeypatch, corpus, progress) == 0
    assert sorted(parsed) == ["doc_a", "doc_b", "doc_c"]


@pytest.mark.parametrize("value", ["yes", 1, None])
def test_publish_state_refuses_a_non_boolean_forced_flag(tmp_path, value):
    import json

    from mainframe_rag.ingest.publish import (
        publish_state_path,
        read_publish_state,
        write_publish_state,
    )

    progress = tmp_path / "inv.jsonl"
    write_publish_state(progress, ALIAS, ALIAS + "__genbuild", "g" * 16, "c" * 12)
    path = publish_state_path(progress, ALIAS)
    state = json.loads(path.read_text())
    assert state["forced"] is True  # the writer's default fails closed
    state["forced"] = value
    path.write_text(json.dumps(state))
    with pytest.raises(RuntimeError, match="forced flag"):
        read_publish_state(progress, ALIAS)



def test_a_forced_attempt_revokes_earlier_carries_for_every_later_attempt(tmp_path, monkeypatch):
    """A --reingest attempt removes earlier carried markers, so a later plain retry
    re-embeds every document."""
    from mainframe_rag.ingest import run_ingest

    fake, corpus, progress = _published_pair(tmp_path, monkeypatch)
    gen1 = fake.aliases[ALIAS]
    _build_doc_with_id(corpus, "doc_c", DOC_C)
    original_upsert = run_ingest._upsert_one

    def failing_upsert(doc, *args, **kwargs):
        if doc.doc_id == DOC_C:
            raise RuntimeError("synthetic connection interruption")
        return original_upsert(doc, *args, **kwargs)

    monkeypatch.setattr(run_ingest, "_upsert_one", failing_upsert)
    assert _run_main(monkeypatch, corpus, progress) == 1
    monkeypatch.setattr(run_ingest, "_upsert_one", original_upsert)
    original_execute = run_ingest._execute

    def crash(*args, **kwargs):
        raise RuntimeError("synthetic crash before any document")

    monkeypatch.setattr(run_ingest, "_execute", crash)
    with pytest.raises(RuntimeError, match="synthetic crash"):
        _run_main(monkeypatch, corpus, progress, "--reingest")
    monkeypatch.setattr(run_ingest, "_execute", original_execute)
    parsed = _capture_parses(monkeypatch)
    assert _run_main(monkeypatch, corpus, progress) == 0
    gen2 = fake.aliases[ALIAS]
    assert gen2 != gen1 and sorted(parsed) == ["doc_a", "doc_b", "doc_c"]
    assert all(m.get("carried_from") is None
               for d in (DOC_A, DOC_B, DOC_C) for m in _doc_markers(fake, gen2, d))


def test_carry_refuses_when_the_contract_moves_after_planning(tmp_path, monkeypatch):
    """The plan was made against a committed current contract; if the build
    opens to anything but `already_current`, the run stops before any carried
    marker is written."""
    from mainframe_rag.ingest import run_ingest

    fake, corpus, progress = _published_pair(tmp_path, monkeypatch)
    gen1 = fake.aliases[ALIAS]
    original_begin = run_ingest.begin_manifest
    monkeypatch.setattr(run_ingest, "begin_manifest",
                        lambda *a, **k: (original_begin(*a, **k)[0], "committed"))
    _build_doc_with_id(corpus, "doc_c", DOC_C)
    with pytest.raises(RuntimeError, match="contract changed between carry planning"):
        _run_main(monkeypatch, corpus, progress)
    assert fake.aliases[ALIAS] == gen1
    stagings = [n for n in _gen_collections(fake) if n != gen1]
    assert stagings and all(
        m.get("carried_from") is None for s in stagings for d in (DOC_A, DOC_B) for m in _doc_markers(fake, s, d)
    )


@pytest.mark.parametrize("case", ["unsealed_live", "unreadable_seal"])
def test_carry_needs_a_readable_live_content_seal(tmp_path, monkeypatch, case):
    """A live build without a content seal, or a seal scan that fails,
    disables carry for the build (every document re-embeds); it never fails
    the publication."""
    from mainframe_rag.ingest import publish, run_ingest

    fake, corpus, progress = _published_pair(tmp_path, monkeypatch)
    gen1 = fake.aliases[ALIAS]
    if case == "unsealed_live":
        # A schema-1 receipt: bound, never sealed (still served).
        receipt = next(p for p in fake.collections[gen1 + "__completions"]
                       if (p.payload or {}).get("record_type") == "publication-metadata")
        receipt.payload["build_schema"] = 1
        for key in ("content_seal", "source_catalog"):
            receipt.payload.pop(key, None)
        assert publish.clone_matches_live_seal(fake, gen1, gen1) is False
    else:
        def broken(*args, **kwargs):
            raise ValueError("incomplete content seal projection")

        monkeypatch.setattr(run_ingest, "clone_matches_live_seal", broken)
    parsed = _capture_parses(monkeypatch)
    _build_doc_with_id(corpus, "doc_c", DOC_C)
    assert _run_main(monkeypatch, corpus, progress) == 0
    assert sorted(parsed) == ["doc_a", "doc_b", "doc_c"]


def test_retirement_only_build_carries_the_retained_documents(tmp_path, monkeypatch):
    fake, corpus, progress = _fresh_publish(tmp_path, monkeypatch)
    a_path, _ = _two_doc_corpus(corpus)
    assert _run_main(monkeypatch, corpus, progress) == 0
    gen1 = fake.aliases[ALIAS]
    old_b = _doc_points(fake, gen1, DOC_B)
    a_path.unlink()
    parsed = _capture_parses(monkeypatch)
    assert _run_main(monkeypatch, corpus, progress, "--retire-doc", DOC_A) == 0
    gen2 = fake.aliases[ALIAS]
    assert gen2 != gen1 and parsed == []
    assert _live_doc_ids(fake) == {DOC_B}
    assert _doc_points(fake, gen2, DOC_B) == old_b
    _assert_carried(fake, gen2, DOC_B, gen1)
    assert _doc_markers(fake, gen2, DOC_A) == []


# ------------------------------------------------ text documents beside PDFs

TEXT_DOC = "SITE-NOHAL-GIBUY-1"
_TEXT_TITLE = "נוהל גיבוי שבועי"
_TEXT_LINES_1 = (
    "יש להריץ את העבודה WKBKUP01 מתוך PROD.JCLLIB.WEEKLY ולחכות לסיומה.",
    "1. עצור את האזור CICSPRD1 (ראה סעיף 3.1) [לפני הגיבוי].",
)
_TEXT_LINES_2 = ("יש להריץ את העבודה WKBKUP02 מתוך PROD.JCLLIB.MONTHLY ולחכות לסיומה.",)


def _text_doc(directory: Path, stem: str, lines: tuple[str, ...], suffix: str = ".md") -> Path:
    path = directory / f"{stem}{suffix}"
    path.write_bytes(("\n\n".join([f"# {_TEXT_TITLE}", "## שלבי הגיבוי", *lines]) + "\n").encode("utf-8"))
    return path


def _pdf_library_sees_only_pdfs(monkeypatch) -> None:
    """PyMuPDF opens a text file as a document of its own, so a text document sent down the
    PDF path would still publish: every file handed to the library must be a PDF."""
    import pymupdf

    real = pymupdf.open

    def guarded(*args, **kwargs):
        if args and isinstance(args[0], (str, Path)) and Path(args[0]).is_file():
            assert Path(args[0]).read_bytes()[:5] == b"%PDF-", "a text document reached the PDF library"
        return real(*args, **kwargs)

    monkeypatch.setattr(pymupdf, "open", guarded)


def _stored_lines(fake: PublishFake, doc_id: str) -> set[str]:
    return {
        line
        for p in fake.alias_target_points(ALIAS)
        if p.payload["doc_id"] == doc_id
        for line in p.payload["text"].split("\n")
    }


def test_a_changed_text_document_replaces_its_revision_in_an_ordinary_run(tmp_path, monkeypatch):
    from mainframe_rag.ingest.inventory import load_inventory

    fake, corpus, progress = _fresh_publish(tmp_path, monkeypatch)
    _pdf_library_sees_only_pdfs(monkeypatch)
    path = _text_doc(corpus, TEXT_DOC, _TEXT_LINES_1)
    assert _run_main(monkeypatch, corpus, progress) == 0
    live_1 = fake.aliases[ALIAS]
    assert _live_doc_ids(fake) == {TEXT_DOC}
    assert {(p.payload["title"], p.payload["page_label"]) for p in fake.alias_target_points(ALIAS)} == {(_TEXT_TITLE, "")}
    assert set(_TEXT_LINES_1) <= _stored_lines(fake, TEXT_DOC)
    rev_1 = load_inventory(progress)[str(path)].source_rev
    assert _run_main(monkeypatch, corpus, progress) == 0
    assert fake.aliases[ALIAS] == live_1, "an unchanged text document is steady state"

    _text_doc(corpus, TEXT_DOC, _TEXT_LINES_2)
    _next_ordinary_run_cuts_over(monkeypatch, fake, corpus, progress, path, rev_1, live_1)
    stored = _stored_lines(fake, TEXT_DOC)
    assert set(_TEXT_LINES_2) <= stored and not set(_TEXT_LINES_1) & stored


def test_a_removed_text_document_needs_the_retirement_path_and_leaves_the_pdf_alone(tmp_path, monkeypatch):
    from mainframe_rag.ingest.publish import publish_state_path

    fake, corpus, progress = _fresh_publish(tmp_path, monkeypatch)
    _pdf_library_sees_only_pdfs(monkeypatch)
    _build_doc_with_id(corpus, "doc_a", DOC_A)
    path = _text_doc(corpus, TEXT_DOC, _TEXT_LINES_1)
    assert _run_main(monkeypatch, corpus, progress) == 0
    gen1 = fake.aliases[ALIAS]
    assert _live_doc_ids(fake) == {DOC_A, TEXT_DOC}
    pdf_points = _doc_points(fake, gen1, DOC_A)

    path.unlink()
    with pytest.raises(RuntimeError, match="unmarked residue"):
        _run_main(monkeypatch, corpus, progress)
    assert fake.aliases[ALIAS] == gen1 and _live_doc_ids(fake) == {DOC_A, TEXT_DOC}

    # Documented path through: abandon the refused build, retire explicitly.
    publish_state_path(progress, ALIAS).unlink()
    assert _run_main(monkeypatch, corpus, progress, "--retire-doc", TEXT_DOC) == 0
    gen2 = fake.aliases[ALIAS]
    assert gen2 != gen1 and _live_doc_ids(fake) == {DOC_A}
    assert _doc_points(fake, gen2, DOC_A) == pdf_points
    assert _doc_markers(fake, gen2, TEXT_DOC) == []
    assert _run_main(monkeypatch, corpus, progress) == 0
    assert fake.aliases[ALIAS] == gen2, "the next ordinary run after the retirement is steady state"

    _text_doc(corpus, TEXT_DOC, _TEXT_LINES_2)
    assert _run_main(monkeypatch, corpus, progress) == 0
    assert _live_doc_ids(fake) == {DOC_A, TEXT_DOC}, "a retired text document may return"
    assert set(_TEXT_LINES_2) <= _stored_lines(fake, TEXT_DOC)
    assert _doc_points(fake, fake.aliases[ALIAS], DOC_A) == pdf_points


@pytest.mark.parametrize("where", ["beside", "elsewhere"])
def test_a_text_document_and_a_pdf_with_one_stem_are_refused_before_any_write(tmp_path, monkeypatch, where):
    """The PDF here carries its own form number, so only the stems are equal."""
    from mainframe_rag.ingest.run_ingest import TextPdfSameStemError

    fake, corpus, progress = _fresh_publish(tmp_path, monkeypatch)
    _pdf_library_sees_only_pdfs(monkeypatch)
    _text_doc(corpus, TEXT_DOC, _TEXT_LINES_1)
    pdf_dir = corpus if where == "beside" else corpus / "converted"
    pdf_dir.mkdir(exist_ok=True)
    pdf = _build_doc_with_id(pdf_dir, TEXT_DOC, DOC_A)
    pdf_rel = pdf.relative_to(corpus).as_posix()
    message = (
        "text_pdf_same_stem: a text document (.md or .txt) and a PDF (.pdf) share a file stem "
        "(refusing before any delete/upsert):\n"
        f"  {TEXT_DOC}.md and {pdf_rel}.\n"
        "The stem is the text document's id, and a PDF converted from that text is the same "
        "document. Keep one of the two in the corpus: move the .md or .txt file out of the "
        "corpus to keep the PDF. To keep the text document, remove the .pdf and retire the "
        "PDF's document id in that run; when that id is the stem, the text file stays out of "
        "the corpus for that run and is placed again in a later one."
    )
    for extra in ((), ("--dry-run",), ("--reingest",)):
        with pytest.raises(TextPdfSameStemError) as refused:
            _run_main(monkeypatch, corpus, progress, *extra)
        assert str(refused.value) == message
        assert _nothing_written(fake, progress)

    pdf.unlink()
    assert _run_main(monkeypatch, corpus, progress) == 0
    live = fake.aliases[ALIAS]
    assert _live_doc_ids(fake) == {TEXT_DOC}
    points = [(p.id, dict(p.payload or {})) for p in fake.collections[live]]
    _build_doc_with_id(pdf_dir, TEXT_DOC, DOC_A)
    with pytest.raises(TextPdfSameStemError):
        _run_main(monkeypatch, corpus, progress)
    assert fake.aliases[ALIAS] == live
    assert [(p.id, dict(p.payload or {})) for p in fake.collections[live]] == points


def test_a_markdown_source_beside_its_published_pdf_is_refused_and_either_remedy_runs(tmp_path, monkeypatch):
    """The upgrade case: a PDF converted from a Markdown file and published under the file
    stem, with the source placed beside it. Each remedy the refusal names is followed by an
    ordinary run that publishes, and by a steady run after it. Keeping the text document
    under the PDF's id takes two runs: the id is retired with both files out of the corpus,
    then the text file is placed again."""
    import hashlib

    from scripts.make_synthetic_pdf import build_plain

    from mainframe_rag.ingest.run_ingest import TextPdfSameStemError

    fake, corpus, progress = _fresh_publish(tmp_path, monkeypatch)
    _pdf_library_sees_only_pdfs(monkeypatch)
    _build_doc_with_id(corpus, "doc_a", DOC_A)
    pdf = build_plain(corpus / f"{TEXT_DOC}.pdf")
    assert _run_main(monkeypatch, corpus, progress) == 0
    assert _live_doc_ids(fake) == {DOC_A, TEXT_DOC}, "a PDF without a form number is published under its stem"
    other_points = _doc_points(fake, fake.aliases[ALIAS], DOC_A)
    pdf_points = _doc_points(fake, fake.aliases[ALIAS], TEXT_DOC)
    outside = tmp_path / "sources"
    outside.mkdir()

    source = _text_doc(corpus, TEXT_DOC, _TEXT_LINES_1)
    with pytest.raises(TextPdfSameStemError):
        _run_main(monkeypatch, corpus, progress)
    source.rename(outside / source.name)  # keep the PDF
    live = fake.aliases[ALIAS]
    assert _run_main(monkeypatch, corpus, progress) == 0
    assert fake.aliases[ALIAS] == live and _doc_points(fake, live, TEXT_DOC) == pdf_points

    pdf.unlink()  # keep the text document: retire the id with both files out, then place it
    assert _run_main(monkeypatch, corpus, progress, "--retire-doc", TEXT_DOC) == 0
    assert _live_doc_ids(fake) == {DOC_A}
    (outside / source.name).rename(source)
    assert _run_main(monkeypatch, corpus, progress) == 0
    live = fake.aliases[ALIAS]
    assert _live_doc_ids(fake) == {DOC_A, TEXT_DOC}
    assert set(_TEXT_LINES_1) <= _stored_lines(fake, TEXT_DOC)
    text_sha = hashlib.sha256(source.read_bytes()).hexdigest()
    assert {p["payload"]["sha256"] for p in _doc_points(fake, live, TEXT_DOC)} == {text_sha}
    assert _doc_points(fake, live, DOC_A) == other_points
    assert _run_main(monkeypatch, corpus, progress) == 0
    assert fake.aliases[ALIAS] == live


def test_two_text_documents_claiming_one_id_follow_the_revision_rules(tmp_path, monkeypatch):
    """Different bytes under one stem are the existing revision collision; equal bytes under
    two stems are two ids for one source revision. Both are refused before any write. Equal
    bytes under one stem collapse onto one document, like copies of a PDF."""
    from mainframe_rag.ingest.identity import RevisionCollisionError
    from mainframe_rag.ingest.run_ingest import TextSameBytesError

    fake, corpus, progress = _fresh_publish(tmp_path, monkeypatch)
    monkeypatch.setenv("INGEST_TEXT_TXT_ENABLED", "true")
    (corpus / "old").mkdir()
    _text_doc(corpus, TEXT_DOC, _TEXT_LINES_1)
    other = _text_doc(corpus / "old", TEXT_DOC, _TEXT_LINES_2)
    with pytest.raises(RevisionCollisionError):
        _run_main(monkeypatch, corpus, progress)
    assert _nothing_written(fake, progress)
    other.unlink()
    plain = _text_doc(corpus, TEXT_DOC, _TEXT_LINES_2, suffix=".txt")
    with pytest.raises(RevisionCollisionError):
        _run_main(monkeypatch, corpus, progress)
    assert _nothing_written(fake, progress)
    plain.unlink()
    renamed = _text_doc(corpus / "old", "SITE-NOHAL-GIBUY-1-COPY", _TEXT_LINES_1)
    with pytest.raises(TextSameBytesError) as refused:
        _run_main(monkeypatch, corpus, progress)
    assert str(refused.value) == (
        "text_same_bytes: text documents with different names hold the same bytes "
        "(refusing before any delete/upsert):\n"
        f"  {TEXT_DOC}.md and old/SITE-NOHAL-GIBUY-1-COPY.md.\n"
        "Each name is a document id and equal bytes can be stored once. Keep one of the "
        "files in the corpus."
    )
    assert _nothing_written(fake, progress)
    renamed.unlink()
    _text_doc(corpus / "old", TEXT_DOC, _TEXT_LINES_1)
    assert _run_main(monkeypatch, corpus, progress) == 0
    assert _live_doc_ids(fake) == {TEXT_DOC}
    assert len(fake.alias_target_points(ALIAS)) == len({p.id for p in fake.alias_target_points(ALIAS)})


def test_which_text_files_join_a_pdf_corpus_is_the_operators_setting(tmp_path, monkeypatch):
    """Off: a PDF corpus with text files beside it runs as a PDF corpus. The default takes
    Markdown only, and a Markdown file whose name cannot be a document id is that file's
    error: the run fails and the live generation stays; the operator moves or renames the
    file and abandons the refused build, as after any file's error. A note whose name can
    be a document id is not refused: it is published and citable like any document."""
    from mainframe_rag.ingest.inventory import load_inventory
    from mainframe_rag.ingest.publish import publish_state_path

    fake, corpus, progress = _fresh_publish(tmp_path, monkeypatch)
    _pdf_library_sees_only_pdfs(monkeypatch)
    _build_doc_with_id(corpus, "doc_a", DOC_A)
    stray = corpus / "README.md"
    stray.write_text("# About this folder\n\nSTRAY-BODY-TOKEN\n", encoding="utf-8")
    _text_doc(corpus, "SITE-LISTING-1", _TEXT_LINES_2, suffix=".txt")
    monkeypatch.setenv("INGEST_TEXT_MD_ENABLED", "false")
    assert _run_main(monkeypatch, corpus, progress) == 0
    gen1 = fake.aliases[ALIAS]
    assert _live_doc_ids(fake) == {DOC_A}
    assert [Path(p).name for p in load_inventory(progress)] == ["doc_a.pdf"]
    pdf_points = _doc_points(fake, gen1, DOC_A)

    monkeypatch.delenv("INGEST_TEXT_MD_ENABLED")
    assert _run_main(monkeypatch, corpus, progress) != 0
    assert fake.aliases[ALIAS] == gen1 and _live_doc_ids(fake) == {DOC_A}
    records = load_inventory(progress)
    assert sorted(Path(p).name for p in records) == ["README.md", "doc_a.pdf"], "plain text is not walked by default"
    refused = records[str(stray)]
    assert (refused.status, refused.error_type) == ("error", "TextDocIdRefused")
    assert "STRAY-BODY-TOKEN" not in progress.read_text(encoding="utf-8")

    stray.unlink()
    publish_state_path(progress, ALIAS).unlink()  # abandon the refused build
    assert _run_main(monkeypatch, corpus, progress) == 0
    assert fake.aliases[ALIAS] == gen1, "the corpus is the published one again"
    _text_doc(corpus, TEXT_DOC, _TEXT_LINES_1)
    assert _run_main(monkeypatch, corpus, progress) == 0
    assert _live_doc_ids(fake) == {DOC_A, TEXT_DOC}
    assert _doc_points(fake, fake.aliases[ALIAS], DOC_A) == pdf_points

    notes = corpus / "meeting-notes.md"
    notes.write_text("# Notes\n\nNOTE-BODY-TOKEN\n", encoding="utf-8")
    shouted = corpus / "NOTES-OLD.MD"  # the suffix in any letter case
    shouted.write_text("# Old\n\nOLD-BODY-TOKEN\n", encoding="utf-8")
    assert _run_main(monkeypatch, corpus, progress) == 0
    assert _live_doc_ids(fake) == {DOC_A, TEXT_DOC, "meeting-notes", "NOTES-OLD"}
    assert "NOTE-BODY-TOKEN" in _stored_lines(fake, "meeting-notes")
    assert "OLD-BODY-TOKEN" in _stored_lines(fake, "NOTES-OLD")
    notes.unlink()
    shouted.unlink()
    assert _run_main(monkeypatch, corpus, progress, "--retire-doc", "meeting-notes", "--retire-doc", "NOTES-OLD") == 0
    assert _live_doc_ids(fake) == {DOC_A, TEXT_DOC}

    monkeypatch.setenv("INGEST_TEXT_TXT_ENABLED", "true")
    assert _run_main(monkeypatch, corpus, progress) == 0
    assert _live_doc_ids(fake) == {DOC_A, TEXT_DOC, "SITE-LISTING-1"}
    assert {(p.payload["title"], p.payload["heading_path"], p.payload["page_start"])
            for p in fake.alias_target_points(ALIAS) if p.payload["doc_id"] == "SITE-LISTING-1"} == {
        ("SITE-LISTING-1", "SITE-LISTING-1", 0)
    }


def test_the_retirement_check_reads_a_walked_text_document_by_its_own_reader(tmp_path, monkeypatch):
    """Retiring a text document that is still walked is refused; retiring the PDF beside it
    succeeds, and the check never hands the text file to the PDF library."""
    fake, corpus, progress = _fresh_publish(tmp_path, monkeypatch)
    _pdf_library_sees_only_pdfs(monkeypatch)
    pdf = _build_doc_with_id(corpus, "doc_a", DOC_A)
    _text_doc(corpus, TEXT_DOC, _TEXT_LINES_1)
    assert _run_main(monkeypatch, corpus, progress) == 0
    gen1 = fake.aliases[ALIAS]
    text_points = _doc_points(fake, gen1, TEXT_DOC)
    with pytest.raises(RuntimeError, match="still present in the walked corpus"):
        _run_main(monkeypatch, corpus, progress, "--retire-doc", TEXT_DOC)
    assert fake.aliases[ALIAS] == gen1 and _live_doc_ids(fake) == {DOC_A, TEXT_DOC}

    pdf.unlink()
    assert _run_main(monkeypatch, corpus, progress, "--retire-doc", DOC_A) == 0
    gen2 = fake.aliases[ALIAS]
    assert gen2 != gen1 and _live_doc_ids(fake) == {TEXT_DOC}
    assert _doc_points(fake, gen2, TEXT_DOC) == text_points
    _assert_carried(fake, gen2, TEXT_DOC, gen1)
    assert _run_main(monkeypatch, corpus, progress) == 0
    assert fake.aliases[ALIAS] == gen2



# ------------------------------------- header block fields of a text document

_HDR_FIELDS = ("header_kind", "header_area", "header_audience", "header_owner", "header_status",
               "header_reviewed", "header_review_by", "header_source",
               "header_source_file", "header_source_sha256", "header_migrated", "text_kind")
_HDR_KEPT = "SITE-NOHAL-SHIKUM-2"


def _unified_doc(stem: str, *, owner: str, status: str, reviewed: str) -> bytes:
    """A document in the Word migration tool's unified form (its documented header block),
    several sections long."""
    lines = [
        f"# {_TEXT_TITLE}",
        f"Document: {stem}   Kind: procedure   Area: storage",
        f"Audience: operators   Owner: {owner}   Status: {status}",
        f"Reviewed: {reviewed}   Review by: 2027-05-30   Source: gibuy.docx, sha256 {'ab' * 32}, migrated 2026-12-08",
        "English title: Weekly backup",
        "English summary: Back up the orders database.",
        "",
    ]
    for n, line in enumerate((*_TEXT_LINES_1, *_TEXT_LINES_2), 1):
        lines += [f"## שלב {n}", "", line, ""]
    return ("\n".join(lines)).encode("utf-8")


def _hdr_expected(owner: str, status: str, reviewed: str) -> dict[str, str]:
    return dict(zip(_HDR_FIELDS, ("procedure", "storage", "operators", owner, status, reviewed, "2027-05-30",
                                  f"gibuy.docx, sha256 {'ab' * 32}, migrated 2026-12-08",
                                  "gibuy.docx", "ab" * 32, "2026-12-08", "markdown"), strict=True))


def _live_fields(fake: PublishFake, doc_id: str) -> list[dict]:
    return [{k: p.payload.get(k, "ABSENT") for k in _HDR_FIELDS}
            for p in fake.alias_target_points(ALIAS) if p.payload["doc_id"] == doc_id]


def test_a_changed_header_is_on_every_stored_chunk_after_the_next_run_and_retire_removes_it(
    tmp_path, monkeypatch, capfd
):
    marker = "MARKER-HDR-OWNER-4QZ"
    fake, corpus, progress = _fresh_publish(tmp_path, monkeypatch)
    _pdf_library_sees_only_pdfs(monkeypatch)
    _build_doc_with_id(corpus, "doc_a", DOC_A)
    changed = corpus / f"{TEXT_DOC}.md"
    changed.write_bytes(_unified_doc(TEXT_DOC, owner=marker, status="current", reviewed="2026-11-30"))
    (corpus / f"{_HDR_KEPT}.md").write_bytes(_unified_doc(_HDR_KEPT, owner="day shift", status="current",
                                                          reviewed="2026-10-01"))
    assert _run_main(monkeypatch, corpus, progress) == 0
    live_1 = fake.aliases[ALIAS]
    first = _live_fields(fake, TEXT_DOC)
    assert len(first) >= 3 and first == [_hdr_expected(marker, "current", "2026-11-30")] * len(first)
    kept = _live_fields(fake, _HDR_KEPT)
    assert len(kept) >= 3 and kept == [_hdr_expected("day shift", "current", "2026-10-01")] * len(kept)
    kept_points = _doc_points(fake, live_1, _HDR_KEPT)
    pdf_points = _doc_points(fake, live_1, DOC_A)
    assert pdf_points and not [k for p in pdf_points for k in p["payload"] if k.startswith(("header_", "text_kind"))]

    # The owner re-reviews the document: new status and review date, the same body.
    changed.write_bytes(_unified_doc(TEXT_DOC, owner=marker, status="superseded", reviewed="2026-12-08"))
    assert _run_main(monkeypatch, corpus, progress) == 0
    live_2 = fake.aliases[ALIAS]
    assert live_2 != live_1
    second = _live_fields(fake, TEXT_DOC)
    assert len(second) == len(first)
    assert second == [_hdr_expected(marker, "superseded", "2026-12-08")] * len(second), "no point keeps the old values"
    assert {(p.payload.get("header_english_title"), p.payload.get("header_english_summary"))
            for p in fake.alias_target_points(ALIAS) if p.payload["doc_id"] == TEXT_DOC} == {
        ("Weekly backup", "Back up the orders database.")}
    stored_lines = _stored_lines(fake, TEXT_DOC)
    assert f"Audience: operators   Owner: {marker}   Status: superseded" in stored_lines
    assert not [line for line in stored_lines if "Status: current" in line]
    assert _doc_points(fake, live_2, _HDR_KEPT) == kept_points
    assert _doc_points(fake, live_2, DOC_A) == pdf_points
    assert _run_main(monkeypatch, corpus, progress) == 0
    assert fake.aliases[ALIAS] == live_2, "a second run is a no-op"

    changed.unlink()
    assert _run_main(monkeypatch, corpus, progress, "--retire-doc", TEXT_DOC) == 0
    live_3 = fake.aliases[ALIAS]
    assert _live_fields(fake, TEXT_DOC) == []
    assert not [p for p in fake.alias_target_points(ALIAS) if p.payload.get("header_owner") == marker]
    assert _doc_points(fake, live_3, _HDR_KEPT) == kept_points
    assert _run_main(monkeypatch, corpus, progress) == 0
    assert fake.aliases[ALIAS] == live_3, "the next ordinary run after the retirement is a no-op"

    # No log line, printed line, inventory or state file carries a header value. The ingest
    # log handler writes JSON lines to standard error, which this captures.
    printed = capfd.readouterr()
    assert '"logger": "ingest"' in printed.err or '"logger":"ingest"' in printed.err, "the log lines were captured"
    assert marker not in printed.out + printed.err
    written = [f for f in tmp_path.rglob("*") if f.is_file() and corpus not in f.parents]
    assert [f.name for f in written if TEXT_DOC.encode() in f.read_bytes()], "the scan reads what the runs wrote"
    assert not [f.name for f in written if marker.encode() in f.read_bytes()]



# ------------------------------------------------- dense quantization of a new generation
_INT8 = models.ScalarQuantization(scalar=models.ScalarQuantizationConfig(
    type=models.ScalarType.INT8, quantile=0.99, always_ram=True))
_BITS4 = models.TurboQuantization(turbo=models.TurboQuantQuantizationConfig(
    bits=models.TurboQuantBitSize.BITS4, always_ram=True))


class _QuantizationFake(PublishFake):
    """Reports each collection's dense quantization as it was created, as the server does,
    and records every update_collection call (none may re-quantize a collection)."""

    def __init__(self):
        super().__init__()
        self.quantization: dict[str, object] = {}
        self.updates: list[dict] = []

    def create_collection(self, name, **kwargs):
        self.quantization[name] = kwargs["vectors_config"]["dense"].quantization_config
        return super().create_collection(name, **kwargs)

    def get_collection(self, name):
        info = super().get_collection(name)
        info.config.params.vectors["dense"].quantization_config = self.quantization.get(self._physical(name))
        return info

    def update_collection(self, *a, **k):
        self.updates.append(k)
        return super().update_collection(*a, **k)


def _quantization_lines(capsys) -> list[dict]:
    """The run's dense_quantization log lines since the last read, without the stamp fields."""
    rows = []
    for line in capsys.readouterr().err.splitlines():
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict) and row.get("action") == "dense_quantization":
            rows.append({k: v for k, v in row.items() if k not in ("ts", "level", "logger")})
    return rows


@pytest.mark.parametrize("form,expected", [("scalar_int8", _INT8), ("turboquant_bits4", _BITS4)])
def test_clone_creates_the_copy_in_the_given_dense_quantization(form, expected):
    """Whatever the source's form: the copy gets the one it is given, with the same points."""
    from mainframe_rag.ingest.qdrant_io import clone_collection

    fake = _RecordingTopologyFake(1, 1)
    live = _seed_live_pair(fake)
    before = _point_records(fake, live)
    clone_collection(fake, _settings(), live, "mainframe_manuals__genNEW", quantization=form)
    assert fake.created["mainframe_manuals__genNEW"]["vectors_config"]["dense"].quantization_config == expected
    assert _point_records(fake, "mainframe_manuals__genNEW") == before
    clone_collection(fake, _settings(), live, "mainframe_manuals__genCTL")
    assert fake.created["mainframe_manuals__genCTL"]["vectors_config"]["dense"].quantization_config == _INT8


def test_a_steady_run_builds_the_selected_dense_quantization_by_clone_and_carry(tmp_path, monkeypatch, capsys):
    """The key is read when a generation is created. An unchanged corpus whose live
    generation has the other form gets a new generation in the selected form, carried from
    live with nothing parsed or embedded, and live itself is never re-quantized; the next
    run is steady again, and setting the key back goes back the same way."""
    monkeypatch.delenv("DENSE_QUANTIZATION", raising=False)
    fake, corpus, progress = _fresh_publish(tmp_path, monkeypatch, store=_QuantizationFake())
    _two_doc_corpus(corpus)
    assert _run_main(monkeypatch, corpus, progress) == 0
    gen1 = fake.aliases[ALIAS]
    assert fake.quantization[gen1] == _INT8 and fake.quantization[gen1 + "__completions"] == _INT8
    parsed = _capture_parses(monkeypatch)
    points1 = {d: _doc_points(fake, gen1, d) for d in (DOC_A, DOC_B)}

    _quantization_lines(capsys)
    assert _run_main(monkeypatch, corpus, progress) == 0
    assert fake.aliases[ALIAS] == gen1, "the default key against an INT8 live is the steady path, as on main"
    assert _quantization_lines(capsys) == [{"action": "dense_quantization", "alias": ALIAS, "live": gen1,
                                            "live_form": "scalar_int8", "selected": "scalar_int8"}]

    monkeypatch.setenv("DENSE_QUANTIZATION", "turboquant_bits4")
    assert _run_main(monkeypatch, corpus, progress) == 0
    gen2 = fake.aliases[ALIAS]
    assert gen2 != gen1 and parsed == []
    assert fake.quantization[gen2] == _BITS4 and fake.quantization[gen2 + "__completions"] == _INT8
    assert fake.quantization[gen1] == _INT8 and gen1 in fake.collections
    assert not any("vectors_config" in update or "quantization_config" in update for update in fake.updates)
    for doc in (DOC_A, DOC_B):
        assert _doc_points(fake, gen2, doc) == points1[doc]
        _assert_carried(fake, gen2, doc, gen1)
    assert _quantization_lines(capsys) == [
        {"action": "dense_quantization", "alias": ALIAS, "live": gen1, "live_form": "scalar_int8",
         "selected": "turboquant_bits4"},
        {"action": "dense_quantization", "alias": ALIAS, "published": gen2, "form": "turboquant_bits4",
         "selected": "turboquant_bits4"},
    ]

    assert _run_main(monkeypatch, corpus, progress) == 0
    assert fake.aliases[ALIAS] == gen2 and parsed == []

    monkeypatch.setenv("DENSE_QUANTIZATION", "scalar_int8")
    assert _run_main(monkeypatch, corpus, progress) == 0
    gen3 = fake.aliases[ALIAS]
    assert gen3 not in (gen1, gen2) and parsed == [] and fake.quantization[gen3] == _INT8
    for doc in (DOC_A, DOC_B):
        assert _doc_points(fake, gen3, doc) == points1[doc]
        _assert_carried(fake, gen3, doc, gen2)


def test_an_unknown_live_form_never_starts_a_build(tmp_path, monkeypatch, capsys):
    """A live config that reports no recognised form (here: none at all) keeps the steady
    path under any key; only a known, different form builds."""
    fake, corpus, progress = _published_pair(tmp_path, monkeypatch)
    gen1 = fake.aliases[ALIAS]
    parsed = _capture_parses(monkeypatch)
    monkeypatch.setenv("DENSE_QUANTIZATION", "turboquant_bits4")
    _quantization_lines(capsys)
    assert _run_main(monkeypatch, corpus, progress) == 0
    assert fake.aliases[ALIAS] == gen1 and parsed == [] and _gen_collections(fake) == [gen1]
    assert _quantization_lines(capsys) == [{"action": "dense_quantization", "alias": ALIAS, "live": gen1,
                                            "live_form": "unknown", "selected": "turboquant_bits4"}]



def test_with_carry_off_a_key_only_build_re_embeds_every_document(tmp_path, monkeypatch):
    """Carry has its own conditions (a sealed live whose clone matches its seal, among
    others). When one fails, the build the key starts parses and embeds every document."""
    from mainframe_rag.ingest import run_ingest

    monkeypatch.delenv("DENSE_QUANTIZATION", raising=False)
    fake, corpus, progress = _fresh_publish(tmp_path, monkeypatch, store=_QuantizationFake())
    _two_doc_corpus(corpus)
    assert _run_main(monkeypatch, corpus, progress) == 0
    gen1 = fake.aliases[ALIAS]
    parsed = _capture_parses(monkeypatch)
    monkeypatch.setattr(run_ingest, "clone_matches_live_seal", lambda *a, **k: False)
    monkeypatch.setenv("DENSE_QUANTIZATION", "turboquant_bits4")
    assert _run_main(monkeypatch, corpus, progress) == 0
    gen2 = fake.aliases[ALIAS]
    assert gen2 != gen1 and fake.quantization[gen2] == _BITS4
    assert sorted(parsed) == ["doc_a", "doc_b"]
    assert all(m.get("carried_from") is None for d in (DOC_A, DOC_B) for m in _doc_markers(fake, gen2, d))


def test_a_recorded_build_finishes_in_its_own_form_and_the_next_run_builds_the_key(tmp_path, monkeypatch, capsys):
    """The key changes while a build is recorded but not yet swapped: the resumed build keeps
    the form it was created with and says so; the next run builds the selected form."""
    monkeypatch.delenv("DENSE_QUANTIZATION", raising=False)
    fake, corpus, progress = _fresh_publish(tmp_path, monkeypatch, store=_QuantizationFake())
    _two_doc_corpus(corpus)
    assert _run_main(monkeypatch, corpus, progress) == 0
    gen1 = fake.aliases[ALIAS]
    _build_doc_with_id(corpus, "doc_c", DOC_C)
    fake.fail_swap = "raise"
    with pytest.raises(RuntimeError, match="injected swap failure"):
        _run_main(monkeypatch, corpus, progress)
    assert fake.aliases[ALIAS] == gen1
    fake.fail_swap = None
    monkeypatch.setenv("DENSE_QUANTIZATION", "turboquant_bits4")
    _quantization_lines(capsys)
    assert _run_main(monkeypatch, corpus, progress) == 0
    gen2 = fake.aliases[ALIAS]
    assert gen2 != gen1 and fake.quantization[gen2] == _INT8
    assert _quantization_lines(capsys)[-1] == {"action": "dense_quantization", "alias": ALIAS, "published": gen2,
                                              "form": "scalar_int8", "selected": "turboquant_bits4"}
    parsed = _capture_parses(monkeypatch)
    assert _run_main(monkeypatch, corpus, progress) == 0
    gen3 = fake.aliases[ALIAS]
    assert gen3 not in (gen1, gen2) and fake.quantization[gen3] == _BITS4 and parsed == []



# ----------------------- what a publish run builds: the extraction rules, the forced record, the key
# docs/ingest.md, "What a publish run builds": a recorded build first, then a spent --reingest,
# then a live of other inputs (extraction rules among them), and only over a live of these inputs
# the dense quantization key.

_OLD_RULES = "0123456789abcdef"
# The vectors of every collection a run creates with the key unset, as the pinned client sends
# them: the INT8 request from before the key existed. A literal, so the default cannot drift.
_INT8_VECTORS_256 = (
    '{"vectors":{"dense":{"size":256,"distance":"Cosine","hnsw_config":{"m":16,"ef_construct":128},'
    '"quantization_config":{"scalar":{"type":"int8","quantile":0.99,"always_ram":true}},"on_disk":true}},'
    '"sparse_vectors":{"bm25":{"index":{"on_disk":true},"modifier":"idf"}}}'
)


class _CreateRecordingFake(_QuantizationFake):
    def __init__(self):
        super().__init__()
        self.creates: list[tuple[str, dict]] = []

    def create_collection(self, name, **kwargs):
        self.creates.append((name, kwargs))
        return super().create_collection(name, **kwargs)


def _vectors_body(kwargs: dict) -> str:
    from qdrant_client.http.api.collections_api import jsonable_encoder

    return jsonable_encoder(models.CreateCollection(
        vectors=kwargs["vectors_config"], sparse_vectors=kwargs["sparse_vectors_config"]))


def _rules(monkeypatch, version: str | None) -> None:
    """None: this tree's extraction rules; a value: an earlier release's, as its builds record."""
    from mainframe_rag.ingest import qdrant_io, rules_version, run_ingest

    current = rules_version.extraction_rules_version
    monkeypatch.setattr(run_ingest, "extraction_rules_version", current if version is None else (lambda: version))
    monkeypatch.setattr(qdrant_io, "extraction_rules_version", current if version is None else (lambda: version))


def _published_under_old_rules(tmp_path, monkeypatch):
    """An INT8 generation an earlier release built under other extraction rules, serving."""
    tmp_path.mkdir(parents=True, exist_ok=True)
    fake, corpus, progress = _fresh_publish(tmp_path, monkeypatch, store=_QuantizationFake())
    _two_doc_corpus(corpus)
    _rules(monkeypatch, _OLD_RULES)
    assert _run_main(monkeypatch, corpus, progress) == 0
    _rules(monkeypatch, None)
    gen_a = fake.aliases[ALIAS]
    assert fake.quantization[gen_a] == _INT8
    return fake, corpus, progress, gen_a


_WRITES = ("create_collection", "delete_collection", "upsert", "delete", "set_payload", "overwrite_payload",
           "delete_payload", "create_payload_index", "delete_payload_index", "update_collection",
           "update_collection_aliases", "create_snapshot", "delete_snapshot", "recover_snapshot",
           "batch_update_points", "update_vectors")


def _counting_writes(monkeypatch, fake) -> list[str]:
    """Every write call the store receives from now on, by method name."""
    calls: list[str] = []
    for name in _WRITES:
        method = getattr(fake, name, None)
        if method is None:
            continue

        def counted(*args, _name=name, _method=method, **kwargs):
            calls.append(_name)
            return _method(*args, **kwargs)

        monkeypatch.setattr(fake, name, counted)
    return calls


def _store_state(fake) -> dict:
    """Everything the store holds: each collection's points, the aliases, the forms."""
    return {"collections": {n: repr(v) for n, v in sorted(fake.collections.items())},
            "aliases": dict(sorted(fake.aliases.items())),
            "forms": repr(sorted((getattr(fake, "quantization", None) or {}).items()))}


def _work_volume(progress: Path) -> dict[str, bytes]:
    """Every file beside the inventory (the ingest-work volume): inventory, publish state,
    forced record, locks."""
    return {p.name: p.read_bytes() for p in sorted(progress.parent.iterdir()) if p.is_file()}


def _all_markers(fake: PublishFake, physical: str) -> list[dict]:
    return [m for d in (DOC_A, DOC_B, DOC_C) for m in _doc_markers(fake, physical, d)]


def test_with_the_key_unset_every_collection_a_run_creates_is_the_int8_one(tmp_path, monkeypatch):
    """A first build, the clone a changed corpus starts, a --reingest repair clone and a held
    build with its short step: each create request carries the INT8 vectors it carried before
    the key existed, control collections included."""
    fake, corpus, progress = _fresh_publish(tmp_path, monkeypatch, store=_CreateRecordingFake())
    _two_doc_corpus(corpus)
    assert _run_main(monkeypatch, corpus, progress) == 0
    _build_doc_with_id(corpus, "doc_c", DOC_C)
    assert _run_main(monkeypatch, corpus, progress) == 0
    assert _run_main(monkeypatch, corpus, progress, "--reingest") == 0
    assert _run_main(monkeypatch, corpus, progress) == 0
    monkeypatch.setenv("INGEST_HOLD_BEFORE_SWITCH", "true")
    assert _run_main(monkeypatch, corpus, progress, "--reingest") == 0
    monkeypatch.delenv("INGEST_HOLD_BEFORE_SWITCH")
    assert _run_main(monkeypatch, corpus, progress, "--reingest") == 0
    data = [name for name, _ in fake.creates if "__gen" in name and not name.endswith("__completions")]
    assert len(data) == 4, "a first build and three clones"
    assert len(fake.creates) == 8
    assert [_vectors_body(kwargs) for _, kwargs in fake.creates] == [_INT8_VECTORS_256] * 8


@pytest.mark.parametrize("key", ["scalar_int8", "turboquant_bits4"])
def test_over_a_live_of_other_extraction_rules_the_key_starts_no_build_and_carries_nothing(
        tmp_path, monkeypatch, capsys, key):
    """The extraction-rules decision comes before the key, and before any write: a live generation an earlier
    release built is never live of this release's inputs, so a key that differs from its form
    starts nothing there. The ordinary run is refused exactly as with the key unset, with
    nothing parsed and the alias where it was; --reingest then builds ONE generation, in the
    key's form, re-embedding every document and carrying nothing from the other rules'
    generation; the runs after it build nothing."""
    from mainframe_rag.ingest.rules_version import extraction_rules_version

    refusals = []
    for name, selected in (("unset", None), ("key", key)):
        fake, corpus, progress, gen_a = _published_under_old_rules(tmp_path / name, monkeypatch)
        if selected is None:
            monkeypatch.delenv("DENSE_QUANTIZATION", raising=False)
        else:
            monkeypatch.setenv("DENSE_QUANTIZATION", selected)
        parsed = _capture_parses(monkeypatch)
        _quantization_lines(capsys)
        before, writes = _store_state(fake), _counting_writes(monkeypatch, fake)
        with pytest.raises(RuntimeError, match="extraction-rules mismatch") as refused:
            _run_main(monkeypatch, corpus, progress)
        refusals.append(str(refused.value))
        del refused
        gc.collect()
        # The rules decision is made before any write, key or no key: no clone at all, no
        # publish state, and the key's form is never even read.
        assert parsed == [] and writes == [] and _store_state(fake) == before
        assert _gen_collections(fake) == [gen_a] and _quantization_lines(capsys) == []
    assert refusals[0] == refusals[1] == (
        f"extraction-rules mismatch: collection {ALIAS!r} holds payloads extracted under rules "
        f"{_OLD_RULES!r}, this tree computes {extraction_rules_version()!r}. Re-ingest required: "
        "re-run with --reingest to re-extract every doc (never serve mixed-rule payloads).")

    builds = _counting_builds(monkeypatch)
    assert _run_main(monkeypatch, corpus, progress, "--reingest") == 0
    gen_b = fake.aliases[ALIAS]
    assert gen_b != gen_a and builds == [gen_b]
    assert fake.quantization[gen_b] == (_BITS4 if key == "turboquant_bits4" else _INT8)
    assert sorted(parsed) == ["doc_a", "doc_b"]
    assert [m.get("carried_from") for m in _all_markers(fake, gen_b)] == [None, None]
    assert fake.quantization[gen_a] == _INT8 and not fake.updates
    names = sorted(fake.collections)
    for extra in (("--reingest",), ()):
        assert _run_main(monkeypatch, corpus, progress, *extra) == 0
        assert fake.aliases[ALIAS] == gen_b and builds == [gen_b] and sorted(fake.collections) == names
    assert _gen_collections(fake) == sorted([gen_a, gen_b])


def test_a_refused_run_over_other_rules_leaves_store_and_work_volume_as_found(tmp_path, monkeypatch):
    """An ordinary run of this release over the earlier release's generation is refused
    before any write: the store and the ingest-work volume are byte for byte as they were,
    so the earlier release's own ordinary ingest runs afterwards and publishes as usual."""
    fake, corpus, progress, gen_a = _published_under_old_rules(tmp_path, monkeypatch)
    store, volume = _store_state(fake), _work_volume(progress)
    writes = _counting_writes(monkeypatch, fake)
    with pytest.raises(RuntimeError, match="extraction-rules mismatch") as refused:
        _run_main(monkeypatch, corpus, progress)
    del refused
    gc.collect()
    assert writes == [] and _store_state(fake) == store and _work_volume(progress) == volume

    _rules(monkeypatch, _OLD_RULES)
    parsed = _capture_parses(monkeypatch)
    _build_doc_with_id(corpus, "doc_c", DOC_C)
    assert _run_main(monkeypatch, corpus, progress) == 0
    gen_a2 = fake.aliases[ALIAS]
    assert gen_a2 != gen_a and parsed == ["doc_c"]
    assert _live_doc_ids(fake) == {DOC_A, DOC_B, DOC_C}


def test_a_copy_left_by_an_earlier_refused_run_becomes_the_upgrades_generation(tmp_path, monkeypatch):
    """A site's ingest-work may hold what an ordinary run refused AFTER its writes left (a
    publish state naming a copy of live, built before the refusal moved ahead of them): the
    upgrade's own --reingest resumes that recorded copy, re-embeds into it and publishes it,
    with no other collection created and the state cleared."""
    from mainframe_rag.ingest import run_ingest
    from mainframe_rag.ingest.publish import publish_state_path

    fake, corpus, progress, gen_a = _published_under_old_rules(tmp_path, monkeypatch)
    real = run_ingest.stored_rules_version
    # The earlier order: the live generation's rules were not read before the copy.
    monkeypatch.setattr(run_ingest, "stored_rules_version",
                        lambda client, s: None if s.qdrant_collection == gen_a else real(client, s))
    with pytest.raises(RuntimeError, match="extraction-rules mismatch") as refused:
        _run_main(monkeypatch, corpus, progress)
    del refused
    gc.collect()
    monkeypatch.setattr(run_ingest, "stored_rules_version", real)
    state = json.loads(publish_state_path(progress, ALIAS).read_text())
    left = state["staging"]
    assert _gen_collections(fake) == sorted([gen_a, left])

    parsed = _capture_parses(monkeypatch)
    assert _run_main(monkeypatch, corpus, progress, "--reingest") == 0
    assert fake.aliases[ALIAS] == left and sorted(parsed) == ["doc_a", "doc_b"]
    assert _gen_collections(fake) == sorted([gen_a, left])
    assert not publish_state_path(progress, ALIAS).exists()


def test_going_back_a_refused_run_then_forward_leaves_no_dead_end(tmp_path, monkeypatch):
    """A publishes; this release re-embeds (--reingest) into B; the alias goes back to A; an
    ordinary run of this release is refused and writes nothing; the alias goes forward to B;
    B's next ordinary ingest with one added document embeds that one document and publishes."""
    fake, corpus, progress, gen_a = _published_under_old_rules(tmp_path, monkeypatch)
    assert _run_main(monkeypatch, corpus, progress, "--reingest") == 0
    gen_b = fake.aliases[ALIAS]
    assert gen_b != gen_a

    fake.aliases[ALIAS] = gen_a
    store, volume = _store_state(fake), _work_volume(progress)
    with pytest.raises(RuntimeError, match="extraction-rules mismatch") as refused:
        _run_main(monkeypatch, corpus, progress)
    del refused
    gc.collect()
    assert _store_state(fake) == store and _work_volume(progress) == volume

    fake.aliases[ALIAS] = gen_b
    parsed = _capture_parses(monkeypatch)
    _build_doc_with_id(corpus, "doc_c", DOC_C)
    assert _run_main(monkeypatch, corpus, progress) == 0
    gen_b2 = fake.aliases[ALIAS]
    assert gen_b2 not in (gen_a, gen_b) and parsed == ["doc_c"]
    assert _live_doc_ids(fake) == {DOC_A, DOC_B, DOC_C}
    for doc in (DOC_A, DOC_B):
        _assert_carried(fake, gen_b2, doc, gen_b)


@pytest.mark.parametrize("hold", [False, True], ids=["one_command", "held_then_short_step"])
def test_an_upgrade_with_the_key_set_builds_one_generation_in_the_keys_form(tmp_path, monkeypatch, capsys, hold):
    """A site that set turboquant_bits4 before the upgrade: the re-embed creates the new
    generation 4-bit, and nothing builds a second generation for the form. Held, the candidate
    is 4-bit (and the hold says so); the short step switches to it and builds nothing more."""
    from mainframe_rag.ingest.publish import publish_state_path

    fake, corpus, progress, gen_a = _published_under_old_rules(tmp_path, monkeypatch)
    monkeypatch.setenv("DENSE_QUANTIZATION", "turboquant_bits4")
    builds = _counting_builds(monkeypatch)
    parsed = _capture_parses(monkeypatch)
    if hold:
        monkeypatch.setenv("INGEST_HOLD_BEFORE_SWITCH", "true")
        _quantization_lines(capsys)
        assert _run_main(monkeypatch, corpus, progress, "--reingest") == 0
        candidate = json.loads(publish_state_path(progress, ALIAS).read_text())["staging"]
        assert fake.aliases[ALIAS] == gen_a and fake.quantization[candidate] == _BITS4
        assert _quantization_lines(capsys)[-1] == {
            "action": "dense_quantization", "alias": ALIAS, "candidate": candidate,
            "form": "turboquant_bits4", "selected": "turboquant_bits4"}
        monkeypatch.delenv("INGEST_HOLD_BEFORE_SWITCH")
    assert _run_main(monkeypatch, corpus, progress, "--reingest") == 0
    gen_b = fake.aliases[ALIAS]
    assert gen_b != gen_a and builds == [gen_b]
    if hold:
        assert gen_b == candidate
    assert fake.quantization[gen_b] == _BITS4
    assert sorted(parsed) == ["doc_a", "doc_b"], "one re-embed"
    names = sorted(fake.collections)
    for extra in (("--reingest",), (), ()):
        assert _run_main(monkeypatch, corpus, progress, *extra) == 0
        assert fake.aliases[ALIAS] == gen_b and builds == [gen_b] and sorted(fake.collections) == names
    assert sorted(parsed) == ["doc_a", "doc_b"]
    assert _gen_collections(fake) == sorted([gen_a, gen_b])


@pytest.mark.parametrize("killed", [None, "at_the_swap", "before_the_record", "before_the_sidecar_cleanup"])
def test_a_key_change_with_the_forced_flag_still_set_builds_by_clone_and_carry(tmp_path, monkeypatch, capsys, killed):
    """INGEST_REINGEST still set after its re-embed published, and the key changed: the record
    does not hide the key change, and the key change is not read as a request to re-embed. The
    run builds the key's form by clone and carry, embedding nothing, and the record moves with
    it, so the flag's next rerun builds nothing; the first ordinary run ends the record, and a
    --reingest after it is a deliberate re-embed. A kill at the swap, or after it before the
    record moved or before the sidecar went, changes none of that."""
    from mainframe_rag.ingest import run_ingest
    from mainframe_rag.ingest.publish import read_forced_record

    fake, corpus, progress = _fresh_publish(tmp_path, monkeypatch, store=_QuantizationFake())
    _two_doc_corpus(corpus)
    assert _run_main(monkeypatch, corpus, progress) == 0
    assert _run_main(monkeypatch, corpus, progress, "--reingest") == 0
    forced = fake.aliases[ALIAS]
    assert read_forced_record(progress, ALIAS)["physical"] == forced
    monkeypatch.setenv("DENSE_QUANTIZATION", "turboquant_bits4")
    parsed = _capture_parses(monkeypatch)
    if killed == "at_the_swap":
        fake.fail_swap = "raise"
        with pytest.raises(RuntimeError, match="injected swap failure"):
            _run_main(monkeypatch, corpus, progress, "--reingest")
        fake.fail_swap = None
    elif killed is not None:
        target = "write_forced_record" if killed == "before_the_record" else "clear_publish_state"
        real = getattr(run_ingest, target)

        def killed_once(*args, **kwargs):
            monkeypatch.setattr(run_ingest, target, real)
            raise RuntimeError("injected kill after the switch")

        monkeypatch.setattr(run_ingest, target, killed_once)
        with pytest.raises(RuntimeError, match="injected kill"):
            _run_main(monkeypatch, corpus, progress, "--reingest")
    capsys.readouterr()
    assert _run_main(monkeypatch, corpus, progress, "--reingest") == 0
    keyed = fake.aliases[ALIAS]
    assert keyed != forced and fake.quantization[keyed] == _BITS4
    actions = [json.loads(line).get("action") for line in capsys.readouterr().err.splitlines() if line.startswith("{")]
    if killed in (None, "at_the_swap"):
        assert "reingest_spent" in actions and "reingest_already_published" not in actions
    assert parsed == [], "a key change is not a request to re-embed"
    for doc in (DOC_A, DOC_B):
        _assert_carried(fake, keyed, doc, forced)
    assert read_forced_record(progress, ALIAS)["physical"] == keyed
    names = sorted(fake.collections)
    assert _run_main(monkeypatch, corpus, progress, "--reingest") == 0
    assert fake.aliases[ALIAS] == keyed and sorted(fake.collections) == names and parsed == []
    assert _run_main(monkeypatch, corpus, progress) == 0
    assert fake.aliases[ALIAS] == keyed and read_forced_record(progress, ALIAS) is None
    assert _run_main(monkeypatch, corpus, progress, "--reingest") == 0
    assert fake.aliases[ALIAS] not in (forced, keyed) and sorted(parsed) == ["doc_a", "doc_b"]


def test_a_held_candidate_the_key_no_longer_asks_for_switches_and_says_so(tmp_path, monkeypatch, capsys):
    """The key changes while a candidate is held: the short step switches to the held
    candidate in the form it was built in, and says so before the switch; the next run builds
    the key's form by clone and carry, embedding nothing (a third generation)."""
    from mainframe_rag.ingest.publish import publish_state_path

    fake, corpus, progress = _fresh_publish(tmp_path, monkeypatch, store=_QuantizationFake())
    _two_doc_corpus(corpus)
    assert _run_main(monkeypatch, corpus, progress) == 0
    gen1 = fake.aliases[ALIAS]
    monkeypatch.setenv("DENSE_QUANTIZATION", "turboquant_bits4")
    monkeypatch.setenv("INGEST_HOLD_BEFORE_SWITCH", "true")
    assert _run_main(monkeypatch, corpus, progress, "--reingest") == 0
    candidate = json.loads(publish_state_path(progress, ALIAS).read_text())["staging"]
    assert fake.aliases[ALIAS] == gen1 and fake.quantization[candidate] == _BITS4

    monkeypatch.setenv("DENSE_QUANTIZATION", "scalar_int8")
    monkeypatch.delenv("INGEST_HOLD_BEFORE_SWITCH")
    parsed = _capture_parses(monkeypatch)
    _quantization_lines(capsys)
    assert _run_main(monkeypatch, corpus, progress, "--reingest") == 0
    assert fake.aliases[ALIAS] == candidate and fake.quantization[candidate] == _BITS4 and parsed == []
    assert _quantization_lines(capsys)[-2:] == [
        {"action": "dense_quantization", "alias": ALIAS, "candidate": candidate,
         "form": "turboquant_bits4", "selected": "scalar_int8"},
        {"action": "dense_quantization", "alias": ALIAS, "published": candidate,
         "form": "turboquant_bits4", "selected": "scalar_int8"},
    ]
    assert _run_main(monkeypatch, corpus, progress, "--reingest") == 0
    gen3 = fake.aliases[ALIAS]
    assert gen3 not in (gen1, candidate) and fake.quantization[gen3] == _INT8 and parsed == []
    for doc in (DOC_A, DOC_B):
        _assert_carried(fake, gen3, doc, candidate)
    names = sorted(fake.collections)
    assert _run_main(monkeypatch, corpus, progress) == 0
    assert fake.aliases[ALIAS] == gen3 and sorted(fake.collections) == names


def test_after_a_hand_re_point_to_the_other_form_the_key_decides_the_next_run(tmp_path, monkeypatch):
    """docs/deploy.md#dense-quantization: the alias re-pointed by hand to the retained
    generation of the other form, and the key left as it was, the next ordinary run builds and
    publishes the key's form again (clone and carry); with the key set back to that
    generation's form first, the run is steady and writes nothing."""
    fake, corpus, progress = _fresh_publish(tmp_path, monkeypatch, store=_QuantizationFake())
    _two_doc_corpus(corpus)
    assert _run_main(monkeypatch, corpus, progress) == 0
    gen1 = fake.aliases[ALIAS]
    monkeypatch.setenv("DENSE_QUANTIZATION", "turboquant_bits4")
    assert _run_main(monkeypatch, corpus, progress) == 0
    gen2 = fake.aliases[ALIAS]
    assert fake.quantization[gen2] == _BITS4
    parsed = _capture_parses(monkeypatch)

    fake.aliases[ALIAS] = gen1
    assert _run_main(monkeypatch, corpus, progress) == 0
    gen3 = fake.aliases[ALIAS]
    assert gen3 not in (gen1, gen2) and fake.quantization[gen3] == _BITS4 and parsed == []
    for doc in (DOC_A, DOC_B):
        _assert_carried(fake, gen3, doc, gen1)

    fake.aliases[ALIAS] = gen1
    monkeypatch.setenv("DENSE_QUANTIZATION", "scalar_int8")
    names = sorted(fake.collections)
    points = {name: [(p.id, dict(p.payload or {})) for p in fake.collections[name]] for name in names}
    assert _run_main(monkeypatch, corpus, progress) == 0
    assert fake.aliases[ALIAS] == gen1 and sorted(fake.collections) == names and parsed == []
    assert {name: [(p.id, dict(p.payload or {})) for p in fake.collections[name]] for name in names} == points


# ------------------------------------------------ full-text phrase index of a generation
class _TextIndexFake(PublishFake):
    """Holds each collection's payload index schema as the server reports it."""

    def __init__(self):
        super().__init__()
        self.schema: dict[str, dict[str, object]] = {}

    def create_payload_index(self, collection, *, field_name, field_schema):
        self.schema.setdefault(self._physical(collection), {})[field_name] = field_schema
        return SimpleNamespace()

    def get_collection(self, name):
        info = super().get_collection(name)
        info.payload_schema = {
            field: models.PayloadIndexInfo(
                data_type=schema.type if isinstance(schema, models.TextIndexParams) else schema,
                params=schema if isinstance(schema, models.TextIndexParams) else None, points=0)
            for field, schema in self.schema.get(self._physical(name), {}).items()
        }
        return info


def test_the_phrase_index_key_builds_a_carried_generation_once_and_unset_never_drops_it(tmp_path, monkeypatch):
    """INGEST_TEXT_PHRASE_INDEX_ENABLED: a live generation without the full-text phrase index
    gets a carried one with it (nothing parsed, live never indexed in place); the next run
    is steady; unsetting the key builds nothing, and a later build keeps the index's
    tokenizer and phrase setting from the generation it clones."""
    from mainframe_rag.ingest.qdrant_io import TEXT_PHRASE_INDEX

    monkeypatch.delenv("INGEST_TEXT_PHRASE_INDEX_ENABLED", raising=False)
    fake, corpus, progress = _fresh_publish(tmp_path, monkeypatch, store=_TextIndexFake())
    _two_doc_corpus(corpus)
    assert _run_main(monkeypatch, corpus, progress) == 0
    gen1 = fake.aliases[ALIAS]
    assert "text" not in fake.schema[gen1]
    parsed = _capture_parses(monkeypatch)

    monkeypatch.setenv("INGEST_TEXT_PHRASE_INDEX_ENABLED", "true")
    assert _run_main(monkeypatch, corpus, progress) == 0
    gen2 = fake.aliases[ALIAS]
    assert gen2 != gen1 and parsed == []
    assert fake.schema[gen2]["text"] == TEXT_PHRASE_INDEX and "text" not in fake.schema[gen1]
    for doc in (DOC_A, DOC_B):
        _assert_carried(fake, gen2, doc, gen1)
    assert _run_main(monkeypatch, corpus, progress) == 0
    assert fake.aliases[ALIAS] == gen2

    monkeypatch.delenv("INGEST_TEXT_PHRASE_INDEX_ENABLED")
    assert _run_main(monkeypatch, corpus, progress) == 0
    assert fake.aliases[ALIAS] == gen2
    _build_doc_with_id(corpus, "doc_c", DOC_C)
    assert _run_main(monkeypatch, corpus, progress) == 0
    gen3 = fake.aliases[ALIAS]
    assert gen3 not in (gen1, gen2) and fake.schema[gen3]["text"] == TEXT_PHRASE_INDEX


def test_an_unreadable_index_schema_never_starts_a_build(tmp_path, monkeypatch):
    """A live whose server config reports no payload schema (as local mode, or an unreadable
    config) keeps the steady path with the phrase index key on; only a readable schema
    without the index builds."""
    fake, corpus, progress = _published_pair(tmp_path, monkeypatch)
    gen1 = fake.aliases[ALIAS]
    parsed = _capture_parses(monkeypatch)
    monkeypatch.setenv("INGEST_TEXT_PHRASE_INDEX_ENABLED", "true")
    assert _run_main(monkeypatch, corpus, progress) == 0
    assert fake.aliases[ALIAS] == gen1 and parsed == [] and _gen_collections(fake) == [gen1]


# ---------------------------------------------------------------- dense reuse, report mode
def _dense_reuse_lines(capsys) -> list[dict]:
    """The run's dense reuse log lines since the last read, without the stamp fields."""
    rows = []
    for line in capsys.readouterr().err.splitlines():
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict) and str(row.get("action", "")).startswith("dense_reuse"):
            rows.append({k: v for k, v in row.items() if k not in ("ts", "level", "logger")})
    return rows


def _generation_content(fake: PublishFake) -> dict:
    """The serving generation's name, its points (ids, payloads, both vectors) and its control
    points (markers, manifest, receipt), without what differs between any two builds: the time a
    marker records, the receipt's random build id and the content seal bound to that id (the
    points it digests are compared whole)."""
    live = fake.aliases[ALIAS]
    points = sorted((p.model_dump() for p in fake.collections[live]), key=lambda d: str(d["id"]))
    controls = sorted(
        ({k: v for k, v in (p.payload or {}).items() if k not in ("finished_at", "build_id", "content_seal")}
         for p in fake.collections[live + "__completions"]),
        key=lambda d: json.dumps(d, sort_keys=True, default=str))
    return {"name": live, "points": points, "controls": controls}


def _vector_reads(monkeypatch, fake, collection: str) -> list[int]:
    """Each read of stored vectors from `collection` from now on, by the number of ids asked for."""
    reads: list[int] = []
    real = fake.retrieve

    def counted(name, ids, **kwargs):
        if fake._physical(name) == collection and kwargs.get("with_vectors"):
            reads.append(len(ids))
        return real(name, ids, **kwargs)

    monkeypatch.setattr(fake, "retrieve", counted)
    return reads


def test_a_report_build_stores_what_a_fresh_build_stores_and_logs_what_reuse_would_take(
        tmp_path, monkeypatch, capsys):
    """Across a rules change, a --reingest build with INGEST_DENSE_REUSE=report writes the same
    generation, under the same name, as one with the key at fresh from the same store and work
    volume: every point, payload and vector, every marker and the manifest. It logs the guard
    and, since only the rules changed, a hit for every chunk with a fresh vector equal to the
    stored one. The next ordinary run builds nothing."""
    import copy
    import shutil

    from mainframe_rag.ingest import run_ingest

    fake, corpus, progress, gen_a = _published_under_old_rules(tmp_path / "report", monkeypatch)
    fresh_fake = copy.deepcopy(fake)
    fresh_progress = tmp_path / "fresh" / progress.name
    shutil.copytree(progress.parent, fresh_progress.parent, ignore=shutil.ignore_patterns("corpus"))
    contents = {}
    for key, store, work in (("fresh", fresh_fake, fresh_progress), ("report", fake, progress)):
        monkeypatch.setattr(run_ingest, "_get_qdrant", lambda settings, store=store: store)
        monkeypatch.setenv("INGEST_DENSE_REUSE", key)
        capsys.readouterr()
        assert _run_main(monkeypatch, corpus, work, "--reingest") == 0
        contents[key] = _generation_content(store)
        lines = _dense_reuse_lines(capsys)
        if key == "fresh":
            assert lines == []
            continue
        chunks = len(store.collections[store.aliases[ALIAS]])
        start, *docs, done = lines
        assert start == {"action": "dense_reuse", "mode": "report", "live": gen_a, "result": "report",
                         "reason": "guard_unusable",
                         "guard": {"sampled": chunks, "admitted": chunks, "median": 1.0, "minimum": 1.0}}
        assert sorted(d["doc_id"] for d in docs) == [DOC_A, DOC_B]
        assert all(d["action"] == "dense_reuse_doc" and d["hits"] == d["chunks"] for d in docs)
        assert done["action"] == "dense_reuse_done" and done["errors"] == 0
        assert (done["documents"], done["chunks"], done["hits"], done["hit_rate"]) == (2, chunks, chunks, 1.0)
        assert done["cosine"]["min"] == 1.0 and done["cosine"]["median"] == 1.0
        # The next ordinary run is steady: nothing parsed, nothing built, alias unchanged.
        parsed, before = _capture_parses(monkeypatch), _store_state(store)
        assert _run_main(monkeypatch, corpus, work) == 0
        assert parsed == [] and _store_state(store) == before
        assert _dense_reuse_lines(capsys) == []
    assert contents["report"] == contents["fresh"]


def test_report_over_a_live_of_the_same_rules_names_its_reason_and_reads_no_stored_vector(
        tmp_path, monkeypatch, capsys):
    """A --reingest repair on unchanged rules never looks anything up: one line names the
    reason, and live's vectors are never read."""
    fake, corpus, progress = _published_pair(tmp_path, monkeypatch)
    live = fake.aliases[ALIAS]
    monkeypatch.setenv("INGEST_DENSE_REUSE", "report")
    reads = _vector_reads(monkeypatch, fake, live)
    capsys.readouterr()
    assert _run_main(monkeypatch, corpus, progress, "--reingest") == 0
    assert reads == []
    assert _dense_reuse_lines(capsys) == [{"action": "dense_reuse", "mode": "report", "live": live,
                                           "result": "fresh", "reason": "rules_equal", "guard": None}]


def test_a_failed_read_of_live_in_report_mode_never_fails_a_document(tmp_path, monkeypatch, capsys):
    """Report mode only observes: a lookup that cannot read live counts an error and the
    document is written and published as with the key unset."""
    fake, corpus, progress, gen_a = _published_under_old_rules(tmp_path, monkeypatch)
    monkeypatch.setenv("INGEST_DENSE_REUSE", "report")
    real = fake.retrieve

    def failing(name, ids, **kwargs):
        if fake._physical(name) == gen_a and kwargs.get("with_payload") == ["dense_input_sha256"]:
            raise RuntimeError("injected read failure")
        return real(name, ids, **kwargs)

    monkeypatch.setattr(fake, "retrieve", failing)
    capsys.readouterr()
    assert _run_main(monkeypatch, corpus, progress, "--reingest") == 0
    assert fake.aliases[ALIAS] != gen_a
    lines = _dense_reuse_lines(capsys)
    errors = [d for d in lines if d["action"] == "dense_reuse_doc"]
    assert sorted(d["doc_id"] for d in errors) == [DOC_A, DOC_B]
    assert all(d["result"] == "error" and d["error_type"] == "RuntimeError" for d in errors)
    assert lines[-1]["action"] == "dense_reuse_done" and lines[-1]["errors"] == 2 and lines[-1]["hits"] == 0
