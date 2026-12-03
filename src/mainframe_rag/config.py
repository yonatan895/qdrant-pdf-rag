"""Environment configuration. All values come from env / airgap.env (section 5.2).

Fail fast rules: DENSE_DIM is required before any Qdrant collection or embed
call in vLLM mode; EMBED_MODEL / EMBED_BASE_URL before vLLM embeddings;
LLM_MODEL_REASONING before /v1/answer (reasoning model only).

EMBED_MODE=hash is a CI/dev-only in-process embedder (issue #8): deterministic
feature hashing, no network, no model weights. Never the default in prod.
"""

import contextlib
import os
from pathlib import Path
from typing import Literal, get_args
from urllib.parse import urlsplit

import httpx2
from opentelemetry import propagate
from pydantic import Field, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from mainframe_rag.model_args import EffortTransport, ModelRequestArgs, parse_body_fields

# Dense dimension of the hashed embedder. Fixed so CI never depends on the
# vLLM team's DENSE_DIM; prod always overrides via embed_mode=vllm + DENSE_DIM.
HASH_EMBED_DIM = 256

# Qdrant closes an idle HTTP keep-alive connection after
# service.http_keep_alive_timeout_sec: 5 s by default in the pinned server
# (src/settings.rs default_http_keep_alive_timeout_sec, v1.19.2), and the
# charts do not override it. Closes were measured at 4.5-5.0 s. The agent's
# Qdrant pool drops idle connections well before that, so a request never
# reuses a socket the server may already have closed (#1128). The margin
# covers the early close plus scheduling delay; a reconnect on the
# in-cluster Service costs one TCP handshake.
QDRANT_SERVER_KEEPALIVE_S = 5.0
QDRANT_CLIENT_KEEPALIVE_EXPIRY_S = 2.0


def qdrant_pool_limits(url: str) -> httpx2.Limits:
    """Connection limits for a sync Qdrant client (ingest, eval; #1131).

    The counts are what qdrant-client picks when given no `limits`: no
    keep-alive on loopback, httpx's defaults (100 / 20) elsewhere. Only the
    idle expiry changes, to QDRANT_CLIENT_KEEPALIVE_EXPIRY_S. The agent
    builds its own limits from Settings with the same expiry."""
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

# Reasoning-effort vocabulary in ascending order (#707). Values are forwarded
# verbatim; LLM_REASONING_EFFORTS declares the subset the served template accepts.
ReasoningEffort = Literal["low", "medium", "high", "xhigh"]
REASONING_EFFORTS: tuple[ReasoningEffort, ...] = get_args(ReasoningEffort)
# Image types a chat image may be (#1287), as CHAT_IMAGE_TYPES names them.
CHAT_IMAGE_TYPES: tuple[str, ...] = ("png", "jpeg", "webp", "gif")
# Symbolic answer depth (#1289): resolved against the deployment's own
# LLM_REASONING_EFFORTS by Settings.reasoning_depth_effort, so a client (the
# Open WebUI docs Pipe) never hard-codes an effort the site may not offer.
ReasoningDepth = Literal["quick", "standard", "thorough"]
# Prompt-count sources (#1266), see Settings.llm_token_count_source.
TokenCountSource = Literal["tokenize", "completion_usage", "auto", "estimate"]
TOKEN_COUNT_SOURCES: tuple[TokenCountSource, ...] = get_args(TokenCountSource)
# The follow-up modes are exclusive arms of one A/B (issue #1268); the air-gap
# mapper refuses the pair with this same text (a test pins both sides).
CHAT_FOLLOWUP_MODES_CONFLICT = (
    "CHAT_CONDENSE_ENABLED and CHAT_FOLLOWUP_ANCHOR_ENABLED are mutually exclusive; enable at most one"
)


# cgroup mount and this process's membership file (#840).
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
    """CPUs granted by the cgroup quota, or None when there is none or it
    cannot be read. v2: the lowest `cpu.max` from this process's own cgroup
    (the `0::` line of /proc/self/cgroup; "/" inside a cgroup namespace) up
    to the mount root, since a parent's quota binds its children. v1:
    `cpu/cpu.cfs_quota_us` / `cpu.cfs_period_us` (-1 means none)."""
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
    """CPUs this process can actually use: the lowest of its affinity mask
    and the cgroup CPU quota, rounded down, at least 1. A container limited
    to 2 CPUs on a 64-core node reports 2, not 64 (#840). Without a quota
    this is `os.process_cpu_count()`."""
    cpus = os.process_cpu_count() or 2
    quota = _cgroup_cpu_quota(
        _CGROUP_ROOT if cgroup_root is None else cgroup_root,
        _PROC_CGROUP if proc_cgroup is None else proc_cgroup,
    )
    if quota is not None:
        cpus = min(cpus, int(quota))
    return max(1, cpus)


def bearer_auth_headers(api_key: str | None) -> dict[str, str]:
    """Headers for every outbound model call: Bearer virtual key + W3C trace
    context (LiteLLM keys, `Bearer sk-...`).

    Single helper for every outbound model call (reasoning LLM, dense embed,
    reranker, tokenizer verify, contextual gist) so auth and propagation
    semantics cannot diverge. Unset, empty, or whitespace-only keys yield no
    Authorization header — never `Bearer None` — keeping the keyless path
    byte-identical to the pre-gateway wire shape. The key is stripped: pasted
    secrets often trail a newline.

    A valid active span adds `traceparent`/`tracestate` so a tracing-enabled
    platform gateway can correlate its own spans with ours (platform-side
    monitoring stays theirs); with tracing off nothing is injected and the
    mapping is byte-identical to the auth-only shape. Injection is fail-open:
    telemetry never breaks a request. Values here must never reach logs;
    callers pass only the returned mapping to httpx."""
    headers: dict[str, str] = {}
    if api_key and api_key.strip():
        headers["Authorization"] = f"Bearer {api_key.strip()}"
    # Telemetry must never fail a request; tracing off injects nothing.
    with contextlib.suppress(Exception):
        propagate.inject(headers)
    return headers


def new_http_client(timeout: float, connect_retries: int) -> httpx2.Client:
    """Outbound model client: request timeout, connect-only retries (a POST is
    never re-sent), cached by the caller unless a client was injected."""
    return httpx2.Client(
        timeout=timeout,
        transport=httpx2.HTTPTransport(retries=connect_retries),
    )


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
    # Container-internal snapshot directory (docker compose layout). The
    # harness restores pins via file:// URLs against it; override for
    # deployments that mount snapshot storage elsewhere.
    qdrant_snapshots_dir: str = "/qdrant/snapshots"
    # Agent query path vs ingest upsert path: different worst-case call shapes,
    # so each gets its own bounded timeout (issue #20 PR C). Whole seconds —
    # qdrant-client's stub types timeout as int.
    qdrant_timeout_s: int = 30
    qdrant_ingest_timeout_s: int = 120
    # Collection distribution policy (issue #360): shard count,
    # replication factor, and write-consistency factor for the corpus and
    # completion collections created by ingest. These generic Settings stay
    # optional for local/dev compatibility; the air-gap production path
    # always supplies a complete tuple (checked-in preset 6/3/2 with
    # explicit caller > operator file > preset precedence) and the one-node
    # profile selects 1/1/1 explicitly. None means "no explicit knob" — it
    # never qualifies the production path, and shard defaults can depend on
    # the cluster at creation, so never reconstruct them from pod count.
    # Self-hosted Qdrant cannot reshard, so the shard count is fixed at
    # creation; replicating an existing collection is a snapshot-gated
    # migration (later slice), never automatic recreation.
    qdrant_shard_number: int | None = Field(default=None, ge=1)
    qdrant_replication_factor: int | None = Field(default=None, ge=1)
    qdrant_write_consistency_factor: int | None = Field(default=None, ge=1)
    # Direct Qdrant peer endpoints for in-process placement enforcement
    # (issue #360): comma-separated REST URLs, one per expected peer. The
    # entry QDRANT_URL (often a load-balanced Service) can never certify
    # peer identities, so the cutover ACTIVE-copy gate needs these
    # addresses. None means unconfigured — never inferred from pod count.
    # Air-gap operator plumbing (example/keys/render/Task) is a follow-up
    # slice; this field is settable via environment in this change.
    qdrant_peer_urls: str | None = None

    # Embeddings. mode "vllm" = internal vLLM (prod, OpenAI-compatible);
    # mode "hash" = local deterministic hashing (CI/dev only, issue #8).
    embed_mode: str = "vllm"
    embed_base_url: str | None = None
    embed_model: str | None = None
    # Gateway virtual key for the dense-embed endpoint (LiteLLM). Unset keeps
    # the keyless wire shape; never logged, never committed — deployment
    # delivers it via secretKeyRef, never plaintext in airgap.env.
    embed_api_key: str | None = None
    # Production embedder Qwen3-Embedding-8B (#777). A mismatch still fails
    # closed: the gateway probe compares vector length, Qdrant rejects wrong-
    # size vectors and the representation manifest records the dimension.
    dense_dim: int | None = 4096
    embed_timeout_s: float = 60.0
    # Per-request bound on the dense embed POST (issue #1406), separate from
    # batch_size, which still sizes the Qdrant upserts. Request time grows
    # with total input, faster than linearly at the site: 128 chunks (~396k
    # chars) outlived the gateway's 95 s backend cut while 16 (~50k) took
    # ~5 s. Inputs are packed in order; a single input over the character
    # bound is sent alone, never truncated or skipped.
    embed_request_max_chars: int = Field(default=48_000, ge=1_000, le=1_000_000)
    embed_request_max_inputs: int = Field(default=16, ge=1, le=256)
    # Operator-declared immutable revision of the dense embedding model
    # (issue #362): the gateway exposes only mutable aliases, so the
    # application cannot infer weights it cannot inspect. Empty means
    # unattested — recorded in the representation manifest; the 362B
    # enforcement step fails closed without it. Never logged.
    embed_model_revision: str = ""

    @field_validator("embed_mode")
    @classmethod
    def _normalize_embed_mode(cls, v: str) -> str:
        """Case/whitespace normalization so an operator writing
        EMBED_MODE=VLLM gets vllm behavior everywhere (dispatch, fail-fast,
        air-gap validation), instead of a confusing startup crash."""
        return v.strip().lower()

    # Reasoning LLM (LiteLLM / vLLM)
    llm_base_url: str | None = None
    llm_model_reasoning: str | None = None
    # Gateway virtual key for the reasoning endpoint (LiteLLM). Unset keeps
    # the keyless wire shape; never logged, never committed.
    llm_api_key: str | None = None
    # Reasoning models think; the long timeout is the retry policy — /v1/answer
    # never retries (issue #20 PR C).
    answer_timeout_s: float = 300.0
    # Prompt excerpt caps (#777, sized for Qwen3.8-27B at a 32k window): a
    # whole chunk (SECTION_MAX_CHARS 3500 plus a <=500-char context prefix)
    # fits per excerpt on both paths; the context caps are the no-tokenizer
    # fallback for 8 such excerpts. The 4096-era caps (8000/4500, 3000/1100)
    # omitted evidence units on 21 of 32 complex #759 requests.
    prompt_max_context_chars: int = Field(default=32000, ge=1000, le=50000)
    prompt_max_context_chars_complex: int = Field(default=32000, ge=1000, le=50000)
    prompt_max_chunk_chars: int = Field(default=4000, ge=500, le=10000)
    prompt_max_chunk_chars_complex: int = Field(default=4000, ge=300, le=5000)
    # Request-size guardrails (issue #87): unbounded operator input must not
    # eat the reasoning window or the embed call. Overlong queries fail
    # closed with the same invalid_request 422 as any other body-validation
    # failure; caller-supplied splunk_context truncates with the standard
    # suffix, like per-chunk text. Longest golden query is 165 chars.
    # Since issue #1192 `query_max_chars` refuses only /v1/search queries and
    # the product/version fields. On the answer and chat paths it is the
    # longest message searched as written: a longer one is answered, with a
    # derived retrieval query and token-budgeted prompt text.
    query_max_chars: int = Field(default=2000, ge=200, le=20000)
    splunk_context_max_chars: int = Field(default=4000, ge=500, le=50000)
    # User-message block ordering policy (answer.build_messages): "retrieval"
    # keeps context/question/excerpts/tail in retrieval order; "stable_cache"
    # (issue #80) puts the static instruction block first for vLLM prefix
    # reuse, then context, delimited excerpts, question, and tail last.
    prompt_order: Literal["retrieval", "stable_cache"] = Field(default="retrieval")
    # Coding mode (issue #1276, default on by maintainer decision 2026-11-16):
    # a request to write, fix, review, convert or explain JCL, REXX, HLASM or
    # (Metal) C takes the complex path and the coding prompt extension. False
    # restores the pre-#1276 complexity and prompt bytes for every request.
    answer_coding_mode_enabled: bool = True
    # SPL mode (issue #1293, default off pending maintainer sign-off on prompt
    # wording and default-on flip): a request to write, fix, optimise or
    # explain Splunk SPL over z/OS data, or pasted Splunk results, takes the
    # complex path and the SPL prompt extension (taking precedence over coding
    # mode when both match). False restores the pre-#1293 complexity and prompt
    # bytes for every request (the `spl` fence tag in SCRIPT_LANGS is not gated).
    answer_spl_mode_enabled: bool = False

    # Dense query instruction prefix for asymmetric embedders (e.g. Qwen3-Embedding).
    # Applied to query vector embeddings; chunks during ingest remain raw text.
    dense_query_prefix: str = Field(
        default="Instruct: Given a web search query, retrieve relevant passages that answer the query\nQuery: "
    )

    # Query understanding (issue #82): deterministic acronym expansion from
    # the versioned glossary (retrieve/acronyms_v1.json via rewrite.py).
    # Default off; identifier-heavy queries bypass rewriting entirely.
    acronym_expansion_enabled: bool = False

    # Multi-path retrieval (issue #214): deterministic comparative split
    # (``X versus Y`` → two entity-focused paths) and diagnostic dual-path
    # (symptom leg + identifier-stripped cause leg, symptom-favoring merge).
    # Comparative ships ON (issue #270): measured on the frozen holdout
    # (2026-09-12, real_manuals vllm, rerank off, 2x2) comparative r@1
    # 0.286->0.429, MRR 0.429->0.536, overall r@1 0.603->0.619, overall MRR
    # 0.700->0.712, r@5 unchanged, 0 must_not violations. Diagnostic stays
    # OFF: class r@1 flat 0.571, class MRR 0.655->0.643, overall r@5
    # 0.873->0.857. Trap and identifier-heavy comparative queries bypass
    # splitting entirely, and every leg shares the original query's filter
    # (splitting changes ranking text only, never the constraint allowlist).
    comparative_split_enabled: bool = True
    diagnostic_dualpath_enabled: bool = False

    # Hybrid retrieval fusion (local RRF) and diversity parameters. rrf_k 60
    # (issue #860): live dev on the production retrieval profile, 2026-10-21,
    # r@1 0.658->0.702, r@5 0.930->0.956, message_id r@1 0.786->0.857 (r@5
    # 1.0 held), section r@5 0.353->0.471, must_not 0. Moves with RRF_K.
    rrf_k: int = Field(default=60, ge=1, le=100)
    # Dense-leg search-time params (issue #842), sent on every dense query;
    # None omits the field (server default). Chosen from the 2026-10-22
    # measurement against exact search on the current-rules corpus
    # (docs/records/2026-10-22-search-params.md): ef 128 equals the server's
    # effective default (ef_construct), so it only pins it; the server's
    # default does NOT rescore on this collection, and rescore with
    # oversampling 2.0 lifts dense overlap@8 0.984 -> 1.000 and @40
    # 0.983 -> 0.9997 for ~+1 ms p50.
    dense_hnsw_ef: int | None = Field(default=128, ge=1, le=4096)
    dense_quant_rescore: bool | None = True
    dense_quant_oversampling: float | None = Field(default=2.0, ge=1.0, le=10.0)
    rrf_weight_dense_nl: float = Field(default=1.0, gt=0.0, le=10.0)
    rrf_weight_sparse_nl: float = Field(default=1.0, gt=0.0, le=10.0)
    rrf_weight_dense_identifier: float = Field(default=1.0, gt=0.0, le=10.0)
    rrf_weight_sparse_identifier: float = Field(default=3.0, gt=0.0, le=10.0)
    # Per-type sparse-leg boost (issue #216): the BM25 contribution of a
    # syntax/table chunk multiplies by its factor inside rrf_fuse (read off
    # the point payload's chunk_type, already indexed). Default 1.0 keeps
    # fusion byte-identical legacy; enabling is an eval-backed ON decision,
    # never a silent flip in a behavior PR.
    rrf_sparse_boost_syntax: float = Field(default=1.0, gt=0.0, le=10.0)
    rrf_sparse_boost_table: float = Field(default=1.0, gt=0.0, le=10.0)
    retrieve_max_chunks_per_page: int = Field(default=1, ge=1, le=10)
    # Chunks kept per manual in every retrieval (5 since #1274, was 3).
    retrieve_max_chunks_per_doc: int = Field(default=5, ge=1, le=10)
    # Hits one answer retrieval returns (#1191; was the fixed 8): /v1/answer,
    # /v1/chat*, the console and an anchored follow-up's fused legs. /v1/search
    # keeps its caller's `limit`. 32 caps it below /v1/search's 40 and keeps the
    # packed evidence within a 65,536-token window at the 4,000-character
    # excerpt cap; the retrieval pool (40 per leg, or `rerank_candidates`) and
    # the per-page/per-doc caps may return fewer. 16 since #1274 (was 8).
    answer_hit_limit: int = Field(default=16, ge=1, le=32)
    # Candidate selection (issue #1309; on by default since #1368, maintainer
    # decision 2026-11-22, confirmed 2026-11-24; operator key
    # ANSWER_SELECT_ENABLED): one lowest-effort reasoning call picks which of
    # one wider retrieval's candidates are the answer's hits. Off: every
    # request is byte-identical to before #1309. The candidate count is that
    # retrieval's limit (at most /v1/search's 40); at or under
    # answer_hit_limit there is nothing to pick.
    answer_select_enabled: bool = True
    answer_select_candidates: int = Field(default=40, ge=2, le=40)
    # Neighbour expansion (issue #1314; on by default since #1368, maintainer
    # decision 2026-11-22, confirmed 2026-11-24; operator key
    # ANSWER_EXPAND_ENABLED): after retrieval and selection, a hit's
    # reading-order neighbours within two pages are appended as separate
    # hits. Off: every request is byte-identical to before #1314. The budget
    # is the most chunks one turn adds (0 adds none); the cap is the most one
    # hit adds.
    answer_expand_enabled: bool = True
    answer_expand_budget: int = Field(default=16, ge=0, le=32)
    answer_expand_per_hit: int = Field(default=4, ge=1, le=8)
    # Research mode (ADR-0013 / issue #1325; default off): bounded
    # model-directed follow-up search loop on opted-in /v1/chat* turns.
    # Off: every request without the field is byte-identical, and a request
    # carrying the field fails closed with 422 research_mode_disabled.
    # Hard ceilings in code: at most 2 follow-up rounds and 3 total searches
    # (first retrieval included). Enabling requires request_deadline_s > 0
    # and research_stage_budget_s + one search overrun < request_deadline_s.
    research_mode_enabled: bool = False
    research_max_rounds: int = Field(default=2, ge=1, le=2)
    research_max_searches: int = Field(default=3, ge=1, le=3)
    research_stage_budget_s: float = Field(default=30.0, gt=0.0, le=120.0, allow_inf_nan=False)
    research_max_packed_excerpts: int = Field(default=24, ge=1, le=64)
    research_plan_max_excerpts: int = Field(default=16, ge=1, le=32)
    research_plan_excerpt_chars: int = Field(default=2000, ge=100, le=4000)
    research_plan_max_tokens: int = Field(default=8192, ge=32, le=16384)

    # Reasoning effort control: directs the reasoning model to think more thoroughly
    # on complex operational, diagnostic, and comparative inquiries while conserving
    # latency on simple factoid/message lookups.
    # Values are forwarded verbatim; operators select the served template's domain.
    # Production target is medium on both paths (#917, maintainer decision
    # 2026-10-23; was xhigh since #777); complexity still selects the complex
    # system-prompt extension. The chart values, air-gap model_config mirror and
    # colab profile carry the same value; a test pins them in step.
    llm_reasoning_effort_simple: ReasoningEffort = Field(default="medium")
    llm_reasoning_effort_complex: ReasoningEffort = Field(default="medium")
    # Comma list of efforts the served chat template accepts (#748): the console
    # offers exactly these, and both defaults above must be members. The stock
    # Qwen3.8 template needs "low,medium,xhigh" (the default since #777).
    llm_reasoning_efforts: str = Field(default="low,medium,xhigh")
    llm_temperature: float = Field(default=0.2, ge=0.0, le=2.0)
    # Model request arguments (#1193). The served model and its chat template
    # are platform-owned and can change, so nothing is assumed about them:
    # LLM_EXTRA_BODY is one JSON object of extra chat-request body fields
    # (sampling parameters, chat_template_kwargs, ...) merged into every chat
    # request; LLM_EFFORT_TRANSPORT selects how the effort travels: top_level
    # (`reasoning_effort`, the default and the pre-#1193 bytes), chat_template
    # (`chat_template_kwargs.reasoning_effort`) or none (not sent). Both unset
    # send exactly the earlier request. Validated at startup, never per
    # request: model/messages/stream/stream_options are protected, and
    # max_tokens/max_completion_tokens/temperature/reasoning_effort are
    # refused because their own settings own them. The /tokenize count renders
    # the same template arguments (model_args.ModelRequestArgs).
    llm_extra_body: str = Field(default="")
    llm_effort_transport: EffortTransport = Field(default="top_level")

    # Context budgeting via tokenizer accounting:
    # budget = max_model_len - reserved_output_tokens - measured_system_prompt - safety_margin
    # Must not exceed the served window. Default 262144 since #1274, which
    # assumes the reasoning model serves at least that (was 32768, the Colab
    # stand-in's, #777); a lane or site serving less sets its window. With a server-verified prompt
    # count, the answer reserve plus the path's thinking reserve is also sent
    # as max_tokens, so a runaway generation ends as `length` instead of
    # running to the window (answer_core._output_cap). An estimator-only count
    # sends a cap only when the prompt's byte upper bound plus the reserves
    # fits the window; otherwise it stays uncapped as before.
    # Visible answers reached 2331 tokens in #759, above the old 1536 reserve.
    llm_max_model_len: int = Field(default=262144, ge=512, le=262144)
    llm_reserved_output_tokens: int = Field(default=2560, ge=128, le=16384)
    # Reasoning also consumes completion space. Keep this separate from the
    # answer reserve. xhigh thinking is provisionally priced at 8192 on both
    # paths until measured (#777).
    llm_thinking_reserve_tokens_simple: int = Field(default=8192, ge=0, le=16384)
    # Thinking reserve, complex path only (issue #298): high-effort thinking
    # draws from the same window as the answer, but the single 1536-token
    # output bucket priced none of it — 0.81 of complex L4 rows truncated at
    # prompt+completion = 4096 with reasoning p50 1120. The default is now
    # 8192 (provisional, #777; it was 1000 under #298). Pricing it into the
    # complex prompt budget trades excerpt chars for a prompt that can
    # actually finish.
    llm_thinking_reserve_tokens_complex: int = Field(default=8192, ge=0, le=16384)
    llm_token_safety_margin: int = Field(default=128, ge=0, le=1024)
    # Complex-path narrative cap above the largest chunk (~1150 tokens, #777).
    llm_max_chunk_tokens_narrative: int = Field(default=1200, ge=50, le=2048)
    llm_tokenize_timeout_s: float = Field(default=5.0, gt=0.0, le=60.0)
    # Where the verified prompt count comes from (#1266; agent/tokenizer.py,
    # docs/agent.md#token-count-sources). tokenize: the server's /tokenize,
    # else the estimator (the behaviour before #1266). completion_usage:
    # `usage.prompt_tokens` of a non-streaming 1-token chat completion built
    # by the generation's own body builder, for a gateway without /tokenize.
    # auto: /tokenize until it is pinned as not served, then completion_usage
    # under its own pin rules, chosen per count (a warn-only startup check
    # names the source); both pinned is the estimator. estimate: never ask the
    # server. Every count is bounded by LLM_TOKENIZE_TIMEOUT_S. Default auto
    # since #1274 (was tokenize): where /tokenize is served nothing changes;
    # where it is not, each verified count is one 1-token completion call.
    llm_token_count_source: TokenCountSource = Field(default="auto")
    llm_stream: bool = Field(default=False, description="Stream chat completions to measure TTFT")

    # Multi-turn chat engine and operator console
    chat_condense_enabled: bool = False
    # Antecedent-anchored follow-up retrieval (issue #1268; default on since
    # #1274): an identifier-free chat follow-up is also searched as the
    # previous user message, with no model call. Exclusive with condensation:
    # an explicit CHAT_CONDENSE_ENABLED=true turns this default off, and only
    # both set true explicitly is refused (_one_follow_up_mode).
    chat_followup_anchor_enabled: bool = True
    # Request-size guard for /v1/answer, /v1/chat and /ui (issue #1192): abuse
    # protection only, the one length refusal on those paths. The Open WebUI
    # Pipe valve MAX_BODY_CHARS must carry the same value.
    chat_max_body_chars: int = Field(default=131072, ge=1000, le=1048576)
    chat_max_turns: int = Field(default=10, ge=1, le=50)
    # Characters kept of each prior chat message (#1268; 4000 since #1274, was 1000).
    chat_max_prior_turn_chars: int = Field(default=4000, ge=200, le=5000)
    # Pasted images in chat (issue #1287; off by maintainer decision
    # 2026-11-17 until the site's `probe_gateway.py --probe-image` passes).
    # Off: a content-part list is today's 422 invalid_request and every
    # request is byte-identical. On: the latest user message of /v1/chat may
    # carry data-URL images, each read once by the reasoning model to feed
    # retrieval and attached to the answer call (docs/agent.md#chat-images).
    chat_images_enabled: bool = False
    # Per-image decoded bytes, images per request and pixels per image
    # (decision 7: 5 MiB, 3, the 2048 px browser downscale squared).
    chat_image_max_bytes: int = Field(default=5242880, ge=1024, le=20971520)
    chat_image_max_count: int = Field(default=3, ge=1, le=8)
    chat_image_max_pixels: int = Field(default=4194304, ge=4096, le=33554432)
    # Accepted image types, comma-separated, from png, jpeg, webp and gif. GIF
    # is parsed but not accepted by default (decision 7: screenshots are PNG
    # or JPEG, and only a GIF's first frame is meaningful).
    chat_image_types: str = Field(default="png,jpeg,webp")
    # The transcription call (decision 8): its completion cap, the characters
    # kept of its reply, and its own timeout (also bounded by half of what the
    # request deadline has left). One attempt, never retried. Its effort is the
    # quick depth's, the lowest LLM_REASONING_EFFORTS offers (maintainer
    # decision 2026-11-17), so turning images on never conflicts with the list.
    chat_image_read_max_tokens: int = Field(default=4096, ge=256, le=32768)
    chat_image_read_max_chars: int = Field(default=4000, ge=500, le=20000)
    chat_image_read_timeout_s: float = Field(default=60.0, gt=0, le=600)
    # Tokens priced per image in the answer prompt (decision 14): counts are
    # text-only, so each image adds this reserve. The default is an estimate
    # (2048x2048 px at 28x28 px per token is about 5350 tokens, rounded up);
    # a site sets the image_tokens its `--probe-image` measured through the
    # operator key LLM_IMAGE_TOKEN_RESERVE (256..65536; unset renders nothing).
    llm_image_token_reserve: int = Field(default=6144, ge=256, le=65536)
    ui_enabled: bool = False

    # Console answer feedback (issue #780). Off by default: no record, no
    # call, no behavior change. When on, finalized answers are sent best-effort
    # to the single-writer feedback service (never on the answer's critical
    # path) and the console can rate them. The bearer token is a Secret
    # reference, never logged. No rater identity is recorded (the agent port
    # is reachable without the OAuth proxy; attribution is PR B's to prove).
    feedback_enabled: bool = False
    feedback_url: str | None = None
    feedback_api_key: str | None = None
    feedback_queue_size: int = Field(default=256, ge=1, le=10000)
    feedback_timeout_s: float = Field(default=2.0, gt=0.0, le=30.0)
    # Bounded shutdown drain of queued records; what is left is counted dropped.
    feedback_drain_timeout_s: float = Field(default=2.0, ge=0.0, le=30.0)
    # Feedback SERVICE process only (the single SQLite writer): store path on
    # its RWO block PVC, its bearer token (Secret reference, never logged; the
    # agents' FEEDBACK_API_KEY carries the same value) and the retention
    # window its purge action enforces (ADR-0005: 180 days).
    feedback_store_path: str = "/data/feedback.sqlite3"
    feedback_service_token: str | None = None
    feedback_retention_days: int = Field(default=180, ge=1, le=3650)
    # The service schedules its own purge (ADR-0005, #804): the first attempt
    # this long after start, then every interval. Truncation retries are a
    # protected ladder in feedback/purge.py, not configuration.
    feedback_purge_first_delay_s: float = Field(default=30.0, ge=0.0, le=3600.0)
    feedback_purge_interval_s: float = Field(default=86400.0, ge=60.0, le=604800.0)

    # Request admission and total deadline (issue #374). EVERY value defaults
    # to the pre-#374 behaviour (0 = no limit / no deadline): selecting a
    # numeric envelope needs measurements on the real site, so no default
    # changes here. When request_max_concurrent > 0, product requests
    # (/v1/search, /v1/answer, /v1/chat*, /ui/chat*) take an admission slot
    # held until the response body finishes (SSE: until the stream closes);
    # up to request_queue_max more may wait at most request_queue_wait_s for
    # a slot, then (or when the queue is full) are refused with the stable
    # 503 `overloaded`. request_deadline_s bounds the whole request from
    # arrival (queue wait included) across condense/embed/search/rerank/
    # tokenize/model legs; expiry is the stable 504 `deadline_exceeded` (a
    # terminal SSE error frame once a stream has started). Probes
    # (/livez, /healthz, /metrics) are never admitted or limited.
    request_max_concurrent: int = Field(default=0, ge=0, le=1000)
    request_queue_max: int = Field(default=0, ge=0, le=1000)
    request_queue_wait_s: float = Field(default=5.0, ge=0.0, le=300.0)
    request_deadline_s: float = Field(default=0.0, ge=0.0, le=3600.0)
    # Request-body memory bounds (issue #1352, maintainer decision 2026-11-22:
    # 24 MiB cap, 128 MiB budget). request_max_body_bytes refuses a larger
    # body before any parse: a Content-Length above it, or a body without one
    # whose streamed bytes pass it (fixed 413 envelope). request_body_budget_bytes
    # is the per-replica sum of request bodies being read or served; a request
    # that cannot get its share waits WITHOUT reading its body (uvicorn stops
    # reading the socket) for at most request_queue_wait_s, then gets the
    # fixed 503 overloaded. Probes and other body-less requests never wait.
    # The budget must hold at least one capped body.
    request_max_body_bytes: int = Field(default=25165824, ge=1048576, le=268435456)
    request_body_budget_bytes: int = Field(default=134217728, ge=1048576, le=4294967296)
    # Embed-input size bound (issue #374), in characters of the exact text
    # sent to the dense embedding endpoint (query path: prefix + effective
    # query; ingest: header + heading path + context + chunk body). 0 = no
    # bound (pre-#374 behaviour: a 43,301-char JCL statement was embedded
    # whole). When set, an over-bound input is refused BEFORE any embed call
    # with a fixed error — never silently truncated: the query path answers
    # 422 invalid_request, and ingest records the whole document as an error
    # (no upsert, no completion). The embedding model's own window owns the
    # supported value; it is not an extraction rule.
    embed_max_input_chars: int = Field(default=0, ge=0, le=1_000_000)

    # Per-document ingest bounds (issue #374), checked in the parse worker
    # before the stage they bound; 0 = unbounded (pre-#374 behaviour). An
    # over-bound document is recorded as an explicit error (`DocumentTooLarge`)
    # and is never partially ingested or marked complete. These are NOT
    # extraction rules and do not enter the representation manifest.
    ingest_max_pdf_bytes: int = Field(default=0, ge=0)
    ingest_max_doc_pages: int = Field(default=0, ge=0)
    ingest_max_doc_chunks: int = Field(default=0, ge=0)

    # Where each parse worker makes its per-call private copy of the PDF it
    # parses (issue #1058). Empty = the default temp dir (local/CLI runs). The
    # ingest Job sets a directory on the /work scratch volume so copies do not
    # fill node ephemeral storage. Not an extraction rule; not in the manifest.
    ingest_parse_tmp_dir: str = ""

    # Bounded httpx2 connection-establishment retries (0-5). These fire only
    # when the request was never sent (DNS/refused), so they are safe for any
    # method. There is deliberately no request-level retry anywhere.
    http_connect_retries: int = Field(default=2, ge=0, le=5)
    http_max_connections: int = Field(default=200, ge=10, le=2000)
    http_max_keepalive_connections: int = Field(default=100, ge=5, le=1000)

    # /healthz probes keep separate budgets: /readyz is a local GET, while a
    # cold vLLM can legitimately take ~10s to answer the embed ping.
    health_qdrant_timeout_s: float = 5.0
    health_embed_timeout_s: float = 10.0
    # Rerank readiness (issue #578): the probe is a real 1x1 score request
    # against a GPU endpoint, so its outcome (up or down) is cached for the
    # TTL instead of firing on every kubelet tick; 0 = probe every scrape.
    health_rerank_timeout_s: float = Field(default=5.0, gt=0.0, le=60.0)
    health_rerank_ttl_s: float = Field(default=15.0, ge=0.0, le=300.0)

    # Serving-generation gate (issues #391 F3/F4): the agent resolves the
    # configured alias to its physical generation and validates that
    # generation's contract at most once per TTL window; every request is
    # bound to the validated physical name, so an alias swap cannot redirect
    # an in-flight request. 0 = validate every request (tests/paranoia);
    # bounded so recovery from a fixed generation is never stale forever.
    representation_cache_ttl_s: float = Field(default=5.0, ge=0.0, le=300.0)

    # Agent startup fail-fast (issue #20 PR D): embed_mode=hash is CI/dev only
    # and must be explicitly allowed (CI overlay sets ALLOW_HASH_MODE=true).
    # Prod (vllm) is validated eagerly at startup: DENSE_DIM / EMBED_* must
    # resolve before the agent listens.
    allow_hash_mode: bool = False
    log_level: str = "INFO"

    # OpenTelemetry tracing (issue #83). Default OFF — a deployment opts in by
    # pointing OTEL_EXPORTER_OTLP_ENDPOINT at its collector (Jaeger v2 OTLP/HTTP).
    # The endpoint is the bare collector origin: the exporter appends /v1/traces.
    # Bounded batch queue so a dead collector can never grow the heap; export
    # failures log and drop (tracing must never fail a request).
    otel_exporter_otlp_endpoint: str | None = None
    otel_sample_ratio: float = Field(default=1.0, ge=0.0, le=1.0)
    otel_export_queue_size: int = Field(default=2048, ge=64, le=65536)
    otel_export_timeout_ms: int = Field(default=5000, ge=100, le=60000)

    # Prometheus metrics (issue #187). Default OFF, mirroring tracing
    # opt-in: UWM scrapes GET /metrics only when the operator enables this.
    # No instruments are registered yet (WS3); the endpoint exposes process
    # and runtime defaults for pipeline verification.
    metrics_enabled: bool = False

    # Ingest. batch_size bounds (16-256, default 128) are project policy,
    # owned by docs/ingest.md and enforced here so no call site can grow a
    # magic number outside them.
    ingest_workers: int = Field(
        default_factory=lambda: max(1, available_cpus() - 1)
    )
    batch_size: int = Field(default=128, ge=16, le=256)
    # Embed+upsert ran serially in the parent process (274s of a 281s corpus
    # run while 23 parse workers idled). Parse workers now embed; this many
    # parallel streams drive the Qdrant upserts (default and bounds owned by
    # the ingest-only settings row in docs/agent.md).
    ingest_upsert_streams: int = Field(default=4, ge=1, le=8)
    # Paginated observer scans (issue #361): revision / marker / stray-sha
    # listings page through scroll with this page size. Throughput knob
    # only — correctness comes from paginating to exhaustion, never from
    # the size, so no call site may cap a listing at a fixed count.
    ingest_scan_page_size: int = Field(default=1000, ge=100, le=10000)
    # Bulk point copies (the staging clone and the completions transfer,
    # issue #1379) size each upsert request by estimated bytes, never by the
    # scan page: 1000 points at 4096 dimensions are about 52 MB of JSON,
    # over Qdrant's default 32 MiB request limit (service.max_request_size_mb).
    # The default keeps a margin under that limit.
    ingest_copy_request_bytes: int = Field(
        default=24 * 1024 * 1024, ge=1024 * 1024, le=32 * 1024 * 1024
    )
    # Bulk-load mode: disable HNSW builds during the initial corpus load and
    # restore after (see set_bulk_indexing in ingest/qdrant_io.py for the
    # measured caveat) — never for incremental prod runs.
    ingest_bulk_load: bool = False
    # Alias publication (issue #359) is the only real-run ingest mode: ingest
    # converges a versioned staging collection (an exact API copy of live)
    # and atomically swaps the collection alias only after every document
    # verifies — readers see a complete old or complete new generation,
    # never a partial mix. In-place ingest was retired (#360); the field
    # remains only so an explicit INGEST_ALIAS_PUBLISH=false fails closed
    # instead of being silently ignored.
    ingest_alias_publish: bool = True

    @model_validator(mode="after")
    def _one_follow_up_mode(self) -> Settings:
        """One follow-up mode (#1268). Anchoring is on by default (#1274), so
        an explicit condense with the anchor left unset turns the anchor
        default off: a deployment that enabled condensation before #1274
        keeps starting and condensing. Both set true explicitly is refused.
        Every source (init, environment, dotenv) marks a field it supplies as
        set, so `model_fields_set` tells a default from an explicit value."""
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
        """Worst-case per-leg timeout overrun of one in-flight follow-up search
        (ADR-0013 D4): dense embed + Qdrant + optional rerank."""
        overrun = float(self.embed_timeout_s) + float(self.qdrant_timeout_s)
        if self.rerank_enabled:
            overrun += float(self.rerank_timeout_s)
        return overrun

    @model_validator(mode="after")
    def _research_mode_bounds(self) -> Settings:
        """ADR-0013 D4 / #1325: refuse enabling research mode at startup when
        REQUEST_DEADLINE_S is unset or cannot cover the stage budget plus one
        in-flight search's per-leg timeouts."""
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
        """The accepted image types (#1287); refuses an unknown, duplicate or
        empty list instead of dropping entries."""
        parts = [part.strip() for part in self.chat_image_types.split(",")]
        if (not parts or any(p not in CHAT_IMAGE_TYPES for p in parts)
                or len(set(parts)) != len(parts)):
            raise ValueError("CHAT_IMAGE_TYPES must list distinct types from png, jpeg, webp, gif")
        return frozenset(parts)

    @model_validator(mode="after")
    def _model_request_args_are_valid(self) -> Settings:
        """Fail closed at startup (#1193): a refused extra body never reaches
        a request. Messages name fields, not supplied values."""
        self.model_request_args()
        return self

    def model_request_args(self) -> ModelRequestArgs:
        """The configured extra body and effort transport as the one value
        the chat-body builder and the tokenizer share."""
        return ModelRequestArgs(
            extra_body=parse_body_fields(self.llm_extra_body, name="LLM_EXTRA_BODY"),
            effort_transport=self.llm_effort_transport,
        )

    def reasoning_efforts(self) -> tuple[ReasoningEffort, ...]:
        """Declared efforts in ascending vocabulary order; refuses unknown,
        duplicate or empty entries instead of dropping them."""
        parts = [part.strip() for part in self.llm_reasoning_efforts.split(",")]
        if not parts or any(part not in REASONING_EFFORTS for part in parts) or len(set(parts)) != len(parts):
            raise ValueError("LLM_REASONING_EFFORTS must list distinct low/medium/high/xhigh values")
        return tuple(effort for effort in REASONING_EFFORTS if effort in parts)

    def reasoning_depth_effort(self, depth: ReasoningDepth) -> ReasoningEffort | None:
        """The effort a symbolic depth resolves to (#1289): quick the lowest
        offered effort, thorough the highest, standard None, so the answer
        core keeps the simple/complex default exactly as with no field. The
        image transcription call (#1287) also goes at the quick effort."""
        if depth == "standard":
            return None
        efforts = self.reasoning_efforts()
        return efforts[0] if depth == "quick" else efforts[-1]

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
    # Pinned sparse-weights revision (issue #362): mirrors the `revision`
    # line in bm25-weights.sha256 (a test pins them equal — bump together
    # in a dedicated PR, never drive-by). Recorded in the manifest; weight
    # changes alter every sparse vector, so this is re-embed-required.
    bm25_weights_revision: str = "22b8d2af71a76161e18dd432d2cee0eefa66e412"

    # Cross-encoder reranker (issue #76 PR-02).
    # Feature flag, default off for byte-identical legacy path.
    rerank_enabled: bool = False
    rerank_model: str = "BAAI/bge-reranker-v2-m3"
    rerank_base_url: str | None = None
    # Gateway virtual key for the rerank endpoint. Unset keeps keyless shape.
    rerank_api_key: str | None = None
    # Which scoring leg HttpReranker tries first: vLLM's proprietary
    # `/v1/score` or the Cohere/TEI-standard `/v1/rerank` that gateways
    # (LiteLLM) serve. The other leg stays the fallback either way, so a
    # wrong choice costs one failed call per batch, never a wrong ranking.
    # Default keeps the legacy wire order byte-identical.
    rerank_endpoint_order: Literal["score_first", "rerank_first"] = "score_first"
    rerank_candidates: int = Field(default=50, ge=10, le=100)
    rerank_batch_size: int = Field(default=32, ge=1, le=128)
    rerank_timeout_s: float = Field(default=5.0, ge=0.5, le=30.0)
    # Fusion of the cross-encoder score with the pre-rerank RRF score inside
    # rerank_candidates (both min-max normalized over the candidate pool):
    # 1.0 = legacy cross-encoder-only order, 0.0 = RRF order exactly (blend
    # ties break by RRF, then stable input order which is already RRF order;
    # the cross-encoder still scores and attaches rerank_score, so 0.0 is the
    # ablation that isolates the CE signal). Mid values keep RRF rank-1s
    # unless the cross-encoder strongly disagrees (measured churn on the
    # real-corpus holdout: CE-only promotes 3 but demotes 3).
    rerank_fusion_alpha: float = Field(default=1.0, ge=0.0, le=1.0)

    # Zowe MCP live state (ADR-0003, phase 2: client + routing only — no
    # prompt wiring yet). Default off; enabling without ZOWE_MCP_BASE_URL
    # refuses at lifespan. Timeouts/caps are dedicated (short, bounded),
    # never the 300s answer budget.
    zowe_mcp_enabled: bool = False
    zowe_mcp_base_url: str | None = None
    zowe_mcp_auth_token: str | None = None
    # The docs Pipe's read secret (ADR-0012 D3(e), #1400): a Secret
    # reference. A Docs request plans a read only when it presents this value
    # (and an audit tag); unset or not 32+ of A-Z a-z 0-9 _ - after stripping
    # surrounding whitespace, no request reads. Never logged.
    zowe_mcp_pipe_secret: str | None = None
    zowe_mcp_timeout_s: float = Field(default=15.0, gt=0.0, le=120.0)
    zowe_mcp_max_bytes: int = Field(default=262144, ge=1000, le=1000000)
    zowe_mcp_dry_run: bool = False

    # Exact-evidence reads (issue #405): one whole retained chunk per call,
    # never a prefix, so a chunk larger than the cap is an explicit 413. The
    # deadline bounds the whole read (alias, control and point lookups); each
    # Qdrant call is additionally bounded by qdrant_timeout_s.
    evidence_max_bytes: int = Field(default=65536, ge=1024, le=1048576)
    evidence_timeout_s: float = Field(default=10.0, gt=0.0, le=60.0)

    # Contextual retrieval (issue #78): an LLM-generated 1-2 sentence
    # situating prefix per chunk, embedded with the chunk. Default off —
    # enabling changes every dense vector, so the collection must be
    # recreated. Calls run sequentially inside each parse worker; worker
    # count (INGEST_WORKERS) is the throughput knob, so there is no
    # separate concurrency setting.
    contextual_embed_enabled: bool = False
    context_llm_base_url: str | None = None
    context_llm_model: str | None = None
    # Gateway virtual key for the contextual-gist endpoint. Unset keeps
    # the keyless wire shape.
    context_llm_api_key: str | None = None
    # Short-call budget, distinct from the 300s answer timeout: context
    # generation is a 1-2 sentence completion, never a reasoning trace.
    context_llm_timeout_s: float = Field(default=30.0, gt=0.0, le=300.0)
    # Deterministic cap so the embed-window budget pin stays provable
    # (tests/test_embed_budget.py accounts for this prefix length).
    context_max_chars: int = Field(default=500, ge=50, le=2000)
    # Sidecar cache file; None resolves to a sibling of the --progress
    # inventory in run_ingest.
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
        """Explicitly selected create_collection distribution knobs
        (issue #360): only set policy travels to the corpus and completion
        constructors, so unset reproduces today's server-default creation
        exactly. One helper so the two collections cannot drift apart."""
        kwargs: dict[str, int] = {}
        if self.qdrant_shard_number is not None:
            kwargs["shard_number"] = self.qdrant_shard_number
        if self.qdrant_replication_factor is not None:
            kwargs["replication_factor"] = self.qdrant_replication_factor
        if self.qdrant_write_consistency_factor is not None:
            kwargs["write_consistency_factor"] = self.qdrant_write_consistency_factor
        return kwargs

    def qdrant_peer_endpoints(self) -> tuple[str, ...]:
        """Parsed direct peer endpoints: comma-split, stripped, empties
        dropped. Duplicates are kept — the placement gate refuses them as
        a misconfiguration (duplicate peer identities) rather than
        silently deduping one peer into several copies."""
        if not self.qdrant_peer_urls:
            return ()
        return tuple(
            part.strip() for part in self.qdrant_peer_urls.split(",") if part.strip()
        )

    def require_embed(self) -> tuple[str, str]:
        if self.embed_mode == "hash":
            # Hash mode never contacts an embedding endpoint.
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
        """Fail fast for contextual ingest: a cheap chat model endpoint and
        model name must be configured. Deliberately separate from the
        reasoning-model knob — per-chunk gist generation is a short,
        high-volume workload, not an answer."""
        if not self.context_llm_base_url or not self.context_llm_model:
            raise RuntimeError(
                "CONTEXT_LLM_BASE_URL and CONTEXT_LLM_MODEL must be set when "
                "CONTEXTUAL_EMBED_ENABLED=true."
            )
        return self.context_llm_base_url, self.context_llm_model


def load_settings() -> Settings:
    return Settings()
