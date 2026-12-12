"""Pure, deterministic keyboard mapping state machine."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from .keymap import CONSUMER_TO_HID, KEY_TO_HID

HARD_CODED_EMERGENCY_CHORD = frozenset({"KEY_LEFTCTRL", "KEY_LEFTALT", "KEY_ESC"})


@dataclass(frozen=True)
class Output:
    kind: str
    code: str | None = None
    down: bool | None = None
    delay_ms: int = 0
    payload: dict[str, Any] | None = None


class MappingEngine:
    """Maps named input key transitions to output events, without I/O."""

    def __init__(self, config: dict[str, Any], now: float = 0.0) -> None:
        self.configure(config, now=now)

    def configure(self, config: dict[str, Any], now: float = 0.0) -> list[Output]:
        released = self.release_all()
        self.config = config
        self.modes = config["modes"]
        self.active_mode = config.get("active_mode", "Normal")
        self.pressed: set[str] = set()
        self.output_down: set[str] = set()
        self.output_counts: dict[str, int] = {}
        self.bindings: dict[str, dict[str, Any]] = {}
        self.layers: set[str] = set()
        self.layer_sources: dict[str, set[str]] = {}
        self.pending_tap_hold: dict[str, tuple[float, dict[str, Any], bool]] = {}
        self.consumers_down: set[str] = set()
        self.consumer_counts: dict[str, int] = {}
        self.now = now
        return released

    def _mode_rules(self, name: str | None = None) -> dict[str, dict[str, Any]]:
        mode_name = name or self.active_mode
        mode = self.modes[mode_name]
        inherited = self._mode_rules(mode["extends"]) if mode.get("extends") else {}
        inherited.update(mode.get("rules", {}))
        return inherited

    def _emit_key(self, code: str, down: bool) -> list[Output]:
        if code not in KEY_TO_HID:
            return []
        if down:
            count = self.output_counts.get(code, 0)
            self.output_counts[code] = count + 1
            if count:
                return []
            self.output_down.add(code)
            return [Output("key", code, True)]
        count = self.output_counts.get(code, 0)
        if count <= 0:
            return []
        if count > 1:
            self.output_counts[code] = count - 1
            return []
        self.output_counts.pop(code, None)
        self.output_down.discard(code)
        return [Output("key", code, False)]

    def _emit_consumer(self, code: str, down: bool) -> list[Output]:
        if code not in CONSUMER_TO_HID:
            return []
        if down:
            count = self.consumer_counts.get(code, 0)
            self.consumer_counts[code] = count + 1
            if count:
                return []
            self.consumers_down.add(code)
            return [Output("consumer", code, True)]
        count = self.consumer_counts.get(code, 0)
        if count <= 0:
            return []
        if count > 1:
            self.consumer_counts[code] = count - 1
            return []
        self.consumer_counts.pop(code, None)
        self.consumers_down.discard(code)
        return [Output("consumer", code, False)]

    def release_all(self) -> list[Output]:
        outputs = [Output("key", code, False) for code in sorted(getattr(self, "output_down", set()))]
        outputs += [Output("consumer", code, False) for code in sorted(getattr(self, "consumers_down", set()))]
        self.output_down = set()
        self.output_counts = {}
        self.bindings = {}
        self.consumers_down = set()
        self.consumer_counts = {}
        self.layers = set()
        self.layer_sources = {}
        self.pending_tap_hold = {}
        self.pressed = set()
        return outputs

    def switch_mode(self, name: str) -> list[Output]:
        if name not in self.modes:
            raise ValueError(f"unknown mode {name!r}")
        outputs = self.release_all()
        self.active_mode = name
        return outputs

    def _action(self, key: str, action: dict[str, Any], down: bool, now: float) -> list[Output]:
        kind = action.get("type", "remap")
        if kind in {"disabled", "disable"}:
            return []
        if kind == "layer":
            layer = action.get("name", key)
            if down:
                self.layer_sources.setdefault(layer, set()).add(key)
                self.layers.add(layer)
            else:
                sources = self.layer_sources.get(layer)
                if sources is not None:
                    sources.discard(key)
                    if not sources:
                        self.layer_sources.pop(layer, None)
                        self.layers.discard(layer)
            return []
        if kind == "tap_hold":
            if down:
                timeout = max(0, int(action.get("timeout_ms", 200))) / 1000
                self.pending_tap_hold[key] = (now + timeout, action, False)
                return []
            pending = self.pending_tap_hold.pop(key, None)
            if pending is None:
                return []
            deadline, spec, held = pending
            if held:
                return self._action(key, spec.get("hold", {}), False, now)
            if now <= deadline:
                tap = spec.get("tap", {})
                return self._action(key, tap, True, now) + self._action(key, tap, False, now)
            return []
        if kind == "macro":
            if not down:
                return []
            outputs: list[Output] = []
            for step in action.get("steps", []):
                step_type = step.get("type", "key")
                if step_type == "delay":
                    outputs.append(Output("delay", delay_ms=max(0, int(step.get("ms", 0)))))
                elif step_type == "type_text":
                    outputs.append(Output("type_text", payload={"text": str(step.get("text", ""))}))
                elif step_type == "pc_command":
                    outputs.append(Output("pc_command", payload=step))
                elif step_type == "consumer":
                    consumer = step.get("key")
                    outputs.extend(self._emit_consumer(consumer, True))
                    outputs.extend(self._emit_consumer(consumer, False))
                elif step_type in {"key_down", "key_up"}:
                    outputs.extend(self._emit_key(step.get("key"), step_type == "key_down"))
                else:
                    step_key = step.get("key")
                    if step_key in KEY_TO_HID:
                        outputs.extend(self._emit_key(step_key, True))
                        outputs.extend(self._emit_key(step_key, False))
            return outputs
        if kind == "pc_command":
            return [Output("pc_command", payload=action)] if down else []
        if kind == "consumer":
            code = action.get("key", key)
            return self._emit_consumer(code, down)
        if kind == "chord":
            keys = action.get("keys", [])
            if down:
                outputs = []
                for member in keys:
                    outputs.extend(self._emit_key(member, True))
                return outputs
            outputs = []
            for member in reversed(keys):
                outputs.extend(self._emit_key(member, False))
            return outputs
        if kind == "remap":
            target = action.get("key")
            if target:
                return self._emit_key(target, down)
            return []
        return []

    def tick(self, now: float) -> list[Output]:
        """Advance timers and activate holds whose configured threshold elapsed."""
        self.now = now
        outputs: list[Output] = []
        for key, (deadline, action, held) in list(self.pending_tap_hold.items()):
            if not held and now >= deadline:
                self.pending_tap_hold[key] = (deadline, action, True)
                outputs.extend(self._action(key, action.get("hold", {}), True, now))
        return outputs

    def process(self, key: str, down: bool, now: float) -> list[Output]:
        self.now = now
        outputs = self.tick(now)
        if down == (key in self.pressed):
            return outputs
        if down:
            self.pressed.add(key)
        else:
            self.pressed.discard(key)

        emergency = set(self.config.get("emergency_chord", [])) | HARD_CODED_EMERGENCY_CHORD
        if down and emergency and emergency <= self.pressed:
            outputs.extend(self.switch_mode("Normal"))
            return outputs

        hotkeys = self.config.get("hotkeys", {})
        for chord, mode_name in hotkeys.items():
            members = set(chord.split("+"))
            if down and members <= self.pressed:
                outputs.extend(self.switch_mode(mode_name))
                return outputs

        rules = self._mode_rules()
        if not down and key in self.pending_tap_hold:
            action = self.pending_tap_hold[key][1]
            self.bindings.pop(key, None)
            return outputs + self._action(key, action, False, now)

        layer_map: dict[str, dict[str, Any]] = {}
        for rule in rules.values():
            if rule.get("type") == "layer" and rule.get("name") in self.layers:
                layer_map.update(rule.get("map", {}))
        passthrough = (
            {"type": "consumer", "key": key}
            if key in CONSUMER_TO_HID
            else {"type": "remap", "key": key}
        )
        selected_action = layer_map.get(key, rules.get(key, passthrough))
        if down:
            self.bindings[key] = selected_action
            action = selected_action
        else:
            action = self.bindings.pop(key, selected_action)
        outputs.extend(self._action(key, action, down, now))
        return outputs
