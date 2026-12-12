"""Environment configuration from env / airgap.env (docs/agent.md, settings catalog).

Fail fast: DENSE_DIM before vLLM-mode Qdrant/embed calls, EMBED_MODEL/EMBED_BASE_URL before
vLLM embeddings, LLM_MODEL_REASONING before /v1/answer. EMBED_MODE=hash is CI/dev only.
"""

import contextlib
import os
import re
from collections.abc import Mapping
from pathlib import Path
from types import MappingProxyType
from typing import Annotated, Literal, get_args, get_origin
from urllib.parse import urlsplit

import httpx2
from opentelemetry import propagate
from pydantic import (
    Field,
    TypeAdapter,
    ValidationInfo,
    ValidatorFunctionWrapHandler,
    field_validator,
    model_validator,
)
from pydantic_settings import BaseSettings, SettingsConfigDict

from mainframe_rag.model_args import EffortTransport, ModelRequestArgs, parse_body_fields
from mainframe_rag.retrieve.hebrew import DEFAULT_PREFIXES as HEBREW_DEFAULT_PREFIXES
from mainframe_rag.retrieve.hebrew import PREFIX_LIST_PATTERN as HEBREW_PREFIX_LIST_PATTERN
from mainframe_rag.retrieve.screen import HEBREW_TRAPS_DEFAULT

# Fixed hash-embedder dimension so CI never depends on the site's DENSE_DIM.
HASH_EMBED_DIM = 256

# Qdrant closes idle keep-alive sockets after 5 s (pinned v1.19.2 default, measured
# 4.5-5.0 s); the client expires them earlier so it never reuses a closed socket.
QDRANT_SERVER_KEEPALIVE_S = 5.0
QDRANT_CLIENT_KEEPALIVE_EXPIRY_S = 2.0


def qdrant_pool_limits(url: str) -> httpx2.Limits:
    """Sync Qdrant client limits: qdrant-client's defaults (no keep-alive on loopback,
    100/20 elsewhere) with idle expiry QDRANT_CLIENT_KEEPALIVE_EXPIRY_S."""
    if urlsplit(url).hostname in ("localhost", "127.0.0.1"):
        return httpx2.Limits(
            max_connections=None,
            max_keepalive_connections=0,
            keepalive_expiry=QDRANT_CLIENT_KEEPALIVE_EXPIRY_S,
        )
    return httpx2.Limits(
        max_connections=100,
        max_keepalive_connections=20,
        keepalive_expiry=QDRANT_CLIENT_KEEPALIVE_EXPIRY_S,
    )

# Ascending effort vocabulary; LLM_REASONING_EFFORTS declares the served subset.
ReasoningEffort = Literal["low", "medium", "high", "xhigh"]
REASONING_EFFORTS: tuple[ReasoningEffort, ...] = get_args(ReasoningEffort)
# The closed table of tools the tool-research stage can offer and the source each belongs to
# (ADR-0017 D3); the stage's own table (answer_tools.SOURCE_TOOLS) is this one. Start-up guards
# are per source, so a tool of a source that has them is covered by them. A new name is a new
# decision record.
TOOL_RESEARCH_TOOL_SOURCES: Mapping[str, str] = MappingProxyType(
    {"dataset_read": "zos", "manuals_search": "manuals", "splunk_search": "splunk",
     "read_file": "gitlab", "read_job_log": "gitlab"}
)
TOOL_RESEARCH_TOOL_NAMES: tuple[str, ...] = tuple(TOOL_RESEARCH_TOOL_SOURCES)
# The tools the site qualification command has scenarios for (ADR-0017 D8, D10): only these may
# be listed. Equal to the tools the command's rows name, and to the mapper's copy (test-pinned).
TOOL_RESEARCH_QUALIFIED_TOOLS: tuple[str, ...] = (
    "dataset_read", "manuals_search", "splunk_search", "read_file", "read_job_log")
# Exclusive ceiling of the mode's operation deadline (ADR-0017 D6, interim rule): it stays
# strictly below the route timeout (chart route.timeoutSeconds; test-pinned).
TOOL_RESEARCH_DEADLINE_CEILING_S: float = 300.0
# With the paced check recorded the interim rule is lifted (decided 2026-12-10) and the bound
# is the route timeout's; the agent never sees the route, so it holds the route's own ceiling
# (chart route.timeoutSeconds, ROUTE_TIMEOUT_S: at most 3600). Validate, deploy and the chart
# hold the deadline below the route itself.
TOOL_RESEARCH_DEADLINE_LIFTED_CEILING_S: float = 3600.0
_TOOL_RESEARCH_DEADLINE_LIFTED: TypeAdapter[float] = TypeAdapter(
    Annotated[float, Field(ge=0.0, lt=TOOL_RESEARCH_DEADLINE_LIFTED_CEILING_S, allow_inf_nan=False)]
)
CHAT_IMAGE_TYPES: tuple[str, ...] = ("png", "jpeg", "webp", "gif")
# Symbolic depth resolved per deployment, so a client never hard-codes an effort.
ReasoningDepth = Literal["quick", "standard", "thorough"]
# Prompt-count sources, see Settings.llm_token_count_source.
TokenCountSource = Literal["tokenize", "completion_usage", "auto", "estimate"]
TOKEN_COUNT_SOURCES: tuple[TokenCountSource, ...] = get_args(TokenCountSource)
# Dense quantization a new data generation is created with (docs/ingest.md section 8).
DenseQuantization = Literal["scalar_int8", "turboquant_bits4"]
DENSE_REUSE_NOT_BUILT = "INGEST_DENSE_REUSE=reuse is not available in this release: set fresh or report"
# The air-gap mapper refuses the same pair with this text (a test pins both).
CHAT_FOLLOWUP_MODES_CONFLICT = (
    "CHAT_CONDENSE_ENABLED and CHAT_FOLLOWUP_ANCHOR_ENABLED are mutually exclusive; enable at most one"
)


_CGROUP_ROOT = Path("/sys/fs/cgroup")
_PROC_CGROUP = Path("/proc/self/cgroup")


def _quota_v2(cpu_max: Path) -> float | None:
    """`cpu.max` is "<quota> <period>"; quota "max" means none."""
    try:
        quota, period = cpu_max.read_text().split()
        if quota == "max":
            return None
        quota_us, period_us = int(quota), int(period)
    except (OSError, ValueError):
        return None
    return quota_us / period_us if quota_us > 0 and period_us > 0 else None


def _cgroup_cpu_quota(root: Path, proc_cgroup: Path) -> float | None:
    """CPUs granted by the tightest cgroup quota (v2 cpu.max from the own cgroup up to the
    root, since a parent's quota binds; else v1 cfs), or None."""
    own = "/"
    with contextlib.suppress(OSError):
        own = next(
            (l[3:] for l in proc_cgroup.read_text().splitlines() if l.startswith("0::")), "/"
        )
    node = root / own.strip("/")
    quotas = []
    for directory in (node, *node.parents):
        quota = _quota_v2(directory / "cpu.max")
        if quota is not None:
            quotas.append(quota)
        if directory == root:
            break
    if quotas:
        return min(quotas)
    try:
        quota_us = int((root / "cpu" / "cpu.cfs_quota_us").read_text())
        period_us = int((root / "cpu" / "cpu.cfs_period_us").read_text())
    except (OSError, ValueError):
        return None
    return quota_us / period_us if quota_us > 0 and period_us > 0 else None


def available_cpus(cgroup_root: Path | None = None, proc_cgroup: Path | None = None) -> int:
    """CPUs usable: min of affinity mask and cgroup quota, rounded down, at least 1."""
    cpus = os.process_cpu_count() or 2
    quota = _cgroup_cpu_quota(
        _CGROUP_ROOT if cgroup_root is None else cgroup_root,
        _PROC_CGROUP if proc_cgroup is None else proc_cgroup,
    )
    if quota is not None:
        cpus = min(cpus, int(quota))
    return max(1, cpus)


def bearer_auth_headers(api_key: str | None) -> dict[str, str]:
    """Outbound model headers: Bearer key (stripped; none when blank) plus W3C trace
    context from the active span, injected fail-open. Values must never reach logs."""
    headers: dict[str, str] = {}
    if api_key and api_key.strip():
        headers["Authorization"] = f"Bearer {api_key.strip()}"
    with contextlib.suppress(Exception):
        propagate.inject(headers)
    return headers


def new_http_client(timeout: float, connect_retries: int) -> httpx2.Client:
    """Outbound model client; transport retries are connect-only, so a POST is never re-sent."""
    return httpx2.Client(
        timeout=timeout,
        transport=httpx2.HTTPTransport(retries=connect_retries),
    )



# The names the read-whole stage takes (docs/agent.md#read-whole), restated by
# scripts/airgap/tunables.py. A document id is letters and digits joined by single - _ or .
# (a text document's or converted library's file stem); a member is a PDS member name. A
# library is named by its document id; a companion is a text document's id or LIBRARY(MEMBER).
READ_WHOLE_DOC_ID = r"[A-Za-z0-9]+(?:[-_.][A-Za-z0-9]+)*"
# Characters of one document id in the name keys, checked per name: the chart's pattern
# engine refuses nested repeats whose maximum counts multiply past 1000 (128 x 64 would).
READ_WHOLE_DOC_ID_MAX_CHARS = 128
READ_WHOLE_MEMBER = r"[A-Z@#$][A-Z0-9@#$]{0,7}"
READ_WHOLE_MAX_LIBRARIES = 64
READ_WHOLE_MAX_COMPANIONS = 16


def read_whole_names_pattern(name: str, most: int) -> str:
    """One to `most` comma-separated names, each matching `name`."""
    return f"(?:{name})(?:,(?:{name})){{0,{most - 1}}}"


READ_WHOLE_NAME_RULES: dict[str, tuple[re.Pattern[str], int]] = {
    "read_whole_libraries": (
        re.compile(read_whole_names_pattern(READ_WHOLE_DOC_ID, READ_WHOLE_MAX_LIBRARIES)),
        READ_WHOLE_MAX_LIBRARIES),
    "read_whole_companions": (
        re.compile(read_whole_names_pattern(
            rf"{READ_WHOLE_DOC_ID}(?:\({READ_WHOLE_MEMBER}\))?", READ_WHOLE_MAX_COMPANIONS)),
        READ_WHOLE_MAX_COMPANIONS),
}


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        hide_input_in_errors=True,
    )

    # Qdrant
    qdrant_url: str = "http://localhost:6333"
    qdrant_api_key: str | None = None
    qdrant_collection: str = "mainframe_manuals"
    # Container-internal snapshot dir the harness restores file:// pins from.
    qdrant_snapshots_dir: str = "/qdrant/snapshots"
    # Query vs ingest-upsert timeouts, whole seconds (qdrant-client types timeout as int).
    qdrant_timeout_s: int = 30
    qdrant_ingest_timeout_s: int = 120
    # Shard/replication/write-consistency for created collections; None = server default,
    # never reconstructed from pod count. Shards are fixed at creation (no resharding).
    qdrant_shard_number: int | None = Field(default=None, ge=1)
    qdrant_replication_factor: int | None = Field(default=None, ge=1)
    qdrant_write_consistency_factor: int | None = Field(default=None, ge=1)
    # Comma-separated direct peer REST URLs for the placement gate; a load-balanced
    # QDRANT_URL cannot certify peer identity. None = unconfigured.
    qdrant_peer_urls: str | None = None

    # Embeddings: "vllm" (prod, OpenAI-compatible) or "hash" (CI/dev only).
    embed_mode: str = "vllm"
    embed_base_url: str | None = None
    embed_model: str | None = None
    # Dense-embed gateway key via secretKeyRef; unset keeps the keyless shape. Never logged.
    embed_api_key: str | None = None
    # Qwen3-Embedding-8B; a mismatch fails closed (gateway probe, Qdrant, manifest).
    dense_dim: int | None = 4096
    embed_timeout_s: float = 60.0
    # Per-POST embed bounds, separate from batch_size: at the site 128 chunks outlived the
    # gateway's 95 s cut while 16 took ~5 s. An oversize input goes alone, never truncated.
    embed_request_max_chars: int = Field(default=48_000, ge=1_000, le=1_000_000)
    embed_request_max_inputs: int = Field(default=16, ge=1, le=256)
    # Dense embed requests one call keeps in flight; 1 sends them one at a time. An ingest
    # worker's endpoint load is this many requests (docs/ingest.md "Request bound").
    embed_request_streams: int = Field(default=1, ge=1, le=16)
    # Operator-attested immutable model revision (the gateway shows only aliases); empty is
    # unattested and refused by vllm-mode ingest and serving. Never logged.
    embed_model_revision: str = ""

    @field_validator("embed_mode")
    @classmethod
    def _normalize_embed_mode(cls, v: str) -> str:
        return v.strip().lower()

    # Reasoning LLM (LiteLLM / vLLM)
    llm_base_url: str | None = None
    llm_model_reasoning: str | None = None
    # Reasoning gateway key; unset keeps the keyless shape. Never logged.
    llm_api_key: str | None = None
    # Long because /v1/answer never retries.
    answer_timeout_s: float = 300.0
    # Excerpt caps fit one whole chunk (3500 + <=500 prefix), so a higher excerpt cap changes
    # nothing; context caps are the no-tokenizer fallback for 8 excerpts, their ceiling above
    # what the widest hit limits can pack.
    prompt_max_context_chars: int = Field(default=32000, ge=1000, le=2_000_000)
    prompt_max_context_chars_complex: int = Field(default=32000, ge=1000, le=2_000_000)
    prompt_max_chunk_chars: int = Field(default=4000, ge=500, le=10000)
    prompt_max_chunk_chars_complex: int = Field(default=4000, ge=300, le=5000)
    # query_max_chars refuses (422) longer /v1/search queries and product/version fields;
    # answer/chat search a longer message via a derived query. splunk_context truncates.
    query_max_chars: int = Field(default=2000, ge=200, le=20000)
    splunk_context_max_chars: int = Field(default=4000, ge=500, le=200_000)
    # "stable_cache" puts the static instruction block first for vLLM prefix reuse.
    prompt_order: Literal["retrieval", "stable_cache"] = Field(default="retrieval")
    # JCL/REXX/HLASM/C coding requests take the complex path and coding prompt extension.
    answer_coding_mode_enabled: bool = True
    # SPL requests take the complex path and SPL extension (wins over coding mode); off
    # pending prompt sign-off.
    answer_spl_mode_enabled: bool = False

    # Query-side prefix for asymmetric embedders; ingest chunks embed raw.
    dense_query_prefix: str = Field(
        default="Instruct: Given a web search query, retrieve relevant passages that answer the query\nQuery: "
    )

    # Glossary acronym expansion (retrieve/acronyms_v1.json); identifier-heavy queries bypass.
    acronym_expansion_enabled: bool = False

    # Hebrew prefix variants on the sparse query (retrieve/hebrew.py, docs/retrieval.md
    # section 7b): off by default; the list is the measured one, the ceiling bounds added terms.
    query_hebrew_prefix_variants_enabled: bool = False
    query_hebrew_prefixes: str = Field(
        default=",".join(HEBREW_DEFAULT_PREFIXES),
        pattern=HEBREW_PREFIX_LIST_PATTERN,
    )
    query_hebrew_variant_max_terms: int = Field(default=1024, ge=1, le=4096)
    # Hebrew comparison and complexity words (retrieve/split.py, agent/answer.py; docs/retrieval.md
    # section 3b, docs/agent.md#query-complexity), read with the prefix list above, and the
    # English-decline line for a Hebrew question (agent/answer.py): off by default.
    query_hebrew_markers_enabled: bool = False
    # Hebrew trap shapes in the injection screen (retrieve/screen.py, docs/retrieval.md section 5):
    # read from the settings each caller of the screen holds (every caller passes its request's).
    query_hebrew_trap_screen_enabled: bool = HEBREW_TRAPS_DEFAULT
    # Dotted data set names as a phrase on stored text (retrieve/name_phrase.py, docs/retrieval.md
    # section 7c), and the full-text index ingest builds for it (ingest/qdrant_io.py).
    retrieve_name_phrase_enabled: bool = False
    # The phrase request's own time limit; on expiry the search is the ordinary one.
    retrieve_name_phrase_timeout_ms: int = Field(default=2000, ge=100, le=10000)
    ingest_text_phrase_index_enabled: bool = False
    # Where-used by exact name (retrieve/name_sweep.py, docs/retrieval.md section 7d): the
    # agent's POST /v1/where-used exists only while this is on; the ceilings bound one sweep
    # (the chunk ceiling also bounds the response: up to about 3.6 KB a chunk, 18 MB at 5000).
    name_sweep_enabled: bool = False
    name_sweep_max_chunks: int = Field(default=2000, ge=1, le=5000)
    name_sweep_max_pages: int = Field(default=16, ge=1, le=200)
    name_sweep_timeout_s: float = Field(default=10.0, gt=0.0, le=120.0)

    # Comparative split on (holdout 2026-09-12: comparative r@1 0.286->0.429); diagnostic
    # dual-path off (class MRR 0.655->0.643). Every leg shares the original query's filter.
    comparative_split_enabled: bool = True
    diagnostic_dualpath_enabled: bool = False

    # RRF fusion; k 60 measured 2026-10-21: r@1 0.658->0.702, r@5 0.930->0.956.
    rrf_k: int = Field(default=60, ge=1, le=100)
    # Dense search params, None = server default (docs/records/2026-10-22-search-params.md):
    # ef 128 pins the effective default; rescore x2 lifts overlap@8 0.984->1.000 for ~1 ms.
    dense_hnsw_ef: int | None = Field(default=128, ge=1, le=4096)
    dense_quant_rescore: bool | None = True
    dense_quant_oversampling: float | None = Field(default=2.0, ge=1.0, le=10.0)
    rrf_weight_dense_nl: float = Field(default=1.0, gt=0.0, le=10.0)
    rrf_weight_sparse_nl: float = Field(default=1.0, gt=0.0, le=10.0)
    rrf_weight_dense_identifier: float = Field(default=1.0, gt=0.0, le=10.0)
    rrf_weight_sparse_identifier: float = Field(default=3.0, gt=0.0, le=10.0)
    # BM25 multiplier per syntax/table chunk in rrf_fuse; 1.0 = none, changes need an eval.
    rrf_sparse_boost_syntax: float = Field(default=1.0, gt=0.0, le=10.0)
    rrf_sparse_boost_table: float = Field(default=1.0, gt=0.0, le=10.0)
    retrieve_max_chunks_per_page: int = Field(default=1, ge=1, le=10)
    # Chunks kept per manual in every retrieval.
    retrieve_max_chunks_per_doc: int = Field(default=5, ge=1, le=10)
    # Hits per answer retrieval (/v1/search keeps its limit). The ceiling is what one retrieval
    # can return: 80 without rerank (40 dense, 40 sparse), rerank_candidates (<= 100) with it.
    answer_hit_limit: int = Field(default=16, ge=1, le=100)
    # One lowest-effort call picks the answer's hits from a wider retrieval (docs/agent.md).
    answer_select_enabled: bool = True
    answer_select_candidates: int = Field(default=40, ge=2, le=100)
    # Seconds an ordinary turn's selection call may take before the turn packs the failure
    # order (reason "timeout"); 0 is no bound of the stage's own (answer_timeout_s and the
    # request deadline, as before). A research turn's call takes the smaller of this and its
    # stage budget (docs/agent.md#candidate-selection).
    answer_select_timeout_s: int = Field(default=0, ge=0, le=299)
    # Append hits' reading-order neighbours within two pages: per-turn budget, per-hit cap.
    answer_expand_enabled: bool = True
    answer_expand_budget: int = Field(default=16, ge=0, le=128)
    answer_expand_per_hit: int = Field(default=4, ge=1, le=16)
    # Reading window (docs/agent.md#reading-window), inside neighbour expansion: a hit whose
    # document stores reading_position on every point gets the chunks within
    # answer_window_per_side positions either side instead of the page-limited walk, at most
    # answer_window_budget per turn; packing drops the farthest first when the prompt is full.
    answer_window_enabled: bool = False
    answer_window_per_side: int = Field(default=8, ge=1, le=32)
    answer_window_budget: int = Field(default=256, ge=0, le=1024)
    # Only the first answer_window_hits hits, in the order packing labels them, get a window; the
    # rest keep the walk. At or above the number of hits, every hit; 100 is answer_hit_limit's ceiling.
    answer_window_hits: int = Field(default=8, ge=1, le=100)
    # A chat answer citing a document with a stored header ends with one code-written currency
    # line per such document: its version, owner and status (docs/agent.md#the-currency-line).
    # Off: no header field is read and nothing changes.
    answer_currency_line_enabled: bool = False
    # One exact lookup per distinct identifier of a long pasted message, after the ordinary
    # retrieval (docs/agent.md#long-messages): at most _max lookups, _concurrency at a time,
    # within _budget_s; appended hits under the _packed_excerpts cap. Off: no lookup, no line.
    identifier_lookups_enabled: bool = False
    identifier_lookups_max: int = Field(default=24, ge=1, le=64)
    identifier_lookups_concurrency: int = Field(default=4, ge=1, le=16)
    identifier_lookups_budget_s: float = Field(default=10.0, gt=0.0, le=60.0, allow_inf_nan=False)
    identifier_lookups_packed_excerpts: int = Field(default=32, ge=1, le=64)
    # Read whole (docs/agent.md#read-whole): after expansion, each text document or library
    # member a hit is from is packed whole, by document rank, while _token_budget lasts; at
    # most _max_documents of them, each of at most _max_chunks chunks fetched _page_size at a
    # time, the stage within _budget_s. _libraries names the converted libraries (doc ids);
    # _companions names what is read with any member read whole. Off: no read, no line.
    read_whole_enabled: bool = False
    read_whole_token_budget: int = Field(default=65536, ge=1024, le=786432)
    read_whole_max_documents: int = Field(default=4, ge=1, le=16)
    read_whole_max_chunks: int = Field(default=256, ge=1, le=1024)
    read_whole_page_size: int = Field(default=64, ge=8, le=256)
    read_whole_budget_s: float = Field(default=10.0, gt=0.0, le=60.0, allow_inf_nan=False)
    read_whole_libraries: str = ""
    read_whole_companions: str = ""
    # Bounded follow-up search loop (ADR-0013); off refuses the field with 422. Enabling
    # needs request_deadline_s > stage budget + one search overrun.
    research_mode_enabled: bool = False
    # A round makes at most one search, so the search ceiling is the round ceiling plus one.
    research_max_rounds: int = Field(default=2, ge=1, le=6)
    research_max_searches: int = Field(default=3, ge=1, le=7)
    research_stage_budget_s: float = Field(default=30.0, gt=0.0, le=900.0, allow_inf_nan=False)
    research_max_packed_excerpts: int = Field(default=24, ge=1, le=256)
    research_plan_max_excerpts: int = Field(default=16, ge=1, le=64)
    # 4000 shows a whole chunk (3500 + <=500 prefix).
    research_plan_excerpt_chars: int = Field(default=2000, ge=100, le=4000)
    research_plan_max_tokens: int = Field(default=8192, ge=32, le=32768)
    # A research turn keeps candidate selection (when answer_select_enabled is on) instead of
    # bypassing it; the selection call then spends research_stage_budget_s (ADR-0013 D1, as
    # amended). Off: research turns bypass selection as before.
    research_select_enabled: bool = False
    # Chat streams that are not tool research (ADR-0017 D6): closed-vocabulary progress frames
    # as each step starts and ends; off, such a stream carries none. Every chat stream has the
    # keepalive comments whatever this says, and a tool-research stream states its steps by its
    # own mode switch.
    chat_stream_progress_enabled: bool = False
    # State of play (docs/agent.md#state-of-play): one model call over the chat the request
    # carries; off refuses the field with 422. The cap is the draft's output tokens beyond the
    # thinking reserve. The strip key lets a chat that read from z/OS be summarised with each
    # reading's answer replaced by a name-and-time line (ADR-0012, amended 2026-12-10).
    state_of_play_enabled: bool = False
    state_of_play_max_tokens: int = Field(default=900, ge=32, le=16384)
    state_of_play_zos_strip_enabled: bool = False
    # Bounded model-directed read stage (ADR-0017); off refuses the field with 422. A tool
    # runs only when the operator lists it here (comma-separated; closed set, see
    # TOOL_RESEARCH_TOOL_NAMES) and, for a z/OS tool, the bridge registers it. The limits can
    # only lower the ceilings in agent/answer_tools.py, and their ranges are those ceilings.
    tool_research_enabled: bool = False
    tool_research_tools: str = ""
    # The secret of the docs Pipe's tool-research entry (ADR-0017 D4): a mode request needs it
    # (32+ of A-Za-z0-9_-) plus an audit tag, whether or not z/OS reads are on. Never logged.
    tool_research_entry_secret: str | None = None
    tool_research_max_steps: int = Field(default=6, ge=1, le=12)
    tool_research_max_zos_calls: int = Field(default=2, ge=1, le=6)
    # Model-written manuals searches per answer, apart from the first retrieval.
    tool_research_max_searches: int = Field(default=2, ge=1, le=4)
    tool_research_stage_budget_s: float = Field(default=20.0, gt=0.0, le=900.0, allow_inf_nan=False)
    # Time kept for the one answer call after the stage: start-up counts it, and at run
    # time no wait of the stage runs into it (answer_tools.time_before_reserve).
    tool_research_answer_reserve_s: float = Field(
        default=232.0, ge=0.0, le=3600.0, allow_inf_nan=False
    )
    tool_research_plan_max_tokens: int = Field(default=8192, ge=32, le=32768)
    # The Splunk tool (ADR-0017 D3, D4): the agent is a second caller of the Splunk gateway, at
    # this URL with its own secret (32+ of A-Za-z0-9_-, never Open WebUI's), and waits for one
    # search at most this long. Both are required while splunk_search is listed; never logged.
    tool_research_splunk_url: str | None = None
    tool_research_splunk_secret: str | None = None
    tool_research_max_splunk_calls: int = Field(default=2, ge=1, le=2)
    tool_research_splunk_timeout_s: float = Field(default=60.0, ge=5.0, le=120.0, allow_inf_nan=False)
    # ADR-0017 D6: "no Splunk tool is offered before that check" (the paced slow-model check: a
    # paced stream with keepalives outlives the site router's idle limit, recorded with the
    # qualification receipt, D8). The record names no machine-readable receipt, so the operator
    # acknowledges the check here. The record lifts D6's interim bound on tool_research_deadline_s
    # (below 3600 s here; validate, deploy and the chart hold it below the route timeout), and
    # splunk_search also needs an operation deadline above 300 s (decided 2026-12-10).
    tool_research_splunk_paced_check: bool = False
    # The GitLab tools read_file and read_job_log (ADR-0017 D3, D4): the agent is a second caller
    # of the GitLab gateway, at this URL with its own secret (32+ of A-Za-z0-9_-, never Open
    # WebUI's), and waits for one read at most this long. Required while either is listed.
    tool_research_gitlab_url: str | None = None
    tool_research_gitlab_secret: str | None = None
    tool_research_max_gitlab_calls: int = Field(default=2, ge=1, le=2)
    tool_research_gitlab_timeout_s: float = Field(default=30.0, ge=5.0, le=120.0, allow_inf_nan=False)
    # Operation deadline of a mode request, from handler entry (ADR-0017 D6): it replaces
    # request_deadline_s for that request once the mode is known; 0 keeps request_deadline_s.
    # With the paced check recorded the lifted bound holds instead (_tool_research_deadline_ceiling).
    tool_research_deadline_s: float = Field(
        default=0.0, ge=0.0, lt=TOOL_RESEARCH_DEADLINE_CEILING_S, allow_inf_nan=False
    )

    # Effort per path, forwarded verbatim; the chart and air-gap mirror carry the same value
    # (test-pinned).
    llm_reasoning_effort_simple: ReasoningEffort = Field(default="medium")
    llm_reasoning_effort_complex: ReasoningEffort = Field(default="medium")
    # Efforts the served template accepts (stock Qwen3.8: low,medium,xhigh).
    llm_reasoning_efforts: str = Field(default="low,medium,xhigh")
    llm_temperature: float = Field(default=0.2, ge=0.0, le=2.0)
    # Extra chat-body JSON and effort transport, validated at startup (model_args;
    # docs/agent.md, model request arguments).
    llm_extra_body: str = Field(default="")
    llm_effort_transport: EffortTransport = Field(default="top_level")

    # budget = max_model_len - output and thinking reserves - fixed prompt - margin; must not
    # exceed the served window. With a verified count the reserves also
    # go out as max_tokens. Visible answers reached 2331 tokens.
    llm_max_model_len: int = Field(default=262144, ge=512, le=1_048_576)
    llm_reserved_output_tokens: int = Field(default=2560, ge=128, le=65536)
    # Thinking shares the completion window; 8192 is provisional until xhigh is measured.
    llm_thinking_reserve_tokens_simple: int = Field(default=8192, ge=0, le=65536)
    # Unpriced thinking truncated 0.81 of complex rows at a 4096 window.
    llm_thinking_reserve_tokens_complex: int = Field(default=8192, ge=0, le=65536)
    llm_token_safety_margin: int = Field(default=128, ge=0, le=1024)
    # Complex-path narrative cap above the largest chunk (~1150 tokens); a higher cap changes
    # nothing.
    llm_max_chunk_tokens_narrative: int = Field(default=1200, ge=50, le=2048)
    llm_tokenize_timeout_s: float = Field(default=5.0, gt=0.0, le=60.0)
    # Prompt-count source (docs/agent.md#token-count-sources); each count is bounded by
    # LLM_TOKENIZE_TIMEOUT_S.
    llm_token_count_source: TokenCountSource = Field(default="auto")
    llm_stream: bool = Field(default=False, description="Stream chat completions to measure TTFT")

    # Multi-turn chat engine
    chat_condense_enabled: bool = False
    # Search an identifier-free follow-up also as the previous user message; exclusive
    # with condensation (_one_follow_up_mode).
    chat_followup_anchor_enabled: bool = True
    # Abuse-only body cap; the Pipe valve MAX_BODY_CHARS must carry the same value.
    chat_max_body_chars: int = Field(default=131072, ge=1000, le=1048576)
    chat_max_turns: int = Field(default=10, ge=1, le=200)
    # Characters kept of each prior chat message; chat_max_body_chars refuses a longer request
    # first.
    chat_max_prior_turn_chars: int = Field(default=4000, ge=200, le=200_000)
    # Pasted chat images (docs/agent.md#chat-images); off until --probe-image passes.
    chat_images_enabled: bool = False
    # Decoded bytes, images per request, pixels per image (5 MiB, 3, 2048 px squared).
    chat_image_max_bytes: int = Field(default=5242880, ge=1024, le=20971520)
    chat_image_max_count: int = Field(default=3, ge=1, le=8)
    chat_image_max_pixels: int = Field(default=4194304, ge=4096, le=33554432)
    # Accepted types; GIF is off by default (only its first frame is meaningful).
    chat_image_types: str = Field(default="png,jpeg,webp")
    # Image-read call: completion cap, kept chars, timeout (also <= half the deadline
    # left). One attempt, at the lowest offered effort.
    chat_image_read_max_tokens: int = Field(default=4096, ge=256, le=32768)
    chat_image_read_max_chars: int = Field(default=4000, ge=500, le=20000)
    chat_image_read_timeout_s: float = Field(default=60.0, gt=0, le=600)
    # Tokens priced per image (counts are text-only); a site sets its probe measurement.
    llm_image_token_reserve: int = Field(default=6144, ge=256, le=65536)

    # Answer feedback (ADR-0005), best-effort off the answer path. No rater identity:
    # the agent port is reachable without the OAuth proxy.
    feedback_enabled: bool = False
    feedback_url: str | None = None
    feedback_api_key: str | None = None
    feedback_queue_size: int = Field(default=256, ge=1, le=10000)
    feedback_timeout_s: float = Field(default=2.0, gt=0.0, le=30.0)
    # Bounded shutdown drain of queued records; what is left is counted dropped.
    feedback_drain_timeout_s: float = Field(default=2.0, ge=0.0, le=30.0)
    # Feedback service only: SQLite path on its RWO PVC, bearer token (Secret), retention.
    feedback_store_path: str = "/data/feedback.sqlite3"
    feedback_service_token: str | None = None
    feedback_retention_days: int = Field(default=180, ge=1, le=3650)
    # Self-scheduled purge: first delay after start, then interval.
    feedback_purge_first_delay_s: float = Field(default=30.0, ge=0.0, le=3600.0)
    feedback_purge_interval_s: float = Field(default=86400.0, ge=60.0, le=604800.0)

    # Admission and total deadline (docs/agent.md section 6a); 0 = unlimited until site
    # measurements. Overflow is 503 overloaded, expiry 504 deadline_exceeded; probes exempt.
    request_max_concurrent: int = Field(default=0, ge=0, le=1000)
    request_queue_max: int = Field(default=0, ge=0, le=1000)
    request_queue_wait_s: float = Field(default=5.0, ge=0.0, le=300.0)
    request_deadline_s: float = Field(default=0.0, ge=0.0, le=3600.0)
    # Body cap refused before parse (413); per-replica body budget waits without reading
    # the socket up to request_queue_wait_s, then 503. Budget >= one capped body.
    request_max_body_bytes: int = Field(default=25165824, ge=1048576, le=268435456)
    request_body_budget_bytes: int = Field(default=134217728, ge=1048576, le=4294967296)
    # Embed-input char bound (0 = none): over-bound input is refused before embedding,
    # never truncated (query 422, ingest records a document error).
    embed_max_input_chars: int = Field(default=0, ge=0, le=1_000_000)

    # Per-document ingest bounds (0 = none); over-bound is DocumentTooLarge, never partial.
    ingest_max_pdf_bytes: int = Field(default=0, ge=0)
    ingest_max_doc_pages: int = Field(default=0, ge=0)
    ingest_max_doc_chunks: int = Field(default=0, ge=0)
    # Text documents the walk takes beside PDFs (docs/ingest.md section 1): Markdown (.md)
    # files, and plain-text (.txt) files. With both off the corpus is its PDFs.
    ingest_text_md_enabled: bool = True
    ingest_text_txt_enabled: bool = False
    # Per-text-document bounds, checked before the text reaches the chunker; over-bound is
    # DocumentTooLarge. A text line has no page to bound it, so the line bound keeps one
    # unbreakable line from becoming one oversized chunk.
    ingest_max_text_bytes: int = Field(default=8388608, ge=1024, le=67108864)
    ingest_max_text_line_chars: int = Field(default=16384, ge=256, le=1000000)
    # Two-step publication (docs/install_and_ops.md#upgrade-across-a-rules-change): the run
    # builds, seals and verifies the new generation, then stops before the alias switch with
    # the build still recorded; the identical rerun without it resumes that sealed build,
    # embeds nothing, verifies it again and switches.
    ingest_hold_before_switch: bool = False

    # Dir for parse workers' private PDF copies; the ingest Job uses /work scratch.
    ingest_parse_tmp_dir: str = ""

    # Connect-only retries (request never sent), so safe for any method; no request retries.
    http_connect_retries: int = Field(default=2, ge=0, le=5)
    http_max_connections: int = Field(default=200, ge=10, le=2000)
    http_max_keepalive_connections: int = Field(default=100, ge=5, le=1000)

    # A cold vLLM can take ~10 s to answer the embed ping.
    health_qdrant_timeout_s: float = 5.0
    health_embed_timeout_s: float = 10.0
    # The rerank probe is a real GPU call, so its outcome is cached for the TTL.
    health_rerank_timeout_s: float = Field(default=5.0, gt=0.0, le=60.0)
    health_rerank_ttl_s: float = Field(default=15.0, ge=0.0, le=300.0)

    # Alias-to-generation validation TTL; requests bind the validated physical name, so an
    # alias swap cannot redirect an in-flight request. 0 = validate every request.
    representation_cache_ttl_s: float = Field(default=5.0, ge=0.0, le=300.0)

    # Hash mode must be explicitly allowed; vllm settings are validated before listening.
    allow_hash_mode: bool = False
    log_level: str = "INFO"

    # OpenTelemetry (tracing.py); off until OTEL_EXPORTER_OTLP_ENDPOINT is set.
    otel_exporter_otlp_endpoint: str | None = None
    otel_sample_ratio: float = Field(default=1.0, ge=0.0, le=1.0)
    otel_export_queue_size: int = Field(default=2048, ge=64, le=65536)
    otel_export_timeout_ms: int = Field(default=5000, ge=100, le=60000)

    # Prometheus GET /metrics; opt-in.
    metrics_enabled: bool = False

    ingest_workers: int = Field(
        default_factory=lambda: max(1, available_cpus() - 1)
    )
    # batch_size bounds 16-256 are project policy (docs/ingest.md).
    batch_size: int = Field(default=128, ge=16, le=256)
    # Parallel Qdrant upsert streams.
    ingest_upsert_streams: int = Field(default=4, ge=1, le=8)
    # Scroll page size; throughput only, listings always paginate to exhaustion.
    ingest_scan_page_size: int = Field(default=1000, ge=100, le=10000)
    # Bulk copies size upserts by bytes: 1000 x 4096-dim points are ~52 MB of JSON, over
    # Qdrant's 32 MiB max_request_size_mb.
    ingest_copy_request_bytes: int = Field(
        default=24 * 1024 * 1024, ge=1024 * 1024, le=32 * 1024 * 1024
    )
    # Disable HNSW for the initial load only (caveat at qdrant_io.set_bulk_indexing).
    ingest_bulk_load: bool = False
    # Alias publication is the only mode; the field exists so an explicit false fails closed.
    ingest_alias_publish: bool = True
    # Dense quantization of a newly created data generation; a live generation is never
    # changed in place, and a steady run whose live form differs builds a carried one.
    dense_quantization: DenseQuantization = "scalar_int8"
    # What a forced build across an extraction-rules change does with live's stored dense
    # vectors (docs/ingest.md#dense-reuse): fresh embeds every chunk; report embeds every chunk
    # too and logs what reuse would take. Taking a stored vector is not built.
    ingest_dense_reuse: Literal["fresh", "report"] = "fresh"

    @field_validator("ingest_dense_reuse", mode="before")
    @classmethod
    def _dense_reuse_not_built(cls, value: object) -> object:
        if value == "reuse":
            raise ValueError(DENSE_REUSE_NOT_BUILT)
        return value

    @model_validator(mode="after")
    def _one_follow_up_mode(self) -> Settings:
        """Explicit condense turns the anchor default off; both explicitly true is refused."""
        if self.chat_condense_enabled and self.chat_followup_anchor_enabled:
            if "chat_followup_anchor_enabled" in self.model_fields_set:
                raise ValueError(CHAT_FOLLOWUP_MODES_CONFLICT)
            object.__setattr__(self, "chat_followup_anchor_enabled", False)
        return self

    @model_validator(mode="after")
    def _body_budget_holds_one_body(self) -> Settings:
        if self.request_body_budget_bytes < self.request_max_body_bytes:
            raise ValueError("REQUEST_BODY_BUDGET_BYTES must be at least REQUEST_MAX_BODY_BYTES")
        return self

    @model_validator(mode="after")
    def _feedback_endpoint_when_enabled(self) -> Settings:
        if self.feedback_enabled and not (
            self.feedback_url and self.feedback_api_key and self.feedback_api_key.strip()
        ):
            raise ValueError("FEEDBACK_ENABLED requires FEEDBACK_URL and FEEDBACK_API_KEY")
        return self

    def research_search_overrun_s(self) -> float:
        """Worst-case timeout overrun of one in-flight search: embed + Qdrant (+ rerank)."""
        overrun = float(self.embed_timeout_s) + float(self.qdrant_timeout_s)
        if self.rerank_enabled:
            overrun += float(self.rerank_timeout_s)
        return overrun

    @model_validator(mode="after")
    def _research_mode_bounds(self) -> Settings:
        if not self.research_mode_enabled:
            return self
        if self.request_deadline_s <= 0:
            raise ValueError("RESEARCH_MODE_ENABLED requires REQUEST_DEADLINE_S > 0")
        if self.research_stage_budget_s + self.research_search_overrun_s() >= self.request_deadline_s:
            raise ValueError(
                "RESEARCH_STAGE_BUDGET_S plus one search overrun must be strictly below "
                "REQUEST_DEADLINE_S"
            )
        return self

    @field_validator("tool_research_deadline_s", mode="wrap")
    @classmethod
    def _tool_research_deadline_ceiling(
        cls, value: object, handler: ValidatorFunctionWrapHandler, info: ValidationInfo
    ) -> float:
        """ADR-0017 D6: the field's own bound (below 300 s, the interim rule) until the paced
        check is recorded (the field above this one); with it, below the route's own ceiling."""
        if info.data.get("tool_research_splunk_paced_check") is True:
            return _TOOL_RESEARCH_DEADLINE_LIFTED.validate_python(value)
        held: float = handler(value)
        return held

    def tool_research_tool_names(self) -> tuple[str, ...]:
        """The operator's tool list for the mode, in order, without duplicates."""
        names = [name.strip() for name in self.tool_research_tools.split(",") if name.strip()]
        return tuple(dict.fromkeys(names))

    @model_validator(mode="after")
    def _tool_research_bounds(self) -> Settings:
        """ADR-0017 D2, D10: a tool needs the mode and its source; the stage budget and the
        answer reserve must fit inside the mode's operation deadline (D6), which is the
        request deadline while TOOL_RESEARCH_DEADLINE_S is unset. No tool's own timeout is
        counted: at run time no wait of the stage outlasts the answer reserve
        (answer_tools.time_before_reserve), so a slow call is cut and stated instead."""
        names = self.tool_research_tool_names()
        if any(name not in TOOL_RESEARCH_TOOL_SOURCES for name in names):
            raise ValueError("TOOL_RESEARCH_TOOLS names a tool this build does not offer")
        if any(name not in TOOL_RESEARCH_QUALIFIED_TOOLS for name in names):
            raise ValueError(
                "TOOL_RESEARCH_TOOLS names a tool with no scenarios in the site qualification "
                "command (ADR-0017 D8, D10): it cannot be listed"
            )
        if names and not self.tool_research_enabled:
            raise ValueError("TOOL_RESEARCH_TOOLS requires TOOL_RESEARCH_ENABLED")
        if not self.tool_research_enabled:
            return self
        # Each guard is its source's, so it holds for every tool of that source (ADR-0017 D3, D4).
        sources = {TOOL_RESEARCH_TOOL_SOURCES[name] for name in names}
        if "zos" in sources and not self.zowe_mcp_enabled:
            raise ValueError("the dataset_read tool requires ZOWE_MCP_ENABLED")
        if "splunk" in sources and not (
            (self.tool_research_splunk_url or "").startswith(("http://", "https://"))
            and re.fullmatch(r"[A-Za-z0-9_-]{32,}", (self.tool_research_splunk_secret or "").strip())
        ):
            raise ValueError(
                "the splunk_search tool requires TOOL_RESEARCH_SPLUNK_URL and "
                "TOOL_RESEARCH_SPLUNK_SECRET (32+ of A-Za-z0-9_-)"
            )
        if "gitlab" in sources and not (
            (self.tool_research_gitlab_url or "").startswith(("http://", "https://"))
            and re.fullmatch(r"[A-Za-z0-9_-]{32,}", (self.tool_research_gitlab_secret or "").strip())
        ):
            raise ValueError(
                "the read_file and read_job_log tools require TOOL_RESEARCH_GITLAB_URL and "
                "TOOL_RESEARCH_GITLAB_SECRET (32+ of A-Za-z0-9_-)"
            )
        operation_deadline = self.tool_research_deadline_s or self.request_deadline_s
        if "splunk" in sources and not (
            self.tool_research_splunk_paced_check and operation_deadline > TOOL_RESEARCH_DEADLINE_CEILING_S
        ):
            raise ValueError(
                "the splunk_search tool requires TOOL_RESEARCH_SPLUNK_PACED_CHECK=true and an operation "
                "deadline above 300 s (TOOL_RESEARCH_DEADLINE_S, else REQUEST_DEADLINE_S), below the route "
                "timeout (ADR-0017 D6, D10 step 5): no Splunk tool is offered before the paced check and an "
                "approved operation deadline"
            )
        if self.request_deadline_s <= 0:
            raise ValueError("TOOL_RESEARCH_ENABLED requires REQUEST_DEADLINE_S > 0")
        needed = self.tool_research_stage_budget_s + self.tool_research_answer_reserve_s
        if self.tool_research_deadline_s > 0:
            if needed >= self.tool_research_deadline_s:
                raise ValueError(
                    "TOOL_RESEARCH_STAGE_BUDGET_S plus TOOL_RESEARCH_ANSWER_RESERVE_S must be "
                    "strictly below TOOL_RESEARCH_DEADLINE_S"
                )
            return self
        if needed >= self.request_deadline_s:
            raise ValueError(
                "TOOL_RESEARCH_STAGE_BUDGET_S plus TOOL_RESEARCH_ANSWER_RESERVE_S must be "
                "strictly below REQUEST_DEADLINE_S"
            )
        return self

    @model_validator(mode="after")
    def _efforts_match_served_template(self) -> Settings:
        """One owner for the served effort domain; messages name fields, not values."""
        efforts = self.reasoning_efforts()
        for name in ("llm_reasoning_effort_simple", "llm_reasoning_effort_complex"):
            if getattr(self, name) not in efforts:
                raise ValueError(f"{name.upper()} must be one of LLM_REASONING_EFFORTS")
        return self

    @model_validator(mode="after")
    def _image_types_are_known(self) -> Settings:
        self.chat_image_type_set()
        return self

    def chat_image_type_set(self) -> frozenset[str]:
        """Accepted image types; refuses unknown, duplicate or empty lists."""
        parts = [part.strip() for part in self.chat_image_types.split(",")]
        if (not parts or any(p not in CHAT_IMAGE_TYPES for p in parts)
                or len(set(parts)) != len(parts)):
            raise ValueError("CHAT_IMAGE_TYPES must list distinct types from png, jpeg, webp, gif")
        return frozenset(parts)

    @model_validator(mode="after")
    def _model_request_args_are_valid(self) -> Settings:
        """Fail closed at startup; messages name fields, not supplied values."""
        self.model_request_args()
        return self

    def model_request_args(self) -> ModelRequestArgs:
        """Extra body and effort transport shared by the chat-body builder and tokenizer."""
        return ModelRequestArgs(
            extra_body=parse_body_fields(self.llm_extra_body, name="LLM_EXTRA_BODY"),
            effort_transport=self.llm_effort_transport,
        )

    def reasoning_efforts(self) -> tuple[ReasoningEffort, ...]:
        """Declared efforts in vocabulary order; refuses unknown, duplicate or empty entries."""
        parts = [part.strip() for part in self.llm_reasoning_efforts.split(",")]
        if not parts or any(part not in REASONING_EFFORTS for part in parts) or len(set(parts)) != len(parts):
            raise ValueError("LLM_REASONING_EFFORTS must list distinct low/medium/high/xhigh values")
        return tuple(effort for effort in REASONING_EFFORTS if effort in parts)

    def reasoning_depth_effort(self, depth: ReasoningDepth) -> ReasoningEffort | None:
        """quick: lowest offered effort; thorough: highest; standard: None (path default)."""
        if depth == "standard":
            return None
        efforts = self.reasoning_efforts()
        return efforts[0] if depth == "quick" else efforts[-1]

    @field_validator("read_whole_libraries", "read_whole_companions")
    @classmethod
    def _read_whole_names(cls, value: str, info: ValidationInfo) -> str:
        """Empty, or the comma-separated names its grammar takes (READ_WHOLE_NAME_RULES)."""
        pattern, _ = READ_WHOLE_NAME_RULES[str(info.field_name)]
        if value and (not pattern.fullmatch(value) or any(
                len(name.partition("(")[0]) > READ_WHOLE_DOC_ID_MAX_CHARS for name in value.split(","))):
            raise ValueError(f"{str(info.field_name).upper()} is not a list of names it takes")
        return value

    @field_validator("ingest_alias_publish")
    @classmethod
    def _in_place_retired(cls, v: bool) -> bool:
        if not v:
            raise ValueError(
                "in-place ingest was retired (#360): alias publication is the only "
                "ingest mode; unset INGEST_ALIAS_PUBLISH"
            )
        return v
    bm25_model: str = "Qdrant/bm25"
    bm25_cache_dir: str | None = None
    # Test-pinned to bm25-weights.sha256; changing it alters every sparse vector.
    bm25_weights_revision: str = "22b8d2af71a76161e18dd432d2cee0eefa66e412"

    # Cross-encoder reranker; default off.
    rerank_enabled: bool = False
    rerank_model: str = "BAAI/bge-reranker-v2-m3"
    rerank_base_url: str | None = None
    # Gateway virtual key for the rerank endpoint. Unset keeps keyless shape.
    rerank_api_key: str | None = None
    # Scoring leg tried first (/v1/score or /v1/rerank); the other is the fallback.
    rerank_endpoint_order: Literal["score_first", "rerank_first"] = "score_first"
    rerank_candidates: int = Field(default=50, ge=10, le=100)
    rerank_batch_size: int = Field(default=32, ge=1, le=128)
    rerank_timeout_s: float = Field(default=5.0, ge=0.5, le=30.0)
    # Blend of min-max-normalized CE and RRF scores: 1.0 = CE order, 0.0 = RRF order
    # (CE still scores, isolating its signal).
    rerank_fusion_alpha: float = Field(default=1.0, ge=0.0, le=1.0)

    # Zowe MCP live state (ADR-0003); needs ZOWE_MCP_BASE_URL; short dedicated timeouts.
    zowe_mcp_enabled: bool = False
    zowe_mcp_base_url: str | None = None
    zowe_mcp_auth_token: str | None = None
    # Docs Pipe read secret (ADR-0012): reads need it (32+ of A-Za-z0-9_-) plus an audit
    # tag. Never logged.
    zowe_mcp_pipe_secret: str | None = None
    zowe_mcp_timeout_s: float = Field(default=15.0, gt=0.0, le=120.0)
    zowe_mcp_max_bytes: int = Field(default=262144, ge=1000, le=1000000)
    zowe_mcp_dry_run: bool = False

    # One whole chunk per read, never a prefix (larger is 413); deadline bounds the read.
    evidence_max_bytes: int = Field(default=65536, ge=1024, le=1048576)
    evidence_timeout_s: float = Field(default=10.0, gt=0.0, le=60.0)

    # LLM 1-2 sentence prefix per chunk; enabling changes every dense vector (recreate).
    contextual_embed_enabled: bool = False
    context_llm_base_url: str | None = None
    context_llm_model: str | None = None
    # Contextual-gist gateway key; unset keeps the keyless shape.
    context_llm_api_key: str | None = None
    # Short-call budget: a 1-2 sentence completion, not a reasoning trace.
    context_llm_timeout_s: float = Field(default=30.0, gt=0.0, le=300.0)
    # Fixed so the embed-window budget stays provable (tests/test_embed_budget.py).
    context_max_chars: int = Field(default=500, ge=50, le=2000)
    # None = sibling of the --progress inventory.
    context_cache_path: str | None = None

    def require_dense_dim(self) -> int:
        if self.embed_mode == "hash":
            return HASH_EMBED_DIM
        if not self.dense_dim or self.dense_dim <= 0:
            raise RuntimeError(
                "DENSE_DIM is unset; it must match the vLLM embedding model. "
                "Set it in the environment before talking to Qdrant."
            )
        return self.dense_dim

    def collection_distribution_kwargs(self) -> dict[str, int]:
        """Only explicitly set knobs, so unset keeps the server-default creation."""
        kwargs: dict[str, int] = {}
        if self.qdrant_shard_number is not None:
            kwargs["shard_number"] = self.qdrant_shard_number
        if self.qdrant_replication_factor is not None:
            kwargs["replication_factor"] = self.qdrant_replication_factor
        if self.qdrant_write_consistency_factor is not None:
            kwargs["write_consistency_factor"] = self.qdrant_write_consistency_factor
        return kwargs

    def qdrant_peer_endpoints(self) -> tuple[str, ...]:
        """Comma-split, stripped, empties dropped; duplicates kept so the placement gate refuses."""
        if not self.qdrant_peer_urls:
            return ()
        return tuple(
            part.strip() for part in self.qdrant_peer_urls.split(",") if part.strip()
        )

    def require_embed(self) -> tuple[str, str]:
        if self.embed_mode == "hash":
            raise RuntimeError("require_embed() is vLLM-only; hash mode embeds locally.")
        if not self.embed_base_url or not self.embed_model:
            raise RuntimeError(
                "EMBED_BASE_URL and EMBED_MODEL must be set (owned by the vLLM team)."
            )
        return self.embed_base_url, self.embed_model

    def require_reasoning_model(self) -> str:
        if not self.llm_model_reasoning:
            raise RuntimeError(
                "LLM_MODEL_REASONING is unset; /v1/answer must use the reasoning model."
            )
        return self.llm_model_reasoning

    def require_context_llm(self) -> tuple[str, str]:
        """Contextual ingest's cheap chat endpoint and model, separate from the reasoning model."""
        if not self.context_llm_base_url or not self.context_llm_model:
            raise RuntimeError(
                "CONTEXT_LLM_BASE_URL and CONTEXT_LLM_MODEL must be set when "
                "CONTEXTUAL_EMBED_ENABLED=true."
            )
        return self.context_llm_base_url, self.context_llm_model

    def away_from_default(self) -> list[str]:
        """Every Setting that differs from its default, by environment name in field order,
        for the one start-up log line. A number, a boolean and a word of a closed choice are
        shown as NAME=value; any other value (a text, a URL, a path, a secret) is named
        alone, so no free text reaches the log."""
        shown = []
        for name, field in type(self).model_fields.items():
            value = getattr(self, name)
            if value == field.get_default(call_default_factory=True):
                continue
            closed = get_args(field.annotation) if get_origin(field.annotation) is Literal else ()
            if isinstance(value, bool):
                shown.append(f"{name.upper()}={str(value).lower()}")
            elif isinstance(value, int | float) or (isinstance(value, str) and value in closed):
                shown.append(f"{name.upper()}={value}")
            else:
                shown.append(name.upper())
        return shown


def load_settings() -> Settings:
    return Settings()
