"""Configuration loading, validation, atomic writes, and backup management."""

from __future__ import annotations

import json
import math
import os
import shutil
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from .keymap import CONSUMER_TO_HID, KEY_TO_HID

DEFAULT_CONFIG = Path("/etc/pi-keymux/config.json")
CONFIG_PATH = Path(os.environ.get("PI_KEYMUX_CONFIG", str(DEFAULT_CONFIG)))
BACKUP_DIR = Path("/etc/pi-keymux/backups")


class ModeConfig(BaseModel):
    model_config = ConfigDict(extra="allow")

    name: str
    extends: str | None = None
    rules: dict[str, dict[str, Any]] = Field(default_factory=dict)
    hotkey: list[str] | None = None
    deck: list[dict[str, Any]] = Field(default_factory=list)


class KeymuxConfig(BaseModel):
    model_config = ConfigDict(extra="allow")

    version: int = 1
    active_mode: str = "Normal"
    modes: dict[str, ModeConfig]
    device: dict[str, Any] = Field(default_factory=dict)
    hotkeys: dict[str, str] = Field(default_factory=dict)
    emergency_chord: list[str] = Field(default_factory=lambda: ["KEY_LEFTCTRL", "KEY_LEFTALT", "KEY_ESC"])
    web: dict[str, Any] = Field(default_factory=dict)
    pc_agent: dict[str, Any] = Field(default_factory=dict)

    @model_validator(mode="after")
    def validate_mode_graph(self) -> "KeymuxConfig":
        if self.version != 1:
            raise ValueError(f"unsupported config version {self.version}; expected 1")
        if not self.modes:
            raise ValueError("at least one mode is required")
        if "Normal" not in self.modes:
            raise ValueError("a Normal mode is required for emergency recovery")
        if self.modes["Normal"].rules or self.modes["Normal"].extends:
            raise ValueError("Normal must be a passthrough mode without inherited rules")
        if self.active_mode not in self.modes:
            raise ValueError(f"active_mode {self.active_mode!r} does not exist")
        for chord, target in self.hotkeys.items():
            if (
                not isinstance(chord, str)
                or not chord
                or any(not part for part in chord.split("+"))
                or not isinstance(target, str)
                or target not in self.modes
            ):
                raise ValueError(f"hotkey {chord!r} must target an existing mode")
            if any(part not in KEY_TO_HID for part in chord.split("+")):
                raise ValueError(f"hotkey {chord!r} contains an unsupported keyboard key")
        for key in self.emergency_chord:
            if not isinstance(key, str) or key not in KEY_TO_HID:
                raise ValueError(f"emergency chord contains unsupported key {key!r}")
        for mode_name, mode in self.modes.items():
            if mode.name != mode_name:
                raise ValueError(f"mode key {mode_name!r} must match its name field")
            if mode.extends and mode.extends not in self.modes:
                raise ValueError(f"mode {mode_name!r} extends missing mode {mode.extends!r}")
            for key, rule in mode.rules.items():
                if key not in KEY_TO_HID and key not in CONSUMER_TO_HID:
                    raise ValueError(f"unsupported input key {key!r} in mode {mode_name!r}")
                _validate_rule(rule, f"modes.{mode_name}.rules.{key}")
            for index, button in enumerate(mode.deck):
                button_path = f"modes.{mode_name}.deck.{index}"
                for field in ("label", "icon", "color"):
                    if field in button and not isinstance(button[field], str):
                        raise ValueError(f"{button_path}.{field} must be a string")
                if "show_status" in button and not isinstance(button["show_status"], bool):
                    raise ValueError(f"{button_path}.show_status must be a boolean")
                action = button.get("action")
                if not isinstance(action, dict):
                    raise ValueError(f"{button_path}.action must be an object")
                if action.get("type") == "macro":
                    _validate_rule(action, f"{button_path}.action")
                elif action.get("type") == "pc_command":
                    _validate_pc_command(action, f"{button_path}.action")
                else:
                    raise ValueError(f"{button_path}.action must be a macro or pc_command")
            seen = {mode_name}
            current = mode.extends
            while current:
                if current in seen:
                    raise ValueError(f"mode inheritance cycle involving {current!r}")
                seen.add(current)
                current = self.modes[current].extends
        if any(not isinstance(value, str) for value in self.device.values()):
            raise ValueError("device selector values must be strings")
        for field in ("host",):
            if field in self.web and not isinstance(self.web[field], str):
                raise ValueError(f"web.{field} must be a string")
        if "port" in self.web and (not isinstance(self.web["port"], int) or not 1 <= self.web["port"] <= 65535):
            raise ValueError("web.port must be between 1 and 65535")
        return self


def _validate_rule(rule: Any, path: str) -> None:
    if not isinstance(rule, dict):
        raise ValueError(f"{path} must be an object")
    kind = rule.get("type", "remap")
    if not isinstance(kind, str):
        raise ValueError(f"{path}.type must be a string")
    if kind in {"disabled", "disable"}:
        return
    if kind == "remap":
        target = rule.get("key")
        if not isinstance(target, str) or target not in KEY_TO_HID:
            raise ValueError(f"{path}.key must be a supported keyboard key name")
    elif kind == "chord":
        keys = rule.get("keys")
        if not isinstance(keys, list) or not keys or not all(isinstance(key, str) and key in KEY_TO_HID for key in keys):
            raise ValueError(f"{path}.keys must be a non-empty list of key names")
    elif kind == "tap_hold":
        timeout = rule.get("timeout_ms", 200)
        if not isinstance(timeout, int) or isinstance(timeout, bool) or timeout < 0:
            raise ValueError(f"{path}.timeout_ms must be non-negative")
        for branch in ("tap", "hold"):
            _validate_rule(rule.get(branch), f"{path}.{branch}")
    elif kind == "layer":
        if not isinstance(rule.get("name"), str) or not isinstance(rule.get("map", {}), dict):
            raise ValueError(f"{path} layer requires a name and mapping object")
        for key, child in rule.get("map", {}).items():
            if key not in KEY_TO_HID and key not in CONSUMER_TO_HID:
                raise ValueError(f"{path}.map contains unsupported input key {key!r}")
            _validate_rule(child, f"{path}.map.{key}")
    elif kind == "consumer":
        target = rule.get("key")
        if not isinstance(target, str) or target not in CONSUMER_TO_HID:
            raise ValueError(f"{path}.key must be a supported consumer key name")
    elif kind == "macro":
        steps = rule.get("steps")
        if not isinstance(steps, list):
            raise ValueError(f"{path}.steps must be a list")
        if len(steps) > 256:
            raise ValueError(f"{path}.steps exceeds 256 steps")
        for index, step in enumerate(steps):
            step_path = f"{path}.steps.{index}"
            if not isinstance(step, dict):
                raise ValueError(f"{step_path} must be an object")
            step_kind = step.get("type", "key")
            if not isinstance(step_kind, str):
                raise ValueError(f"{step_path}.type must be a string")
            if step_kind in {"key", "key_down", "key_up", "consumer"}:
                supported = CONSUMER_TO_HID if step_kind == "consumer" else KEY_TO_HID
                target = step.get("key")
                if not isinstance(target, str) or target not in supported:
                    raise ValueError(f"{step_path}.key is not supported for {step_kind}")
            elif step_kind == "delay":
                delay = step.get("ms", 0)
                if not isinstance(delay, int) or isinstance(delay, bool) or delay < 0:
                    raise ValueError(f"{step_path}.ms must be non-negative")
            elif step_kind == "type_text":
                if not isinstance(step.get("text", ""), str):
                    raise ValueError(f"{step_path}.text must be a string")
                if len(step.get("text", "")) > 4096:
                    raise ValueError(f"{step_path}.text exceeds 4096 characters")
            elif step_kind == "pc_command":
                _validate_pc_command(step, step_path)
            else:
                raise ValueError(f"{step_path}.type {step_kind!r} is unsupported")
    elif kind == "pc_command":
        _validate_pc_command(rule, path)
    else:
        raise ValueError(f"{path}.type {kind!r} is unsupported")


def _validate_pc_command(action: dict[str, Any], path: str) -> None:
    transport = action.get("transport")
    if not isinstance(transport, str):
        raise ValueError(f"{path}.transport must be a string")
    if transport not in {"hid", "http", "usb_serial"}:
        raise ValueError(f"{path}.transport must be hid, http, or usb_serial")
    if transport == "hid":
        keys = action.get("keys", [])
        if not isinstance(keys, (list, str)) or not all(
            isinstance(key, str) and key in KEY_TO_HID
            for key in ([keys] if isinstance(keys, str) else keys)
        ):
            raise ValueError(f"{path}.keys must be a key name or list of names")
    elif transport == "http":
        method = action.get("method", "POST")
        if not isinstance(method, str) or method not in {"GET", "POST"}:
            raise ValueError(f"{path}.method must be GET or POST")
        url = action.get("url", "")
        if not isinstance(url, str) or not url.startswith(("http://", "https://")):
            raise ValueError(f"{path}.url must be an HTTP(S) URL")
        timeout = action.get("timeout_seconds", 2)
        if not isinstance(timeout, (int, float)) or isinstance(timeout, bool) or not math.isfinite(timeout) or not 0 < timeout <= 30:
            raise ValueError(f"{path}.timeout_seconds must be between 0 and 30")
        retries = action.get("retries", 0)
        if not isinstance(retries, int) or isinstance(retries, bool) or not 0 <= retries <= 5:
            raise ValueError(f"{path}.retries must be between 0 and 5")
    elif transport == "usb_serial":
        serial_args = action.get("args", [])
        if (
            not isinstance(action.get("name"), str)
            or not action.get("name")
            or not isinstance(serial_args, list)
            or not all(isinstance(arg, str) for arg in serial_args)
        ):
            raise ValueError(f"{path} usb_serial action requires a string name and args list")
        if not isinstance(action.get("token", ""), str):
            raise ValueError(f"{path}.token must be a string")
        timeout = action.get("timeout_seconds", 1)
        if not isinstance(timeout, (int, float)) or isinstance(timeout, bool) or not math.isfinite(timeout) or not 0 < timeout <= 30:
            raise ValueError(f"{path}.timeout_seconds must be between 0 and 30")


class ConfigError(ValueError):
    """A user-facing configuration error."""


def validate_config(data: Any) -> KeymuxConfig:
    try:
        return KeymuxConfig.model_validate(data)
    except ValidationError as exc:
        details = "; ".join(
            f"{'.'.join(str(part) for part in error['loc'])}: {error['msg']}"
            for error in exc.errors()
        )
        raise ConfigError(f"invalid pi-keymux configuration: {details}") from exc


def load_config(path: Path = DEFAULT_CONFIG) -> KeymuxConfig:
    try:
        with path.open(encoding="utf-8") as stream:
            data = json.load(stream)
    except (OSError, json.JSONDecodeError) as exc:
        raise ConfigError(f"cannot read config {path}: {exc}") from exc
    return validate_config(data)


def _backup(path: Path, backup_dir: Path, keep: int) -> None:
    if not path.exists() or keep <= 0:
        return
    backup_dir.mkdir(parents=True, exist_ok=True)
    timestamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    destination = backup_dir / f"config-{timestamp}.json"
    shutil.copy2(path, destination)
    backups = sorted(backup_dir.glob("config-*.json"))
    for old in backups[:-keep]:
        old.unlink()


def save_config(
    data: Any,
    path: Path = DEFAULT_CONFIG,
    backup_dir: Path = BACKUP_DIR,
    keep_backups: int = 10,
) -> KeymuxConfig:
    config = validate_config(data)
    path.parent.mkdir(parents=True, exist_ok=True)
    _backup(path, backup_dir, keep_backups)
    fd, temporary_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(config.model_dump(mode="json"), stream, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(temporary_name, 0o640)
        os.replace(temporary_name, path)
    except Exception:
        try:
            os.unlink(temporary_name)
        except FileNotFoundError:
            pass
        raise
    return config


def restore_backup(name: str, path: Path = DEFAULT_CONFIG, backup_dir: Path = BACKUP_DIR) -> KeymuxConfig:
    if Path(name).name != name or not name.endswith(".json"):
        raise ConfigError("invalid backup filename")
    backup = backup_dir / name
    try:
        with backup.open(encoding="utf-8") as stream:
            data = json.load(stream)
    except (OSError, json.JSONDecodeError) as exc:
        raise ConfigError(f"cannot read backup {name}: {exc}") from exc
    return save_config(data, path=path, backup_dir=backup_dir)
