import pytest

from pi_keymux.daemon import _text_outputs


def test_text_translation_handles_ascii_and_shifted_characters():
    outputs = _text_outputs("aA!")
    assert [(event.code, event.down) for event in outputs] == [
        ("KEY_A", True), ("KEY_A", False),
        ("KEY_LEFTSHIFT", True), ("KEY_A", True), ("KEY_A", False), ("KEY_LEFTSHIFT", False),
        ("KEY_LEFTSHIFT", True), ("KEY_1", True), ("KEY_1", False), ("KEY_LEFTSHIFT", False),
    ]


def test_text_translation_reports_unsupported_unicode():
    with pytest.raises(ValueError, match="US keyboard ASCII"):
        _text_outputs("café")
