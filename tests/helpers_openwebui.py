"""The docs Pipe and the rating Action, loaded from their one copy in the chart.

Open WebUI runs each file as a standalone module and the chart directory is not a package,
so tests load them by path, once: every test that uses a file shares one module object."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from types import ModuleType

OPENWEBUI_FILES = Path(__file__).resolve().parents[1] / "charts" / "mainframe-rag" / "files" / "openwebui"


def _load(name: str) -> ModuleType:
    key = f"mfr_chart_openwebui_{name}"
    if key in sys.modules:
        return sys.modules[key]
    spec = importlib.util.spec_from_file_location(key, OPENWEBUI_FILES / f"{name}.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[key] = module
    spec.loader.exec_module(module)
    return module


docs_pipe = _load("docs_pipe")
rating_action = _load("rating_action")
