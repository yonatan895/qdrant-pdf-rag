"""Qdrant least-privilege battery against the pinned image (marker ``integration``).

Read-only key: every serving read allowed, every mutation denied; rotation rejects the
old keyset without data loss. Random per-run keys never reach output; no image prep here.
"""

from __future__ import annotations

import secrets
import subprocess
import time
from pathlib import Path

import httpx2
import pytest

pytestmark = pytest.mark.integration

REPO_ROOT = Path(__file__).resolve().parents[1]
COLLECTION = "authz"
VEC = [0.1, 0.2, 0.3, 0.4]


def _docker(*args: str, timeout: int = 60) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["docker", *args], capture_output=True, text=True, timeout=timeout, check=False
    )


def _start(auth: dict[str, str], volume: str | None = None) -> tuple[str, str]:
    from scripts.qdrant_pin import prepared_image, qdrant_digest_pin

    image = prepared_image(qdrant_digest_pin(REPO_ROOT / "images.txt"))
    cmd = ["run", "--pull=never", "-d", "--rm", "-p", "127.0.0.1::6333"]
    for env_key, env_val in auth.items():
        cmd += ["-e", f"{env_key}={env_val}"]
    if volume is not None:
        cmd += ["-v", f"{volume}:/qdrant/storage"]
    cmd.append(image)
    proc = _docker(*cmd, timeout=60)
    if proc.returncode != 0:
        pytest.skip(f"docker run failed: {proc.stderr.strip()[-200:]}")
    cid = proc.stdout.strip()
    port = _docker("port", cid, "6333/tcp", timeout=15).stdout.strip()
    base = f"http://127.0.0.1:{port.split(':')[-1]}"
    for _ in range(60):
        try:
            resp = httpx2.get(f"{base}/readyz", timeout=3.0)
            if resp.status_code == 200 and "all shards are ready" in resp.text.lower():
                return base, cid
        except Exception:  # noqa: BLE001, S110 — still starting
            pass
        time.sleep(1)
    _docker("stop", cid, timeout=30)
    pytest.fail("ephemeral Qdrant did not become ready")


def _stop(cid: str) -> None:
    _docker("stop", cid, timeout=30)


def _new_keys() -> dict[str, str]:
    return {
        "QDRANT__SERVICE__API_KEY": secrets.token_hex(16),
        "QDRANT__SERVICE__READ_ONLY_API_KEY": secrets.token_hex(16),
    }


def _headers(key: str) -> dict[str, str]:
    return {"api-key": key, "Content-Type": "application/json"}


def _seed(base: str, write_key: str) -> None:
    """Every call asserts success: a failed setup must fail the test, never pass it."""
    resp = httpx2.put(
        f"{base}/collections/{COLLECTION}",
        headers=_headers(write_key),
        json={"vectors": {"size": 4, "distance": "Cosine"}},
        timeout=10.0,
    )
    assert resp.status_code == 200, resp.status_code
    resp = httpx2.put(
        f"{base}/collections/{COLLECTION}/points",
        headers=_headers(write_key),
        json={
            "points": [
                {"id": 1, "vector": VEC, "payload": {"doc_id": "d1"}},
                {"id": 2, "vector": [0.4, 0.3, 0.2, 0.1], "payload": {"doc_id": "d2"}},
            ]
        },
        timeout=10.0,
    )
    assert resp.status_code == 200, resp.status_code


@pytest.fixture(scope="session")
def auth_cluster():
    # Shared per session: denials change no state and the write roundtrip only adds.
    keys = _new_keys()
    base, cid = _start(keys)
    try:
        _seed(base, keys["QDRANT__SERVICE__API_KEY"])
        yield base, keys
    finally:
        _stop(cid)


def _ro(auth: tuple[str, dict[str, str]]) -> tuple[str, str]:
    base, keys = auth
    return base, keys["QDRANT__SERVICE__READ_ONLY_API_KEY"]


def test_readonly_key_permits_serving_reads(auth_cluster):
    base, ro = _ro(auth_cluster)
    # query_points shape as retrieve issues it (vector + filter + payload).
    resp = httpx2.post(
        f"{base}/collections/{COLLECTION}/points/query",
        headers=_headers(ro),
        json={
            "query": VEC,
            "limit": 2,
            "with_payload": True,
            "filter": {"must": [{"key": "doc_id", "match": {"value": "d1"}}]},
        },
        timeout=10.0,
    )
    assert resp.status_code == 200, resp.status_code
    assert [p["id"] for p in resp.json()["result"]["points"]] == [1]
    for method, path, body in (
        ("POST", f"/collections/{COLLECTION}/points/search", {"vector": VEC, "limit": 1}),
        ("GET", f"/collections/{COLLECTION}", None),
        ("GET", f"/collections/{COLLECTION}/exists", None),
        ("GET", "/collections", None),
        ("GET", f"/collections/{COLLECTION}/snapshots", None),
        ("POST", f"/collections/{COLLECTION}/points/count", {"exact": True}),
    ):
        resp = httpx2.request(
            method, f"{base}{path}", headers=_headers(ro), json=body, timeout=10.0
        )
        assert resp.status_code == 200, (method, path, resp.status_code)


@pytest.mark.parametrize(
    ("method", "path", "body"),
    [
        ("PUT", "/collections/authz-new", {"vectors": {"size": 4, "distance": "Cosine"}}),
        ("PUT", f"/collections/{COLLECTION}/points", {"points": []}),
        ("POST", f"/collections/{COLLECTION}/points/delete", {"points": [1]}),
        (
            "POST",
            f"/collections/{COLLECTION}/points/payload",
            {"payload": {"x": 1}, "points": [1]},
        ),
        (
            "PUT",
            f"/collections/{COLLECTION}/index",
            {"field_name": "doc_id", "field_schema": "keyword"},
        ),
        ("POST", f"/collections/{COLLECTION}/snapshots", None),
        ("DELETE", f"/collections/{COLLECTION}", None),
    ],
)
def test_readonly_key_denied_mutations(auth_cluster, method, path, body):
    # A serving compromise or programming error cannot mutate the corpus.
    base, ro = _ro(auth_cluster)
    resp = httpx2.request(
        method, f"{base}{path}", headers=_headers(ro), json=body, timeout=10.0
    )
    assert resp.status_code == 403, (method, path, resp.status_code)


@pytest.mark.parametrize("key", ["wrong-key", ""])
def test_wrong_and_missing_keys_rejected(auth_cluster, key):
    base, _ = auth_cluster
    headers = _headers(key) if key else {"Content-Type": "application/json"}
    resp = httpx2.post(
        f"{base}/collections/{COLLECTION}/points/query",
        headers=headers,
        json={"query": VEC, "limit": 1},
        timeout=10.0,
    )
    assert resp.status_code == 401, resp.status_code
    resp = httpx2.put(
        f"{base}/collections/{COLLECTION}/points",
        headers=headers,
        json={"points": []},
        timeout=10.0,
    )
    assert resp.status_code == 401, resp.status_code


def test_write_key_ingests_and_serves_roundtrip(auth_cluster):
    base, keys = auth_cluster
    write = keys["QDRANT__SERVICE__API_KEY"]
    resp = httpx2.put(
        f"{base}/collections/roundtrip",
        headers=_headers(write),
        json={"vectors": {"size": 4, "distance": "Cosine"}},
        timeout=10.0,
    )
    assert resp.status_code == 200, resp.status_code
    resp = httpx2.put(
        f"{base}/collections/roundtrip/points",
        headers=_headers(write),
        json={"points": [{"id": 7, "vector": VEC}]},
        timeout=10.0,
    )
    assert resp.status_code == 200, resp.status_code
    ro = keys["QDRANT__SERVICE__READ_ONLY_API_KEY"]
    resp = httpx2.post(
        f"{base}/collections/roundtrip/points/query",
        headers=_headers(ro),
        json={"query": VEC, "limit": 1},
        timeout=10.0,
    )
    assert resp.status_code == 200, resp.status_code
    assert [p["id"] for p in resp.json()["result"]["points"]] == [7]


def test_rotation_rejects_old_keys_without_data_loss(tmp_path):
    # Chart-native rotation: delete the Secret; helm upgrade regenerates both keys.
    voldir = tmp_path / "qdrant-data"
    voldir.mkdir()
    voldir.chmod(0o777)
    old = _new_keys()
    base, cid = _start(old, volume=str(voldir))
    try:
        _seed(base, old["QDRANT__SERVICE__API_KEY"])
    finally:
        _stop(cid)
    new = _new_keys()
    base, cid = _start(new, volume=str(voldir))
    try:
        new_ro = new["QDRANT__SERVICE__READ_ONLY_API_KEY"]
        resp = httpx2.post(
            f"{base}/collections/{COLLECTION}/points/query",
            headers=_headers(new_ro),
            json={"query": VEC, "limit": 5},
            timeout=10.0,
        )
        assert resp.status_code == 200, resp.status_code
        assert sorted(p["id"] for p in resp.json()["result"]["points"]) == [1, 2]
        for stale in (
            old["QDRANT__SERVICE__API_KEY"],
            old["QDRANT__SERVICE__READ_ONLY_API_KEY"],
        ):
            resp = httpx2.post(
                f"{base}/collections/{COLLECTION}/points/query",
                headers=_headers(stale),
                json={"query": VEC, "limit": 1},
                timeout=10.0,
            )
            assert resp.status_code == 401, resp.status_code
    finally:
        _stop(cid)
