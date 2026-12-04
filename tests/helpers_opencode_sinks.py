"""Egress sinks for the host-run OpenCode sandbox (helpers_opencode_sandbox.py).

Run as `python3 -I helpers_opencode_sinks.py LOG` inside the sandbox's network namespace, where every IPv4
destination routes to lo: DNS on udp/53 (answers A 127.0.0.1, logs the name) and TCP on 80 and 443 (logs the
request head or the TLS SNI). Any connection attempt lands here, so an empty LOG means no egress was tried
(on those ports; IPv6 is unrouted and fails at once).
"""
import json
import socket
import struct
import sys
import threading
import time

LOG = sys.argv[1]
lock = threading.Lock()


def log(rec):
    rec["t"] = round(time.time(), 3)
    with lock, open(LOG, "a") as f:
        f.write(json.dumps(rec) + "\n")


def qname(data, off=12):
    labels = []
    while data[off]:
        length = data[off]
        labels.append(data[off + 1:off + 1 + length].decode("ascii", "replace"))
        off += length + 1
    return ".".join(labels), off + 1


def dns():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.bind(("0.0.0.0", 53))
    while True:
        data, addr = s.recvfrom(4096)
        try:
            name, end = qname(data)
            qtype = struct.unpack(">H", data[end:end + 2])[0]
            log({"sink": "dns", "qname": name, "qtype": qtype})
            header = data[:2] + b"\x81\x80" + data[4:6] + (b"\x00\x01" if qtype == 1 else b"\x00\x00")
            answer = b""
            if qtype == 1:
                answer = b"\xc0\x0c\x00\x01\x00\x01\x00\x00\x00\x3c\x00\x04" + socket.inet_aton("127.0.0.1")
            s.sendto(header + b"\x00\x00\x00\x00" + data[12:end + 4] + answer, addr)
        except (IndexError, struct.error, OSError) as error:
            log({"sink": "dns", "error": str(error)})


def sni(data):
    try:
        if data[0] != 0x16:
            return None
        p = 5 + 4 + 2 + 32
        p += 1 + data[p]
        p += 2 + struct.unpack(">H", data[p:p + 2])[0]
        p += 1 + data[p]
        end = p + 2 + struct.unpack(">H", data[p:p + 2])[0]
        p += 2
        while p < end:
            kind, length = struct.unpack(">HH", data[p:p + 4])
            p += 4
            if kind == 0:
                return data[p + 5:p + length].decode()
            p += length
    except (IndexError, struct.error, UnicodeDecodeError):
        return None
    return None


def tcp(port):
    s = socket.socket()
    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    s.bind(("0.0.0.0", port))
    s.listen(50)
    while True:
        conn, _ = s.accept()
        conn.settimeout(3)
        try:
            data = conn.recv(4096)
        except OSError:
            data = b""
        rec = {"sink": "tcp", "port": port}
        if port == 443:
            rec["sni"] = sni(data)
        else:
            rec["head"] = data[:300].decode("latin1")
        log(rec)
        conn.close()


threads = [threading.Thread(target=dns, daemon=True)]
threads += [threading.Thread(target=tcp, args=(port,), daemon=True) for port in (80, 443)]
for thread in threads:
    thread.start()
open(LOG + ".ready", "w").close()
threading.Event().wait()
