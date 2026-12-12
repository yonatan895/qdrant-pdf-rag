"""Config fail-fast behavior (architecture.md section 5.2)."""

import json

import pytest
from pydantic import ValidationError

from mainframe_rag.config import CHAT_FOLLOWUP_MODES_CONFLICT, Settings


def test_reasoning_model_required():
    s = Settings(llm_model_reasoning=None, _env_file=None)
    with pytest.raises(RuntimeError, match="reasoning"):
        s.require_reasoning_model()


def test_env_loads(monkeypatch):
    monkeypatch.setenv("DENSE_DIM", "768")
    s = Settings(_env_file=None)
    assert s.require_dense_dim() == 768
    assert s.qdrant_collection == "mainframe_manuals"
    assert s.qdrant_snapshots_dir == "/qdrant/snapshots"


def test_collection_policy_env_override(monkeypatch):
    """Unset keeps the server default (None)."""
    s = Settings(_env_file=None)
    assert s.collection_distribution_kwargs() == {}
    monkeypatch.setenv("QDRANT_SHARD_NUMBER", "6")
    monkeypatch.setenv("QDRANT_REPLICATION_FACTOR", "2")
    monkeypatch.setenv("QDRANT_WRITE_CONSISTENCY_FACTOR", "1")
    s = Settings(_env_file=None)
    assert s.qdrant_shard_number == 6
    assert s.qdrant_replication_factor == 2
    assert s.qdrant_write_consistency_factor == 1
    assert s.collection_distribution_kwargs() == {
        "shard_number": 6,
        "replication_factor": 2,
        "write_consistency_factor": 1,
    }


def test_peer_endpoints_env_override(monkeypatch):
    """Unset means unconfigured, never inferred."""
    assert Settings(_env_file=None).qdrant_peer_endpoints() == ()
    monkeypatch.setenv(
        "QDRANT_PEER_URLS", "http://qdrant-0:6333,http://qdrant-1:6333"
    )
    s = Settings(_env_file=None)
    assert s.qdrant_peer_endpoints() == (
        "http://qdrant-0:6333",
        "http://qdrant-1:6333",
    )


def test_collection_policy_rejects_non_positive(monkeypatch):
    monkeypatch.setenv("QDRANT_REPLICATION_FACTOR", "0")
    with pytest.raises(ValidationError):
        Settings(_env_file=None)
    monkeypatch.delenv("QDRANT_REPLICATION_FACTOR")
    with pytest.raises(ValidationError):
        Settings(_env_file=None, qdrant_shard_number=0)


def test_alias_publication_is_the_only_ingest_mode(monkeypatch):
    """In-place ingest was retired: an explicit opt-out fails closed, never ignored."""
    assert Settings(_env_file=None).ingest_alias_publish is True
    monkeypatch.setenv("INGEST_ALIAS_PUBLISH", "true")
    assert Settings(_env_file=None).ingest_alias_publish is True
    monkeypatch.setenv("INGEST_ALIAS_PUBLISH", "false")
    with pytest.raises(ValueError, match="in-place ingest was retired"):
        Settings(_env_file=None)


def test_require_context_llm_fails_closed():
    """Never a silent fallback to header-only embeddings."""
    s = Settings(
        _env_file=None,
        contextual_embed_enabled=True,
        context_llm_base_url=None,
        context_llm_model=None,
    )
    with pytest.raises(RuntimeError, match="CONTEXT_LLM_BASE_URL"):
        s.require_context_llm()


@pytest.mark.parametrize("field", ["llm_reasoning_effort_simple", "llm_reasoning_effort_complex"])
@pytest.mark.parametrize("effort", ["xhigh"])
@pytest.mark.parametrize("from_env", [False, True])
def test_reasoning_effort_round_trips_configuration(monkeypatch, field, effort, from_env):
    monkeypatch.delenv(field.upper(), raising=False)
    domain = "low,medium,high,xhigh"  # every value is a member of the served set
    if from_env:
        monkeypatch.setenv(field.upper(), effort)
        monkeypatch.setenv("LLM_REASONING_EFFORTS", domain)
        settings = Settings(_env_file=None)
    else:
        settings = Settings(_env_file=None, **{field: effort, "llm_reasoning_efforts": domain})
    assert getattr(settings, field) == effort


@pytest.mark.parametrize(("efforts", "simple", "complex_", "expected"), [
    ("low,medium,high", "low", "high", ("low", "medium", "high")),
    (" xhigh , low,medium ", "low", "xhigh", ("low", "medium", "xhigh")),  # ascending, stripped
])
def test_served_efforts_parse_in_vocabulary_order(monkeypatch, efforts, simple, complex_, expected):
    for name in ("LLM_REASONING_EFFORTS", "LLM_REASONING_EFFORT_SIMPLE", "LLM_REASONING_EFFORT_COMPLEX"):
        monkeypatch.delenv(name, raising=False)
    settings = Settings(_env_file=None, llm_reasoning_efforts=efforts,
                        llm_reasoning_effort_simple=simple, llm_reasoning_effort_complex=complex_)
    assert settings.reasoning_efforts() == expected


@pytest.mark.parametrize(("overrides", "field"), [
    # A served domain without a selected effort must not start; medium is the default
    # and in every shipped domain, so the counterexample selects xhigh explicitly.
    ({"llm_reasoning_efforts": "low,medium,high", "llm_reasoning_effort_simple": "xhigh"},
     "LLM_REASONING_EFFORT_SIMPLE"),
    ({"llm_reasoning_efforts": "low,medium,high", "llm_reasoning_effort_simple": "low",
      "llm_reasoning_effort_complex": "xhigh"}, "LLM_REASONING_EFFORT_COMPLEX"),
    ({"llm_reasoning_efforts": "low,high"}, "LLM_REASONING_EFFORT_SIMPLE"),  # default medium not served
    ({"llm_reasoning_efforts": "low,low,high"}, "LLM_REASONING_EFFORTS"),
    ({"llm_reasoning_efforts": "low,maximal-private,high"}, "LLM_REASONING_EFFORTS"),
    ({"llm_reasoning_efforts": ""}, "LLM_REASONING_EFFORTS"),
])
def test_efforts_outside_the_served_set_refuse_startup(monkeypatch, overrides, field):
    from pydantic import ValidationError

    for name in ("LLM_REASONING_EFFORTS", "LLM_REASONING_EFFORT_SIMPLE", "LLM_REASONING_EFFORT_COMPLEX"):
        monkeypatch.delenv(name, raising=False)
    with pytest.raises(ValidationError) as caught:
        Settings(_env_file=None, **overrides)
    message = "; ".join(error["msg"] for error in caught.value.errors())
    assert field in message and "maximal-private" not in message


def test_dense_reuse_takes_fresh_or_report_and_refuses_reuse_with_a_fixed_text(monkeypatch):
    """Taking stored vectors is not built yet: INGEST_DENSE_REUSE=reuse refuses start-up with
    one fixed text, whatever else is set."""
    from pydantic import ValidationError

    assert Settings(_env_file=None).ingest_dense_reuse == "fresh"
    monkeypatch.setenv("INGEST_DENSE_REUSE", "report")
    assert Settings(_env_file=None).ingest_dense_reuse == "report"
    monkeypatch.setenv("INGEST_DENSE_REUSE", "reuse")
    with pytest.raises(ValidationError) as caught:
        Settings(_env_file=None)
    assert [error["msg"] for error in caught.value.errors()] == [
        "Value error, INGEST_DENSE_REUSE=reuse is not available in this release: set fresh or report"]


def test_reasoning_effort_validation():
    import pytest
    from pydantic import ValidationError

    with pytest.raises(ValidationError):
        Settings(_env_file=None, llm_reasoning_effort_simple="ultra")  # type: ignore[arg-type]

    with pytest.raises(ValidationError):
        Settings(_env_file=None, llm_reasoning_effort_complex="extreme")  # type: ignore[arg-type]


def test_rerank_endpoint_order_validation():
    """Fails at startup, never as a silent score-first at request time."""
    from pydantic import ValidationError

    assert Settings(_env_file=None, rerank_endpoint_order="rerank_first").rerank_endpoint_order == "rerank_first"
    with pytest.raises(ValidationError):
        Settings(_env_file=None, rerank_endpoint_order="bogus")  # type: ignore[arg-type]


def test_otel_bounds_are_enforced():
    """Bounded so a dead collector cannot grow the heap."""
    with pytest.raises(ValidationError):
        Settings(_env_file=None, otel_sample_ratio=1.5)  # type: ignore[arg-type]
    with pytest.raises(ValidationError):
        Settings(_env_file=None, otel_export_queue_size=32)  # type: ignore[arg-type]
    with pytest.raises(ValidationError):
        Settings(_env_file=None, otel_export_timeout_ms=50)  # type: ignore[arg-type]


def test_chat_bounds_are_enforced():
    with pytest.raises(ValidationError):
        Settings(_env_file=None, chat_max_body_chars=500)
    with pytest.raises(ValidationError):
        Settings(_env_file=None, chat_max_body_chars=2_000_000)
    with pytest.raises(ValidationError):
        Settings(_env_file=None, chat_max_turns=0)
    with pytest.raises(ValidationError):
        Settings(_env_file=None, chat_max_turns=201)
    with pytest.raises(ValidationError):
        Settings(_env_file=None, chat_max_prior_turn_chars=100)
    with pytest.raises(ValidationError):
        Settings(_env_file=None, chat_max_prior_turn_chars=200_001)


def test_request_body_bounds_are_enforced():
    """The budget must hold one capped body, or no body could ever be admitted."""
    mib = 1024 * 1024
    with pytest.raises(ValidationError, match="REQUEST_BODY_BUDGET_BYTES must be at least"):
        Settings(_env_file=None, request_max_body_bytes=32 * mib, request_body_budget_bytes=16 * mib)
    with pytest.raises(ValidationError):
        Settings(_env_file=None, request_max_body_bytes=mib - 1)
    with pytest.raises(ValidationError):
        Settings(_env_file=None, request_max_body_bytes=256 * mib + 1, request_body_budget_bytes=1024 * mib)
    equal = Settings(_env_file=None, request_max_body_bytes=8 * mib, request_body_budget_bytes=8 * mib)
    assert (equal.request_max_body_bytes, equal.request_body_budget_bytes) == (8 * mib, 8 * mib)


@pytest.mark.parametrize("field,low,high", [
    ("answer_hit_limit", 1, 100), ("retrieve_max_chunks_per_doc", 1, 10),
    ("answer_expand_budget", 0, 128), ("answer_expand_per_hit", 1, 16),
    ("answer_window_per_side", 1, 32), ("answer_window_budget", 0, 1024),
    ("answer_window_hits", 1, 100),
])
def test_answer_depth_bounds_are_enforced(field, low, high):
    """The air-gap mapper and chart schema mirror these ranges; neighbour-expansion
    bounds are Settings-only."""
    for value in (low, high):
        assert getattr(Settings(_env_file=None, **{field: value}), field) == value
    for value in (low - 1, high + 1):
        with pytest.raises(ValidationError):
            Settings(_env_file=None, **{field: value})


def test_bearer_auth_headers_matrix():
    """Blank keys yield no header (never `Bearer None`); a pasted key is stripped."""
    from mainframe_rag.config import bearer_auth_headers

    assert bearer_auth_headers(None) == {}
    assert bearer_auth_headers("") == {}
    assert bearer_auth_headers("   ") == {}
    assert bearer_auth_headers("sk-test-key") == {"Authorization": "Bearer sk-test-key"}
    assert bearer_auth_headers("  sk-test-key\n") == {"Authorization": "Bearer sk-test-key"}


@pytest.mark.parametrize("reserve", [16384])
def test_simple_thinking_reserve_loads_from_env(monkeypatch, reserve):
    monkeypatch.setenv("LLM_THINKING_RESERVE_TOKENS_SIMPLE", str(reserve))
    settings = Settings(_env_file=None)
    assert settings.llm_thinking_reserve_tokens_simple == reserve
    assert settings.llm_thinking_reserve_tokens_complex == 8192
    assert settings.llm_max_model_len == 262144


@pytest.mark.parametrize("reserve", [-1, 65537])
def test_simple_thinking_reserve_rejects_out_of_range(reserve):
    with pytest.raises(ValidationError):
        Settings(_env_file=None, llm_thinking_reserve_tokens_simple=reserve)


def test_gateway_api_keys_load_from_env(monkeypatch):
    monkeypatch.setenv("LLM_API_KEY", "sk-llm")
    monkeypatch.setenv("EMBED_API_KEY", "sk-embed")
    monkeypatch.setenv("RERANK_API_KEY", "sk-rerank")
    monkeypatch.setenv("CONTEXT_LLM_API_KEY", "sk-context")
    s = Settings(_env_file=None)
    assert s.llm_api_key == "sk-llm"
    assert s.embed_api_key == "sk-embed"
    assert s.rerank_api_key == "sk-rerank"
    assert s.context_llm_api_key == "sk-context"


def test_model_validation_error_hides_secret_input(monkeypatch):
    """A model-level failure must not echo the settings repr, which holds gateway keys."""
    key = "synthetic-key-abcdefghijklmnop"
    monkeypatch.setenv("LLM_API_KEY", key)
    for name in ("LLM_REASONING_EFFORT_SIMPLE", "LLM_REASONING_EFFORT_COMPLEX"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("LLM_REASONING_EFFORTS", "low")
    with pytest.raises(ValidationError) as caught:
        Settings(_env_file=None)
    message = str(caught.value)
    assert key not in message
    assert key[:6] not in message
    assert "input_value" not in message


def test_field_validation_error_hides_input_value(monkeypatch):
    monkeypatch.setenv("ANSWER_TIMEOUT_S", "not-a-number")
    with pytest.raises(ValidationError) as caught:
        Settings(_env_file=None)
    assert "not-a-number" not in str(caught.value)


# AGENTS.md: no silent default changes. Every Settings field is pinned here so a change
# fails CI; host-dependent `ingest_workers` pins its factory (asserted separately).
PINNED_SETTING_DEFAULTS: dict[str, object] = {
    "qdrant_url": "http://localhost:6333",
    "qdrant_api_key": None,
    "qdrant_collection": "mainframe_manuals",
    "qdrant_snapshots_dir": "/qdrant/snapshots",
    "qdrant_timeout_s": 30,
    "qdrant_ingest_timeout_s": 120,
    "qdrant_shard_number": None,
    "qdrant_replication_factor": None,
    "qdrant_write_consistency_factor": None,
    "qdrant_peer_urls": None,
    "embed_mode": "vllm",
    "embed_base_url": None,
    "embed_model": None,
    "embed_api_key": None,
    "dense_dim": 4096,
    "embed_timeout_s": 60.0,
    "embed_request_max_chars": 48_000,
    "embed_request_max_inputs": 16,
    "embed_request_streams": 1,
    "embed_model_revision": "",
    "llm_base_url": None,
    "llm_model_reasoning": None,
    "llm_api_key": None,
    "answer_timeout_s": 300.0,
    "prompt_max_context_chars": 32000,
    "prompt_max_context_chars_complex": 32000,
    "prompt_max_chunk_chars": 4000,
    "prompt_max_chunk_chars_complex": 4000,
    "query_max_chars": 2000,
    "splunk_context_max_chars": 4000,
    "prompt_order": "retrieval",
    "answer_coding_mode_enabled": True,
    "answer_spl_mode_enabled": False,  # off pending maintainer sign-off
    "state_of_play_enabled": False,
    "state_of_play_max_tokens": 900,
    "state_of_play_zos_strip_enabled": False,
    "dense_query_prefix": (
        "Instruct: Given a web search query, retrieve relevant passages that answer the query\nQuery: "
    ),
    "acronym_expansion_enabled": False,
    "query_hebrew_prefix_variants_enabled": False,
    "query_hebrew_prefixes": "ה,ב,ל,מ,ש,ו,כ,וה,שה,מה,וב,ול,ומ,וש,וכ,שב,של,שמ,כש,מש",
    "query_hebrew_variant_max_terms": 1024,
    "query_hebrew_markers_enabled": False,
    "query_hebrew_trap_screen_enabled": False,
    "retrieve_name_phrase_enabled": False,
    "retrieve_name_phrase_timeout_ms": 2000,
    "ingest_text_phrase_index_enabled": False,
    "comparative_split_enabled": True,
    "diagnostic_dualpath_enabled": False,
    "rrf_k": 60,
    "dense_hnsw_ef": 128,
    "dense_quant_rescore": True,
    "dense_quant_oversampling": 2.0,
    "rrf_weight_dense_nl": 1.0,
    "rrf_weight_sparse_nl": 1.0,
    "rrf_weight_dense_identifier": 1.0,
    "rrf_weight_sparse_identifier": 3.0,
    "rrf_sparse_boost_syntax": 1.0,
    "rrf_sparse_boost_table": 1.0,
    "retrieve_max_chunks_per_page": 1,
    "retrieve_max_chunks_per_doc": 5,
    "answer_hit_limit": 16,
    "llm_reasoning_effort_simple": "medium",
    "llm_reasoning_effort_complex": "medium",
    "answer_select_enabled": True,
    "answer_select_candidates": 40,
    "answer_select_timeout_s": 0,
    "answer_expand_enabled": True,
    "answer_expand_budget": 16,
    "answer_expand_per_hit": 4,
    "answer_window_enabled": False,
    "answer_window_per_side": 8,
    "answer_window_budget": 256,
    "answer_window_hits": 8,
    "answer_currency_line_enabled": False,
    "identifier_lookups_enabled": False,
    "identifier_lookups_max": 24,
    "identifier_lookups_concurrency": 4,
    "identifier_lookups_budget_s": 10.0,
    "identifier_lookups_packed_excerpts": 32,
    "read_whole_enabled": False,
    "read_whole_token_budget": 65536,
    "read_whole_max_documents": 4,
    "read_whole_max_chunks": 256,
    "read_whole_page_size": 64,
    "read_whole_budget_s": 10.0,
    "read_whole_libraries": "",
    "read_whole_companions": "",
    "research_mode_enabled": False,
    "research_max_rounds": 2,
    "research_max_searches": 3,
    "research_stage_budget_s": 30.0,
    "research_max_packed_excerpts": 24,
    "research_plan_max_excerpts": 16,
    "research_plan_excerpt_chars": 2000,
    "research_plan_max_tokens": 8192,
    "research_select_enabled": False,
    "chat_stream_progress_enabled": False,
    "tool_research_enabled": False,
    "tool_research_tools": "",
    "tool_research_entry_secret": None,
    "tool_research_max_steps": 6,
    "tool_research_max_zos_calls": 2,
    "tool_research_max_searches": 2,
    "tool_research_splunk_url": None,
    "tool_research_splunk_secret": None,
    "tool_research_max_splunk_calls": 2,
    "tool_research_splunk_timeout_s": 60.0,
    "tool_research_splunk_paced_check": False,
    "tool_research_gitlab_url": None,
    "tool_research_gitlab_secret": None,
    "tool_research_max_gitlab_calls": 2,
    "tool_research_gitlab_timeout_s": 30.0,
    "tool_research_stage_budget_s": 20.0,
    "tool_research_answer_reserve_s": 232.0,
    "tool_research_deadline_s": 0.0,
    "tool_research_plan_max_tokens": 8192,
    "llm_reasoning_efforts": "low,medium,xhigh",
    "llm_temperature": 0.2,
    "llm_extra_body": "",
    "llm_effort_transport": "top_level",
    "llm_max_model_len": 262144,
    "llm_reserved_output_tokens": 2560,
    "llm_thinking_reserve_tokens_simple": 8192,
    "llm_thinking_reserve_tokens_complex": 8192,
    "llm_token_safety_margin": 128,
    "llm_max_chunk_tokens_narrative": 1200,
    "llm_tokenize_timeout_s": 5.0,
    "llm_token_count_source": "auto",
    "llm_stream": False,
    "chat_condense_enabled": False,
    "chat_followup_anchor_enabled": True,
    "chat_max_body_chars": 131072,
    "chat_max_turns": 10,
    "chat_max_prior_turn_chars": 4000,
    "chat_images_enabled": False,  # off until the site's --probe-image passes
    "chat_image_max_bytes": 5242880,
    "chat_image_max_count": 3,
    "chat_image_max_pixels": 4194304,
    "chat_image_types": "png,jpeg,webp",
    "chat_image_read_max_tokens": 4096,
    "chat_image_read_max_chars": 4000,
    "chat_image_read_timeout_s": 60.0,
    "llm_image_token_reserve": 6144,
    "feedback_enabled": False,
    "feedback_url": None,
    "feedback_api_key": None,
    "feedback_queue_size": 256,
    "feedback_timeout_s": 2.0,
    "feedback_drain_timeout_s": 2.0,
    "feedback_store_path": "/data/feedback.sqlite3",
    "feedback_service_token": None,
    "feedback_retention_days": 180,
    "feedback_purge_first_delay_s": 30.0,
    "feedback_purge_interval_s": 86400.0,
    "request_max_concurrent": 0,
    "request_queue_max": 0,
    "request_queue_wait_s": 5.0,
    "request_deadline_s": 0.0,
    "request_max_body_bytes": 25165824,  # 24 MiB
    "request_body_budget_bytes": 134217728,  # 128 MiB
    "embed_max_input_chars": 0,
    "ingest_max_pdf_bytes": 0,
    "ingest_max_doc_pages": 0,
    "ingest_max_doc_chunks": 0,
    "ingest_text_md_enabled": True,
    "ingest_text_txt_enabled": False,
    "ingest_max_text_bytes": 8388608,  # 8 MiB
    "ingest_max_text_line_chars": 16384,
    "ingest_hold_before_switch": False,
    "ingest_parse_tmp_dir": "",
    "http_connect_retries": 2,
    "http_max_connections": 200,
    "http_max_keepalive_connections": 100,
    "health_qdrant_timeout_s": 5.0,
    "health_embed_timeout_s": 10.0,
    "health_rerank_timeout_s": 5.0,
    "health_rerank_ttl_s": 15.0,
    "representation_cache_ttl_s": 5.0,
    "allow_hash_mode": False,
    "log_level": "INFO",
    "otel_exporter_otlp_endpoint": None,
    "otel_sample_ratio": 1.0,
    "otel_export_queue_size": 2048,
    "otel_export_timeout_ms": 5000,
    "metrics_enabled": False,
    "batch_size": 128,
    "ingest_upsert_streams": 4,
    "ingest_scan_page_size": 1000,
    "ingest_copy_request_bytes": 25165824,  # 24 MiB, under the 32 MiB server limit
    "ingest_bulk_load": False,
    "ingest_alias_publish": True,
    "dense_quantization": "scalar_int8",
    "ingest_dense_reuse": "fresh",
    "bm25_model": "Qdrant/bm25",
    "bm25_cache_dir": None,
    "bm25_weights_revision": "22b8d2af71a76161e18dd432d2cee0eefa66e412",
    "rerank_enabled": False,
    "rerank_model": "BAAI/bge-reranker-v2-m3",
    "rerank_base_url": None,
    "rerank_api_key": None,
    "rerank_endpoint_order": "score_first",
    "rerank_candidates": 50,
    "rerank_batch_size": 32,
    "rerank_timeout_s": 5.0,
    "rerank_fusion_alpha": 1.0,
    "zowe_mcp_enabled": False,
    "zowe_mcp_base_url": None,
    "zowe_mcp_auth_token": None,
    "zowe_mcp_pipe_secret": None,
    "zowe_mcp_timeout_s": 15.0,
    "zowe_mcp_max_bytes": 262144,
    "zowe_mcp_dry_run": False,
    "evidence_max_bytes": 65536,
    "evidence_timeout_s": 10.0,
    "contextual_embed_enabled": False,
    "context_llm_base_url": None,
    "context_llm_model": None,
    "context_llm_api_key": None,
    "context_llm_timeout_s": 30.0,
    "context_max_chars": 500,
    "context_cache_path": None,
    "name_sweep_enabled": False,
    "name_sweep_max_chunks": 2000,
    "name_sweep_max_pages": 16,
    "name_sweep_timeout_s": 10.0,
}


_MODEL_ARG_KEYS = ("LLM_EXTRA_BODY", "LLM_EFFORT_TRANSPORT")


@pytest.mark.parametrize("from_env", [False, True])
def test_model_request_arguments_round_trip_configuration(monkeypatch, from_env):
    for name in _MODEL_ARG_KEYS:
        monkeypatch.delenv(name, raising=False)
    raw = '{"top_k": 20, "chat_template_kwargs": {"enable_thinking": false, "nested": {"a": [1, 2.5, null]}}}'
    if from_env:
        monkeypatch.setenv("LLM_EXTRA_BODY", raw)
        monkeypatch.setenv("LLM_EFFORT_TRANSPORT", "chat_template")
        settings = Settings(_env_file=None)
    else:
        settings = Settings(_env_file=None, llm_extra_body=raw, llm_effort_transport="chat_template")
    args = settings.model_request_args()
    assert args.effort_transport == "chat_template"
    assert args.extra_body == {
        "top_k": 20, "chat_template_kwargs": {"enable_thinking": False, "nested": {"a": [1, 2.5, None]}}}
    for name in _MODEL_ARG_KEYS:
        monkeypatch.delenv(name, raising=False)
    unset = Settings(_env_file=None, llm_extra_body="  ").model_request_args()
    assert (dict(unset.extra_body), unset.effort_transport) == ({}, "top_level")


@pytest.mark.parametrize(("overrides", "named"), [
    # Protected: the application builds these.
    *[({"llm_extra_body": json.dumps({key: 1})}, key) for key in ("model", "messages", "stream", "stream_options")],
    # Owned by another setting: refused, never a second owner.
    ({"llm_extra_body": '{"max_tokens": 9}'}, "LLM_RESERVED_OUTPUT_TOKENS"),
    ({"llm_extra_body": '{"max_completion_tokens": 9}'}, "LLM_RESERVED_OUTPUT_TOKENS"),
    ({"llm_extra_body": '{"temperature": 1.5}'}, "LLM_TEMPERATURE"),
    ({"llm_extra_body": '{"reasoning_effort": "low"}'}, "LLM_EFFORT_TRANSPORT"),
    # A fixed template effort competes with a sent effort on both transports.
    ({"llm_extra_body": '{"chat_template_kwargs": {"reasoning_effort": "low"}}'}, "LLM_EFFORT_TRANSPORT=none"),
    ({"llm_extra_body": '{"chat_template_kwargs": {"reasoning_effort": "low"}}',
      "llm_effort_transport": "chat_template"}, "LLM_EFFORT_TRANSPORT=none"),
    ({"llm_extra_body": '{"chat_template_kwargs": "private-text"}'}, "chat_template_kwargs must be a JSON object"),
    ({"llm_extra_body": '["private-text"]'}, "one JSON object"),
    ({"llm_extra_body": '"private-text"'}, "one JSON object"),
    ({"llm_extra_body": '{"top_k": 1, "top_k": 2}'}, "unique"),
    ({"llm_extra_body": '{"": 1}'}, "nonempty keys"),
    ({"llm_extra_body": '{"top_p": NaN}'}, "finite"),
    ({"llm_extra_body": '{"top_p": 1e999}'}, "finite"),
    ({"llm_extra_body": '{"private-text": '}, "one JSON object"),
    ({"llm_extra_body": json.dumps({"pad": "x" * 4096})}, "at most 4096"),
    ({"llm_effort_transport": "private-text"}, "top_level"),
])
def test_refused_model_request_arguments_stop_startup(monkeypatch, overrides, named):
    """The message names the field, never the supplied text."""
    from pydantic import ValidationError

    for name in _MODEL_ARG_KEYS:
        monkeypatch.delenv(name, raising=False)
    with pytest.raises(ValidationError) as caught:
        Settings(_env_file=None, **overrides)
    message = "; ".join(error["msg"] for error in caught.value.errors())
    assert named in message and "private-text" not in message


def test_fixed_template_effort_is_accepted_when_no_effort_is_sent(monkeypatch):
    for name in _MODEL_ARG_KEYS:
        monkeypatch.delenv(name, raising=False)
    settings = Settings(_env_file=None, llm_effort_transport="none",
                        llm_extra_body='{"chat_template_kwargs": {"reasoning_effort": "minimal"}}')
    assert settings.model_request_args().extra_fields("high") == {
        "chat_template_kwargs": {"reasoning_effort": "minimal"}}


@pytest.mark.parametrize("source", ["tokenize", "completion_usage", "auto", "estimate"])
def test_token_count_source_round_trips_from_the_environment(monkeypatch, source):
    monkeypatch.setenv("LLM_TOKEN_COUNT_SOURCE", source)
    assert Settings(_env_file=None).llm_token_count_source == source


def test_unknown_token_count_source_stops_startup(monkeypatch):
    from pydantic import ValidationError

    monkeypatch.setenv("LLM_TOKEN_COUNT_SOURCE", "private-text")
    with pytest.raises(ValidationError) as caught:
        Settings(_env_file=None)
    message = "; ".join(error["msg"] for error in caught.value.errors())
    assert "completion_usage" in message and "private-text" not in message


def test_every_setting_default_is_pinned(tmp_path, monkeypatch):
    import os

    from mainframe_rag import config

    fields = Settings.model_fields
    factory_fields = {name for name, f in fields.items() if f.default_factory is not None}
    assert factory_fields == {"ingest_workers"}, (
        f"unexpected default_factory fields: {factory_fields - {'ingest_workers'}}"
    )
    assert set(fields) == set(PINNED_SETTING_DEFAULTS) | factory_fields
    for name, want in PINNED_SETTING_DEFAULTS.items():
        got = fields[name].get_default()
        assert got == want, f"{name} default changed: {got!r} != pinned {want!r}"
    # Without a cgroup quota the default stays CPU-1.
    monkeypatch.setattr(config, "_CGROUP_ROOT", tmp_path)
    monkeypatch.setattr(config, "_PROC_CGROUP", tmp_path / "absent")
    monkeypatch.setattr(os, "process_cpu_count", lambda: 8)
    assert fields["ingest_workers"].get_default(call_default_factory=True) == 7


def _cgroup(root, files):
    for rel, text in files.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(text)
    return root


@pytest.mark.parametrize(
    ("files", "affinity", "expected"),
    [
        ({}, 64, 64),  # no cgroup files: affinity/cpu_count only
        ({"cpu.max": "max 100000\n"}, 64, 64),  # v2, unlimited
        ({"cpu.max": "200000 100000\n"}, 64, 2),  # v2, 2 CPUs
        ({"cpu.max": "150000 100000\n"}, 64, 1),  # fractional quota rounds down
        ({"cpu.max": "50000 100000\n"}, 64, 1),  # never below one
        ({"cpu.max": "800000 100000\n"}, 4, 4),  # affinity lower than quota
        ({"cpu.max": "garbage\n"}, 64, 64),  # unreadable quota is ignored
        ({"cpu.max": "200000 0\n"}, 64, 64),  # a zero period is unreadable too
        ({"cpu/cpu.cfs_quota_us": "300000\n", "cpu/cpu.cfs_period_us": "100000\n"}, 64, 3),  # v1
        ({"cpu/cpu.cfs_quota_us": "-1\n", "cpu/cpu.cfs_period_us": "100000\n"}, 64, 64),  # v1, unlimited
        # Not namespaced: this process's own cgroup, where a parent's quota binds.
        ({"proc": "0::/pods/job\n", "pods/cpu.max": "300000 100000\n",
          "pods/job/cpu.max": "max 100000\n", "cpu.max": "max 100000\n"}, 64, 3),
        ({"proc": "0::/pods/job\n", "pods/job/cpu.max": "200000 100000\n"}, 64, 2),
        # Quotas on both levels: the tighter one binds, wherever it sits.
        ({"proc": "0::/pods/job\n", "pods/cpu.max": "300000 100000\n",
          "pods/job/cpu.max": "400000 100000\n"}, 64, 3),
    ],
)
def test_available_cpus_takes_the_lowest_of_quota_and_affinity(
    tmp_path, monkeypatch, files, affinity, expected
):
    import os

    from mainframe_rag.config import available_cpus

    monkeypatch.setattr(os, "process_cpu_count", lambda: affinity)
    root = _cgroup(tmp_path / "cgroup", {k: v for k, v in files.items() if k != "proc"})
    proc = tmp_path / "proc-self-cgroup"
    if "proc" in files:
        proc.write_text(files["proc"])
    assert available_cpus(root, proc) == expected


def test_two_cpu_quota_bounds_the_default_not_an_explicit_count(tmp_path, monkeypatch):
    """The operator may oversubscribe a network-bound ingest."""
    import multiprocessing
    import os

    from mainframe_rag import config
    from mainframe_rag.ingest.run_ingest import resolve_workers

    monkeypatch.setattr(config, "_CGROUP_ROOT", _cgroup(tmp_path, {"cpu.max": "200000 100000\n"}))
    monkeypatch.setattr(config, "_PROC_CGROUP", tmp_path / "absent")
    monkeypatch.setattr(os, "process_cpu_count", lambda: 64)
    monkeypatch.delenv("INGEST_WORKERS", raising=False)
    settings = Settings(_env_file=None)
    assert settings.ingest_workers == 1
    assert resolve_workers(None, settings) == 1
    monkeypatch.setattr(multiprocessing, "cpu_count", lambda: 64)  # the node
    monkeypatch.setenv("INGEST_WORKERS", "8")
    assert resolve_workers(None, Settings(_env_file=None)) == 8


@pytest.mark.parametrize("source", ["env", "kwargs"])
def test_explicit_condensation_turns_the_anchor_default_off(monkeypatch, source):
    """So a deployment that sets only CHAT_CONDENSE_ENABLED=true keeps starting; only an
    explicit pair is refused."""
    monkeypatch.delenv("CHAT_FOLLOWUP_ANCHOR_ENABLED", raising=False)
    if source == "env":
        monkeypatch.setenv("CHAT_CONDENSE_ENABLED", "true")
        settings = Settings(_env_file=None)
    else:
        monkeypatch.delenv("CHAT_CONDENSE_ENABLED", raising=False)
        settings = Settings(_env_file=None, chat_condense_enabled=True)
    assert (settings.chat_condense_enabled, settings.chat_followup_anchor_enabled) == (True, False)
    # An explicit anchor=false beside condense is the same state, not a conflict.
    monkeypatch.setenv("CHAT_CONDENSE_ENABLED", "true")
    monkeypatch.setenv("CHAT_FOLLOWUP_ANCHOR_ENABLED", "false")
    settings = Settings(_env_file=None)
    assert (settings.chat_condense_enabled, settings.chat_followup_anchor_enabled) == (True, False)
    monkeypatch.setenv("CHAT_CONDENSE_ENABLED", "false")
    monkeypatch.delenv("CHAT_FOLLOWUP_ANCHOR_ENABLED")
    settings = Settings(_env_file=None)
    assert (settings.chat_condense_enabled, settings.chat_followup_anchor_enabled) == (False, True)


def test_explicit_condensation_from_an_env_file_turns_the_anchor_default_off(tmp_path, monkeypatch):
    monkeypatch.delenv("CHAT_CONDENSE_ENABLED", raising=False)
    monkeypatch.delenv("CHAT_FOLLOWUP_ANCHOR_ENABLED", raising=False)
    env = tmp_path / ".env"
    env.write_text("CHAT_CONDENSE_ENABLED=true\n", encoding="utf-8")
    settings = Settings(_env_file=env)
    assert (settings.chat_condense_enabled, settings.chat_followup_anchor_enabled) == (True, False)
    env.write_text("CHAT_CONDENSE_ENABLED=true\nCHAT_FOLLOWUP_ANCHOR_ENABLED=true\n", encoding="utf-8")
    with pytest.raises(ValidationError) as exc:
        Settings(_env_file=env)
    assert CHAT_FOLLOWUP_MODES_CONFLICT in str(exc.value)


@pytest.mark.parametrize(("raw", "expected"), [("false", False), ("0", False), ("true", True)])
def test_coding_mode_is_on_by_default_and_one_env_line_turns_it_off(monkeypatch, raw, expected):
    assert Settings(_env_file=None).answer_coding_mode_enabled is True
    monkeypatch.setenv("ANSWER_CODING_MODE_ENABLED", raw)
    assert Settings(_env_file=None).answer_coding_mode_enabled is expected


@pytest.mark.parametrize(("raw", "expected"), [("true", True), ("1", True), ("false", False)])
def test_spl_mode_is_off_by_default_and_one_env_line_toggles_it(monkeypatch, raw, expected):
    assert Settings(_env_file=None).answer_spl_mode_enabled is False
    monkeypatch.setenv("ANSWER_SPL_MODE_ENABLED", raw)
    assert Settings(_env_file=None).answer_spl_mode_enabled is expected


def test_condensation_and_anchoring_cannot_both_be_enabled(monkeypatch):
    """The mapper and chart refuse the same pair before a pod starts."""
    from pydantic import ValidationError

    assert Settings(_env_file=None).chat_followup_anchor_enabled is True
    assert Settings(_env_file=None, chat_followup_anchor_enabled=True).chat_condense_enabled is False
    monkeypatch.setenv("CHAT_CONDENSE_ENABLED", "true")
    monkeypatch.setenv("CHAT_FOLLOWUP_ANCHOR_ENABLED", "true")
    with pytest.raises(ValidationError) as exc:
        Settings(_env_file=None)
    assert CHAT_FOLLOWUP_MODES_CONFLICT in str(exc.value)


def test_chat_images_are_off_by_default_and_one_env_line_turns_them_on(monkeypatch):
    assert Settings(_env_file=None).chat_images_enabled is False
    monkeypatch.setenv("CHAT_IMAGES_ENABLED", "true")
    assert Settings(_env_file=None).chat_images_enabled is True
    monkeypatch.setenv("CHAT_IMAGES_ENABLED", "false")
    assert Settings(_env_file=None).chat_images_enabled is False


@pytest.mark.parametrize(("raw", "accepted"), [
    ("255", False), ("256", True), ("6144", True), ("65536", True), ("65537", False), ("0", False)])
def test_image_token_reserve_bounds_match_the_operator_key(monkeypatch, raw, accepted):
    """256..65536, the bounds the mapper and the chart schema use."""
    monkeypatch.setenv("LLM_IMAGE_TOKEN_RESERVE", raw)
    if accepted:
        assert Settings(_env_file=None).llm_image_token_reserve == int(raw)
    else:
        with pytest.raises(ValidationError):
            Settings(_env_file=None)


@pytest.mark.parametrize(("efforts", "default", "lowest"), [
    ("medium,high", "medium", "medium"),
    ("high,xhigh", "high", "high"),
    ("high", "high", "high"),
    ("xhigh,medium", "xhigh", "medium"),
])
def test_chat_images_start_with_any_offered_effort_list(monkeypatch, efforts, default, lowest):
    """The read takes the lowest offered effort, so there is no read effort to mismatch."""
    monkeypatch.setenv("CHAT_IMAGES_ENABLED", "true")
    monkeypatch.setenv("LLM_REASONING_EFFORTS", efforts)
    monkeypatch.setenv("LLM_REASONING_EFFORT_SIMPLE", default)
    monkeypatch.setenv("LLM_REASONING_EFFORT_COMPLEX", default)
    monkeypatch.setenv("CHAT_IMAGE_READ_EFFORT", "low")  # not a setting: ignored
    loaded = Settings(_env_file=None)
    assert loaded.chat_images_enabled is True
    assert loaded.reasoning_depth_effort("quick") == lowest
    assert not hasattr(loaded, "chat_image_read_effort")


@pytest.mark.parametrize("raw", ["", "png,bmp", "png,png", "svg"])
def test_chat_image_types_refuse_unknown_or_duplicate_entries(raw):
    with pytest.raises(ValueError, match="CHAT_IMAGE_TYPES must list distinct types"):
        Settings(_env_file=None, chat_image_types=raw)


@pytest.mark.parametrize("field,low,high", [
    ("research_max_rounds", 1, 6),
    ("research_max_searches", 1, 7),
    ("research_max_packed_excerpts", 1, 256),
    ("research_plan_max_excerpts", 1, 64),
    ("research_plan_excerpt_chars", 100, 4000),
    ("research_plan_max_tokens", 32, 32768),
])
def test_research_mode_hard_ceilings_are_enforced(field, low, high):
    """ADR-0013 D4: hard ceilings in code."""
    for value in (low, high):
        assert getattr(Settings(_env_file=None, **{field: value}), field) == value
    for value in (low - 1, high + 1):
        with pytest.raises(ValidationError):
            Settings(_env_file=None, **{field: value})


@pytest.mark.parametrize("field,low,high", [
    ("identifier_lookups_max", 1, 64),
    ("identifier_lookups_concurrency", 1, 16),
    ("identifier_lookups_packed_excerpts", 1, 64),
])
def test_identifier_lookup_bounds_are_enforced(field, low, high):
    """No value means "no limit": every lookup bound starts at 1."""
    for value in (low, high):
        assert getattr(Settings(_env_file=None, **{field: value}), field) == value
    for value in (low - 1, high + 1):
        with pytest.raises(ValidationError):
            Settings(_env_file=None, **{field: value})
    for bad in (0.0, -1.0, 60.1, float("inf")):
        with pytest.raises(ValidationError):
            Settings(_env_file=None, identifier_lookups_budget_s=bad)


@pytest.mark.parametrize("bad_budget", [0.0, -1.0, 900.1])
def test_research_stage_budget_bounds(bad_budget):
    with pytest.raises(ValidationError):
        Settings(_env_file=None, research_stage_budget_s=bad_budget)


def test_research_mode_requires_request_deadline_and_strict_overrun_margin():
    """ADR-0013 D4."""
    assert Settings(_env_file=None).research_mode_enabled is False
    with pytest.raises(ValidationError, match="REQUEST_DEADLINE_S"):
        Settings(_env_file=None, research_mode_enabled=True, request_deadline_s=0.0)

    # Default overrun without rerank: embed 60 s + qdrant 30 s = 90 s; budget 30 + 90 = 120 s
    # must fail (strictly below).
    with pytest.raises(ValidationError, match="RESEARCH_STAGE_BUDGET_S"):
        Settings(
            _env_file=None,
            research_mode_enabled=True,
            research_stage_budget_s=30.0,
            request_deadline_s=120.0,
        )
    # Strictly below succeeds (and the supported 270s deployment deadline fits easily).
    ok = Settings(
        _env_file=None,
        research_mode_enabled=True,
        research_stage_budget_s=30.0,
        request_deadline_s=120.1,
    )
    assert ok.research_mode_enabled is True
    assert ok.research_search_overrun_s() == 90.0
    assert Settings(_env_file=None, research_mode_enabled=True, request_deadline_s=270.0).research_mode_enabled is True

    # Rerank enabled adds rerank_timeout_s (5s) -> overrun 95s; 30 + 95 = 125s must fail at 125.0.
    with pytest.raises(ValidationError, match="RESEARCH_STAGE_BUDGET_S"):
        Settings(
            _env_file=None,
            research_mode_enabled=True,
            rerank_enabled=True,
            research_stage_budget_s=30.0,
            request_deadline_s=125.0,
        )
    ok_rerank = Settings(
        _env_file=None,
        research_mode_enabled=True,
        rerank_enabled=True,
        research_stage_budget_s=30.0,
        request_deadline_s=125.1,
    )
    assert ok_rerank.research_search_overrun_s() == 95.0
