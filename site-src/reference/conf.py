"""Sphinx configuration for the mainframe_rag API reference.

Docs-only: Sphinx is installed from site-src/reference/requirements.docs.lock.txt
and never from a product lock. The package is imported from the checked-out
source tree; third-party runtime dependencies are mocked so the build needs
nothing but Sphinx and cannot reach Qdrant, models or secrets.
"""

import logging
import os
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[1]
sys.path.insert(0, str(REPO / "src"))

project = "mainframe_rag API reference"
author = "mainframe-rag contributors"
copyright = "Apache-2.0"
language = "en"

extensions = [
    "sphinx.ext.apidoc",
    "sphinx.ext.autodoc",
    "sphinx.ext.napoleon",
    "sphinx.ext.viewcode",
]

# Module stubs are generated at build time from src/, so they cannot drift.
apidoc_modules = [
    {
        "path": str(REPO / "src" / "mainframe_rag"),
        "destination": "api",
        "exclude_patterns": ["**/__main__.py"],
        "max_depth": 2,
        "separate_modules": True,
        "module_first": True,
    },
]

autodoc_default_options = {
    "members": True,
    "undoc-members": False,
    "show-inheritance": True,
}
autodoc_member_order = "bysource"
# viewcode would list mocked third-party modules and link to pages it never writes.
viewcode_follow_imported_members = False

# Third-party runtime dependencies: mocked, never imported.
autodoc_mock_imports = [
    "anyio",
    "fastapi",
    "fastembed",
    "httpx2",
    "jwt",
    "opentelemetry",
    "prometheus_client",
    "pydantic",
    "pydantic_core",
    "pydantic_settings",
    "pymupdf",
    "qdrant_client",
    "starlette",
    "uvicorn",
    "yaml",
]

exclude_patterns = ["_build"]
html_theme = "furo"
html_title = "mainframe_rag API reference"
html_show_sourcelink = False


def _build_commit():
    """The commit this reference is built from: set by scripts/build_reference.sh,
    else read from git. A build that cannot name its commit fails."""
    commit = os.environ.get("SITE_COMMIT", "")
    if not commit:
        commit = subprocess.run(
            ["git", "-C", str(REPO), "rev-parse", "HEAD"], check=True, capture_output=True, text=True
        ).stdout.strip()
    return commit


_COMMIT = _build_commit()
rst_epilog = f"""
.. |build_commit| replace:: ``{_COMMIT[:12]}``
.. _build_commit: https://github.com/yonatan895/qdrant-pdf-rag/tree/{_COMMIT}
"""

# The project site's look, within Furo's own options: system font stacks, the
# site's one accent colour and surfaces, in both themes. Furo stores the reader's
# theme choice under the same key as the site's switch.
_FONT = 'system-ui, -apple-system, "Segoe UI", Roboto, "Noto Sans", "Liberation Sans", Arial, sans-serif'
_MONO = 'ui-monospace, "SFMono-Regular", "Cascadia Mono", "Segoe UI Mono", Menlo, Consolas, "Liberation Mono", monospace'
# The sidebar's brand links back to the project site (_templates/sidebar/brand.html).
templates_path = ["_templates"]
html_static_path = ["_static"]
html_css_files = ["site-overrides.css"]
html_theme_options = {
    "light_css_variables": {
        "font-stack": _FONT,
        "font-stack--monospace": _MONO,
        "color-brand-primary": "#0a58a8",
        "color-brand-content": "#0a58a8",
        "color-background-primary": "#ffffff",
        "color-background-secondary": "#f5f7fa",
        "color-foreground-primary": "#16191d",
        "color-foreground-secondary": "#4b5563",
    },
    "dark_css_variables": {
        "color-brand-primary": "#7ab4ff",
        "color-brand-content": "#7ab4ff",
        "color-background-primary": "#0f1216",
        "color-background-secondary": "#161a20",
        "color-foreground-primary": "#e5e8ec",
        "color-foreground-secondary": "#a3acb9",
    },
}

# Docstrings in this package are plain prose, not reStructuredText, so docutils
# reports markup findings on text that is correct as written. Source files are
# protected (some modules' bytes are the ingest rules version), so these are
# filtered here rather than edited. Real failures stay fatal under -W: import
# errors (autodoc.import_object), unresolved toctree entries and broken
# references to documented objects. Two ambiguous cross-references are dropped
# by exact-message filters below (``type`` between CoreToken.type and
# CoreFinal.type; ``Tool``, the name of both the gateways' tool record and the
# page-image arm's run record, where a signature outside either module names
# it), so ``ref.python`` stays fatal for every other broken reference.
suppress_warnings = ["docutils"]


# Missing Python cross-references only warn when nitpicky. Turn that on so a
# broken reference to this package fails -W, and ignore targets that cannot be
# resolved offline: everything outside mainframe_rag (no intersphinx, so the
# stdlib and mocked third-party types have no inventory) and private
# (underscore) names that are intentionally not documented.
nitpicky = True
nitpick_ignore_regex = [
    (r"py:.*", r"(?!mainframe_rag\.).*"),
    (r"py:.*", r".*\._.*"),
]


def _skip_mock_artifacts(app, what, name, obj, skip, options):
    """Skip raw classmethod objects.

    With pydantic mocked, ``@field_validator`` (stacked over ``@classmethod``)
    leaves an uncallable classmethod object on the class, for which autodoc
    cannot build a signature. Validators are implementation detail.
    """
    if isinstance(obj, classmethod):
        return True
    return skip


_KNOWN_AMBIGUOUS = (
    "more than one target found for cross-reference 'type': "
    "mainframe_rag.agent.answer_core.CoreToken.type, "
    "mainframe_rag.agent.answer_core.CoreFinal.type",
    "more than one target found for cross-reference 'Tool': "
    "mainframe_rag.eval.page_image_arm.Tool, "
    "mainframe_rag.gateways.common.Tool",
)


class _DropKnownAmbiguity(logging.Filter):
    def filter(self, record):
        message = record.getMessage()
        return not any(known in message for known in _KNOWN_AMBIGUOUS)


def _install_filter(app):
    # Handlers (not the logger) carry Sphinx's -W counting; put ours first.
    for handler in logging.getLogger("sphinx").handlers:
        handler.addFilter(_DropKnownAmbiguity())
        handler.filters.insert(0, handler.filters.pop())


def _unlink_problematic(app, doctree, docname):
    """Docstring markup docutils cannot read (a bare ``*`` in prose) becomes a
    problematic node linking to its system message. Those messages are
    suppressed above, so the link would dangle: keep the text, drop the link."""
    from docutils import nodes

    for node in list(doctree.findall(nodes.problematic)):
        node.replace_self(nodes.inline(node.rawsource, node.astext(), ids=list(node["ids"])))


def setup(app):
    app.connect("autodoc-skip-member", _skip_mock_artifacts)
    app.connect("builder-inited", _install_filter)
    app.connect("doctree-resolved", _unlink_problematic)
