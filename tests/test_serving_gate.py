"""Serving-generation gate: alias->physical resolution, contract validation,
TTL binding, and refusal. Hermetic: scripted Qdrant doubles and a fake clock;
endpoints live in test_agent_api/test_webui, the real server in test_integration_sim.
"""

from __future__ import annotations

import asyncio
import contextlib
import traceback

import pytest

from mainframe_rag.config import Settings
from mainframe_rag.ingest.representation import (
    read_manifest_record_async,
    resolve_serving_generation,
)
from mainframe_rag.ingest.rules_version import extraction_rules_version
from tests.fakes import AliasQdrant, manifest_envelope

RULES = extraction_rules_version()


def _settings(**overrides):
    base = {
        "_env_file": None,
        "embed_mode": "hash",
        "embed_model": None,
        "embed_model_revision": "",
        "dense_dim": None,
        "contextual_embed_enabled": False,
        "context_llm_model": None,
        "context_max_chars": 500,
        "bm25_model": "Qdrant/bm25",
        "bm25_weights_revision": "22b8d2af71a76161e18dd432d2cee0eefa66e412",
        "dense_query_prefix": "Q:",
    }
    base.update(overrides)
    return Settings(**base)


@pytest.mark.anyio
async def test_resolve_binds_physical_and_reads_its_own_metadata():
    """Validation reads `<physical>__completions`; a stale collection under the
    alias-derived name must not certify or contaminate it."""
    s = _settings()
    alias, physical = s.qdrant_collection, f"{s.qdrant_collection}__genabc"
    qd = AliasQdrant(
        aliases={alias: physical},
        manifests={
            f"{physical}__completions": manifest_envelope(
                s, RULES, f"{physical}__completions"
            ),
            f"{alias}__completions": manifest_envelope(
                s, RULES, f"{alias}__completions", embed_model_revision="stale"
            ),
        },
        points={physical},
    )
    got, outcome, details = await resolve_serving_generation(qd, s, RULES)
    assert (got, outcome, details) == (physical, "compatible", [])
    assert qd.retrieved == [f"{physical}__completions"], "alias-derived metadata was read"
    assert qd.writes == [], "resolution and validation must stay read-only"


@pytest.mark.anyio
async def test_resolve_refuses_physical_drift_even_when_alias_metadata_is_compatible():
    s = _settings()
    alias, physical = s.qdrant_collection, f"{s.qdrant_collection}__gendrift"
    qd = AliasQdrant(
        aliases={alias: physical},
        manifests={
            f"{physical}__completions": manifest_envelope(
                s, RULES, f"{physical}__completions", embed_model_revision="other"
            ),
            f"{alias}__completions": manifest_envelope(
                s, RULES, f"{alias}__completions"
            ),
        },
        points={physical},
    )
    got, outcome, details = await resolve_serving_generation(qd, s, RULES)
    assert (got, outcome) == (physical, "reembed_required")
    assert "embed_model_revision" in details


@pytest.mark.anyio
async def test_resolve_flat_legacy_empty_and_dangling():
    s = _settings()
    alias = s.qdrant_collection

    flat = AliasQdrant(
        manifests={f"{alias}__completions": manifest_envelope(s, RULES, f"{alias}__completions")},
        points={alias},
    )
    assert await resolve_serving_generation(flat, s, RULES) == (alias, "compatible", [])

    legacy = AliasQdrant(points={alias})
    assert await resolve_serving_generation(legacy, s, RULES) == (alias, "legacy", [])

    fresh = AliasQdrant()
    assert await resolve_serving_generation(fresh, s, RULES) == (None, "empty", [])

    dangling = AliasQdrant(aliases={alias: "gone"}, points={alias})
    assert await resolve_serving_generation(dangling, s, RULES) == (None, "empty", [])


@pytest.mark.anyio
async def test_async_manifest_read_missing_collection_is_absent_without_retrieve():
    s = _settings()
    qd = AliasQdrant()
    assert await read_manifest_record_async(qd, f"{s.qdrant_collection}__completions") is None
    assert qd.retrieved == []


@pytest.mark.anyio
async def test_gate_caches_within_ttl_and_revalidates(monkeypatch):
    import mainframe_rag.agent.serving as serving_mod

    clock = {"t": 1000.0}
    monkeypatch.setattr(serving_mod.time, "monotonic", lambda: clock["t"])
    calls: list[str] = []

    async def fake_resolve(client, settings, rules_v):
        calls.append(settings.qdrant_collection)
        return serving_mod.ServingGeneration("physical-1", "compatible")

    monkeypatch.setattr(serving_mod, "resolve_published_generation", fake_resolve)
    s = _settings()
    gate = serving_mod.ServingGate(ttl_s=5.0)

    first = await gate.generation(object(), s, RULES)
    again = await gate.generation(object(), s, RULES)
    assert calls == [s.qdrant_collection]
    assert first is again

    clock["t"] += 6.0
    refreshed = await gate.generation(object(), s, RULES)
    assert calls == [s.qdrant_collection, s.qdrant_collection]
    assert refreshed is not first

    forced = await gate.generation(object(), s, RULES, fresh=True)
    assert calls == [s.qdrant_collection] * 3
    assert forced is not refreshed
    assert refreshed.physical == "physical-1" and refreshed.servable


@pytest.mark.anyio
async def test_gate_zero_ttl_validates_every_request_and_caches_refusals(monkeypatch):
    import mainframe_rag.agent.serving as serving_mod

    calls: list[int] = []

    async def fake_resolve(client, settings, rules_v):
        calls.append(1)
        return serving_mod.ServingGeneration("physical-1", "pending")

    monkeypatch.setattr(serving_mod, "resolve_published_generation", fake_resolve)
    s = _settings()
    gate = serving_mod.ServingGate(ttl_s=0.0)
    generation = await gate.generation(object(), s, RULES)
    await gate.generation(object(), s, RULES)
    assert len(calls) == 2
    assert generation.outcome == "pending" and not generation.servable


def _faulting_gate(monkeypatch, *, ttl_s: float = 120.0):
    """The resolution seam raises while `probe["state"]["faulty"]`; the clock is frozen, so
    the probe count is the only witness of what the gate did."""
    import mainframe_rag.agent.serving as serving_mod

    calls: list[int] = []
    clock = {"t": 1000.0}
    state = {"faulty": True}

    async def fake_resolve(client, settings, rules_v):
        calls.append(1)
        if state["faulty"]:
            raise RuntimeError("alias lookup failed")
        return serving_mod.ServingGeneration("physical-1", "compatible")

    monkeypatch.setattr(serving_mod.time, "monotonic", lambda: clock["t"])
    monkeypatch.setattr(serving_mod, "resolve_published_generation", fake_resolve)
    probe = {"calls": calls, "clock": clock, "state": state}
    return serving_mod.ServingGate(ttl_s=ttl_s), _settings(), probe


@pytest.mark.anyio
async def test_gate_caches_resolution_failure_for_the_ttl(monkeypatch):
    gate, s, probe = _faulting_gate(monkeypatch, ttl_s=60.0)

    raised: list[BaseException] = []
    for _ in range(3):
        with pytest.raises(RuntimeError, match="alias lookup failed") as captured:
            await gate.generation(object(), s, RULES)
        raised.append(captured.value)

    assert len(probe["calls"]) == 1
    assert raised[0] is raised[1] is raised[2]


@pytest.mark.anyio
async def test_gate_cached_failure_traceback_stays_bounded(monkeypatch):
    """Python appends the raising frames to `__traceback__` on every raise, so re-raising one
    shared exception would retain frames for every refusal in the TTL window."""
    gate, s, probe = _faulting_gate(monkeypatch, ttl_s=300.0)

    for _ in range(200):
        with pytest.raises(RuntimeError, match="alias lookup failed") as captured:
            await gate.generation(object(), s, RULES)

    assert len(probe["calls"]) == 1
    frames = traceback.extract_tb(captured.value.__traceback__)
    assert len(frames) <= 3, f"{len(frames)} frames retained after 200 cached refusals"


@pytest.mark.anyio
async def test_gate_concurrent_misses_during_a_failure_probe_once(monkeypatch):
    """The cached failure is read before the lock, so callers queued behind the
    single-flight probe never re-run the resolution."""
    gate, s, probe = _faulting_gate(monkeypatch, ttl_s=120.0)

    outcomes = await asyncio.gather(
        *(gate.generation(object(), s, RULES) for _ in range(8)),
        return_exceptions=True,
    )

    assert all(isinstance(outcome, RuntimeError) for outcome in outcomes)
    assert len(probe["calls"]) == 1
    assert outcomes[0] is outcomes[-1]


@pytest.mark.anyio
async def test_gate_reprobes_after_ttl_and_recovers(monkeypatch):
    gate, s, probe = _faulting_gate(monkeypatch, ttl_s=30.0)
    with pytest.raises(RuntimeError):
        await gate.generation(object(), s, RULES)

    probe["clock"]["t"] += 31.0
    probe["state"]["faulty"] = False
    recovered = await gate.generation(object(), s, RULES)
    assert len(probe["calls"]) == 2
    assert recovered.physical == "physical-1" and recovered.servable

    cached = await gate.generation(object(), s, RULES)
    assert cached is recovered
    assert len(probe["calls"]) == 2


@pytest.mark.anyio
async def test_gate_fresh_probe_bypasses_cached_failure(monkeypatch):
    gate, s, probe = _faulting_gate(monkeypatch, ttl_s=120.0)
    with pytest.raises(RuntimeError):
        await gate.generation(object(), s, RULES)

    with pytest.raises(RuntimeError):
        await gate.generation(object(), s, RULES, fresh=True)
    assert len(probe["calls"]) == 2

    probe["state"]["faulty"] = False
    forced = await gate.generation(object(), s, RULES, fresh=True)
    assert len(probe["calls"]) == 3
    assert forced.servable

    served = await gate.generation(object(), s, RULES)
    assert served is forced
    assert len(probe["calls"]) == 3


@pytest.mark.anyio
async def test_gate_failed_fresh_probe_is_not_recorded_for_requests(monkeypatch):
    """One readiness probe that meets a store blip must not refuse every request for the TTL."""
    gate, s, probe = _faulting_gate(monkeypatch, ttl_s=300.0)
    with pytest.raises(RuntimeError, match="alias lookup failed"):
        await gate.generation(object(), s, RULES, fresh=True)

    probe["state"]["faulty"] = False
    served = await gate.generation(object(), s, RULES)
    assert served.servable
    assert len(probe["calls"]) == 2


@pytest.mark.anyio
async def test_gate_zero_ttl_does_not_cache_failures(monkeypatch):
    gate, s, probe = _faulting_gate(monkeypatch, ttl_s=0.0)

    for _ in range(3):
        with pytest.raises(RuntimeError, match="alias lookup failed"):
            await gate.generation(object(), s, RULES)

    assert len(probe["calls"]) == 3


def _published_store(s, *, fault=None, physical_suffix="__genfault"):
    """A servable published build behind the alias, in a store double that can fail one read."""
    from tests.fakes import FaultingAliasQdrant, published_build

    alias, physical = s.qdrant_collection, s.qdrant_collection + physical_suffix
    build_aliases, publications = published_build(alias, physical)
    control = physical + "__completions"
    return FaultingAliasQdrant(
        aliases={alias: physical, **build_aliases},
        manifests={control: manifest_envelope(s, RULES, control)},
        points={physical}, publications=publications, fault=fault,
    ), physical


def _frozen_gate(monkeypatch, ttl_s: float):
    import mainframe_rag.agent.serving as serving_mod

    monkeypatch.setattr(serving_mod.time, "monotonic", lambda: 1000.0)
    return serving_mod.ServingGate(ttl_s=ttl_s)


# Every store read after the alias lookup; `physical-exists` raises out of the resolution.
_READS_AFTER_ALIAS = ("physical-exists", "manifest-exists", "manifest", "control-aliases", "publication")


@pytest.mark.anyio
@pytest.mark.parametrize("read", _READS_AFTER_ALIAS)
async def test_fresh_validation_store_fault_never_refuses_requests(monkeypatch, read):
    """A readiness probe or startup check that meets a store fault reports it, but the next
    request after the store recovers validates for itself instead of reading the probe's result."""
    s = _settings()
    qd, physical = _published_store(s, fault=read)
    gate = _frozen_gate(monkeypatch, ttl_s=300.0)

    try:
        probed = await gate.generation(qd, s, RULES, fresh=True)
    except ConnectionError:
        probed = None
    assert qd.faulted == 1
    assert probed is None or (probed.outcome, probed.servable) == ("unknown", False)

    qd.fault = None
    before = qd.reads
    served = await gate.generation(qd, s, RULES)
    assert (served.physical, served.outcome, served.servable) == (physical, "compatible", True)
    assert qd.reads > before, "the request validated against the recovered store"

    settled = qd.reads
    assert await gate.generation(qd, s, RULES) is served
    assert qd.reads == settled, "the request's own result is cached for the TTL"


@pytest.mark.anyio
@pytest.mark.parametrize("read", _READS_AFTER_ALIAS)
async def test_fresh_validation_store_fault_keeps_the_validated_entry(monkeypatch, read):
    """A probe's store fault neither replaces nor clears a still-fresh validated entry."""
    s = _settings()
    qd, _physical = _published_store(s)
    gate = _frozen_gate(monkeypatch, ttl_s=300.0)
    warm = await gate.generation(qd, s, RULES)
    assert warm.servable

    qd.fault = read
    with contextlib.suppress(ConnectionError):
        await gate.generation(qd, s, RULES, fresh=True)
    settled = qd.reads
    assert await gate.generation(qd, s, RULES) is warm
    assert qd.reads == settled


@pytest.mark.anyio
async def test_fresh_validation_legacy_scroll_fault_is_not_served_to_requests(monkeypatch):
    """The manifest-less path reads the data collection instead; its fault is not a verdict either."""
    from tests.fakes import FaultingAliasQdrant

    s = _settings()
    qd = FaultingAliasQdrant(points={s.qdrant_collection}, fault="legacy-scroll")
    gate = _frozen_gate(monkeypatch, ttl_s=300.0)
    assert (await gate.generation(qd, s, RULES, fresh=True)).outcome == "unknown"

    qd.fault = None
    refused = await gate.generation(qd, s, RULES)
    assert (refused.outcome, refused.details) == ("legacy", ())


@pytest.mark.anyio
@pytest.mark.parametrize("damage", ["redirect-control", "invalid-record", "reembed", "pending"])
async def test_fresh_validation_real_refusal_is_cached_for_requests(monkeypatch, damage):
    """Preservation: a build the store answered for and that is not servable stays refused for
    requests for the TTL, even once the store is repaired."""
    s = _settings()
    qd, physical = _published_store(s)
    control = physical + "__completions"
    good_aliases = dict(qd.aliases)
    good_manifest = qd.manifests[control]
    good_publication = dict(qd.publications[control])
    if damage == "redirect-control":
        qd.aliases[next(a for a in qd.aliases if a.endswith("__completions"))] = "wrong__completions"
    elif damage == "invalid-record":
        qd.publications[control] = {**good_publication, "record_type": "something-else"}
    elif damage == "reembed":
        qd.manifests[control] = manifest_envelope(s, RULES, control, embed_model_revision="other")
    else:
        qd.manifests[control] = manifest_envelope(s, RULES, control, state="pending")
    gate = _frozen_gate(monkeypatch, ttl_s=300.0)

    refused = await gate.generation(qd, s, RULES, fresh=True)
    assert not refused.servable

    qd.aliases, qd.manifests[control], qd.publications[control] = (
        good_aliases, good_manifest, good_publication)
    settled = qd.reads
    assert await gate.generation(qd, s, RULES) is refused
    assert qd.reads == settled, "the refusal is enforced from the cache"


@pytest.mark.anyio
@pytest.mark.parametrize("read", ["manifest", "publication"])
async def test_request_path_store_fault_stays_cached_for_the_ttl(monkeypatch, read):
    """Preservation: the request-path failure cache is unchanged, one store round-trip per TTL."""
    s = _settings()
    qd, _physical = _published_store(s, fault=read)
    gate = _frozen_gate(monkeypatch, ttl_s=300.0)
    first = await gate.generation(qd, s, RULES)
    assert (first.outcome, first.servable) == ("unknown", False)

    qd.fault = None
    settled = qd.reads
    assert await gate.generation(qd, s, RULES) is first
    assert qd.reads == settled


@pytest.mark.anyio
@pytest.mark.parametrize(
    "damage,direct,schema",
    [(None, direct, schema) for direct in (False, True) for schema in (1, 2)]
    + [(d, False, 1) for d in ("version", "uuid", "pair", "logical", "missing-record",
                               "unbound-record", "missing-data-alias", "missing-control-alias", "redirect-control",
                               "seal-missing", "seal-schema", "seal-count")]
    + [("pair", True, 2)],
)
async def test_serving_requires_full_published_build_pair(damage, direct, schema):
    s = _settings()
    alias = s.qdrant_collection
    physical = alias + "__gen_build_test"
    control = physical + "__completions"
    build_id = "12345678-1234-4234-8234-123456789abc"
    data_alias = alias + "__build_" + build_id
    control_alias = data_alias + "__completions"
    payload = {"record_type": "publication-metadata", "target_collection": control,
               "build_schema": schema, "build_id": build_id, "logical_alias": alias,
               "data_collection": physical, "gen_fp": "recipe", "corpus_fp": "corpus"}
    if schema == 2 or (damage and damage.startswith("seal-")):
        payload["build_schema"] = 2
        payload["content_seal"] = {"schema": 1, "data": {"count": 1, "sha256": "a" * 64},
                                   "control": {"count": 2, "sha256": "b" * 64}}
    if damage == "seal-missing":
        del payload["content_seal"]
    elif damage == "seal-schema":
        payload["content_seal"]["schema"] = 999
    elif damage == "seal-count":
        payload["content_seal"]["data"]["count"] = True
    qd = AliasQdrant(
        aliases={alias: physical, data_alias: physical, control_alias: control},
        manifests={control: manifest_envelope(s, RULES, control)},
        publications={control: payload}, points={physical},
    )
    if damage == "version":
        payload["build_schema"] = 99
    elif damage == "uuid":
        payload["build_id"] = build_id.upper()
    elif damage == "pair":
        payload["data_collection"] = "another-generation"
    elif damage == "logical":
        payload["logical_alias"] = "another-corpus"
    elif damage == "missing-record":
        qd.publications.clear()
    elif damage == "unbound-record":
        for key in ("build_schema", "build_id", "logical_alias", "data_collection"):
            del payload[key]
    elif damage == "missing-data-alias":
        del qd.aliases[data_alias]
    elif damage == "missing-control-alias":
        del qd.aliases[control_alias]
    elif damage == "redirect-control":
        qd.aliases[control_alias] = "wrong__completions"
    configured = s.model_copy(update={"qdrant_collection": physical}) if direct else s
    from mainframe_rag.agent.serving import ServingGate

    generation = await ServingGate(ttl_s=0).generation(qd, configured, RULES)
    assert generation.physical == physical
    if damage is None:
        assert (generation.outcome, generation.details) == ("compatible", ())
    elif damage in ("missing-record", "unbound-record"):
        assert (generation.outcome, generation.details) == ("legacy", ("unbound_generation",))
    else:
        assert (generation.outcome, generation.details) == ("unknown", ("build_control",))
    # The store answered: a refusal here is a verdict on the build, never a read fault.
    assert not generation.fault
    # Search mints exact-evidence references from this binding, so only a validated build
    # pair may hand one out.
    if damage is None:
        assert generation.binding is not None
        assert (generation.binding.build_id, generation.binding.physical) == (build_id, physical)
    else:
        assert generation.binding is None
    assert not qd.writes


@pytest.mark.anyio
async def test_publication_during_validation_preserves_resolved_reader(monkeypatch):
    from mainframe_rag.agent.serving import ServingGate

    settings = _settings()
    alias = settings.qdrant_collection
    old, new = alias + "__old", alias + "__new"
    aliases = {alias: old}
    records = {}
    for physical, build_id in ((old, "12345678-1234-4234-8234-123456789abc"),
                               (new, "22345678-1234-4234-8234-123456789abc")):
        controls = physical + "__completions"
        private = alias + "__build_" + build_id
        aliases[private] = physical
        aliases[private + "__completions"] = controls
        records[controls] = {
            "record_type": "publication-metadata", "target_collection": controls,
            "build_schema": 1, "build_id": build_id, "logical_alias": alias,
            "data_collection": physical, "gen_fp": "recipe", "corpus_fp": physical,
        }
    client = AliasQdrant(aliases=aliases, publications=records, points={old, new},
                        manifests={physical + "__completions": manifest_envelope(
                            settings, RULES, physical + "__completions") for physical in (old, new)})
    get_aliases = client.get_aliases
    async def advance_after_resolution():
        observed = await get_aliases()
        client.aliases[alias] = new
        return observed
    monkeypatch.setattr(client, "get_aliases", advance_after_resolution)
    gate = ServingGate(ttl_s=0)
    admitted = await gate.generation(client, settings, RULES)
    assert admitted.physical == old and admitted.servable
    following = await gate.generation(client, settings, RULES)
    assert following.physical == new and following.servable
    assert not client.writes


@pytest.mark.anyio
async def test_flat_unbound_collection_is_refused_as_legacy():
    from mainframe_rag.agent.serving import ServingGate

    s = _settings()
    alias = s.qdrant_collection
    flat = AliasQdrant(
        manifests={f"{alias}__completions": manifest_envelope(s, RULES, f"{alias}__completions")},
        points={alias},
    )
    generation = await ServingGate(ttl_s=0).generation(flat, s, RULES)
    assert (generation.physical, generation.outcome) == (alias, "legacy")
    assert generation.details == ("unbound_generation",)
    assert not generation.servable and generation.binding is None
    assert not flat.writes


def _tombstoned(state="retiring", tombstone=None):
    """A published serving build whose control holds a retirement tombstone (by default this
    build's own, as disposal S1 stores it when the alias moved onto the target)."""
    from tests.fakes import published_build, retirement_tombstone

    s = _settings()
    alias = s.qdrant_collection
    physical = alias + "__gen_tombstoned"
    control = physical + "__completions"
    build_aliases, publications = published_build(alias, physical)
    qd = AliasQdrant(
        aliases={alias: physical, **build_aliases},
        manifests={control: manifest_envelope(s, RULES, control)},
        publications=publications, points={physical},
        tombstones={control: tombstone or retirement_tombstone(alias, physical, state=state)},
    )
    return s, qd, control


def _signals(caplog):
    import json

    return [json.loads(r.getMessage()) for r in caplog.records
            if r.levelname == "WARNING" and "serving_build_tombstoned" in r.getMessage()]


@pytest.mark.anyio
@pytest.mark.parametrize("state", ["retiring", "retired"])
async def test_a_tombstoned_serving_build_is_served_and_signalled_once_per_validation(state, caplog):
    """Serve and signal: the tombstone rides on the control read the gate already makes, the
    build stays servable, and each validation (not each cached request) logs one fixed event."""
    import logging

    from mainframe_rag.agent.serving import ServingGate

    s, qd, control = _tombstoned(state)
    gate = ServingGate(ttl_s=60.0)
    with caplog.at_level(logging.WARNING):
        served = [await gate.generation(qd, s, RULES) for _ in range(4)]
    assert all(g.servable and g.outcome == "compatible" and g.binding is not None for g in served)
    assert qd.retrieved == [control, control], "manifest and publication reads only, no added read"
    signals = _signals(caplog)
    assert len(signals) == 1, signals
    assert signals[0]["state"] == state and signals[0]["physical"] == s.qdrant_collection + "__gen_tombstoned"
    assert "op" not in signals[0].values() and "CHG-1" not in caplog.text, "tombstone payload leaked"
    assert getattr(served[0], "retirement", None) == state
    assert not qd.writes

    # Recovery (the documented tombstone-point delete): the next validation clears the signal.
    del qd.tombstones[control]
    caplog.clear()
    with caplog.at_level(logging.WARNING):
        recovered = await gate.generation(qd, s, RULES, fresh=True)
        following = await gate.generation(qd, s, RULES)
    assert recovered.servable and following is recovered
    assert getattr(recovered, "retirement", "unset") is None
    assert _signals(caplog) == []


@pytest.mark.anyio
async def test_moving_the_alias_off_a_tombstoned_build_clears_the_signal(caplog):
    import logging

    from mainframe_rag.agent.serving import ServingGate
    from tests.fakes import published_build

    s, qd, _control = _tombstoned()
    alias = s.qdrant_collection
    successor = alias + "__gen_successor"
    build_aliases, publications = published_build(alias, successor, "22345678-1234-4234-8234-123456789abc")
    qd.aliases.update(build_aliases)
    qd.publications.update(publications)
    qd.manifests[successor + "__completions"] = manifest_envelope(s, RULES, successor + "__completions")
    qd.points.add(successor)
    gate = ServingGate(ttl_s=0.0)
    with caplog.at_level(logging.WARNING):
        tombstoned = await gate.generation(qd, s, RULES)
        qd.aliases[alias] = successor
        moved = await gate.generation(qd, s, RULES)
    assert tombstoned.servable and getattr(tombstoned, "retirement", None) == "retiring"
    assert moved.servable and moved.physical == successor
    assert getattr(moved, "retirement", "unset") is None
    assert [e["physical"] for e in _signals(caplog)] == [alias + "__gen_tombstoned"]


@pytest.mark.anyio
@pytest.mark.parametrize("damage", ["undecodable", "another-build", "tombstone-first"])
async def test_a_damaged_or_reordered_tombstone_point_never_refuses_serving(damage, caplog):
    """A point at the tombstone id that is not this build's valid tombstone is still signalled
    (exact reads refuse it as storage damage); the store may return the two records in any order."""
    import logging

    from mainframe_rag.agent.serving import ServingGate
    from tests.fakes import retirement_tombstone

    s = _settings()
    physical = s.qdrant_collection + "__gen_tombstoned"
    stored = {
        "undecodable": {"record_type": "retirement-tombstone"},
        "another-build": retirement_tombstone(s.qdrant_collection, physical,
                                              "99345678-1234-4234-8234-123456789abc"),
        "tombstone-first": None,
    }[damage]
    s, qd, _control = _tombstoned(tombstone=stored)
    if damage == "tombstone-first":
        retrieve = qd.retrieve

        async def reversed_records(name, ids, **kwargs):
            return list(reversed(await retrieve(name, ids, **kwargs)))

        qd.retrieve = reversed_records
    with caplog.at_level(logging.WARNING):
        generation = await ServingGate(ttl_s=0.0).generation(qd, s, RULES)
    assert (generation.outcome, generation.details) == ("compatible", ())
    assert generation.servable and generation.binding is not None
    expected = "retiring" if damage == "tombstone-first" else "invalid"
    assert [e["state"] for e in _signals(caplog)] == [expected]
    assert getattr(generation, "retirement", None) == expected


@pytest.mark.anyio
@pytest.mark.parametrize("state", ["retiring", "retired"])
async def test_a_probe_fault_on_the_tombstoned_build_read_is_not_cached_and_recovery_signals(
        monkeypatch, state, caplog):
    """Both serving-gate rules on one read: the publication record and the tombstone come from
    one retrieve, so a store fault there is a probe fault (never cached as a refusal for
    requests) and no signal, and once the store recovers the request serves the build and
    signals its tombstone."""
    import logging

    from tests.fakes import FaultingAliasQdrant, retirement_tombstone

    s = _settings()
    qd, physical = _published_store(s, fault="publication")
    control = physical + "__completions"
    qd.tombstones[control] = retirement_tombstone(s.qdrant_collection, physical, state=state)
    gate = _frozen_gate(monkeypatch, ttl_s=300.0)
    assert isinstance(qd, FaultingAliasQdrant)

    with caplog.at_level(logging.WARNING):
        probed = await gate.generation(qd, s, RULES, fresh=True)
    assert (probed.outcome, probed.details, probed.fault) == ("unknown", ("build_control",), True)
    assert probed.retirement is None and qd.faulted == 1
    assert _signals(caplog) == [], "a faulted read signals nothing"

    qd.fault = None
    before = qd.reads
    with caplog.at_level(logging.WARNING):
        served = await gate.generation(qd, s, RULES)
        again = await gate.generation(qd, s, RULES)
    assert qd.reads > before, "the request validated for itself instead of reading the probe's fault"
    assert (served.physical, served.outcome, served.servable) == (physical, "compatible", True)
    assert (served.retirement, served.fault) == (state, False)
    assert again is served
    assert [e["state"] for e in _signals(caplog)] == [state], "one signal per validation"
    assert not qd.writes


def test_serving_read_surface_accepts_real_clients_and_rejects_writes(tmp_path):
    """Read-only credentials stay the runtime boundary; this pins the code-level one that the
    qa:typecheck checker enforces on real sync/async clients."""
    import subprocess
    import sys

    command = [sys.executable, "-m", "mypy", "--strict", "--follow-imports=silent", "--no-incremental"]
    good = tmp_path / "good.py"
    good.write_text("""
import qdrant_client

from mainframe_rag.ports import AsyncQdrantReader, AsyncReaderAdapter, QdrantPoints, QdrantReader


def readers(
    a: qdrant_client.AsyncQdrantClient, s: qdrant_client.QdrantClient, w: QdrantPoints
) -> list[AsyncQdrantReader | QdrantReader]:
    return [a, s, w]


def adapted(s: qdrant_client.QdrantClient) -> AsyncQdrantReader:
    return AsyncReaderAdapter(s)


def writer(s: qdrant_client.QdrantClient) -> QdrantPoints:
    return s
""")
    bad = tmp_path / "bad.py"
    bad.write_text("""
from mainframe_rag.agent.resources import AgentResources
from mainframe_rag.ports import AsyncQdrantReader, QdrantReader


def bad(res: AgentResources, a: AsyncQdrantReader, s: QdrantReader) -> None:
    res.qdrant.upsert("c", points=[])
    a.delete_collection("c")
    s.update_collection_aliases([])
""")
    checked = subprocess.run([*command, str(good), str(bad)], capture_output=True, text=True, check=False)
    assert checked.returncode == 1, checked.stdout + checked.stderr
    out = checked.stdout
    assert str(good) not in out
    error_lines = [line for line in out.splitlines() if ": error:" in line]
    assert len(error_lines) == 3 and all(line.startswith(f"{bad}:") for line in error_lines)
    assert '"AsyncQdrantReader" has no attribute "upsert"' in out
    assert '"AsyncQdrantReader" has no attribute "delete_collection"' in out
    assert '"QdrantReader" has no attribute "update_collection_aliases"' in out
    assert "Found 3 errors in 1 file (checked 2 source files)" in out
