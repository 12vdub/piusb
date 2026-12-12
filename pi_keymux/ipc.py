"""Small newline-delimited JSON client for the daemon Unix socket."""

from __future__ import annotations

import json
import socket

SOCKET_PATH = "/run/pi-keymux/control.sock"


def request(payload: dict, timeout: float = 2.0, path: str = SOCKET_PATH) -> dict:
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
        client.settimeout(timeout)
        client.connect(path)
        client.sendall(json.dumps(payload).encode("utf-8") + b"\n")
        data = bytearray()
        while b"\n" not in data and len(data) < 1_000_000:
            chunk = client.recv(4096)
            if not chunk:
                break
            data.extend(chunk)
    if not data:
        raise RuntimeError("daemon returned an empty response")
    return json.loads(bytes(data).split(b"\n", 1)[0])
