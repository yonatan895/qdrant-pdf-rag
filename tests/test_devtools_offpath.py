"""The off-path tool (tests/devtools/offpath.py): its verdicts and minimal diffs on synthetic
captures, its masking, and its refusals. The real-app oracle runs through --self-check."""

from __future__ import annotations

from pathlib import Path

from tests.devtools import offpath
from tests.devtools.offpath_driver import _response_item, mask, route_table

REPO = Path(__file__).resolve().parents[1]


def _capture(**surfaces):
    base = {name: {"POST /v1/chat turn": {"status": 200, "body": {"answer": "restart it"}}}
            for name in offpath.SURFACES}
    return {"surfaces": {**base, **surfaces}}


def test_identical_captures_are_identical_on_every_surface_and_exit_0():
    verdicts = offpath.compare_captures(_capture(), _capture())
    assert {v["status"] for v in verdicts.values()} == {"identical"}
    assert offpath.overall_exit(verdicts) == offpath.EXIT_IDENTICAL


def test_a_change_is_reported_on_its_surface_only_with_its_path_and_exit_1():
    head = _capture(logs={"POST /v1/chat turn": {"status": 200, "body": {"answer": "restart It"}}})
    verdicts = offpath.compare_captures(_capture(), head)
    assert [name for name, v in verdicts.items() if v["status"] == "differs"] == ["logs"]
    assert verdicts["logs"]["first_differences"] == [{
        "item": "POST /v1/chat turn", "change": "changed",
        "differences": [{"path": "/body/answer", "base": "restart it", "head": "restart It"}]}]
    assert offpath.overall_exit(verdicts) == offpath.EXIT_DIFFERS


def test_one_inserted_call_reads_as_one_added_element_not_a_shifted_list():
    calls = [{"method": "get_aliases"}, {"method": "retrieve"}, {"method": "scroll"}]
    planted = [calls[0], {"method": "collection_exists"}, *calls[1:]]
    assert offpath.differences(calls, planted) == [
        {"path": "[1]", "added": {"method": "collection_exists"}}]


def test_a_surface_missing_on_one_side_is_unavailable_and_exit_2():
    head = _capture()
    del head["surfaces"]["chart"]
    verdicts = offpath.compare_captures(_capture(), head)
    assert verdicts["chart"] == {"status": "unavailable", "missing_on": ["head"]}
    assert offpath.overall_exit(verdicts) == offpath.EXIT_UNAVAILABLE


def test_a_masked_value_is_replaced_and_counted_never_dropped():
    counts: dict[str, int] = {}
    masked = mask({"request_id": "3f2a9c1b7d4e", "limit": 25, "note": '{"elapsed_ms": 14}'}, counts)
    assert masked == {"request_id": "<request id>", "limit": 25,
                      "note": {"__json__": {"elapsed_ms": "<durations>"},
                               "__text__": '{"elapsed_ms": "<durations>"}'}}
    assert counts == {"request id": 1, "durations": 1}


def test_a_stream_event_boundary_change_differs():
    import httpx2

    def item(body: str) -> dict:
        resp = httpx2.Response(200, content=body.encode(), headers={"content-type": "text/event-stream"})
        return _response_item(resp, {})

    two_events = item('data: {"a": 1}\n\ndata: {"a": 2}\n\n')
    one_event = item('data: {"a": 1}\ndata: {"a": 2}\n\n')
    assert two_events["events"] == ['data: {"a": 1}', 'data: {"a": 2}', ""]
    assert one_event != two_events


def test_a_route_on_an_included_router_is_in_the_route_table():
    from fastapi import APIRouter, FastAPI

    router = APIRouter(prefix="/ui")

    @router.post("/chat")
    def chat() -> dict:
        return {}

    app = FastAPI()
    app.include_router(router)
    assert {"method": "POST", "path": "/ui/chat"} in [
        {"method": row["method"], "path": row["path"]} for row in route_table(app)]


def test_a_side_that_imports_another_trees_source_is_refused(tmp_path):
    side = tmp_path / "side"
    side.mkdir()
    proc = offpath.run_driver(side, tmp_path / "side.json", {}, pythonpath_tree=REPO)
    capture = offpath.wait_captures({"side": (proc, tmp_path / "side.json")})["side"]
    assert capture["exit"] == offpath.EXIT_UNAVAILABLE
    assert capture["refused"] == "side imports another tree's source"


def test_an_out_directory_inside_a_repository_is_refused(capsys):
    out = REPO / "offpath-out-refused"
    assert offpath.main(["--base", "HEAD", "--head", str(REPO), "--out", str(out)]) == 2
    assert "outside every repository" in capsys.readouterr().err
    assert not out.exists()
