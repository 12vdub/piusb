from pi_keymux.mapping import MappingEngine


def make_engine(modes, active="Normal", emergency=None):
    return MappingEngine({
        "active_mode": active,
        "modes": modes,
        "hotkeys": {},
        "emergency_chord": ["KEY_LEFTCTRL", "KEY_LEFTALT", "KEY_ESC"] if emergency is None else emergency,
    })


def test_simple_remap_down_and_up():
    engine = make_engine({"Normal": {"rules": {"KEY_A": {"type": "remap", "key": "KEY_B"}}}})
    assert [(o.code, o.down) for o in engine.process("KEY_A", True, 0)] == [("KEY_B", True)]
    assert [(o.code, o.down) for o in engine.process("KEY_A", False, 0.1)] == [("KEY_B", False)]


def test_default_mode_passes_consumer_media_keys():
    engine = make_engine({"Normal": {"rules": {}}})
    assert [(o.kind, o.code, o.down) for o in engine.process("KEY_VOLUMEUP", True, 0)] == [
        ("consumer", "KEY_VOLUMEUP", True),
    ]
    assert [(o.kind, o.code, o.down) for o in engine.process("KEY_VOLUMEUP", False, .1)] == [
        ("consumer", "KEY_VOLUMEUP", False),
    ]


def test_chord_emits_down_then_releases_in_reverse_order():
    engine = make_engine({"Normal": {"rules": {"KEY_A": {
        "type": "chord", "keys": ["KEY_LEFTCTRL", "KEY_C"],
    }}}})
    assert [(o.code, o.down) for o in engine.process("KEY_A", True, 0)] == [
        ("KEY_LEFTCTRL", True), ("KEY_C", True),
    ]
    assert [(o.code, o.down) for o in engine.process("KEY_A", False, .1)] == [
        ("KEY_C", False), ("KEY_LEFTCTRL", False),
    ]


def test_shared_remap_target_stays_down_until_all_sources_release():
    mode = {"rules": {
        "KEY_A": {"type": "remap", "key": "KEY_B"},
        "KEY_C": {"type": "remap", "key": "KEY_B"},
    }}
    engine = make_engine({"Normal": mode})
    assert [(o.code, o.down) for o in engine.process("KEY_A", True, 0)] == [("KEY_B", True)]
    assert engine.process("KEY_C", True, .01) == []
    assert engine.process("KEY_A", False, .02) == []
    assert [(o.code, o.down) for o in engine.process("KEY_C", False, .03)] == [("KEY_B", False)]


def test_tap_hold_emits_tap_or_hold_at_timeout():
    mode = {"rules": {"KEY_CAPSLOCK": {
        "type": "tap_hold", "timeout_ms": 100,
        "tap": {"type": "remap", "key": "KEY_ESC"},
        "hold": {"type": "remap", "key": "KEY_LEFTCTRL"},
    }}}
    engine = make_engine({"Normal": mode})
    assert engine.process("KEY_CAPSLOCK", True, 0) == []
    tapped = engine.process("KEY_CAPSLOCK", False, 0.05)
    assert [(o.code, o.down) for o in tapped] == [("KEY_ESC", True), ("KEY_ESC", False)]
    engine.process("KEY_CAPSLOCK", True, 1)
    held = engine.tick(1.11)
    assert [(o.code, o.down) for o in held] == [("KEY_LEFTCTRL", True)]
    released = engine.process("KEY_CAPSLOCK", False, 1.2)
    assert [(o.code, o.down) for o in released] == [("KEY_LEFTCTRL", False)]


def test_layer_mapping_is_active_only_while_layer_key_held():
    mode = {"rules": {
        "KEY_RIGHTALT": {"type": "layer", "name": "nav", "map": {
            "KEY_H": {"type": "remap", "key": "KEY_LEFT"},
        }},
    }}
    engine = make_engine({"Normal": mode})
    assert engine.process("KEY_RIGHTALT", True, 0) == []
    assert [(o.code, o.down) for o in engine.process("KEY_H", True, .01)] == [("KEY_LEFT", True)]
    engine.process("KEY_H", False, .02)
    engine.process("KEY_RIGHTALT", False, .03)
    assert [(o.code, o.down) for o in engine.process("KEY_H", True, .04)] == [("KEY_H", True)]


def test_layer_release_does_not_change_binding_for_already_held_key():
    mode = {"rules": {
        "KEY_RIGHTALT": {"type": "layer", "name": "nav", "map": {
            "KEY_H": {"type": "remap", "key": "KEY_LEFT"},
        }},
    }}
    engine = make_engine({"Normal": mode})
    engine.process("KEY_RIGHTALT", True, 0)
    engine.process("KEY_H", True, .01)
    engine.process("KEY_RIGHTALT", False, .02)
    released = engine.process("KEY_H", False, .03)
    assert [(o.code, o.down) for o in released] == [("KEY_LEFT", False)]


def test_same_layer_remains_active_until_every_layer_key_is_released():
    mode = {"rules": {
        "KEY_RIGHTALT": {"type": "layer", "name": "nav", "map": {}},
        "KEY_LEFTALT": {"type": "layer", "name": "nav", "map": {
            "KEY_H": {"type": "remap", "key": "KEY_LEFT"},
        }},
    }}
    engine = make_engine({"Normal": mode})
    engine.process("KEY_RIGHTALT", True, 0)
    engine.process("KEY_LEFTALT", True, .01)
    engine.process("KEY_RIGHTALT", False, .02)
    output = engine.process("KEY_H", True, .03)
    assert [(event.code, event.down) for event in output] == [("KEY_LEFT", True)]


def test_macro_preserves_order_and_delay_steps():
    engine = make_engine({"Normal": {"rules": {"KEY_A": {
        "type": "macro", "steps": [
            {"type": "key", "key": "KEY_B"},
            {"type": "delay", "ms": 25},
            {"type": "key", "key": "KEY_C"},
        ],
    }}}})
    output = engine.process("KEY_A", True, 0)
    assert [(o.kind, o.code, o.down, o.delay_ms) for o in output] == [
        ("key", "KEY_B", True, 0), ("key", "KEY_B", False, 0),
        ("delay", None, None, 25), ("key", "KEY_C", True, 0), ("key", "KEY_C", False, 0),
    ]


def test_mode_switch_releases_held_output():
    engine = make_engine({
        "Normal": {"rules": {"KEY_A": {"type": "remap", "key": "KEY_B"}}},
        "Custom": {"extends": "Normal", "rules": {}},
    })
    engine.process("KEY_A", True, 0)
    switched = engine.switch_mode("Custom")
    assert [(o.code, o.down) for o in switched] == [("KEY_B", False)]


def test_emergency_chord_returns_to_normal():
    engine = make_engine({
        "Normal": {"rules": {}},
        "Custom": {"rules": {"KEY_A": {"type": "remap", "key": "KEY_B"}}},
    }, active="Custom")
    engine.process("KEY_A", True, 0)
    engine.process("KEY_LEFTCTRL", True, .01)
    engine.process("KEY_LEFTALT", True, .02)
    output = engine.process("KEY_ESC", True, .03)
    assert engine.active_mode == "Normal"
    assert ("KEY_B", False) in [(event.code, event.down) for event in output]


def test_hard_coded_emergency_chord_works_when_config_disables_configured_chords():
    engine = make_engine({
        "Normal": {"rules": {}},
        "Custom": {"rules": {"KEY_A": {"type": "remap", "key": "KEY_B"}}},
    }, active="Custom", emergency=[])
    engine.process("KEY_LEFTCTRL", True, 0)
    engine.process("KEY_LEFTALT", True, .01)
    engine.process("KEY_ESC", True, .02)
    assert engine.active_mode == "Normal"
