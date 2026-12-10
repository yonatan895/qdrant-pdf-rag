"""Where-used by exact name: the sweep, its coverage line and the read-only route
(retrieve/name_sweep.py, agent/where_used.py, docs/retrieval.md section 7d)."""

from __future__ import annotations

import asyncio
import json
import re
from types import SimpleNamespace

import pytest
from qdrant_client import QdrantClient, models

from mainframe_rag.ingest.qdrant_io import _KEYWORD_INDEXES, TEXT_PHRASE_INDEX
from mainframe_rag.retrieve import name_sweep
from mainframe_rag.retrieve.name_sweep import (
    SweepLimits,
    coverage_line,
    mentions,
    name_pattern,
    sweep,
    sweep_name,
)

WIDE = SweepLimits(max_chunks=1000, max_pages=100, timeout_s=30.0)


def _chunk(pid, text, doc_id="SITE-JCLLIB-PROD-20261210", heading="PAYJOB1", page=0,
           product="jcllib"):
    return models.PointStruct(id=pid, vector={}, payload={
        "text": text, "doc_id": doc_id, "title": "Site export PROD.JCLLIB members",
        "heading_path": heading, "page_start": page, "page_end": page, "page_label": "",
        "chunk_type": "narrative", "product": product, "version": "2026",
    })


CHUNKS = [
    _chunk(1, "//PAYJOB1 JOB\n//IN DD DSN=PROD.PAY.MASTER,DISP=SHR\n//* PROD.PAY.MASTER IS READ"),
    _chunk(2, "//OUT DD DSN=PROD.PAY.MASTER(+1),DISP=(NEW,CATLG)", heading="PAYJOB1", page=1),
    _chunk(3, "//X DD DSN=PROD.PAY.MASTER.OLD,DISP=SHR", heading="PAYJOB2"),
    _chunk(4, "//Y DD DSN=&HLQ..PAY.MASTER,DISP=SHR", heading="PAYJOB3"),
    _chunk(5, "//S1 EXEC PGM=PAYP010,PARM='PROD.PAY.MASTER'", heading="GLJOB1"),
    _chunk(6, "Restore PROD.PAY.MASTER from the backup first.", doc_id="SITE-PROC-RESTORE",
           heading="Restore", product="procedures"),
]


@pytest.fixture
def store():
    client = QdrantClient(":memory:")
    client.create_collection("gen", vectors_config={})
    client.upsert("gen", CHUNKS)
    return client


@pytest.mark.parametrize("raw, taken", [
    ("prod.pay.master", "PROD.PAY.MASTER"),
    ("SYS1.PROCLIB", "SYS1.PROCLIB"),
    ("iefbr14", "IEFBR14"),
    ("SYS1.PARMLIB(IEASYS00)", None),
    ("ABCDEFGHI", None),
    ("1ABC", None),
    (" IEFBR14", None),
    (".".join(["ABCDEFGH"] * 5 + ["A"]), None),
    ("$$$$", None),
])
def test_a_sweep_takes_one_exact_name(raw, taken):
    assert sweep_name(raw) == taken


@pytest.mark.parametrize("name, text, found", [
    ("PROD.PAY.MASTER", "DSN=PROD.PAY.MASTER,DISP=SHR", 1),
    ("PROD.PAY.MASTER", "DSN=prod.pay.master(+1)", 1),
    ("PROD.PAY.MASTER", "DSN=PROD.PAY.MASTER.OLD", 0),
    ("PROD.PAY.MASTER", "DSN=X.PROD.PAY.MASTER", 0),
    ("PROD.PAY.MASTER", "DSN=&HLQ..PROD.PAY.MASTER", 0),
    ("PROD.PAY.MASTER", "DSN=PROD.PAY.MASTER&SFX", 0),
    ("HPGM01", "EXEC PGM=HPGM01,REGION=4M", 1),
    ("HPGM01", "EXEC PGM=XHPGM01", 0),
    ("HPGM01", "EXEC PGM=&HPGM01", 0),
    ("PROCLIB", "DSN=SYS1.PROCLIB", 1),
    ("PROD.PAY.MASTER", "קובץ בPROD.PAY.MASTER", 1),
    ("PROD.PAY.MASTER", "קובץ ה-PROD.PAY.MASTER", 1),
    ("PROD.PAY.MASTER", "DSN=X-PROD.PAY.MASTER", 0),
    ("PROD.PAY.MASTER", "ראו PROD.PAY.MASTER-ים", 1),
    ("PROD.PAY.MASTER", "DSN=PROD.PAY.MASTER-X", 0),
])
def test_a_name_counts_only_where_it_stands_whole(name, text, found):
    assert mentions(name_pattern(name), text) == found


def test_a_sweep_returns_every_chunk_that_holds_the_name_grouped_by_member(store):
    result = asyncio.run(sweep(store, "gen", "PROD.PAY.MASTER", WIDE))
    assert [(g.doc_id, g.heading, [m.chunk_id for m in g.matches], g.mentions)
            for g in result.groups] == [
        ("SITE-JCLLIB-PROD-20261210", "GLJOB1", ["5"], 1),
        ("SITE-JCLLIB-PROD-20261210", "PAYJOB1", ["1", "2"], 3),
        ("SITE-PROC-RESTORE", "Restore", ["6"], 1),
    ]
    assert (result.cut, result.candidates, result.chunks, result.documents) == ("none", 5, 4, 2)
    assert coverage_line(result) == (
        "Name sweep for PROD.PAY.MASTER: chunks holding it 4, members or sections 3, "
        "documents 2; every stored chunk in scope was searched. Not found by this sweep: "
        "a name built from symbols, a name split across a continuation line, a name split "
        "by a chunk boundary, a name written against a letter or digit outside A to Z and 0 "
        "to 9 (a listed Hebrew prefix before it is found). A match is a mention, not proof of use."
    )


def test_a_scope_keeps_the_sweep_inside_one_document(store):
    scope = name_sweep.scope_filter(doc_id="SITE-PROC-RESTORE")
    result = asyncio.run(sweep(store, "gen", "PROD.PAY.MASTER", WIDE, scope=scope))
    assert [g.doc_id for g in result.groups] == ["SITE-PROC-RESTORE"]


class _Tokenized:
    """The pinned server's phrase match over a text index as ingest builds it: words split at
    every character that is not a letter or digit of any script, lower-cased; a phrase holds
    where its words stand in a row."""

    def __init__(self, points):
        self.points = sorted(points, key=lambda point: point.id)

    @staticmethod
    def _words(text):
        return [word.lower() for word in re.findall(r"[^\W_]+", text)]

    def _holds(self, condition, payload):
        if isinstance(condition, models.Filter):
            return (all(self._holds(c, payload) for c in condition.must or [])
                    and (not condition.should
                         or any(self._holds(c, payload) for c in condition.should)))
        if isinstance(condition.match, models.MatchPhrase):
            words, phrase = self._words(payload["text"]), self._words(condition.match.phrase)
            return any(words[i:i + len(phrase)] == phrase for i in range(len(words)))
        return payload.get(condition.key) == condition.match.value

    async def scroll(self, _collection, *, scroll_filter, limit, offset=None, **_kwargs):
        held = [p for p in self.points if self._holds(scroll_filter, p.payload)]
        start = offset or 0
        more = start + limit < len(held)
        return ([SimpleNamespace(id=p.id, payload=p.payload) for p in held[start:start + limit]],
                start + limit if more else None)


def test_a_listed_hebrew_prefix_written_onto_the_name_is_found_and_other_joins_are_not():
    index = _Tokenized([
        _chunk(1, "קראו את בPROD.PAY.MASTER בבוקר"),
        _chunk(2, "ה-PROD.PAY.MASTER נמחק"),
        _chunk(3, "גיבוי PROD.PAY.MASTERים ישנים"),
        _chunk(4, "ושPROD.PAY.MASTER נקרא"),
    ])
    result = asyncio.run(sweep(index, "gen", "PROD.PAY.MASTER", WIDE, prefixes=("ב", "ה")))
    assert [m.chunk_id for g in result.groups for m in g.matches] == ["1", "2"]
    assert result.cut == "none"


def _ticking(step):
    now = [0.0]

    def clock():
        now[0] += step
        return now[0]
    return clock


@pytest.mark.parametrize("limits, page, clock, cut", [
    (SweepLimits(5, 100, 30.0), 128, None, "none"),
    (SweepLimits(4, 100, 30.0), 128, None, "chunks"),
    (SweepLimits(1000, 2, 30.0), 2, None, "pages"),
    (SweepLimits(1000, 100, 1.0), 1, _ticking(0.4), "time"),
])
def test_a_sweep_says_not_all_searched_at_each_ceiling(store, monkeypatch, limits, page, clock, cut):
    monkeypatch.setattr(name_sweep, "SCROLL_PAGE", page)
    kwargs = {"clock": clock} if clock else {}
    result = asyncio.run(sweep(store, "gen", "PROD.PAY.MASTER", limits, **kwargs))
    assert result.cut == cut
    assert ("not all searched" in coverage_line(result)) is (cut != "none")


def test_the_time_limit_covers_a_scroll_in_flight():
    class Stalled:
        async def scroll(self, *_a, **_k):
            await asyncio.Event().wait()

    result = asyncio.run(sweep(Stalled(), "gen", "IEFBR14", SweepLimits(10, 10, 0.05)))
    assert (result.cut, result.pages, result.chunks) == ("time", 0, 0)


# ---- the route


class _Served:
    """The local store behind the agent's reader, with the server config a collection reports."""

    def __init__(self, client, schema):
        self.client, self.schema, self.scrolls = client, schema, 0

    async def get_collection(self, _name):
        if isinstance(self.schema, Exception):
            raise self.schema
        return SimpleNamespace(payload_schema=self.schema)

    async def scroll(self, collection_name, **kwargs):
        self.scrolls += 1
        return self.client.scroll("gen", **kwargs)


def _schema(text_index):
    """A config as ingest writes it; `text_index` True for its phrase index, or other params."""
    schema = {field: SimpleNamespace(data_type=models.PayloadSchemaType.KEYWORD, params=None)
              for field in _KEYWORD_INDEXES}
    if text_index:
        params = TEXT_PHRASE_INDEX if text_index is True else text_index
        schema["text"] = SimpleNamespace(data_type=models.PayloadSchemaType.TEXT, params=params)
    return schema


@pytest.fixture
def agent(monkeypatch, store, servable_representation_gate):
    from fastapi.testclient import TestClient

    from mainframe_rag.agent import app as app_mod
    from tests.helpers_agent_local import set_agent_env

    def start(enabled, schema=None):
        env = {"NAME_SWEEP_ENABLED": "true"} if enabled else {}
        set_agent_env(monkeypatch, **env)
        served = _Served(store, schema if schema is not None else _schema(True))
        stack.append(TestClient(app_mod.app).__enter__())
        monkeypatch.setattr(app_mod, "qdrant", served)
        return stack[-1], served

    stack = []
    yield start
    for client in stack:
        client.__exit__(None, None, None)


def test_with_the_key_unset_the_route_does_not_exist(agent):
    client, served = agent(False)
    unknown = client.post("/v1/no-such-route", json={"name": "IEFBR14"})
    for response in (client.post("/v1/where-used", json={"name": "IEFBR14"}),
                     client.post("/v1/where-used", content=b"{not json"),
                     client.get("/v1/where-used")):
        assert (response.status_code, response.content) == (unknown.status_code, unknown.content)
    assert "/v1/where-used" not in json.dumps(client.get("/openapi.json").json())
    assert served.scrolls == 0


def test_the_route_returns_the_grouped_matches_and_logs_counts_only(agent, capsys):
    client, _ = agent(True)
    capsys.readouterr()
    response = client.post("/v1/where-used", json={"name": "prod.pay.master", "product": "jcllib"})
    assert response.status_code == 200, response.text
    body = response.json()
    assert (body["name"], body["complete"], body["chunks"], body["groups_count"]) == (
        "PROD.PAY.MASTER", True, 3, 2)
    assert [(g["heading"], g["chunks"]) for g in body["groups"]] == [("GLJOB1", 1), ("PAYJOB1", 2)]
    assert set(body["groups"][1]["hits"][0]) == {
        "chunk_id", "page_label", "page_start", "page_end", "chunk_type", "mentions"}
    assert body["coverage"].startswith("Name sweep for PROD.PAY.MASTER: chunks holding it 3,")
    assert "/v1/where-used" not in json.dumps(client.get("/openapi.json").json())
    logged = capsys.readouterr().err
    assert '"action":"where_used"' in logged and "PAY" not in logged


@pytest.mark.parametrize("schema, status, refusal", [
    (_schema(False), 422, "missing"),
    ({}, 422, "missing"),
    (_schema(TEXT_PHRASE_INDEX.model_copy(update={"tokenizer": models.TokenizerType.WHITESPACE})),
     422, "missing"),
    (_schema(TEXT_PHRASE_INDEX.model_copy(update={"lowercase": False})), 422, "missing"),
    (ConnectionError("down"), 503, "unreadable"),
])
def test_without_a_phrase_index_as_ingest_builds_it_the_route_refuses_and_scans_nothing(
        agent, schema, status, refusal):
    from mainframe_rag.agent import where_used

    client, served = agent(True, schema)
    response = client.post("/v1/where-used", json={"name": "IEFBR14"})
    code, message = {
        "missing": (where_used.NO_INDEX_CODE, where_used.NO_INDEX_MESSAGE),
        "unreadable": (where_used.UNREADABLE_INDEX_CODE, where_used.UNREADABLE_INDEX_MESSAGE),
    }[refusal]
    assert (response.status_code, response.json()) == (status, {"code": code, "message": message})
    assert served.scrolls == 0


def test_a_name_outside_the_grammar_is_the_fixed_validation_refusal(agent):
    client, served = agent(True)
    response = client.post("/v1/where-used", json={"name": "SYS1.PARMLIB(IEASYS00)"})
    assert (response.status_code, response.json()) == (
        422, {"code": "invalid_request", "message": "request body failed validation"})
    assert served.scrolls == 0


def test_the_site_check_prints_counts_and_states_only(store):
    from mainframe_rag.config import Settings
    from mainframe_rag.tools.name_sweep_count import counts
    from tests.fakes import ServingGateFake

    code, out = asyncio.run(counts(_Served(store, _schema(True)), Settings(_env_file=None),
                                   "PROD.PAY.MASTER", gate=ServingGateFake(physical="gen")))
    assert code == 0
    assert out == {"outcome": "swept", "documents": 2, "members_or_sections": 3, "chunks": 4,
                   "mentions": 5, "candidates": 5, "pages": 1, "cut": "none",
                   "seconds": out["seconds"]}


def test_the_site_check_gives_a_usage_error_and_a_wrong_name_their_own_exit_codes(capsys):
    from mainframe_rag.tools.name_sweep_count import main

    with pytest.raises(SystemExit) as usage:
        main(["IEFBR14", "--no-such-option"])
    assert usage.value.code == 2
    assert main(["SYS1.PARMLIB(IEASYS00)"]) == 5
    assert capsys.readouterr().out == '{"outcome": "invalid_name"}\n'
