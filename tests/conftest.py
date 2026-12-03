"""Shared fixtures: generate original test PDFs at runtime. Never commit PDFs."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest
from qdrant_client import models

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))
sys.path.insert(0, str(REPO_ROOT))


class _HermeticAsyncQdrant:
    """Empty store: the lifespan reads the manifest at startup, so unit tests never hit a sim.
    Tests needing a verdict patch AsyncQdrantClient themselves (fixtures apply first)."""

    def __init__(self, *a, **k):
        pass

    async def retrieve(self, *a, **k):
        return []

    async def scroll(self, *a, **k):
        return ([], None)

    def close(self):
        pass


@pytest.fixture(autouse=True)
def _hermetic_qdrant_client(monkeypatch, request):
    if request.node.get_closest_marker("integration"):
        return
    monkeypatch.setattr("qdrant_client.AsyncQdrantClient", _HermeticAsyncQdrant)


@pytest.fixture(autouse=True)
def _private_colab_assignment_lock(request, tmp_path_factory, monkeypatch):
    # Per-test lock dir (subprocesses inherit it): never contend for the host-wide /tmp lock.
    if not request.module.__name__.rsplit(".", 1)[-1].startswith("test_colab"):
        return
    monkeypatch.setenv("COLAB_ASSIGNMENT_LOCK_DIR", str(tmp_path_factory.mktemp("colab-lock") / "assignment"))


@pytest.fixture(scope="session")
def synthetic_pdf(tmp_path_factory) -> Path:
    from scripts.make_synthetic_pdf import build

    out = tmp_path_factory.mktemp("ibm_shape") / "SA22-0000-00_outline.pdf"
    build(out)
    return out


@pytest.fixture(scope="session")
def plain_pdf(tmp_path_factory) -> Path:
    from scripts.make_synthetic_pdf import build_plain

    out = tmp_path_factory.mktemp("plain") / "widget-guide.pdf"
    build_plain(out)
    return out


@pytest.fixture(scope="session")
def jcl_pdf(tmp_path_factory) -> Path:
    from scripts.make_synthetic_pdf import build_jcl

    out = tmp_path_factory.mktemp("jcl") / "SA22-8004-00_smpjcl.pdf"
    build_jcl(out)
    return out


@pytest.fixture(scope="session")
def rexx_pdf(tmp_path_factory) -> Path:
    from scripts.make_synthetic_pdf import build_rexx

    out = tmp_path_factory.mktemp("rexx") / "SA22-8005-00_smprexx.pdf"
    build_rexx(out)
    return out


# Aliases of the tests.fakes doubles for suites that import them from conftest.

from tests.fakes import (  # noqa: F401
    EmbedderFake as FakeEmbedder,
)
from tests.fakes import (  # noqa: F401
    PromotingRerankerFake as PromotingReranker,
)
from tests.fakes import (  # noqa: F401
    QdrantFake as FakeQdrant,
)
from tests.fakes import (  # noqa: F401
    RerankerFake as MockReranker,
)
from tests.fakes import (  # noqa: F401
    make_hit as _make_hit,
)
from tests.fakes import (
    make_point as _point,
)


def _typed_point(pid: str, chunk_type: str, page: str, score: float = 1.0) -> models.ScoredPoint:
    """_point with its own chunk_type/page, so diversify does not collapse the pool."""
    base = _point(pid, score)
    payload = dict(base.payload or {})
    payload["chunk_type"] = chunk_type
    payload["page_label"] = page
    return base.model_copy(update={"payload": payload})


@pytest.fixture
def servable_representation_gate(monkeypatch):
    """Servable gate for TestClient tests; request it before the client fixture so the lifespan
    keeps it (a real gate 503s against the hermetic double). Not autouse: pure tests never
    import the serving app."""
    from mainframe_rag.agent import app as app_mod
    from tests.fakes import ServingGateFake

    monkeypatch.setattr(app_mod, "serving_gate", ServingGateFake())
    yield
