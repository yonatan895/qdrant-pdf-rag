"""Versioned immutable build binding, independent of representation and chunk IDs."""

from __future__ import annotations

import uuid
from collections.abc import Mapping
from dataclasses import dataclass

from mainframe_rag.ingest.catalog import decode_catalog_summary
from mainframe_rag.ingest.seal import decode_content_seal

# 2 made the content seal mandatory, 3 the source catalog; older receipts still serve.
BUILD_SCHEMA = 3
_SUPPORTED_SCHEMAS = (1, 2, BUILD_SCHEMA)

# A retirement tombstone (ingest/retirement.py) decides the phase whatever the aliases
# say; `retiring` is written while both immutable aliases still resolve. Neither is readable.
PHASE_RETIRING = "retiring"
PHASE_RETIRED = "retired"
RETIREMENT_PHASES = (PHASE_RETIRING, PHASE_RETIRED)
READABLE_PHASES = ("published", "retained")

# Whether THIS release's readers refuse a tombstoned build (agent/evidence.py); unless
# True, data disposal refuses `--execute`. Set in code with that reader, never from env,
# flag or file; deploy order: docs/ingest.md#data-disposal.
READERS_REFUSE_TOMBSTONED_BUILDS = True


def canonical_build_id(value: object) -> str:
    if not isinstance(value, str):
        raise TypeError("invalid build identity")
    parsed = uuid.UUID(value)
    if str(parsed) != value or parsed.int == 0:
        raise ValueError("invalid build identity")
    return value


def build_aliases(alias: str, build_id: str) -> tuple[str, str]:
    canonical_build_id(build_id)
    data = f"{alias}__build_{build_id}"
    return data, data + "__completions"


def is_build_alias(name: str) -> bool:
    """Recognize the private UUID namespace, not incidental corpus-name text."""
    logical, separator, identity = name.rpartition("__build_")
    if not logical or not separator:
        return False
    identity = identity.removesuffix("__completions")
    try:
        return str(uuid.UUID(identity)) == identity.lower()
    except ValueError:
        return False


@dataclass(frozen=True)
class BuildBinding:
    build_id: str
    alias: str
    physical: str
    gen_fp: str
    corpus_fp: str


class UnboundGenerationError(ValueError):
    """A generation with no build binding or aliases: an unsupported pre-build publication."""


def decode_build_binding(payload: dict, control: str) -> BuildBinding:
    """Decode a publication control record's build binding; raises
    UnboundGenerationError for a pre-build record, ValueError when invalid."""
    fields = {"build_schema", "build_id", "logical_alias", "data_collection"}
    if not fields.intersection(payload):
        if "content_seal" in payload:
            raise ValueError("content seal lacks build identity")
        raise UnboundGenerationError("publication record has no build binding: unsupported")
    if type(payload.get("build_schema")) is not int or payload["build_schema"] not in _SUPPORTED_SCHEMAS:
        raise ValueError("unsupported build schema")
    if (
        payload.get("record_type") != "publication-metadata"
        or payload.get("target_collection") != control
    ):
        raise ValueError("invalid build control binding")
    for key in ("logical_alias", "data_collection", "gen_fp", "corpus_fp"):
        if not isinstance(payload.get(key), str) or not payload[key].strip():
            raise ValueError("invalid build control fields")
    if payload["data_collection"] + "__completions" != control:
        raise ValueError("invalid build control pair")
    if payload["build_schema"] >= 2 and "content_seal" not in payload:
        raise ValueError("build lacks mandatory content seal")
    if "content_seal" in payload:
        decode_content_seal(payload["content_seal"])
    if payload["build_schema"] >= 3:
        decode_catalog_summary(payload.get("source_catalog"))
    elif "source_catalog" in payload:
        raise ValueError("source catalog requires build schema 3")
    return BuildBinding(
        canonical_build_id(payload.get("build_id")),
        payload["logical_alias"],
        payload["data_collection"],
        payload["gen_fp"],
        payload["corpus_fp"],
    )


def build_phase(
    binding: BuildBinding, aliases: Mapping[str, str], *, tombstone_state: str | None = None,
) -> str:
    """Infer sealed/published/retained from the aliases; `tombstone_state`, the build's
    own valid tombstone state when read, decides the phase before any alias."""
    if tombstone_state is not None:
        if tombstone_state not in RETIREMENT_PHASES:
            raise ValueError("invalid retirement state")
        return tombstone_state
    data, control = build_aliases(binding.alias, binding.build_id)
    if data not in aliases and control not in aliases:
        if aliases.get(binding.alias) == binding.physical:
            raise ValueError("serving build lacks its immutable aliases")
        return "sealed"
    if (
        aliases.get(data) != binding.physical
        or aliases.get(control) != binding.physical + "__completions"
    ):
        raise ValueError("inconsistent immutable build aliases")
    return "published" if aliases.get(binding.alias) == binding.physical else "retained"


def require_published_binding(
    binding: BuildBinding | None,
    configured: str,
    physical: str,
    aliases: Mapping[str, str],
) -> None:
    if binding is None:
        if any(
            is_build_alias(name) and target in (physical, physical + "__completions")
            for name, target in aliases.items()
        ):
            raise ValueError("immutable build aliases lack their control record")
        raise UnboundGenerationError("generation has no build binding: pre-build publications are unsupported")
    if binding.physical != physical or configured not in (binding.alias, physical):
        raise ValueError("build control names another logical or physical corpus")
    if build_phase(binding, aliases) not in READABLE_PHASES:
        raise ValueError("unpublished build cannot serve")
