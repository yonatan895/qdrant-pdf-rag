"""Converge Open WebUI's Functions to the hash-checked docs Pipe and rating Action (ADR-0007 V2).

Run in the pod by deploy.sh: provision_pipe.py EXPECTED_SHA256, the admin API key on stdin (never
argv, environment or pod spec). Ratings install: docs/agent.md "Open WebUI ratings". Output is fixed
text plus HTTP status; bodies, the key and Function content are never printed. Stdlib only."""
from __future__ import annotations

import hashlib
import http.client
import json
import ssl
import sys
from pathlib import Path

PIPE_ID = "mainframe_rag_docs"
PIPE_NAME = "Rosetta"
PIPE_DESCRIPTION = "Documentation corpus through the mainframe-rag agent"
ACTION_ID = "mainframe_rag_rating"
ACTION_NAME = "Rosetta rating"
ACTION_DESCRIPTION = "Rate a Rosetta answer; stored by the agent's feedback store only"
# sha256 of rating_action.py (a test pins it): deploy.sh passes only the Pipe's hash.
ACTION_SHA256 = "4bd14ee2593a28283bc3badca1565ff0d41e0fcd9d6d562ff3594eb6275f186b"
MOUNT = Path("/opt/mainframe-rag/openwebui")
CERT = Path("/etc/tls/private/tls.crt")
HOST = "127.0.0.1"
PORT = 8443
TIMEOUT_S = 30


class ProvisionError(Exception):
    """A fixed, operator-facing refusal (never carries response text)."""


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def leaf_der(pem_text: str) -> bytes:
    begin = "-----BEGIN CERTIFICATE-----"
    end = "-----END CERTIFICATE-----"
    start = pem_text.find(begin)
    stop = pem_text.find(end, start)
    if start < 0 or stop < 0:
        raise ProvisionError("serving certificate is missing or not PEM")
    return ssl.PEM_cert_to_DER_cert(pem_text[start:stop + len(end)])


class Client:
    """HTTPS to this pod's own listener, pinned to its serving certificate."""

    def __init__(self, key: str, pinned_der: bytes, host: str = HOST, port: int = PORT) -> None:
        self._key = key
        self._pinned = pinned_der
        self._host = host
        self._port = port

    def _connect(self) -> http.client.HTTPSConnection:
        context = ssl.create_default_context()
        # Hostname and chain are replaced by an exact pin of the pod's own leaf.
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE
        conn = http.client.HTTPSConnection(self._host, self._port, timeout=TIMEOUT_S,
                                           context=context)
        try:
            conn.connect()
        except OSError:
            conn.close()
            raise ProvisionError("Open WebUI is unreachable on 127.0.0.1:8443") from None
        sock = conn.sock
        peer = sock.getpeercert(binary_form=True) if isinstance(sock, ssl.SSLSocket) else None
        if peer != self._pinned:
            conn.close()
            raise ProvisionError("the listener on 127.0.0.1:8443 does not present this pod's "
                                 "serving certificate; the admin key was not sent")
        return conn

    def call(self, method: str, path: str,
             body: dict | None = None) -> tuple[int, dict | list | None]:
        conn = self._connect()
        try:
            headers = {"Authorization": f"Bearer {self._key}", "Accept": "application/json"}
            payload = None
            if body is not None:
                payload = json.dumps(body).encode("utf-8")
                headers["Content-Type"] = "application/json"
            conn.request(method, path, body=payload, headers=headers)
            response = conn.getresponse()
            raw = response.read()
            status = response.status
        except (OSError, http.client.HTTPException):
            raise ProvisionError(f"{method} {path} failed: Open WebUI is unreachable") from None
        finally:
            conn.close()
        if status != 200:
            return status, None
        try:
            document = json.loads(raw)
        except ValueError:
            raise ProvisionError(f"{method} {path} returned a non-JSON body") from None
        return status, document if isinstance(document, (dict, list)) else None


LIST_PATH = "/api/v1/functions/list"
# The repository Function set: id -> Open WebUI type, and the word in messages.
KINDS = {PIPE_ID: "pipe", ACTION_ID: "action"}
LABELS = {PIPE_ID: "Pipe", ACTION_ID: "Action"}


def _listing(client: Client) -> dict[str, str]:
    """{id: type} from the admin-only listing, which alone decides presence: v0.13.4 answers 401
    for an absent Function too, but the listing's 401/403 can only be the key's refusal. Any
    other Function is refused, since every Function can read the user's tokens (ADR-0007 V2)."""
    status, document = client.call("GET", LIST_PATH)
    if status in (401, 403):
        raise ProvisionError(f"GET {LIST_PATH} refused the admin API key (HTTP {status})")
    if status != 200 or not isinstance(document, list):
        raise ProvisionError(f"cannot list Functions (HTTP {status})")
    if any(not isinstance(item, dict) or item.get("id") not in KINDS for item in document):
        raise ProvisionError("a Function other than the repository docs Pipe and rating Action is "
                             "installed; only the hash-checked repository Functions may exist "
                             "(Functions can read user tokens): remove it and re-run; nothing "
                             "was installed")
    listed = {str(item["id"]): str(item.get("type") or KINDS[item["id"]]) for item in document}
    for fid, kind in listed.items():
        if kind != KINDS[fid]:
            raise ProvisionError(f"Function {fid} is not a {KINDS[fid]}; remove it and re-run; "
                                 "nothing was installed")
    return listed


def _function(client: Client, fid: str) -> dict:
    """Read a Function the listing showed or the write just stored: any non-200
    here (v0.13.4 answers an absent Function with 401) is a failure."""
    status, document = client.call("GET", f"/api/v1/functions/id/{fid}")
    if status != 200 or not isinstance(document, dict):
        raise ProvisionError(f"cannot read Function {fid} (HTTP {status})")
    return document


def _stored_sha(document: dict) -> str:
    content = document.get("content")
    return sha256_hex(content.encode("utf-8")) if isinstance(content, str) else ""


def _switch_on(client: Client, fid: str, field: str, path: str, what: str) -> dict:
    """Toggle `field` on when it is off; toggles flip, so read the state first."""
    stored = _function(client, fid)
    if stored.get(field) is not True:
        status, _ = client.call("POST", f"/api/v1/functions/id/{fid}/{path}")
        if status != 200:
            raise ProvisionError(f"cannot make Function {fid} {what} (HTTP {status})")
        stored = _function(client, fid)
        if stored.get(field) is not True:
            raise ProvisionError(f"Function {fid} is not {what} after the switch")
    return stored


def _converge(client: Client, fid: str, form: dict, expected: str, listed: dict[str, str]) -> str:
    """Create or update one repository Function to its expected content, read it
    back by hash and kind, and return the action word."""
    current = _function(client, fid) if fid in listed else None
    if current is None:
        status, _ = client.call("POST", "/api/v1/functions/create", form)
        action = "installed"
    elif _stored_sha(current) != expected:
        status, _ = client.call("POST", f"/api/v1/functions/id/{fid}/update", form)
        action = "updated"
    else:
        status, action = 200, "unchanged"
    if status != 200:
        raise ProvisionError(f"cannot write Function {fid} (HTTP {status})")
    stored = _function(client, fid)
    if _stored_sha(stored) != expected:
        raise ProvisionError(f"stored Function {fid} does not match the repository "
                             f"{LABELS[fid]} after the write")
    if stored.get("type", KINDS[fid]) != KINDS[fid]:
        raise ProvisionError(f"Function {fid} is not a {KINDS[fid]} after the write")
    if fid not in _listing(client):
        raise ProvisionError(f"Function {fid} is missing from the listing after the write")
    _switch_on(client, fid, "is_active", "toggle", "active")
    return action


def provision(client: Client, source: str, expected: str, action: str | None = None) -> list[str]:
    """Converge the Functions to the repository set; return fixed status lines.
    `action` is the mounted rating Action, or None when ratings are off."""
    if sha256_hex(source.encode("utf-8")) != expected:
        raise ProvisionError("mounted docs Pipe does not match the repository file "
                             "(sha256 differs); nothing was installed")
    if action is not None and sha256_hex(action.encode("utf-8")) != ACTION_SHA256:
        raise ProvisionError("mounted rating Action does not match the repository file "
                             "(sha256 differs); nothing was installed")
    listed = _listing(client)
    form = {"id": PIPE_ID, "name": PIPE_NAME, "content": source,
            "meta": {"description": PIPE_DESCRIPTION, "manifest": {}}}
    done = _converge(client, PIPE_ID, form, expected, listed)
    lines = [f"docs Pipe {done}: Function {PIPE_ID} active, sha256 {expected}"]
    if action is not None:
        form = {"id": ACTION_ID, "name": ACTION_NAME, "content": action,
                "meta": {"description": ACTION_DESCRIPTION, "manifest": {}}}
        done = _converge(client, ACTION_ID, form, ACTION_SHA256, listed)
        # A Function-backed model shows only global Actions.
        _switch_on(client, ACTION_ID, "is_global", "toggle/global", "global")
        lines.append(f"rating Action {done}: Function {ACTION_ID} active and global, "
                     f"sha256 {ACTION_SHA256}")
    elif ACTION_ID in listed:
        status, _ = client.call("DELETE", f"/api/v1/functions/id/{ACTION_ID}/delete")
        if status != 200 or ACTION_ID in _listing(client):
            raise ProvisionError(f"cannot remove Function {ACTION_ID} (HTTP {status})")
        lines.append(f"rating Action removed: Function {ACTION_ID} (ratings are off)")
    return lines


def main(argv: list[str]) -> int:
    try:
        if len(argv) != 1 or len(argv[0]) != 64 or any(c not in "0123456789abcdef" for c in argv[0]):
            raise ProvisionError("usage: provision_pipe.py EXPECTED_SHA256 (admin API key on stdin)")
        key = sys.stdin.readline().strip()
        if not key:
            raise ProvisionError("no admin API key on stdin")
        try:
            source = (MOUNT / "docs_pipe.py").read_text(encoding="utf-8")
            pinned = leaf_der(CERT.read_text(encoding="ascii"))
            # Mounted only with ratings on (openwebui.ratings.enabled, else feedback.enabled).
            action_file = MOUNT / "rating_action.py"
            action = action_file.read_text(encoding="utf-8") if action_file.exists() else None
        except (OSError, UnicodeDecodeError, ValueError):
            raise ProvisionError("cannot read the mounted docs Pipe, rating Action or serving "
                                 "certificate") from None
        for line in provision(Client(key, pinned, HOST, PORT), source, argv[0], action):
            print(line)
    except ProvisionError as exc:
        print(f"FAIL: docs Pipe provisioning refused: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
