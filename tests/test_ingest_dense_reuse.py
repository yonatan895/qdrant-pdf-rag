"""Dense reuse in report mode (docs/ingest.md#dense-reuse): the eligibility of a live generation,
the drift guard and the lookup of a stored vector by point id and dense-input digest."""

from __future__ import annotations

import json
import math

import pytest
from qdrant_client import models

from mainframe_rag.ingest import dense_reuse
from mainframe_rag.ingest.completion import completion_collection_for
from mainframe_rag.ingest.embed import HashEmbedder, hash_dense_embed
from mainframe_rag.ingest.embed_text import build_embed_text, dense_input_sha256
from mainframe_rag.ingest.representation import write_manifest
from tests.helpers_ingest_local import PointStore
from tests.helpers_ingest_local import settings as _settings

LIVE = "manuals__genLIVE"
STAGING = "manuals__genNEXT"
OLD_RULES = "0123456789abcdef"
NEW_RULES = "fedcba9876543210"


def _payload(i: int, *, text: str | None = None, digest: bool = True) -> dict:
    body = text if text is not None else f"body {i} " + "word " * (i % 37) + f"tail{i}"
    payload = {"product": "z/OS", "version": "3.1", "doc_id": f"DOC{i % 7}", "title": "Title",
               "heading_path": f"H{i}", "text": body}
    if digest:
        payload["dense_input_sha256"] = dense_input_sha256(
            build_embed_text("z/OS", "3.1", payload["doc_id"], "Title", f"H{i}", body))
    return payload


def _live_store(n: int, *, digest: bool = True) -> PointStore:
    """A live generation of n points, each holding the vector its own input embeds to."""
    store = PointStore(dim=256)
    points = []
    for i in range(n):
        payload = _payload(i, digest=digest)
        text = build_embed_text("z/OS", "3.1", payload["doc_id"], "Title", f"H{i}", payload["text"])
        points.append(models.PointStruct(id=_pid(i), vector={"dense": hash_dense_embed([text])[0]},
                                         payload=payload))
    store.collections[LIVE] = points
    return store


def _pid(i: int) -> str:
    return f"00000000-0000-0000-0000-{i:012d}"


class _Drifted(HashEmbedder):
    """A server answering the same model a little differently: every vector turned slightly."""

    def dense(self, texts):
        out = []
        for vec in super().dense(texts):
            turned = [v + 0.08 * (1.0 if k % 2 else -1.0) / math.sqrt(len(vec)) for k, v in enumerate(vec)]
            norm = math.sqrt(sum(v * v for v in turned))
            out.append([v / norm for v in turned])
        return out


class _Truncating(HashEmbedder):
    """A server cutting inputs over 200 characters: only the longest few embed to other vectors."""

    def dense(self, texts):
        return super().dense([t[:200] for t in texts])


def _guard(store, embedder=None):
    return dense_reuse.run_guard(store, embedder or HashEmbedder(), LIVE, seed="build-1", page_size=64)


def test_the_guard_passes_when_the_endpoint_reproduces_the_stored_vectors():
    guard = _guard(_live_store(260))
    assert (guard.result, guard.sampled, guard.admitted) == ("pass", 200, 200)
    assert guard.minimum == pytest.approx(1.0) and guard.median == pytest.approx(1.0)


def test_the_guard_fails_on_a_drifted_endpoint_by_its_median():
    """Every vector a little off: the floor holds, the median does not."""
    guard = _guard(_live_store(260), _Drifted())
    assert (guard.result, guard.admitted) == ("guard_failed", 200)
    assert guard.minimum >= 0.99 and guard.median < 0.9995


def test_the_guard_fails_on_a_truncating_endpoint_by_its_minimum():
    """Only the longest few inputs changed: the median holds, the floor does not."""
    guard = _guard(_live_store(260), _Truncating())
    assert (guard.result, guard.admitted) == ("guard_failed", 200)
    assert guard.median >= 0.9995 and guard.minimum < 0.99


def test_the_guard_is_unusable_below_150_admitted_samples_and_admits_only_rebuildable_inputs():
    """A sample whose stored payload no longer rebuilds its stored digest (here: a changed body)
    is never embedded or compared, so a recipe change cannot fake a sample."""
    store = _live_store(200)
    for point in store.collections[LIVE][:60]:
        point.payload["text"] = point.payload["text"] + " edited"
    guard = _guard(store)
    assert (guard.result, guard.sampled, guard.admitted) == ("guard_unusable", 200, 140)
    assert _guard(_live_store(149)).result == "guard_unusable"


def test_the_guard_finds_no_digest_on_a_generation_written_before_the_field():
    guard = _guard(_live_store(260, digest=False))
    assert (guard.result, guard.sampled, guard.admitted) == ("no_digest", 0, 0)


def test_the_guard_sample_is_the_longest_hundred_plus_a_seeded_hundred():
    store = _live_store(400)
    seen: list[list[str]] = []
    real = store.retrieve

    def recording(collection, ids, **kwargs):
        seen.append(sorted(str(i) for i in ids))
        return real(collection, ids, **kwargs)

    store.retrieve = recording
    dense_reuse.run_guard(store, HashEmbedder(), LIVE, seed="build-1", page_size=64)
    dense_reuse.run_guard(store, HashEmbedder(), LIVE, seed="build-1", page_size=64)
    dense_reuse.run_guard(store, HashEmbedder(), LIVE, seed="build-2", page_size=64)
    first, again, other = (set(ids) for ids in seen)
    by_length = sorted(store.collections[LIVE], key=lambda p: (-len(p.payload["text"]), str(p.id)))
    longest = {str(p.id) for p in by_length[:100]}
    assert len(first) == 200 and longest <= first and first == again
    assert longest <= other and other != first


def test_lookup_pairs_by_point_id_and_takes_only_an_equal_stored_digest():
    """A shuffled server answer still pairs by id; another digest, a point without one and
    an absent point are misses."""
    store = PointStore(dim=4)
    vectors = {i: [float(i), 0.0, 0.0, 1.0] for i in range(3)}
    store.collections[LIVE] = [
        models.PointStruct(id=_pid(0), vector={"dense": vectors[0]}, payload={"dense_input_sha256": "a" * 64}),
        models.PointStruct(id=_pid(1), vector={"dense": vectors[1]}, payload={"dense_input_sha256": "b" * 64}),
        models.PointStruct(id=_pid(2), vector={"dense": vectors[2]}, payload={}),
    ]
    real = store.retrieve
    store.retrieve = lambda collection, ids, **kwargs: list(reversed(real(collection, ids, **kwargs)))
    wanted = {_pid(0): "a" * 64, _pid(1): "c" * 64, _pid(2): "d" * 64, _pid(3): "e" * 64}
    assert dense_reuse.lookup(store, LIVE, wanted) == {_pid(0): [0.0, 0.0, 0.0, 1.0]}


def _eligibility_store(live_rules: str, **live_overrides) -> PointStore:
    store = PointStore(dim=256)
    write_manifest(store, completion_collection_for(LIVE), _settings(**live_overrides), live_rules)
    store.collections.setdefault(LIVE, [])
    store.collections.setdefault(STAGING, [])
    return store


def _reason(store, live=LIVE):
    return dense_reuse.ineligible_reason(store, _settings(), live=live, staging=STAGING, rules_v=NEW_RULES)


def test_a_live_of_other_rules_and_the_same_declared_embedder_is_eligible():
    assert _reason(_eligibility_store(OLD_RULES)) is None


@pytest.mark.parametrize("case,reason", [
    ("no live", "no_live"),
    ("no manifest", "no_live"),
    ("same rules", "rules_equal"),
    ("other revision", "manifest_differs"),
    ("other distance", "vector_config_differs"),
])
def test_each_ineligible_live_names_its_reason(case, reason):
    store = _eligibility_store(NEW_RULES if case == "same rules" else OLD_RULES,
                               **({"embed_model_revision": "rev-2"} if case == "other revision" else {}))
    if case == "no manifest":
        del store.collections[completion_collection_for(LIVE)]
    if case == "other distance":
        store.dense_params[LIVE] = (256, "Dot")
    assert _reason(store, live=None if case == "no live" else LIVE) == reason


def _start_lines(caplog) -> list[dict]:
    return [json.loads(r.getMessage()) for r in caplog.records
            if r.name == "ingest" and r.getMessage().startswith('{"action": "dense_reuse"')]


@pytest.mark.parametrize("digest,embedder,result,reason,looks_up", [
    (False, HashEmbedder(), "fresh", "no_digest", False),
    (True, _Drifted(), "report", "guard_failed", True),
])
def test_the_build_start_looks_up_only_over_a_live_with_digests(caplog, digest, embedder, result, reason, looks_up):
    """A live written before the digest gives no report, so no document is read; a failed
    guard still reports, since report mode takes nothing and measures the hit rate either way."""
    store = _live_store(260, digest=digest)
    write_manifest(store, completion_collection_for(LIVE), _settings(), OLD_RULES)
    store.collections.setdefault(STAGING, [])
    caplog.set_level("INFO", logger="ingest")
    report = dense_reuse.start_report(store, _settings(), embedder, live=LIVE, staging=STAGING, rules_v=NEW_RULES)
    assert (report is not None) == looks_up
    [line] = _start_lines(caplog)
    assert (line["result"], line["reason"], line["live"]) == (result, reason, LIVE)
