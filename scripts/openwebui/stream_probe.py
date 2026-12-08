"""One timed /v1/chat stream for the paced phase, run inside the lane's client pod.

    kubectl exec -i pod/zos-read-client -- python3 - ARGS_JSON < stream_probe.py

ARGS_JSON: question, mode ("ordinary" | "research" | "tool"), and for tool mode tag (64 hex)
and secret_file (the mount of tool research's own Pipe secret, not the z/OS read's); optional
url and read_timeout_s. The request is the docs Pipe's: the same body keys and, in tool mode,
the same two headers (the secret travels in the read secret's header). Every line is timed
as this socket delivers it, so a silence is what a hop in front of the agent would see. Prints
one STREAM_PROBE line of times and counts: never the question, answer text, a secret or an
address.
"""
from __future__ import annotations

import hashlib
import http.client
import json
import re
import sys
import time
from collections.abc import Iterable
from urllib.parse import urlsplit

KEEPALIVE = b": keepalive"
LEDGER_HEADER = "Live reads for this answer:"  # answer_tools.LEDGER_HEADER (a test pins the copy)
KINDS = ("search", "planning", "answering", "read")
STATES = ("started", "done")
_WORD = re.compile(r"[a-z_]{1,40}")
READ_TIMEOUT_S = 60.0


def _cited_lines(text: str) -> int:
    """Count of bullet lines under the last `**Citations:**` header; the text is never returned."""
    lines = text.splitlines()
    starts = [i for i, line in enumerate(lines) if line.strip() == "**Citations:**"]
    if not starts:
        return 0
    return sum(1 for line in lines[starts[-1] + 1:] if line.startswith("- ") and line[2:].strip())


def _word(value: object) -> str | None:
    return value if isinstance(value, str) and _WORD.fullmatch(value) else None


def _count(value: object) -> int | None:
    return value if type(value) is int and 0 <= value < 10**6 else None


def _progress(value: object) -> dict | None:
    """A progress object of the closed vocabulary, else None."""
    if not isinstance(value, dict) or set(value) != {"step", "kind", "state"}:
        return None
    if _count(value["step"]) is None or value["kind"] not in KINDS or value["state"] not in STATES:
        return None
    return {"step": value["step"], "kind": value["kind"], "state": value["state"]}


class Timeline:
    """Facts of one chat stream, fed one line at a time with the seconds since the request.
    A model token is a content delta other than the agent's own ledger, which opens a
    tool-research answer before the model has written anything."""

    def __init__(self, headers_s: float) -> None:
        self.headers_s = headers_s
        self.last = headers_s
        self.token_s: float | None = None
        self.parts: list[str] = []
        self.progress: list[dict] = []
        self.done = False
        self.facts: dict = {
            "writes": 0, "max_gap_s": 0.0, "max_gap_to_token_s": 0.0, "keepalives_before_token": 0,
            "keepalives_after_token": 0, "other_comments": 0, "other_lines": 0, "unparsed": 0,
            "stray_frames": 0, "ledger": False, "first_content_s": None, "last_content_s": None,
            "finish": None, "done_frame": False, "after_done": 0, "error_frames": 0,
            "error_code": None, "error_message_sha256": None, "frames_after_error": 0,
        }

    def silence(self, at: float) -> None:
        """Time passed without a write (a write, or a read that gave up waiting)."""
        gap = at - self.last
        self.last = at
        self.facts["max_gap_s"] = max(self.facts["max_gap_s"], gap)
        if self.token_s is None:
            self.facts["max_gap_to_token_s"] = max(self.facts["max_gap_to_token_s"], gap)

    def feed(self, at: float, raw: bytes) -> None:
        line = raw.strip()
        if not line:
            return
        facts = self.facts
        self.silence(at)
        facts["writes"] += 1
        if self.done:
            facts["after_done"] += 1
        elif line.startswith(b":"):
            if line != KEEPALIVE:
                facts["other_comments"] += 1
            elif self.token_s is None:
                facts["keepalives_before_token"] += 1
            else:
                facts["keepalives_after_token"] += 1
        elif not line.startswith(b"data:"):
            facts["other_lines"] += 1
        elif line[5:].strip() == b"[DONE]":
            self.done = facts["done_frame"] = True
        else:
            try:
                frame = json.loads(line[5:])
            except ValueError:
                frame = None
            if isinstance(frame, dict):
                self._frame(at, frame)
            else:
                facts["unparsed"] += 1

    def _frame(self, at: float, frame: dict) -> None:
        facts = self.facts
        if "error" in frame:
            facts["error_frames"] += 1
            error = frame["error"] if isinstance(frame["error"], dict) else {}
            facts["error_code"] = _word(error.get("code"))
            message = error.get("message")
            if isinstance(message, str):
                facts["error_message_sha256"] = hashlib.sha256(message.encode()).hexdigest()
            return
        if facts["error_frames"]:
            facts["frames_after_error"] += 1
        choices = frame.get("choices")
        if choices == []:
            stated = _progress(frame.get("progress"))
            if stated is None or set(frame) != {"id", "object", "created", "model", "choices", "progress"}:
                facts["stray_frames"] += 1
            else:
                self.progress.append({**stated, "at_s": round(at, 2)})
            return
        if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
            facts["unparsed"] += 1
            return
        choice = choices[0]
        delta = choice.get("delta")
        content = delta.get("content") if isinstance(delta, dict) else None
        if isinstance(content, str) and content:
            if not self.parts and content.startswith(LEDGER_HEADER):
                facts["ledger"] = True
            elif self.token_s is None:
                self.token_s = at
            self.parts.append(content)
            if facts["first_content_s"] is None:
                facts["first_content_s"] = round(at, 2)
            facts["last_content_s"] = round(at, 2)
        if isinstance(choice.get("finish_reason"), str):
            facts["finish"] = _word(choice["finish_reason"])
            self._final(choice)

    def _final(self, choice: dict) -> None:
        """Counts and closed words of the final frame's fields."""
        facts = self.facts
        for key in ("citations", "hits", "observations"):
            if isinstance(choice.get(key), list):
                facts[key] = len(choice[key])
        if isinstance(choice.get("observations"), list):
            facts["observation_outcomes"] = [
                _word(obs.get("outcome")) if isinstance(obs, dict) else None
                for obs in choice["observations"]]
        if _count(choice.get("research_searches")) is not None:
            facts["research_searches"] = choice["research_searches"]
        summary = choice.get("tool_research")
        if isinstance(summary, dict):
            facts["tool_research"] = {
                "stop_reason": _word(summary.get("stop_reason")),
                **{key: _count(summary.get(key)) for key in ("steps", "source_calls", "searches")}}

    def result(self) -> dict:
        text = "".join(self.parts)
        rounded = {key: round(self.facts[key], 2) for key in ("max_gap_s", "max_gap_to_token_s")}
        return {**self.facts, **rounded, "headers_s": round(self.headers_s, 2),
                "first_token_s": None if self.token_s is None else round(self.token_s, 2),
                "end_s": round(self.last, 2), "content_chars": len(text),
                "cited_lines": _cited_lines(text), "progress": self.progress}


def summarize(headers_s: float, writes: Iterable[tuple[float, bytes]]) -> dict:
    """The timeline of a stream from its lines as a client read them: (seconds, line) each."""
    timeline = Timeline(headers_s)
    for at, raw in writes:
        timeline.feed(at, raw)
    return timeline.result()


def probe(args: dict) -> dict:
    mode = args.get("mode", "ordinary")
    out: dict = {"mode": mode, "status": None}
    headers = {"content-type": "application/json", "accept": "text/event-stream"}
    body: dict = {"messages": [{"role": "user", "content": args["question"]}], "stream": True}
    if mode == "research":
        body["research_mode"] = True
    elif mode == "tool":
        body["tool_research"] = True
        headers["x-zos-audit-tag"] = args.get("tag", "")
        try:
            with open(args["secret_file"], encoding="ascii") as fh:
                headers["x-zos-pipe-secret"] = fh.read().strip()
        except (OSError, KeyError, UnicodeDecodeError):
            headers["x-zos-pipe-secret"] = ""
        if not headers["x-zos-pipe-secret"]:
            return {**out, "error": "pipe_secret_unreadable"}
    elif mode != "ordinary":
        return {**out, "error": "mode"}
    url = urlsplit(args.get("url", "http://rag-agent:8080"))
    conn = http.client.HTTPConnection(url.hostname or "", url.port or 80,
                                      timeout=float(args.get("read_timeout_s", READ_TIMEOUT_S)))
    started = time.monotonic()
    timeline: Timeline | None = None
    try:
        conn.request("POST", "/v1/chat", body=json.dumps(body).encode(), headers=headers)
        response = conn.getresponse()
        timeline = Timeline(time.monotonic() - started)
        out["status"] = response.status
        if response.status == 200:
            while raw := response.readline():
                timeline.feed(time.monotonic() - started, raw)
        else:
            response.read()
    except TimeoutError:
        # No write for the read timeout: the silence is the finding, and the probe stops here.
        out["error"] = "silence"
        if timeline is not None:
            timeline.silence(time.monotonic() - started)
    except OSError as exc:
        out["error"] = type(exc).__name__
    finally:
        conn.close()
    return {**out, **(timeline.result() if timeline is not None else {})}


if __name__ == "__main__":
    print("STREAM_PROBE " + json.dumps(probe(json.loads(sys.argv[1])), sort_keys=True))
