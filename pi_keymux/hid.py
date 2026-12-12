"""USB HID report generation and resilient non-blocking gadget writes."""

from __future__ import annotations

import errno
import os
from pathlib import Path
import time

from .keymap import CONSUMER_TO_HID, KEY_TO_HID

KEYBOARD_REPORT_ID = 1
CONSUMER_REPORT_ID = 2
KEYBOARD_BITMAP_BYTES = 29


class HidWriter:
    """Writes report-ID keyboard and consumer reports to configfs hidg."""

    def __init__(self, path: str = "/dev/hidg0") -> None:
        self.path = Path(path)
        self.fd: int | None = None
        self.keys: set[str] = set()
        self.consumers: set[str] = set()
        self.dropped_reports = 0
        self.last_error: str | None = None
        self.pending_reports: dict[int, bytes] = {}
        self.next_retry = 0.0
        self._open()

    def _open(self) -> None:
        now = time.monotonic()
        if now < self.next_retry:
            return
        try:
            self.fd = os.open(self.path, os.O_WRONLY | os.O_NONBLOCK)
            self.next_retry = 0.0
        except OSError as exc:
            self.fd = None
            self.last_error = str(exc)
            self.next_retry = now + 0.1

    @property
    def connected(self) -> bool:
        return self.host_state in {"configured", "suspended"}

    @property
    def host_state(self) -> str:
        """Report UDC state separately from device-node availability."""
        try:
            udc_name = Path("/sys/kernel/config/usb_gadget/pi-keymux/UDC").read_text().strip()
            if not udc_name:
                return "not attached"
            return Path("/sys/class/udc", udc_name, "state").read_text().strip()
        except OSError:
            return "unavailable"

    def _write(self, report: bytes) -> None:
        report_id = report[0]
        if self.fd is None:
            self._open()
        if self.fd is None:
            self.dropped_reports += 1
            self.pending_reports[report_id] = report
            return
        try:
            written = os.write(self.fd, report)
            if written != len(report):
                raise OSError(errno.EIO, "short HID report write")
            self.last_error = None
            self.pending_reports.pop(report_id, None)
        except OSError as exc:
            self.dropped_reports += 1
            self.last_error = str(exc)
            self.pending_reports[report_id] = report
            try:
                os.close(self.fd)
            except OSError:
                pass
            self.fd = None
            self.next_retry = time.monotonic() + 0.1

    def flush(self) -> None:
        """Retry the latest state for disconnected or temporarily busy endpoints."""
        for report in tuple(self.pending_reports.values()):
            self._write(report)

    def _keyboard_report(self) -> bytes:
        bitmap = bytearray(KEYBOARD_BITMAP_BYTES)
        for key in self.keys:
            usage = KEY_TO_HID.get(key)
            if usage is not None and 0 <= usage < KEYBOARD_BITMAP_BYTES * 8:
                bitmap[usage // 8] |= 1 << (usage % 8)
        return bytes([KEYBOARD_REPORT_ID]) + bytes(bitmap)

    def _consumer_report(self) -> bytes:
        usage = next((CONSUMER_TO_HID[k] for k in self.consumers if k in CONSUMER_TO_HID), 0)
        return bytes([CONSUMER_REPORT_ID, usage & 0xFF, (usage >> 8) & 0xFF])

    def key(self, code: str, down: bool) -> None:
        if code not in KEY_TO_HID:
            return
        (self.keys.add if down else self.keys.discard)(code)
        self._write(self._keyboard_report())

    def consumer(self, code: str, down: bool) -> None:
        if code not in CONSUMER_TO_HID:
            return
        (self.consumers.add if down else self.consumers.discard)(code)
        self._write(self._consumer_report())

    def release_all(self) -> None:
        if self.keys:
            self.keys.clear()
            self._write(self._keyboard_report())
        if self.consumers:
            self.consumers.clear()
            self._write(self._consumer_report())

    def close(self) -> None:
        self.release_all()
        if self.fd is not None:
            try:
                os.close(self.fd)
            except OSError as exc:
                self.last_error = str(exc)
            self.fd = None
