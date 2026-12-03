"""Declared serving profiles: inputs to budget.py's rules, never probed.

Weight and KV figures are conservative estimates. OPENSHIFT_PROD states sizing
requirements for the platform team (this repo never deploys vLLM); its SKU
weights are illustrative until the platform confirms them.
"""

from __future__ import annotations

from mainframe_rag.serve.budget import HostSpec, ModelSpec, ProfileBundle

# The 4096 window is pinned by tests/test_embed_budget.py (measured worst
# case 2043 tokens; a 2048 window was rejected).
QWEN3_EMBED_06B = ModelSpec(
    model_id="Qwen/Qwen3-Embedding-0.6B",
    role="embed",
    runner="pooling",
    convert="embed",
    weight_mib=1150.0,
    kv_bytes_per_token=0.0,
    context_need=4096,
    max_num_seqs=1,
    # Measured 3221 MiB unreclaimable on vLLM v0.28.0 + 15%; a 2600 cap was
    # OOM-killed while loading.
    host_mem_mb=3700,
)

# KV figure is a representative 4B-class GQA shape (2 x 24 x 8 x 128 x 2 B).
# prefix_cache pins vLLM's current default against an upstream default flip.
GEMMA4_E4B_QAT = ModelSpec(
    model_id="google/gemma-4-E4B-it-qat-mobile-ct",
    role="reasoning",
    runner="generate",
    weight_mib=2800.0,
    kv_bytes_per_token=98304.0,
    context_need=4096,
    max_num_seqs=1,
    prefix_cache=True,
    # UNMEASURED: the 0.5B server's 3.8 GB RSS + ~1.7 GB weight delta + 15%.
    host_mem_mb=6400,
)

# nvidia-smi reports 8151 MiB on the local 8GB card.
LOCAL_RT_8GB = ProfileBundle(
    name="LOCAL_RT_8GB",
    host=HostSpec(total_vram_mib=8151.0),
    servers=[GEMMA4_E4B_QAT, QWEN3_EMBED_06B],
)

# Sub-billion reasoning stand-in so all three legs fit one 8GB card; answers
# are weak. The compiled margin overrides the 2 GiB floor, which would price it
# off a card it fits, on a measured basis (0.08 GiB graph resident).
QWEN2_5_05B = ModelSpec(
    model_id="Qwen/Qwen2.5-0.5B-Instruct",
    role="reasoning",
    runner="generate",
    weight_mib=1000.0,
    kv_bytes_per_token=24576.0,
    # A 2048 window 400s real RAG prompts (system + 3 excerpts).
    context_need=4096,
    max_num_seqs=4,
    compiled_margin_mib=500.0,
    # Measured 3.8 GB RSS (OOM-killed under a 3 GB cap) + 15%.
    host_mem_mb=4500,
)

# Illustrative 31B-class figures (KV 2 x 48 x 8 x 128 x 2 B); confirm SKUs
# with the platform team before treating explain output as a purchase order.
GEMMA4_31B = ModelSpec(
    model_id="google/gemma-4-31B-it",
    role="reasoning",
    runner="generate",
    weight_mib=59500.0,
    kv_bytes_per_token=196608.0,
    context_need=8192,
    max_num_seqs=8,
)

QWEN3_EMBED_4B = ModelSpec(
    model_id="Qwen/Qwen3-Embedding-4B",
    role="embed",
    runner="pooling",
    convert="embed",
    weight_mib=8100.0,
    kv_bytes_per_token=0.0,
    context_need=4096,
    max_num_seqs=32,
)

# 2k window: query+passage pairs overflow 1k (23/70 holdout queries 400d at
# 1024).
BGE_RERANKER_V2_M3 = ModelSpec(
    model_id="BAAI/bge-reranker-v2-m3",
    role="rerank",
    runner="pooling",
    weight_mib=1200.0,
    kv_bytes_per_token=0.0,
    context_need=2048,
    max_num_seqs=32,
)

# Local copy carries a host-RAM cap without touching OPENSHIFT_PROD: 4.1 GB
# steady RSS (OOM-killed under 3.5 GB) + 15%.
BGE_RERANKER_LOCAL = BGE_RERANKER_V2_M3.model_copy(update={"host_mem_mb": 4700})

OPENSHIFT_PROD = ProfileBundle(
    name="OPENSHIFT_PROD",
    host=HostSpec(total_vram_mib=81920.0, reserve_mib=1024.0),
    servers=[GEMMA4_31B, QWEN3_EMBED_4B, BGE_RERANKER_V2_M3],
)

# Validated live: all three legs 200 at 5777 MiB resident. LOCAL_RT_8GB fails
# ROLE=rerank closed by design; use this profile for it.
TRIPLE_8GB = ProfileBundle(
    name="TRIPLE_8GB",
    host=HostSpec(total_vram_mib=8151.0),
    servers=[QWEN2_5_05B, QWEN3_EMBED_06B, BGE_RERANKER_LOCAL],
)

# Retrieval-only pack for rerank A/B without LLM VRAM; answers fall back to
# hash-mode abstention in this shape.
RANK_EMBED_8GB = ProfileBundle(
    name="RANK_EMBED_8GB",
    host=HostSpec(total_vram_mib=8151.0),
    servers=[QWEN3_EMBED_06B, BGE_RERANKER_LOCAL],
)

PROFILES: dict[str, ProfileBundle] = {
    LOCAL_RT_8GB.name: LOCAL_RT_8GB,
    OPENSHIFT_PROD.name: OPENSHIFT_PROD,
    TRIPLE_8GB.name: TRIPLE_8GB,
    RANK_EMBED_8GB.name: RANK_EMBED_8GB,
}


def list_profiles() -> list[str]:
    return sorted(PROFILES)
