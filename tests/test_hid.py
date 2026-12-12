from pi_keymux.hid import HidWriter


def test_keyboard_report_is_bitmap_with_f13_f24_and_modifiers():
    writer = HidWriter.__new__(HidWriter)
    writer.keys = {"KEY_A", "KEY_LEFTCTRL", "KEY_F13", "KEY_F24"}
    report = writer._keyboard_report()
    assert len(report) == 30
    assert report[0] == 1
    assert report[1] & (1 << 4)
    assert report[14] & (1 << (0x68 % 8))
    assert report[15] & (1 << (0x73 % 8))
    assert report[29] & 1


def test_consumer_report_uses_separate_report_id_and_usage():
    writer = HidWriter.__new__(HidWriter)
    writer.consumers = {"KEY_VOLUMEUP"}
    assert writer._consumer_report() == bytes([2, 0xE9, 0])


def test_latest_hid_state_is_retried_after_endpoint_recovers(monkeypatch):
    writer = HidWriter.__new__(HidWriter)
    writer.fd = 7
    writer.pending_reports = {1: b"\x01\x00"}
    writer.dropped_reports = 0
    writer.last_error = "temporarily unavailable"
    written = []
    monkeypatch.setattr("pi_keymux.hid.os.write", lambda fd, report: written.append((fd, report)) or len(report))
    def ignore_close(fd):
        assert fd == 7

    monkeypatch.setattr("pi_keymux.hid.os.close", ignore_close)
    writer.flush()
    assert written == [(7, b"\x01\x00")]
    assert writer.pending_reports == {}
