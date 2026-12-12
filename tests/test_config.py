import json
from pathlib import Path

import pytest

from pi_keymux.config import ConfigError, load_config, validate_config


ROOT = Path(__file__).parents[1]


def test_shipped_config_has_required_modes_and_valid_rules():
    config = load_config(ROOT / "config.json")
    assert set(config.modes) == {"Normal", "Custom", "Keybinds"}
    assert config.modes["Custom"].extends == "Normal"


def test_invalid_nested_rule_is_rejected_with_clear_error():
    payload = {
        "version": 1,
        "active_mode": "Normal",
        "modes": {
            "Normal": {"name": "Normal", "rules": {}},
            "Custom": {"name": "Custom", "extends": "Normal", "rules": {"KEY_A": {"type": []}}},
        },
    }
    with pytest.raises(ConfigError, match="type must be a string"):
        validate_config(payload)


def test_invalid_config_does_not_affect_existing_file(tmp_path):
    destination = tmp_path / "config.json"
    destination.write_text(json.dumps({
        "version": 1, "active_mode": "Normal",
        "modes": {"Normal": {"name": "Normal", "rules": {}}},
    }))
    with pytest.raises(ConfigError):
        validate_config({"version": 1, "active_mode": "Missing", "modes": {"Normal": {"name": "Normal"}}})
    assert load_config(destination).active_mode == "Normal"


@pytest.mark.parametrize(
    ("rule", "message"),
    [
        ({"type": "remap", "key": []}, "supported keyboard key"),
        ({"type": "chord", "keys": [[]]}, "non-empty list of key names"),
        ({"type": "consumer", "key": {}}, "supported consumer key"),
        ({"type": "macro", "steps": [{"type": "key", "key": []}]}, "not supported"),
        ({"type": "pc_command", "transport": "hid", "keys": [[]]}, "key name or list"),
    ],
)
def test_unhashable_key_values_are_rejected_as_config_errors(rule, message):
    payload = {
        "version": 1,
        "active_mode": "Custom",
        "modes": {
            "Normal": {"name": "Normal"},
            "Custom": {"name": "Custom", "extends": "Normal", "rules": {"KEY_A": rule}},
        },
    }
    with pytest.raises(ConfigError, match=message):
        validate_config(payload)


@pytest.mark.parametrize(
    "payload",
    [
        {
            "version": 1,
            "active_mode": "Normal",
            "modes": {"Normal": {"name": "Normal"}},
            "hotkeys": {"KEY_LEFTCTRL+KEY_F1": []},
        },
        {
            "version": 1,
            "active_mode": "Normal",
            "modes": {"Normal": {"name": "Normal"}},
            "emergency_chord": [[]],
        },
    ],
)
def test_unhashable_hotkey_values_are_rejected_as_config_errors(payload):
    with pytest.raises(ConfigError):
        validate_config(payload)
