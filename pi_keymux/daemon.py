"""Keyboard daemon: evdev input, pure mapping, HID reports, and local control socket."""

from __future__ import annotations

import heapq
import json
import os
import queue
import select
import socketserver
import threading
import time
from collections import deque
from pathlib import Path
from typing import Any

from .actions import ActionDispatcher
from .config import ConfigError, load_config
from .hid import HidWriter
from .keymap import evdev_code_to_name
from .mapping import MappingEngine, Output

CONFIG_PATH = Path(os.environ.get("PI_KEYMUX_CONFIG", "/etc/pi-keymux/config.json"))
SOCKET_PATH = Path(os.environ.get("PI_KEYMUX_SOCKET", "/run/pi-keymux/control.sock"))


def _text_outputs(text: str) -> list[Output]:
    """Translate printable US-ASCII into explicit key strokes."""
    symbols = {
        "!": ("KEY_1", "KEY_LEFTSHIFT"), "@": ("KEY_2", "KEY_LEFTSHIFT"),
        "#": ("KEY_3", "KEY_LEFTSHIFT"), "$": ("KEY_4", "KEY_LEFTSHIFT"),
        "%": ("KEY_5", "KEY_LEFTSHIFT"), "^": ("KEY_6", "KEY_LEFTSHIFT"),
        "&": ("KEY_7", "KEY_LEFTSHIFT"), "*": ("KEY_8", "KEY_LEFTSHIFT"),
        "(": ("KEY_9", "KEY_LEFTSHIFT"), ")": ("KEY_0", "KEY_LEFTSHIFT"),
        "_": ("KEY_MINUS", "KEY_LEFTSHIFT"), "+": ("KEY_EQUAL", "KEY_LEFTSHIFT"),
        "{": ("KEY_LEFTBRACE", "KEY_LEFTSHIFT"), "}": ("KEY_RIGHTBRACE", "KEY_LEFTSHIFT"),
        "|": ("KEY_BACKSLASH", "KEY_LEFTSHIFT"), ":": ("KEY_SEMICOLON", "KEY_LEFTSHIFT"),
        '"': ("KEY_APOSTROPHE", "KEY_LEFTSHIFT"), "~": ("KEY_GRAVE", "KEY_LEFTSHIFT"),
        "<": ("KEY_COMMA", "KEY_LEFTSHIFT"), ">": ("KEY_DOT", "KEY_LEFTSHIFT"),
        "?": ("KEY_SLASH", "KEY_LEFTSHIFT"),
    }
    outputs: list[Output] = []
    for character in text:
        key: str | None = None
        modifier: str | None = None
        if character == "\n":
            key = "KEY_ENTER"
        elif character == "\t":
            key = "KEY_TAB"
        elif character == " ":
            key = "KEY_SPACE"
        elif character.isascii() and character.isalpha():
            key = f"KEY_{character.upper()}"
            modifier = "KEY_LEFTSHIFT" if character.isupper() else None
        elif character.isdigit():
            key = f"KEY_{character}"
        elif character in symbols:
            key, modifier = symbols[character]
        elif character in "-=[]\\;',./":
            key = {
                "-": "KEY_MINUS", "=": "KEY_EQUAL", "[": "KEY_LEFTBRACE",
                "]": "KEY_RIGHTBRACE", "\\": "KEY_BACKSLASH", ";": "KEY_SEMICOLON",
                "'": "KEY_APOSTROPHE", ",": "KEY_COMMA", ".": "KEY_DOT",
                "/": "KEY_SLASH",
            }[character]
        elif character == "`":
            key = "KEY_GRAVE"
        if key:
            if modifier:
                outputs.append(Output("key", modifier, True))
            outputs.extend((Output("key", key, True), Output("key", key, False)))
            if modifier:
                outputs.append(Output("key", modifier, False))
        else:
            raise ValueError(f"cannot type character {character!r}; only US keyboard ASCII is supported")
    return outputs


class Daemon:
    def __init__(self) -> None:
        self.lock = threading.RLock()
        self.config = load_config(CONFIG_PATH)
        raw = self.config.model_dump(mode="json")
        self.engine = MappingEngine(raw)
        self.hid = HidWriter()
        self.actions = ActionDispatcher()
        self.outbound: queue.SimpleQueue[tuple[int, Output, float]] = queue.SimpleQueue()
        self.scheduled: list[tuple[float, int, tuple[int, Output]]] = []
        self.sequence = 0
        self.generation = 0
        self.events: deque[dict[str, Any]] = deque(maxlen=200)
        self.event_id = 0
        self.capture_next = False
        self.last_capture: dict[str, Any] | None = None
        self.input_device: Any = None
        self.input_identity: dict[str, str] | None = None
        self.input_error: str | None = None
        self.last_config_mtime = self._mtime()
        self.started_at = time.monotonic()
        self.socket_server: _ControlServer | None = None
        self.stop_event = threading.Event()

    def _mtime(self) -> float | None:
        try:
            return CONFIG_PATH.stat().st_mtime
        except OSError:
            return None

    def _push(self, outputs: list[Output]) -> None:
        due = time.monotonic()
        generation = self.generation
        for output in outputs:
            if output.kind == "delay":
                due += output.delay_ms / 1000
            else:
                self.outbound.put((generation, output, due))

    def _switch(self, name: str) -> None:
        with self.lock:
            self.generation += 1
            self._push(self.engine.switch_mode(name))

    def _record(self, key: str, down: bool) -> None:
        self.event_id += 1
        event = {
            "id": self.event_id,
            "key": key,
            "down": down,
            "time": time.time(),
            "mode": self.engine.active_mode,
            "captured": False,
        }
        if self.capture_next and down:
            self.capture_next = False
            self.last_capture = {"key": key, "id": self.event_id}
            event["captured"] = True
        self.events.append(event)

    def _input_key(self, key: str, down: bool) -> None:
        with self.lock:
            before = self.engine.active_mode
            outputs = self.engine.process(key, down, time.monotonic())
            after = self.engine.active_mode
            if before != after:
                self.generation += 1
            self._push(outputs)
            self._record(key, down)

    def _reload_config(self) -> None:
        mtime = self._mtime()
        if mtime is None or mtime == self.last_config_mtime:
            return
        try:
            updated = load_config(CONFIG_PATH)
        except ConfigError as exc:
            self.input_error = str(exc)
            self.last_config_mtime = mtime
            return
        with self.lock:
            released = self.engine.configure(updated.model_dump(mode="json"))
            self.config = updated
            self.generation += 1
            self._push(released)
        self.input_error = None
        self.last_config_mtime = mtime

    @staticmethod
    def _devices() -> list[dict[str, str]]:
        from evdev import InputDevice, list_devices

        result = []
        for path in list_devices():
            try:
                device = InputDevice(path)
                result.append({"path": path, "name": device.name or "", "uniq": device.uniq or "", "phys": device.phys or ""})
                device.close()
            except OSError:
                continue
        return result

    def _device_matches(self, device: Any) -> bool:
        selector = self.config.device
        if not selector:
            return bool(device.capabilities().get(1))
        return all(
            not selector.get(field) or selector[field] == value
            for field, value in (("path", device.path), ("name", device.name), ("uniq", device.uniq), ("phys", device.phys))
        )

    def _connect_input(self) -> None:
        from evdev import InputDevice, list_devices

        for path in list_devices():
            device = None
            try:
                device = InputDevice(path)
                if not self._device_matches(device):
                    device.close()
                    continue
                device.grab()
                self.input_device = device
                self.input_identity = {
                    "path": device.path, "name": device.name or "",
                    "uniq": device.uniq or "", "phys": device.phys or "",
                }
                self.input_error = None
                return
            except OSError as exc:
                if device is not None:
                    try:
                        device.close()
                    except OSError as exc:
                        self.input_error = f"error closing keyboard device: {exc}"
                self.input_error = f"cannot grab {path}: {exc}"

    def _disconnect_input(self) -> None:
        with self.lock:
            self.generation += 1
            self._push(self.engine.release_all())
        device, self.input_device = self.input_device, None
        self.input_identity = None
        if device is not None:
            try:
                device.ungrab()
            except OSError:
                pass
            device.close()

    def _schedule_output(self, generation: int, output: Output, due: float) -> float:
        if output.kind == "delay":
            return due + output.delay_ms / 1000
        self.sequence += 1
        heapq.heappush(self.scheduled, (due, self.sequence, (generation, output)))
        return due

    def _dispatch_output(self, generation: int, output: Output) -> None:
        if generation != self.generation:
            return
        if output.kind == "key" and output.code:
            self.hid.key(output.code, bool(output.down))
        elif output.kind == "consumer" and output.code:
            self.hid.consumer(output.code, bool(output.down))
        elif output.kind == "type_text" and output.payload:
            try:
                due = time.monotonic()
                for item in _text_outputs(str(output.payload.get("text", ""))):
                    due = self._schedule_output(generation, item, due)
            except ValueError as exc:
                self.input_error = str(exc)
        elif output.kind == "pc_command" and output.payload:
            action = output.payload
            if action.get("transport") == "hid":
                keys = action.get("keys", [])
                if isinstance(keys, str):
                    keys = [keys]
                if not isinstance(keys, list) or not all(isinstance(key, str) for key in keys):
                    self.input_error = "pc_command hid keys must be a key name or list of names"
                    return
                due = time.monotonic()
                for key in keys:
                    due = self._schedule_output(generation, Output("key", key, True), due)
                for key in reversed(keys):
                    due = self._schedule_output(generation, Output("key", key, False), due)
            else:
                try:
                    future = self.actions.submit(action)
                    future.add_done_callback(lambda completed: self._action_finished(completed))
                except (RuntimeError, ValueError) as exc:
                    self.input_error = f"pc_command: {exc}"

    def _action_finished(self, future: Any) -> None:
        try:
            result = future.result()
            if not result.get("ok", True):
                self.input_error = f"pc_command failed: {result}"
        except Exception as exc:
            self.input_error = f"pc_command failed: {exc}"

    def _flush_outputs(self) -> None:
        while True:
            try:
                generation, output, due = self.outbound.get_nowait()
            except queue.Empty:
                break
            self._schedule_output(generation, output, due)
        now = time.monotonic()
        while self.scheduled and self.scheduled[0][0] <= now:
            item = heapq.heappop(self.scheduled)[2]
            self._dispatch_output(*item)
        self.hid.flush()

    def status(self, since: int = 0) -> dict[str, Any]:
        with self.lock:
            events = [event for event in self.events if event["id"] > since]
            return {
                "ok": True,
                "mode": self.engine.active_mode,
                "modes": list(self.config.modes),
                "keyboard_connected": self.input_device is not None,
                "keyboard": self.input_identity,
                "device_error": self.input_error,
                "gadget_connected": self.hid.connected,
                "gadget_state": self.hid.host_state,
                "daemon_uptime_seconds": round(time.monotonic() - self.started_at, 1),
                "dropped_hid_reports": self.hid.dropped_reports,
                "hid_error": self.hid.last_error,
                "events": events,
                "last_event_id": self.event_id,
                "capture": self.last_capture,
                "capture_waiting": self.capture_next,
            }

    def handle_control(self, payload: dict[str, Any]) -> dict[str, Any]:
        operation = payload.get("op")
        if operation == "status":
            return self.status(int(payload.get("since", 0)))
        if operation == "devices":
            try:
                return {"ok": True, "devices": self._devices()}
            except ImportError as exc:
                return {"ok": False, "error": f"python-evdev is unavailable: {exc}"}
        if operation == "capture":
            self.capture_next = True
            return {"ok": True, "waiting": True}
        if operation == "switch":
            try:
                self._switch(str(payload.get("mode", "")))
                return {"ok": True, "mode": payload["mode"]}
            except ValueError as exc:
                return {"ok": False, "error": str(exc)}
        if operation == "test_action":
            action = payload.get("action", {})
            try:
                if action.get("transport") == "hid":
                    self._push([Output("pc_command", payload=action)])
                    return {"ok": True, "status": "queued"}
                future = self.actions.submit(action)
                return {"ok": True, "result": future.result(timeout=min(float(action.get("timeout_seconds", 2)) + 1, 10))}
            except Exception as exc:
                return {"ok": False, "error": str(exc)}
        if operation == "test_macro":
            action = payload.get("action", {})
            if not isinstance(action, dict) or action.get("type") != "macro":
                return {"ok": False, "error": "a macro action is required"}
            with self.lock:
                self._push(self.engine._action("TEST", action, True, time.monotonic()))
            return {"ok": True, "status": "queued"}
        return {"ok": False, "error": f"unknown operation {operation!r}"}

    def run(self) -> None:
        self.socket_server = _ControlServer(str(SOCKET_PATH), self)
        os.chmod(SOCKET_PATH, 0o660)
        threading.Thread(target=self.socket_server.serve_forever, daemon=True).start()
        last_reload = 0.0
        try:
            while not self.stop_event.is_set():
                now = time.monotonic()
                if now - last_reload > 1:
                    self._reload_config()
                    last_reload = now
                if self.input_device is None:
                    try:
                        self._connect_input()
                    except (OSError, RuntimeError) as exc:
                        self.input_error = f"cannot enumerate input devices: {exc}"
                    if self.input_device is None:
                        self._flush_outputs()
                        self.stop_event.wait(1)
                        continue
                try:
                    ready, _, _ = select.select([self.input_device.fd], [], [], 0.01)
                    if ready:
                        for event in self.input_device.read():
                            if event.type != 1 or event.value not in (0, 1):
                                continue
                            key = evdev_code_to_name(event.code)
                            if key:
                                self._input_key(key, event.value == 1)
                except (OSError, IOError, ValueError) as exc:
                    self.input_error = f"keyboard disconnected: {exc}"
                    self._disconnect_input()
                    self.stop_event.wait(0.5)
                self._flush_outputs()
        finally:
            self._disconnect_input()
            self.hid.close()
            self.actions.close()
            if self.socket_server:
                self.socket_server.shutdown()
                self.socket_server.server_close()
            try:
                SOCKET_PATH.unlink()
            except FileNotFoundError:
                pass


class _ControlServer(socketserver.ThreadingUnixStreamServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, address: str, daemon: Daemon) -> None:
        self.daemon_app = daemon
        super().__init__(address, _ControlHandler)


class _ControlHandler(socketserver.StreamRequestHandler):
    def handle(self) -> None:
        try:
            line = self.rfile.readline(1_000_001)
            if len(line) > 1_000_000:
                response = {"ok": False, "error": "request too large"}
            else:
                payload = json.loads(line)
                if not isinstance(payload, dict):
                    raise ValueError("request must be a JSON object")
                response = self.server.daemon_app.handle_control(payload)  # type: ignore[attr-defined]
        except (json.JSONDecodeError, ValueError, OSError) as exc:
            response = {"ok": False, "error": str(exc)}
        self.wfile.write(json.dumps(response).encode("utf-8") + b"\n")


def main() -> None:
    import logging

    logging.basicConfig(level=os.environ.get("PI_KEYMUX_LOG_LEVEL", "INFO"))
    try:
        Daemon().run()
    except (ConfigError, OSError) as exc:
        raise SystemExit(f"pi-keymux-daemon: {exc}") from exc


if __name__ == "__main__":
    main()
