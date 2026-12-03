"""Contextual retrieval prefixes: an LLM-generated 1-2 sentence gist embedded with each chunk.

Off by default (CONTEXTUAL_EMBED_ENABLED); uses a cheap chat model, never the reasoning model.
`ContextBinding` owns the sidecar cache identity (docs/ingest.md section 6).
"""

from __future__ import annotations

import hashlib
import json
import logging
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

import httpx2

from mainframe_rag.config import Settings, bearer_auth_headers, new_http_client
from mainframe_rag.ports import ChatMessage

if TYPE_CHECKING:
    from mainframe_rag.ingest.chunk import Chunk

log = logging.getLogger("ingest")


def normalize_context(text: str, max_chars: int) -> str:
    """Delegates to the payload rule module (hashed into the rules version). Deferred import:
    payload loads PyMuPDF, which the serving agent (importing this module) must not."""
    from mainframe_rag.ingest import payload

    return payload.normalize_context(text, max_chars)


# Rides the cache key and the manifest: bump only with the template. The prompt forbids
# restating the header and avoids lists: small models echoed both back into the gist.
CONTEXT_PROMPT_VERSION = "v2"

CONTEXT_SYSTEM_PROMPT = (
    "In one or two sentences, say what the passage states. "
    "Never repeat the manual title, document ID, or section path. "
    "No headings, lists, or preamble."
)

# A gist is ~150 tokens; settings.context_max_chars truncation is the real bound.
MAX_COMPLETION_TOKENS = 256


def build_context_messages(
    *,
    product: str | None,
    version: str | None,
    doc_id: str,
    title: str,
    heading_path: str,
    body: str,
) -> list[ChatMessage]:
    """Prompt for one chunk's situating context. Header fields mirror
    build_embed_text so the model sees exactly what the header-only
    baseline embeds (the ablation in the issue compares against this)."""
    header = " ".join(p for p in (product, version, doc_id) if p)
    user = "\n".join(
        p
        for p in (
            f"Manual: {title} ({header})" if header else f"Manual: {title}",
            f"Section: {heading_path}" if heading_path else None,
            f"Passage:\n{body}",
        )
        if p
    )
    return [
        ChatMessage(role="system", content=CONTEXT_SYSTEM_PROMPT),
        ChatMessage(role="user", content=user),
    ]


# Bumped only when the identity fields change; records without it are misses.
CONTEXT_CACHE_SCHEMA = 2


def input_digest(messages: list[ChatMessage]) -> str:
    """sha256 over the exact messages sent to the model, framed by JSON encoding."""
    payload = json.dumps(
        [[m.role, m.content] for m in messages], ensure_ascii=False, separators=(",", ":")
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def cache_key(
    *,
    prompt_version: str,
    doc_sha256: str,
    chunk_id: str,
    model: str,
    max_chars: int,
    digest: str,
) -> str:
    """The single key constructor: every generation-relevant input rides it."""
    bound = json.dumps([prompt_version, doc_sha256, chunk_id, model, max_chars, digest])
    return f"ctx{CONTEXT_CACHE_SCHEMA}:{hashlib.sha256(bound.encode('utf-8')).hexdigest()}"


@dataclass(frozen=True)
class ContextBinding:
    """One owner of a document's prompt, cache key and sidecar record, so the worker's
    load path and the parent's write path cannot drift."""

    doc_sha256: str
    product: str | None
    version: str | None
    title: str
    model: str
    max_chars: int

    @classmethod
    def from_settings(
        cls,
        settings: Settings,
        *,
        doc_sha256: str,
        product: str | None,
        version: str | None,
        title: str,
    ) -> ContextBinding:
        return cls(
            doc_sha256=doc_sha256,
            product=product,
            version=version,
            title=title,
            model=settings.require_context_llm()[1],
            max_chars=settings.context_max_chars,
        )

    def messages(self, chunk: Chunk) -> list[ChatMessage]:
        return build_context_messages(
            product=self.product,
            version=self.version,
            doc_id=chunk.doc_id,
            title=self.title,
            heading_path=chunk.heading_path,
            body=chunk.text,
        )

    def key(self, chunk: Chunk) -> str:
        return cache_key(
            prompt_version=CONTEXT_PROMPT_VERSION,
            doc_sha256=self.doc_sha256,
            chunk_id=chunk.chunk_id,
            model=self.model,
            max_chars=self.max_chars,
            digest=input_digest(self.messages(chunk)),
        )

    def record(self, chunk: Chunk, context: str) -> dict[str, Any]:
        return {
            "schema": CONTEXT_CACHE_SCHEMA,
            "v": CONTEXT_PROMPT_VERSION,
            "doc_sha256": self.doc_sha256,
            "chunk_id": chunk.chunk_id,
            "model": self.model,
            "max_chars": self.max_chars,
            "input_sha256": input_digest(self.messages(chunk)),
            "context": context,
        }


def _record_key(obj: Any) -> tuple[str, str] | None:
    """(key, context) for a valid schema-2 record, else None: a malformed record is a
    miss, never a wrong hit."""
    if not isinstance(obj, dict) or obj.get("schema") != CONTEXT_CACHE_SCHEMA:
        return None
    strs = [obj.get(f) for f in ("v", "doc_sha256", "chunk_id", "model", "input_sha256")]
    max_chars = obj.get("max_chars")
    context = obj.get("context")
    if not all(isinstance(x, str) and x for x in strs):
        return None
    if isinstance(max_chars, bool) or not isinstance(max_chars, int) or max_chars < 1:
        return None
    if not isinstance(context, str) or not context or len(context) > max_chars:
        return None
    version, doc_sha256, chunk_id, model, digest = strs
    key = cache_key(
        prompt_version=str(version),
        doc_sha256=str(doc_sha256),
        chunk_id=str(chunk_id),
        model=str(model),
        max_chars=max_chars,
        digest=str(digest),
    )
    return key, context


def load_context_cache(path: Path) -> dict[str, str]:
    """Last-wins merge of the sidecar JSONL. Corrupt or pre-schema lines are logged and
    skipped as misses (the cache is disposable and never rewritten)."""
    entries: dict[str, str] = {}
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return entries
    for lineno, line in enumerate(raw.splitlines(), 1):
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except ValueError:
            obj = None
        parsed = _record_key(obj)
        if parsed is None:
            log.warning(
                json.dumps(
                    {
                        "action": "context_cache_skip_line",
                        "path": str(path),
                        "lineno": lineno,
                    }
                )
            )
            continue
        entries[parsed[0]] = parsed[1]
    return entries


def _lacks_final_newline(path: Path) -> bool:
    try:
        with path.open("rb") as fh:
            fh.seek(0, 2)
            if fh.tell() == 0:
                return False
            fh.seek(-1, 2)
            return fh.read(1) != b"\n"
    except FileNotFoundError:
        return False


def append_context_entries(
    path: Path,
    binding: ContextBinding,
    chunks: list[Chunk],
    entries: dict[str, str],
) -> None:
    """Append bound records for `entries` (chunk id -> context); single parent writer,
    so no locking."""
    if not entries:
        return
    by_id = {c.chunk_id: c for c in chunks}
    missing = [cid for cid in entries if cid not in by_id]
    if missing:
        raise ValueError(f"context entries for unknown chunk ids: {missing[:3]}")
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        if _lacks_final_newline(path):
            # A crash can leave a torn last line; start fresh so it cannot swallow this record.
            fh.write("\n")
        for chunk_id, context in entries.items():
            fh.write(json.dumps(binding.record(by_id[chunk_id], context)) + "\n")


def resolve_cache_path(settings: Settings, progress: Path) -> Path:
    """CONTEXT_CACHE_PATH, else `<progress stem>.contexts.jsonl` beside the inventory."""
    if settings.context_cache_path:
        return Path(settings.context_cache_path)
    name = progress.name
    stem = name[: -len(progress.suffix)] if progress.suffix else name
    return progress.with_name(f"{stem}.contexts.jsonl")


class ContextLLMClient:
    """Chat client for gist generation: sync POST, own timeout, connect-only retries (a POST is
    never re-sent)."""

    def __init__(self, settings: Settings, client: httpx2.Client | None = None) -> None:
        self._settings = settings
        self._client = client

    @property
    def model(self) -> str:
        return self._settings.require_context_llm()[1]

    def _http(self) -> httpx2.Client:
        if self._client is None:
            self._client = new_http_client(
                self._settings.context_llm_timeout_s, self._settings.http_connect_retries
            )
        return self._client

    def complete(self, messages: list[ChatMessage]) -> str:
        base_url, model = self._settings.require_context_llm()
        resp = self._http().post(
            f"{base_url.rstrip('/')}/chat/completions",
            json={
                "model": model,
                "messages": [m.model_dump() for m in messages],
                "temperature": 0.0,
                "max_tokens": MAX_COMPLETION_TOKENS,
            },
            headers=bearer_auth_headers(self._settings.context_llm_api_key),
        )
        resp.raise_for_status()
        data = resp.json()
        content = data["choices"][0]["message"].get("content") or ""
        return normalize_context(str(content), self._settings.context_max_chars)


def generate_contexts(
    chunks: list[Chunk],
    *,
    doc_sha256: str,
    product: str | None,
    version: str | None,
    title: str,
    client: ContextLLMClient,
    cache: dict[str, str],
    max_chars: int,
) -> tuple[dict[str, str], dict[str, str]]:
    """Returns (full, new): every chunk's context, and only fresh generations for the
    parent to append. A failed or empty generation raises: never a silent empty prefix."""
    binding = ContextBinding(
        doc_sha256=doc_sha256,
        product=product,
        version=version,
        title=title,
        model=client.model,
        max_chars=max_chars,
    )
    full: dict[str, str] = {}
    new: dict[str, str] = {}
    for chunk in chunks:
        key = binding.key(chunk)
        hit = cache.get(key)
        if hit and normalize_context(hit, max_chars) == hit:
            full[chunk.chunk_id] = hit
            continue
        context = normalize_context(client.complete(binding.messages(chunk)), max_chars)
        if not context:
            raise RuntimeError(f"context model returned empty gist for chunk {chunk.chunk_id}")
        full[chunk.chunk_id] = context
        new[chunk.chunk_id] = context
        cache[key] = context
    return full, new
