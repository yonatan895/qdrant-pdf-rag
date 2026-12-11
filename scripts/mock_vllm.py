#!/usr/bin/env python3
"""Deterministic OpenAI-compatible model stand-in for CI rehearsal (CI only; never the air gap).

Replaces the owning team's vLLM because the airgap scripts refuse EMBED_MODE=hash:
/v1/embeddings (blake2b vectors of DENSE_DIM), /healthz, /tokenize at the origin root, and
/v1/chat/completions echoing hit 1's cite so parse_answer's hit-set validation passes.

Load-tier knobs (default off; chat only, every other route stays instant and infallible):
    MOCK_TTFT_MS, MOCK_TOKEN_INTERVAL_MS  sleep before the first chunk / between chunks
    MOCK_JITTER_MS   uniform(-JITTER, +JITTER) added to each sleep
    MOCK_SEED        jitter and failure seed (same seed + fresh process = same bytes)
    MOCK_ERROR_RATE  per-request failure probability in [0, 1]: a stream aborts after the
                     first chunk (no [DONE]); non-stream answers a fixed HTTP 500
Open WebUI slow-model lane (default off): only chat whose last user message contains
MOCK_PACED_MARKER (8-64 letters/digits) is paced, never the selection call. A stream sends
headers at once, then is silent MOCK_PACED_TTFT_MS before the first chunk and spreads the
rest over MOCK_PACED_STREAM_MS (non-stream sleeps both). The body equals an unpaced reply.
A planning call of a marked turn (research mode, tool research) is never paced like an answer:
it waits MOCK_PACED_PLAN_MS and returns a strict planning reply. Research mode: {"done": true}.
Tool research: one manuals_search, then {"done": true} once the prompt lists a follow-up
search. A marked turn that also carries MOCK_PACED_FAULT_MARKER (8-64 letters/digits) gets a
search whose query holds that marker followed by EMBED; /v1/embeddings answers 503 for an
input holding that token, so the model-written search fails and no other search does.
Rerank (CI gateway lane): POST .../score (vLLM text_1/text_2) and .../rerank (query/documents);
candidate i of n scores (i+1)/n, reversing the order: proves the leg engaged, not quality.
GET /stats counts requests per route, probe vs search. MOCK_RERANK_FAULT: score_unavailable
(score answers 404) or unavailable (both 503). MOCK_EMBED_MAX_INPUTS > 0: an embeddings request
with more inputs answers 504, like the site gateway's backend timeout.

    MOCK_DIM=64 PORT=8000 python3 scripts/mock_vllm.py
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import random
import re
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

DIM = int(os.environ.get("MOCK_DIM", "64"))
PORT = int(os.environ.get("PORT", "8000"))

TTFT_MS = float(os.environ.get("MOCK_TTFT_MS", "0"))
TOKEN_INTERVAL_MS = float(os.environ.get("MOCK_TOKEN_INTERVAL_MS", "0"))
JITTER_MS = float(os.environ.get("MOCK_JITTER_MS", "0"))
SEED = int(os.environ.get("MOCK_SEED", "0"))
ERROR_RATE = float(os.environ.get("MOCK_ERROR_RATE", "0"))
# MOCK_CHAT_FAULT: upstream (503), malformed (misshapen non-stream payload), truncated (SSE
# abort before [DONE]), error_frame (200 error frame, then [DONE]), no_finish (no finish_reason).
CHAT_FAULT = os.environ.get("MOCK_CHAT_FAULT", "healthy")
EMBED_FAULT = os.environ.get("MOCK_EMBED_FAULT", "healthy")
EMBED_MAX_INPUTS = int(os.environ.get("MOCK_EMBED_MAX_INPUTS", "0"))
if CHAT_FAULT not in ("healthy", "upstream", "malformed", "truncated", "error_frame", "no_finish"):
    raise ValueError("invalid MOCK_CHAT_FAULT")
if EMBED_FAULT not in ("healthy", "upstream", "malformed", "dimension"):
    raise ValueError("invalid MOCK_EMBED_FAULT")
RERANK_FAULT = os.environ.get("MOCK_RERANK_FAULT", "healthy")
if RERANK_FAULT not in ("healthy", "score_unavailable", "unavailable"):
    raise ValueError("invalid MOCK_RERANK_FAULT")

if TTFT_MS < 0 or TOKEN_INTERVAL_MS < 0 or JITTER_MS < 0 or not 0.0 <= ERROR_RATE <= 1.0:
    raise ValueError(
        "mock realism knobs must satisfy TTFT/INTERVAL/JITTER >= 0 and 0 <= ERROR_RATE <= 1"
    )

PACED_MARKER = os.environ.get("MOCK_PACED_MARKER", "")
PACED_TTFT_MS = float(os.environ.get("MOCK_PACED_TTFT_MS", "0"))
PACED_STREAM_MS = float(os.environ.get("MOCK_PACED_STREAM_MS", "0"))
if PACED_MARKER and not re.fullmatch(r"[A-Za-z0-9]{8,64}", PACED_MARKER):
    raise ValueError("MOCK_PACED_MARKER must be 8-64 letters or digits")
PACED_PLAN_MS = float(os.environ.get("MOCK_PACED_PLAN_MS", "0"))
PACED_FAULT_MARKER = os.environ.get("MOCK_PACED_FAULT_MARKER", "")
if not all(math.isfinite(v) and v >= 0 for v in (PACED_TTFT_MS, PACED_STREAM_MS, PACED_PLAN_MS)):
    raise ValueError(
        "MOCK_PACED_TTFT_MS, MOCK_PACED_STREAM_MS and MOCK_PACED_PLAN_MS must be finite and >= 0")
if PACED_FAULT_MARKER and not re.fullmatch(r"[A-Za-z0-9]{8,64}", PACED_FAULT_MARKER):
    raise ValueError("MOCK_PACED_FAULT_MARKER must be 8-64 letters or digits")
if PACED_FAULT_MARKER and (not PACED_MARKER or PACED_MARKER in PACED_FAULT_MARKER
                           or PACED_FAULT_MARKER in PACED_MARKER):
    raise ValueError("MOCK_PACED_FAULT_MARKER needs MOCK_PACED_MARKER and neither may hold the other")
# The token only the scripted planner writes: an embeddings input holding it answers 503.
EMBED_FAULT_TOKEN = PACED_FAULT_MARKER + "EMBED" if PACED_FAULT_MARKER else ""

# One lock: the same seed in a fresh process replays jitter and failures; draws never alter a successful reply's body.
_rng = random.Random(SEED)
_rng_lock = threading.Lock()

# X-Mock-Sleep-Ms / X-Mock-Ttft-Ms headers let tests pin pacing without wall-clock assertions.

# Counted before any fault, so a faulted attempt still shows as an attempt.
_rerank_stats = {route: {"search": 0, "probe": 0} for route in ("score", "rerank")}
_rerank_stats_lock = threading.Lock()


def _count_rerank(route: str, query: object, documents: object) -> None:
    probe = query == "probe" and documents == ["probe"]
    with _rerank_stats_lock:
        _rerank_stats[route]["probe" if probe else "search"] += 1


def _rerank_scores(count: int) -> list[float]:
    return [round((i + 1) / count, 6) for i in range(count)]


# Fixed-shape injected failure: no internals, no request echo.
_INJECTED_FAILURE = {"error": {"message": "mock injected failure"}}


def _pace(base_ms: float) -> float:
    """Returns the milliseconds actually slept (base plus jitter, floored at zero)."""
    delay_ms = base_ms
    if JITTER_MS > 0:
        with _rng_lock:
            delay_ms += _rng.uniform(-JITTER_MS, JITTER_MS)
    slept_ms = max(0.0, delay_ms)
    if slept_ms > 0:
        time.sleep(slept_ms / 1000.0)
    return slept_ms


def _should_fail() -> bool:
    if ERROR_RATE <= 0:
        return False
    with _rng_lock:
        return _rng.random() < ERROR_RATE

# A cite always ends ", p. <label>", which tells hit markers from numbered prose lines.
_HIT_HEADER_RE = re.compile(r"^\[\d+\]\s+(?P<cite>.+,\s+p\.\s+.+)$")


def _embed(text: str) -> list[float]:
    """L2-normalized bag-of-hashes vector."""
    vec = [0.0] * DIM
    for token in text.split():
        digest = hashlib.blake2b(token.lower().encode(), digest_size=8).digest()
        idx = int.from_bytes(digest, "big") % DIM
        vec[idx] += 1.0
    norm = math.sqrt(sum(v * v for v in vec))
    if norm > 0:
        vec = [v / norm for v in vec]
    return vec


def _chat_content(messages: list) -> str:
    """Echoes hit 1's cite, which is in the hit set, so parse_answer validation passes."""
    user = ""
    for msg in reversed(messages):
        if isinstance(msg, dict) and msg.get("role") == "user":
            user = str(msg.get("content") or "")
            break

    blocks: list[tuple[str, str]] = []  # (cite, first text line)
    cite: str | None = None
    text_lines: list[str] = []
    for line in user.splitlines():
        m = _HIT_HEADER_RE.match(line.strip())
        if m:
            if cite is not None:
                blocks.append((cite, _first_line(text_lines)))
            cite, text_lines = m.group("cite").strip(), []
        elif cite is not None:
            text_lines.append(line)
    if cite is not None:
        blocks.append((cite, _first_line(text_lines)))

    if not blocks:
        return "The retrieved excerpts did not contain a usable citation."
    top_cite, snippet = blocks[0]
    return (
        f"Based on the retrieved excerpts, the manual states: {snippet}\n\n"
        "```jcl\n"
        "// DETERMINISTIC SIMULATION EXAMPLE - NOT PRODUCTION-READY\n"
        f"// derived from: {top_cite}\n"
        "IOSCMDS LIST\n"
        "```\n\n"
        "Citations:\n"
        f"- {top_cite}\n"
    )


# Recognised by the first sentence of answer_select.SELECT_SYSTEM_PROMPT (a test pins the two);
# keeps the first `limit` candidates in order and is never paced.
_SELECT_PROMPT_PREFIX = "You choose which manual excerpts will be used to answer a question."
_SELECT_LIMIT_RE = re.compile(r"at most (\d+)\.")
_CANDIDATE_RE = re.compile(r"(?:EXCERPTS_DATA>>>\n|\n\n)\[(\d+)\] ")


def _select_limit(messages: list) -> int | None:
    for msg in messages:
        if isinstance(msg, dict) and msg.get("role") == "system":
            text = str(msg.get("content") or "")
            if text.startswith(_SELECT_PROMPT_PREFIX):
                found = _SELECT_LIMIT_RE.search(text)
                return int(found.group(1)) if found else 0
    return None


def _select_content(messages: list, limit: int) -> str:
    user = ""
    for msg in reversed(messages):
        if isinstance(msg, dict) and msg.get("role") == "user":
            user = str(msg.get("content") or "")
            break
    count = len(_CANDIDATE_RE.findall(user))
    return json.dumps(list(range(1, min(limit, count) + 1)))


def _paced(messages: list) -> bool:
    if not PACED_MARKER:
        return False
    for msg in reversed(messages):
        if isinstance(msg, dict) and msg.get("role") == "user":
            return PACED_MARKER in str(msg.get("content") or "")
    return False


# Planning calls of a marked turn, recognised by the first sentence of the agent's planning
# prompts (answer_tools.PLAN_SYSTEM_PROMPT, answer_research.PLAN_SYSTEM_PROMPT; a test pins
# each). An unmarked turn's planning call keeps the ordinary reply, as in every other lane.
_TOOL_PLAN_PROMPT_PREFIX = (
    "You decide the next step of a bounded investigation before a question about IBM "
    "mainframe systems is answered."
)
_RESEARCH_PLAN_PROMPT_PREFIX = (
    "You decide whether one additional search of IBM mainframe technical manuals is needed "
    "before answering a question."
)
# How a planning prompt lists a follow-up search already made (ManualsSearch.ledger_line).
_PLAN_SEARCH_MADE = "Follow-up search of the manuals"
PLAN_QUERY = "IEA500I system action and operator response"


def _plan_kind(messages: list) -> str | None:
    """The kind (tool or research) of a planning call of a marked turn, else None."""
    if not _paced(messages):
        return None
    for msg in messages:
        if isinstance(msg, dict) and msg.get("role") == "system":
            text = str(msg.get("content") or "")
            if text.startswith(_TOOL_PLAN_PROMPT_PREFIX):
                return "tool"
            if text.startswith(_RESEARCH_PLAN_PROMPT_PREFIX):
                return "research"
    return None


def _plan_content(kind: str, messages: list) -> str:
    user = ""
    for msg in reversed(messages):
        if isinstance(msg, dict) and msg.get("role") == "user":
            user = str(msg.get("content") or "")
            break
    if kind != "tool" or _PLAN_SEARCH_MADE in user:
        return '{"done": true}'
    query = PLAN_QUERY
    if PACED_FAULT_MARKER and PACED_FAULT_MARKER in user:
        query = f"{PLAN_QUERY} {EMBED_FAULT_TOKEN}"
    return json.dumps({"tool": "manuals_search", "args": {"query": query}})


def _first_line(lines: list[str], limit: int = 160) -> str:
    for line in lines:
        stripped = line.strip()
        if not stripped:
            continue
        if len(stripped) <= limit:
            return stripped
        cut = stripped[:limit].rsplit(" ", 1)[0]
        return cut + " ..."
    return "(no text)"


class Handler(BaseHTTPRequestHandler):
    def _send(self, code: int, payload: dict | str, headers: dict[str, str] | None = None) -> None:
        body = payload if isinstance(payload, str) else json.dumps(payload)
        data = body.encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        for key, value in (headers or {}).items():
            self.send_header(key, value)
        self.end_headers()
        self.wfile.write(data)

    def _read_json(self) -> dict | None:
        length = int(self.headers.get("Content-Length") or 0)
        try:
            req = json.loads(self.rfile.read(length) or b"{}")
        except ValueError:
            self._send(400, {"error": {"message": "invalid JSON body"}})
            return None
        if not isinstance(req, dict):
            self._send(400, {"error": {"message": "request body must be an object"}})
            return None
        return req

    def do_GET(self) -> None:  # http.server API requires this camelCase name
        if self.path in ("/healthz", "/health"):
            self._send(200, {"status": "ok", "chat_fault": CHAT_FAULT,
                             "embed_fault": EMBED_FAULT, "ttft_ms": TTFT_MS,
                             "rerank_fault": RERANK_FAULT, "paced_marker": PACED_MARKER,
                             "paced_ttft_ms": PACED_TTFT_MS, "paced_stream_ms": PACED_STREAM_MS,
                             "paced_plan_ms": PACED_PLAN_MS,
                             "paced_fault_marker": PACED_FAULT_MARKER})
        elif self.path == "/stats":
            with _rerank_stats_lock:
                snapshot = {route: dict(counts) for route, counts in _rerank_stats.items()}
            self._send(200, {**snapshot, "rerank_fault": RERANK_FAULT})
        elif self.path.endswith("/models"):
            self._send(
                200,
                {
                    "object": "list",
                    "data": [
                        {"id": "mock-reasoning", "object": "model"},
                        {"id": "mock-embed", "object": "model"},
                    ],
                },
            )
        else:
            self._send(404, {"error": {"message": f"unknown path {self.path}"}})

    def do_POST(self) -> None:  # http.server API requires this camelCase name
        if self.path.endswith("/chat/completions"):
            self._chat_completions()
        elif self.path.endswith("/embeddings"):
            self._embeddings()
        elif self.path.endswith("/score"):
            self._score()
        elif self.path.endswith("/rerank"):
            self._rerank()
        elif self.path == "/tokenize":
            # Exact origin-root route (vLLM serves /tokenize beside /v1): a wrong-URL client must 404.
            self._tokenize()
        else:
            self._send(404, {"error": {"message": f"unknown path {self.path}"}})

    def _chat_completions(self) -> None:
        req = self._read_json()
        if req is None:
            return
        if CHAT_FAULT == "upstream":
            self._send(503, _INJECTED_FAILURE)
            return
        if CHAT_FAULT == "malformed":
            self._send(200, {"choices": [{"message": None}]})
            return
        messages = req.get("messages")
        if not isinstance(messages, list) or not all(isinstance(m, dict) for m in messages):
            self._send(400, {"error": {"message": "'messages' must be a list of objects"}})
            return
        select_limit = _select_limit(messages)
        plan = _plan_kind(messages) if select_limit is None else None
        if plan is not None:
            # A planning call thinks briefly and answers in one piece, stream or not.
            content = _plan_content(plan, messages)
            time.sleep(PACED_PLAN_MS / 1000.0)
        else:
            content = (_chat_content(messages) if select_limit is None
                       else _select_content(messages, select_limit))
        prompt_tokens = sum(len(str(m.get("content", "")).split()) for m in messages)
        completion_tokens = len(content.split())
        finish_reason = req.get("mock_finish_reason", "stop")
        model = req.get("model", "mock-reasoning")
        usage = {
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
            "reasoning_tokens": 10,
            "total_tokens": prompt_tokens + completion_tokens + 10,
        }
        paced = select_limit is None and plan is None and _paced(messages)
        if req.get("stream"):
            ttft_ms = 0.0 if paced else _pace(TTFT_MS)
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("X-Mock-Ttft-Ms", f"{ttft_ms:.1f}")
            self.end_headers()
            if paced:
                # Headers out, then silence, as while a reasoning model thinks.
                self.wfile.flush()
                time.sleep(PACED_TTFT_MS / 1000.0)
            abort = CHAT_FAULT == "truncated" or _should_fail()
            # error_frame and no_finish still end with [DONE]: the counterexample the parser must reject.
            error_frame = CHAT_FAULT == "error_frame"
            no_finish = CHAT_FAULT == "no_finish"
            # One flushed chunk per piece; pieces keep whitespace so the join is byte-exact.
            pieces = re.findall(r"\S+\s*|\s+", content) or [""]
            paced_gap_s = PACED_STREAM_MS / 1000.0 / max(len(pieces) - 1, 1)
            for i, piece in enumerate(pieces):
                if i > 0:
                    if paced:
                        time.sleep(paced_gap_s)
                    else:
                        _pace(TOKEN_INTERVAL_MS)
                delta: dict[str, str] = {"content": piece}
                if i == 0:
                    delta["role"] = "assistant"
                choice: dict = {"index": 0, "delta": delta, "finish_reason": None}
                chunk: dict = {
                    "id": "chatcmpl-mock-deterministic",
                    "object": "chat.completion.chunk",
                    "model": model,
                    "choices": [choice],
                }
                if (
                    i == len(pieces) - 1
                    and not abort
                    and not error_frame
                    and not no_finish
                ):
                    choice["finish_reason"] = finish_reason
                    chunk["usage"] = usage
                self.wfile.write(f"data: {json.dumps(chunk)}\n\n".encode())
                self.wfile.flush()
                if abort:
                    # Truncated SSE (no [DONE]): the agent's stream recovery must survive it.
                    return
            if error_frame:
                # A failed generation that still looks terminated.
                self.wfile.write(f"data: {json.dumps(_INJECTED_FAILURE)}\n\n".encode())
                self.wfile.flush()
            self.wfile.write(b"data: [DONE]\n\n")
            self.wfile.flush()
            return

        if paced:
            slept_ms = PACED_TTFT_MS + PACED_STREAM_MS
            time.sleep(slept_ms / 1000.0)
        else:
            slept_ms = _pace(TTFT_MS)
        pace_headers = {"X-Mock-Sleep-Ms": f"{slept_ms:.1f}"}
        if _should_fail():
            self._send(500, _INJECTED_FAILURE, headers=pace_headers)
            return
        self._send(
            200,
            {
                "id": "chatcmpl-mock-deterministic",
                "object": "chat.completion",
                "model": model,
                "choices": [
                    {
                        "index": 0,
                        "finish_reason": finish_reason,
                        "message": {"role": "assistant", "content": content},
                    }
                ],
                "usage": usage,
            },
            headers=pace_headers,
        )

    def _score(self) -> None:
        req = self._read_json()
        if req is None:
            return
        documents = req.get("text_2")
        _count_rerank("score", req.get("text_1"), documents)
        if RERANK_FAULT == "score_unavailable":
            self._send(404, _INJECTED_FAILURE)
            return
        if RERANK_FAULT == "unavailable":
            self._send(503, _INJECTED_FAILURE)
            return
        if not isinstance(req.get("text_1"), str) or not isinstance(documents, list):
            self._send(400, {"error": {"message": "'text_1' and 'text_2' are required"}})
            return
        self._send(
            200,
            {
                "id": "score-mock",
                "object": "list",
                "model": req.get("model", "mock-rerank"),
                "data": [
                    {"index": i, "object": "score", "score": score}
                    for i, score in enumerate(_rerank_scores(len(documents)))
                ],
                "usage": {"prompt_tokens": 0, "total_tokens": 0},
            },
        )

    def _rerank(self) -> None:
        req = self._read_json()
        if req is None:
            return
        documents = req.get("documents")
        _count_rerank("rerank", req.get("query"), documents)
        if RERANK_FAULT == "unavailable":
            self._send(503, _INJECTED_FAILURE)
            return
        if not isinstance(req.get("query"), str) or not isinstance(documents, list):
            self._send(400, {"error": {"message": "'query' and 'documents' are required"}})
            return
        self._send(
            200,
            {
                "id": "rerank-mock",
                "model": req.get("model", "mock-rerank"),
                "results": [
                    {"index": i, "relevance_score": score}
                    for i, score in enumerate(_rerank_scores(len(documents)))
                ],
                "meta": {"billed_units": {"search_units": 1}},
            },
        )

    def _tokenize(self) -> None:
        req = self._read_json()
        if req is None:
            return
        # vLLM /tokenize accepts {"prompt": str} or chat-template-aware {"messages": [...]}.
        msgs = req.get("messages")
        if isinstance(msgs, list):
            text = " ".join(
                str(m.get("content") or "") for m in msgs if isinstance(m, dict)
            )
        else:
            text = str(req.get("prompt") or "")
        # blake2b, not salted hash(), keeps ids stable across processes. Mock ids, never vLLM BPE
        # ids (docs/eval.md §9).
        tokens = [
            int.from_bytes(hashlib.blake2b(w.encode(), digest_size=8).digest(), "big") % 10000 + 1
            for w in text.split()
        ]
        self._send(
            200,
            {
                "count": len(tokens),
                "max_model_len": 4096,
                "tokens": tokens,
                "token_strs": None,
            },
        )

    def _embeddings(self) -> None:
        req = self._read_json()
        if req is None:
            return
        if EMBED_FAULT == "upstream":
            self._send(503, _INJECTED_FAILURE)
            return
        if EMBED_FAULT == "malformed":
            self._send(200, {"data": []})
            return
        inputs = req.get("input")
        if isinstance(inputs, str):
            inputs = [inputs]
        if not isinstance(inputs, list) or not all(isinstance(t, str) for t in inputs):
            self._send(400, {"error": {"message": "'input' must be a string or list of strings"}})
            return
        # Any case: a query may be folded on its way here.
        if EMBED_FAULT_TOKEN and any(EMBED_FAULT_TOKEN.lower() in text.lower() for text in inputs):
            self._send(503, _INJECTED_FAILURE)
            return
        if EMBED_MAX_INPUTS and len(inputs) > EMBED_MAX_INPUTS:
            self._send(504, {"error": {"message": "mock gateway backend timeout"}})
            return
        self._send(
            200,
            {
                "object": "list",
                "model": req.get("model", "mock-embed"),
                "data": [
                    {"object": "embedding", "index": i,
                     "embedding": _embed(text)[:-1] if EMBED_FAULT == "dimension" else _embed(text)}
                    for i, text in enumerate(inputs)
                ],
                "usage": {"prompt_tokens": sum(len(t.split()) for t in inputs), "total_tokens": 0},
            },
        )

    def log_message(self, fmt: str, *args) -> None:  # keep CI logs one-line JSON-ish
        print(f'{{"logger": "mock-vllm", "msg": "{fmt % args}"}}', flush=True)


if __name__ == "__main__":
    print(json.dumps({"logger": "mock-vllm", "msg": f"listening on :{PORT} dim={DIM}"}), flush=True)
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()
