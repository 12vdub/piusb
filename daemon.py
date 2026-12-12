#!/usr/bin/env python3
"""Minimal desktop PC agent: allowlisted named actions only, no shell command API."""

from __future__ import annotations

import argparse
import hmac
import json
import os
import subprocess
import re
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any


def load_allowlist(path: Path) -> dict[str, dict[str, Any]]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(f"cannot load allowlist {path}: {exc}") from exc
    if not isinstance(data, dict):
        raise ValueError("allowlist must be a JSON object")
    for name, entry in data.items():
        if not isinstance(name, str) or not isinstance(entry, dict):
            raise ValueError("allowlist entries must map names to objects")
        if not isinstance(entry.get("command"), str) or not isinstance(entry.get("args", []), list):
            raise ValueError(f"allowlist entry {name!r} requires command and args array")
        if any(not isinstance(arg, str) for arg in entry.get("args", [])):
            raise ValueError(f"allowlist args for {name!r} must be strings")
        count = entry.get("argument_count", 0)
        if not isinstance(count, int) or count < 0:
            raise ValueError(f"argument_count for {name!r} must be a non-negative integer")
        for argument in entry.get("args", []):
            for placeholder in re.findall(r"\{([^{}]*)\}", argument):
                if not re.fullmatch(r"arg[0-9]+", placeholder) or int(placeholder[3:]) >= count:
                    raise ValueError(f"invalid argument placeholder {{{placeholder}}} in {name!r}")
            if "{" in re.sub(r"\{[^{}]*\}", "", argument) or "}" in re.sub(r"\{[^{}]*\}", "", argument):
                raise ValueError(f"unmatched brace in allowlist entry {name!r}")
    return data


def execute_allowlisted(name: str, args: list[str], allowlist: dict[str, dict[str, Any]]) -> dict[str, Any]:
    """Resolve a fixed entry and substitute only its declared {argN} placeholders."""
    if name not in allowlist:
        raise PermissionError(f"action {name!r} is not allowlisted")
    entry = allowlist[name]
    allowed_count = int(entry.get("argument_count", 0))
    if len(args) != allowed_count:
        raise ValueError(f"action {name!r} expects {allowed_count} arguments")
    placeholders = {f"arg{index}": value for index, value in enumerate(args)}
    command = [entry["command"]]
    def replace_placeholder(match: re.Match[str]) -> str:
        key = match.group(1)
        if key not in placeholders:
            raise ValueError(f"invalid placeholder in allowlist entry {name!r}")
        return placeholders[key]

    for part in entry.get("args", []):
        rendered = re.sub(r"\{([^{}]*)\}", replace_placeholder, str(part))
        if "{" in rendered or "}" in rendered:
            raise ValueError(f"invalid placeholder in allowlist entry {name!r}")
        command.append(rendered)
    # Never invoke a shell. The command and argument pattern come only from the local file.
    result = subprocess.run(
        command, shell=False, capture_output=True, text=True,
        timeout=min(max(float(entry.get("timeout_seconds", 10)), 0.1), 60), check=False,
    )
    return {
        "ok": result.returncode == 0,
        "returncode": result.returncode,
        "stdout": result.stdout[-4096:],
        "stderr": result.stderr[-4096:],
    }


def process_agent_request(payload: Any, token: str, allowlist_path: Path) -> dict[str, Any]:
    if not isinstance(payload, dict) or set(payload) - {"name", "args", "token"}:
        raise ValueError("request must contain only name, args, and token")
    supplied = payload.get("token", "")
    if not isinstance(supplied, str) or not hmac.compare_digest(supplied.encode(), token.encode()):
        raise PermissionError("invalid token")
    name = payload.get("name")
    args = payload.get("args", [])
    if not isinstance(name, str) or not isinstance(args, list) or not all(isinstance(arg, str) for arg in args):
        raise ValueError("name must be a string and args must be strings")
    return execute_allowlisted(name, args, load_allowlist(allowlist_path))


def _is_windows() -> bool:
    return os.name == "nt"


def serve_serial(port: str, token: str, allowlist_path: Path, stop: threading.Event) -> None:
    """Serve the same allowlisted actions over a CDC-ACM port using newline JSON."""
    while not stop.is_set():
        fd = None
        try:
            device = port
            if _is_windows() and device.upper().startswith("COM") and device[3:].isdigit():
                device = rf"\\.\{device}"
            fd = os.open(device, os.O_RDWR | getattr(os, "O_NOCTTY", 0) | getattr(os, "O_BINARY", 0))
            if not _is_windows():
                import termios
                import tty

                tty.setraw(fd)
                settings = termios.tcgetattr(fd)
                settings[4] = termios.B115200
                settings[5] = termios.B115200
                termios.tcsetattr(fd, termios.TCSANOW, settings)
            pending = bytearray()
            while not stop.is_set():
                byte = os.read(fd, 1)
                if not byte:
                    break
                if byte != b"\n":
                    pending.extend(byte)
                    if len(pending) > 65536:
                        pending.clear()
                    continue
                try:
                    payload = json.loads(pending)
                    result = process_agent_request(payload, token, allowlist_path)
                    response = {"ok": True, **result}
                except PermissionError as exc:
                    response = {"ok": False, "error": str(exc)}
                except (ValueError, OSError, subprocess.TimeoutExpired) as exc:
                    response = {"ok": False, "error": str(exc)}
                pending.clear()
                os.write(fd, json.dumps(response).encode("utf-8") + b"\n")
        except OSError:
            if stop.wait(1):
                break
        finally:
            if fd is not None:
                try:
                    os.close(fd)
                except OSError:
                    pass


def make_handler(token: str, allowlist_path: Path):
    class Handler(BaseHTTPRequestHandler):
        server_version = "pi-keymux-agent/1"

        def do_POST(self) -> None:
            if self.path != "/action":
                self.send_error(404)
                return
            supplied = self.headers.get("Authorization", "")
            expected = f"Bearer {token}"
            if not hmac.compare_digest(supplied.encode(), expected.encode()):
                self.send_error(401, "invalid token")
                return
            try:
                length = int(self.headers.get("Content-Length", "0"))
                if length <= 0 or length > 65536:
                    raise ValueError("request body must be between 1 and 65536 bytes")
                payload = json.loads(self.rfile.read(length))
                if not isinstance(payload, dict) or set(payload) - {"name", "args"}:
                    raise ValueError("body must contain only name and args")
                result = process_agent_request(
                    {"token": token, **payload}, token, allowlist_path,
                )
                self._json(200 if result["ok"] else 500, result)
            except PermissionError as exc:
                self._json(403, {"ok": False, "error": str(exc)})
            except (ValueError, json.JSONDecodeError, OSError, subprocess.TimeoutExpired) as exc:
                self._json(400, {"ok": False, "error": str(exc)})

        def _json(self, status: int, value: dict[str, Any]) -> None:
            body = json.dumps(value).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, fmt: str, *args: Any) -> None:
            _ = fmt, args

    return Handler


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--token", default=os.environ.get("PI_KEYMUX_AGENT_TOKEN", ""))
    parser.add_argument("--allowlist", default="allowlist.json")
    parser.add_argument("--serial-port", help="optional CDC-ACM port (COMx or /dev/ttyACM*)")
    args = parser.parse_args()
    if len(args.token) < 16:
        parser.error("provide a shared token of at least 16 characters using --token or PI_KEYMUX_AGENT_TOKEN")
    load_allowlist(Path(args.allowlist))
    server = ThreadingHTTPServer((args.host, args.port), make_handler(args.token, Path(args.allowlist)))
    server.daemon_threads = True
    stop = threading.Event()
    if args.serial_port:
        threading.Thread(
            target=serve_serial,
            args=(args.serial_port, args.token, Path(args.allowlist), stop),
            daemon=True,
        ).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        stop.set()
        server.shutdown()


if __name__ == "__main__":
    main()
