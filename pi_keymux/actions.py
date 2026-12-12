"""Out-of-band PC command transports; network and serial work runs off the key loop."""

from __future__ import annotations

import json
import os
import select
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import Future, ThreadPoolExecutor
from typing import Any


def execute_http(action: dict[str, Any]) -> dict[str, Any]:
    """Perform a configured HTTP action with bounded timeout and retry count."""
    method = str(action.get("method", "POST")).upper()
    if method not in {"GET", "POST"}:
        raise ValueError("HTTP pc_command method must be GET or POST")
    url = str(action.get("url", ""))
    if not url.startswith(("http://", "https://")):
        raise ValueError("HTTP pc_command requires an http:// or https:// URL")
    body = action.get("body")
    headers = {"Accept": "application/json"}
    token = action.get("bearer_token")
    if token:
        headers["Authorization"] = f"Bearer {token}"
    encoded = None
    if method == "POST":
        encoded = json.dumps(body if body is not None else {}).encode("utf-8")
        headers["Content-Type"] = "application/json"
    timeout = min(max(float(action.get("timeout_seconds", 2)), 0.05), 30)
    retries = min(max(int(action.get("retries", 0)), 0), 5)
    last_error: Exception | None = None
    for attempt in range(retries + 1):
        request = urllib.request.Request(url, data=encoded, headers=headers, method=method)
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                content = response.read(64 * 1024).decode("utf-8", errors="replace")
                return {"ok": 200 <= response.status < 300, "status": response.status, "body": content}
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            last_error = exc
            if attempt == retries:
                break
    raise RuntimeError(f"HTTP pc_command failed: {last_error}") from last_error


class ActionDispatcher:
    """Bounded worker pool so potentially slow transports never stall keyboard input."""

    def __init__(self, workers: int = 2) -> None:
        self._pool = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="pi-keymux-action")
        self._lock = threading.Lock()
        self._pending = 0

    def submit(self, action: dict[str, Any]) -> Future[dict[str, Any]]:
        with self._lock:
            if self._pending >= 32:
                raise RuntimeError("pc_command queue is full")
            self._pending += 1
        future = self._pool.submit(self._execute, action)
        future.add_done_callback(self._finished)
        return future

    def _finished(self, _future: Future[dict[str, Any]]) -> None:
        if not _future.done():
            return
        with self._lock:
            self._pending -= 1

    @staticmethod
    def _execute(action: dict[str, Any]) -> dict[str, Any]:
        transport = action.get("transport")
        if transport == "http":
            return execute_http(action)
        if transport == "usb_serial":
            path = action.get("device", "/dev/ttyGS0")
            payload = json.dumps({
                "token": action.get("token", ""),
                "name": action.get("name"),
                "args": action.get("args", []),
            }) + "\n"
            fd = os.open(path, os.O_RDWR | os.O_NONBLOCK | os.O_NOCTTY)
            try:
                timeout = min(max(float(action.get("timeout_seconds", 1)), 0.05), 30)
                deadline = time.monotonic() + timeout
                encoded = payload.encode("utf-8")
                sent = 0
                while sent < len(encoded):
                    try:
                        sent += os.write(fd, encoded[sent:])
                    except BlockingIOError:
                        _, writable, _ = select.select([], [fd], [], max(0, deadline - time.monotonic()))
                        if not writable:
                            raise TimeoutError("USB serial write timed out")
                received = bytearray()
                while len(received) < 65536:
                    ready, _, _ = select.select([fd], [], [], max(0, deadline - time.monotonic()))
                    if not ready:
                        break
                    chunk = os.read(fd, min(4096, 65536 - len(received)))
                    if not chunk:
                        break
                    received.extend(chunk)
                    if b"\n" in received:
                        break
                response = received.decode("utf-8", errors="replace")
            finally:
                os.close(fd)
            return {"ok": True, "status": "sent", "response": response}
        raise ValueError(f"unsupported asynchronous transport {transport!r}")

    def close(self) -> None:
        self._pool.shutdown(wait=False, cancel_futures=True)
