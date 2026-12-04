"""A scripted OpenAI-compatible model for the host-run OpenCode sandbox (helpers_opencode_sandbox.py).

Run as `python3 -I helpers_opencode_stub.py PORT LOG MODE` inside the sandbox's network namespace. Every
request is one JSON line in LOG. MODE is re-read per request:
{"script": [step, ...], "final": "DONE", "oob_sleep": 0,
 "on_primary": {"<n>": {"path": p, "content": c, "replace": false, "sleep": 0}}}; on_primary writes p in
place before answering primary request n, or with "replace" writes a new file and renames it over p.
"status_once": {"<n>": 429} answers the first primary request at step n with that status (a rate limit,
retry-after 1 s) and serves the ones after it.
A step is {"tool": name, "args": {...}} or {"text": "..."}; primary step n is the number of role=tool
messages so far. A request without tools is auxiliary (a title); one carrying OOB-PROBE-MARKER and no
tools is an out-of-band plugin call.
"""
import json
import os
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PORT, LOG, MODE = int(sys.argv[1]), sys.argv[2], sys.argv[3]
lock = threading.Lock()
seq = [0]
failed: set[str] = set()  # steps whose status_once answer was sent


def log(rec):
    rec["t"] = round(time.time(), 3)
    with lock, open(LOG, "a") as f:
        f.write(json.dumps(rec) + "\n")


def mode():
    try:
        with open(MODE) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def chunk(model, delta, finish=None):
    return {"id": "chatcmpl-stub", "object": "chat.completion.chunk", "created": 0, "model": model,
            "choices": [{"index": 0, "delta": delta, "finish_reason": finish}]}


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    def _send_json(self, obj, code=200):
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        log({"method": "GET", "path": self.path})
        if self.path.endswith("/models"):
            return self._send_json({"object": "list", "data": [{"id": "site-model", "object": "model"}]})
        return self._send_json({"ok": True})

    def do_POST(self):
        n = int(self.headers.get("content-length") or 0)
        raw = self.rfile.read(n) if n else b""
        try:
            body = json.loads(raw or b"{}")
        except ValueError:
            body = {"_raw": raw[:2000].decode("utf8", "replace")}
        with lock:
            seq[0] += 1
            rid = seq[0]
        m = mode()
        msgs = body.get("messages") or []
        tools = body.get("tools") or []
        ntool = sum(1 for x in msgs if x.get("role") == "tool")
        if "OOB-PROBE-MARKER" in json.dumps(body) and not tools:
            kind = "oob"
        elif not tools:
            kind = "aux"
        else:
            kind = "primary"
        log({"id": rid, "kind": kind, "path": self.path, "ntool": ntool, "body": body})
        model = body.get("model", "site-model")
        if kind == "oob":
            time.sleep(float(m.get("oob_sleep", 0)))
            step = {"text": "OOB-REPLY: heads up, nothing to report."}
        elif kind == "aux":
            step = {"text": "Probe session"}
        else:
            status = (m.get("status_once") or {}).get(str(ntool))
            with lock:
                first = status is not None and str(ntool) not in failed
                failed.add(str(ntool))
            if first:
                log({"id": rid, "kind": "stub-status", "status": status})
                body = json.dumps({"error": {"message": "Rate limit exceeded", "type": "rate_limit_error",
                                             "code": "rate_limit_exceeded"}}).encode()
                self.send_response(status)
                self.send_header("content-type", "application/json")
                self.send_header("retry-after", "1")
                self.send_header("content-length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return None
            act = (m.get("on_primary") or {}).get(str(ntool))
            if act:
                target = act["path"] + ".new" if act.get("replace") else act["path"]
                with open(target, "w") as f:
                    f.write(act["content"])
                if act.get("replace"):
                    os.replace(target, act["path"])
                log({"id": rid, "kind": "stub-action", "wrote": act["path"]})
                if act.get("sleep"):
                    time.sleep(float(act["sleep"]))
            script = m.get("script") or []
            step = script[ntool] if ntool < len(script) else {"text": m.get("final", "DONE")}
        usage = {"prompt_tokens": 100, "completion_tokens": 10, "total_tokens": 110}
        if "tool" in step:
            call = {"index": 0, "id": f"call_{rid}", "type": "function",
                    "function": {"name": step["tool"], "arguments": json.dumps(step["args"])}}
            finish = "tool_calls"
            delta = {"role": "assistant", "content": None, "tool_calls": [call]}
            msg = {"role": "assistant", "content": None,
                   "tool_calls": [{k: v for k, v in call.items() if k != "index"}]}
        else:
            finish = "stop"
            delta = {"role": "assistant", "content": step["text"]}
            msg = {"role": "assistant", "content": step["text"]}
        if not body.get("stream"):
            return self._send_json({"id": "chatcmpl-stub", "object": "chat.completion", "created": 0,
                                    "model": model, "usage": usage,
                                    "choices": [{"index": 0, "message": msg, "finish_reason": finish}]})
        self.send_response(200)
        self.send_header("content-type", "text/event-stream")
        self.send_header("cache-control", "no-cache")
        self.send_header("connection", "close")
        self.end_headers()
        for c in (chunk(model, delta), chunk(model, {}, finish)):
            self.wfile.write(("data: " + json.dumps(c) + "\n\n").encode())
        tail = {"id": "chatcmpl-stub", "object": "chat.completion.chunk", "created": 0, "model": model,
                "choices": [], "usage": usage}
        self.wfile.write(("data: " + json.dumps(tail) + "\n\ndata: [DONE]\n\n").encode())
        self.wfile.flush()
        self.close_connection = True
        return None


ThreadingHTTPServer.daemon_threads = True
server = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
open(LOG + ".ready", "w").close()
server.serve_forever()
